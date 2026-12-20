"""Henter Fight club-kamper rett fra gambinomafia.no med brukerens egen innlogging.

Bare lesing: de samme to kallene som spillsiden selv gjør når den lastes
(api/fightClub/state og api/fightClub/history). Ingen kall som endrer noe i spillet.
Ved antibot-sperre, utløpt innlogging eller andre avvisninger stopper synken og
venter på at brukeren kobler til på nytt.

Antibot-vakt (lagt til 19.12.2026):
ALLE forespørsler til spillet går gjennom _http (live-strømmen gjennom _gate). Der
sjekkes hvert svar for antibot. Ved første tegn stopper hele appen: ingen løkke kan
sende noe mer, stoppen lagres i databasen (gjelder også etter omstart), og siden
varsler med rødt felt, lyd og skrivebordsvarsel. Bare brukeren kan starte igjen,
med egen knapp etter å ha løst sjekken i spillet. Hele appen deler også én kvote:
minst REQ_MIN_GAP sekunder mellom to forespørsler og høyst REQ_MAX_10MIN per 10 min.
"""
import collections
import gzip
import html
import json
import os
import random
import re
import shlex
import socket
import threading
import time
import urllib.error
import urllib.request
import zlib

from datetime import datetime, timedelta
from urllib.parse import urlsplit

MYPAGE_EVERY = 180      # sekunder mellom henting av «Min side» mens dashbordet er åpent (var 15 s)
MYPAGE_MIN_GAP = 30     # aldri «Min side» tettere enn dette, heller ikke etter hendelser (var 5 s)
SYNC_MIN_GAP = 60       # aldri Fight club-synk tettere enn dette, heller ikke etter hendelser (var 2 s)
REQ_MIN_GAP = 10        # sekunder mellom to forespørsler til spillet, uansett hvilken del av appen som spør
REQ_MAX_10MIN = 20      # høyst så mange forespørsler til spillet per 10 minutter for hele appen

METHODS = {"KO": "KO", "SUBMISSION": "Submission", "DECISION": "Poeng"}
KEEP_HEADERS = ("user-agent", "cookie", "x-csrf-token", "referer", "accept-language")
ANTIBOT_MSG = ("Spillet ba om antibot-sjekk. Appen har stoppet ALL henting fra spillet. Løs sjekken i spillet selv, "
               "og start appen igjen med knappen i det røde feltet først etterpå.")
# Antibot-siden (HTML) som spillet viser i stedet for den siden du ba om. Vanlige sider har bare oversettelsene
# «shell.ANTIBOT_TITLE» og «shell.ANTIBOT_COOLDOWN», så ordet alene i en HTML-side er IKKE et tegn.
ANTIBOT_HTML = re.compile(r"__antibotLockoutActive\s*=\s*true|name=\"submitAntibot\"|class=\"antibot-v\d|"
                          r"<h1>\s*Antibot\s*</h1>|api/antibot/")
ANTIBOT_JSON_FIELDS = ("error", "error_msg", "errorMsg", "message", "msg", "code", "status", "type", "reason",
                       "redirect", "redirectTo", "url", "location")


class GmError(Exception):
    def __init__(self, msg, stop=True):
        super().__init__(msg)
        self.stop = stop


class AntibotError(GmError):
    """Spillet viste antibot. Hele appen er stoppet til brukeren starter den igjen."""
    def __init__(self, msg=ANTIBOT_MSG):
        super().__init__(msg, stop=True)


class GmBusy(GmError):
    """Kvoten mot spillet er brukt opp for nå: forespørselen ble ikke sendt. Prøv igjen senere."""
    def __init__(self, msg="Appen har brukt kvoten sin mot spillet de siste 10 minuttene, venter litt."):
        super().__init__(msg, stop=False)


def antibot_seen(code, text, final=""):
    """Grunnen hvis svaret fra spillet er en antibot-sjekk, ellers None. Heller én falsk alarm for mye enn én for lite."""
    if code == 429:
        return "HTTP 429 (for mange forespørsler)"
    if "antibot" in (final or "").lower():
        return "omdirigert til antibot-siden"
    text = text or ""
    if ANTIBOT_HTML.search(text):
        return "antibot-siden"
    head = text.lstrip()[:1]
    if head in ("{", "["):
        if "ANTIBOT" in text:
            return "ANTIBOT i svaret"
        try:
            d = json.loads(text)
        except ValueError:
            return None
        if isinstance(d, dict):
            for k, v in d.items():
                if "antibot" in str(k).lower() and v not in (None, False, 0, "", [], {}):
                    return f"«{k}» i svaret"
                if k in ANTIBOT_JSON_FIELDS and isinstance(v, str) and "antibot" in v.lower():
                    return f"«{k}» i svaret nevner antibot"
        return None
    if head != "<" and re.search(r"antibot", text, re.I):
        return "ANTIBOT i svaret"
    return None


class GmSync:
    def __init__(self, db, lock, tz, now, interval_active=60, interval_idle=600, page_delay=4.0):
        self.db, self.lock, self.tz, self.now = db, lock, tz, now
        self.interval_active, self.interval_idle, self.page_delay = interval_active, interval_idle, page_delay
        self.wake = threading.Event()
        self.busy = threading.Lock()
        self.last_view = 0.0
        self.next_at = 0.0
        self.want_full = False
        # live: nettlesere som lytter på /api/events, og endringsteller
        self.watchers = 0
        self.watch_until = 0.0
        self.version = 0
        self.changed = threading.Condition()
        self.sse_state = "av"          # av | kobler til | live | sperret
        self.sse_blocked_until = 0.0
        self.sse_note = None
        self.last_sync_mono = 0.0
        # live status for hele spillet (fra spillets egen strøm, ingen ekstra forespørsler)
        self.game = {}
        self.game_since = {}     # handling -> når den sist byttet klar/ikke klar (unix)
        self.counters = {}
        self.game_seen = None
        self.extra_wake = threading.Event()   # vekker henting av ekstra spillersider (f.eks. når et detektivsøk er ferdig)
        # Antibot-vakt og felles kvote: se _gate og _http
        self._req_lock = threading.Lock()
        self._req_times = collections.deque()
        self._req_last = 0.0
        self.antibot = None     # {"at", "why", "path"} når spillet har vist antibot; lagres i gm_status
        self.stopped = None     # grunnen til at ALL henting er stoppet (antibot, utlogget o.l.), ellers None
        self._sse_resp = None   # åpen live-strøm, så knappen kan lukke den med en gang
        db.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
        cols = [r[1] for r in db.execute("PRAGMA table_info(fights)")]
        if "match_id" not in cols:
            db.execute("ALTER TABLE fights ADD COLUMN match_id INTEGER")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS fights_match ON fights(match_id) WHERE match_id IS NOT NULL")
        # Auksjoner slik vi sist så dem. Spillet viser bare aktive, så historikken finnes bare her.
        db.execute("""CREATE TABLE IF NOT EXISTS auctions(id INTEGER PRIMARY KEY, title TEXT, enlister TEXT, bid_start INTEGER,
            bid_increase INTEGER, suggestion INTEGER, end_at REAL, renew TEXT, total_bids INTEGER, high_bid INTEGER, high_user TEXT,
            you_bid INTEGER NOT NULL DEFAULT 0, my_bid INTEGER, lead INTEGER, outbid_at REAL, bids TEXT,
            ended INTEGER NOT NULL DEFAULT 0, force_stopped INTEGER NOT NULL DEFAULT 0, me TEXT,
            first_seen REAL, last_seen REAL, gone_at REAL, raw TEXT)""")
        db.commit()
        self.live_off = bool(self._get("gm_live_off"))   # live-strømmen slått av med knappen (huskes etter omstart)
        st = self._get("gm_status", {})
        if st.get("paused"):   # stoppet før omstart: forblir stoppet
            self.stopped = st.get("error") or "Synken er stoppet."
            if st.get("antibot") or "antibot" in (st.get("error") or "").lower():
                self.antibot = st.get("antibot") or {"at": None, "why": "oppdaget av den gamle versjonen av appen", "path": None}
                self.stopped = ANTIBOT_MSG
                if st.get("error") != ANTIBOT_MSG or not st.get("antibot"):
                    # Stopp fra før vakten (gammel tekst: «trykk Synk nå»): lagre den med dagens melding, som peker på knappen
                    self._status(error=ANTIBOT_MSG, paused=True, antibot=self.antibot)
                    db.commit()

    # ---------- innstillinger ----------
    def _get(self, key, default=None):
        r = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def _set(self, key, value):
        self.db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, json.dumps(value)))

    def status(self) -> dict:
        conn = self._get("gm_conn")
        st = self._get("gm_status", {})
        return {
            "connected": bool(conn), "paused": bool(st.get("paused") or self.stopped), "error": st.get("error"),
            "antibot": self.antibot, "live_off": self.live_off,
            "quota": {"used": len(self._req_times), "max": REQ_MAX_10MIN, "gap": REQ_MIN_GAP},
            "last_sync": st.get("last_sync"), "last_added": st.get("last_added"),
            "total_remote": st.get("total_remote"), "running": self.busy.locked(),
            "next_in": max(0, int(self.next_at - time.time())) if conn and not st.get("paused") else None,
            "live": self.sse_state, "live_note": self.sse_note,
            "fighter": self._get("gm_fighter") if conn else None,
            "game": self._game_view() if conn and (self.game or self.counters) else None,
        }

    def _status(self, **kw):
        if self.antibot and kw.get("antibot", self.antibot):
            # Antibot-stoppen kan bare oppheves av brukeren (resume_after_antibot), ikke av en synk eller side som ble
            # ferdig samtidig, og meldingen skal ikke byttes ut med en annen feil
            if kw.get("paused") is False:
                kw.pop("paused")
            if "error" in kw:
                kw["error"] = ANTIBOT_MSG
        st = self._get("gm_status", {})
        st.update(kw)
        self._set("gm_status", st)
        if "paused" in kw:
            self.stopped = (st.get("error") or "Synken er stoppet.") if kw["paused"] else None

    # ---------- tilkobling ----------
    @staticmethod
    def parse_curl(text: str) -> dict:
        """Leser «Kopier som cURL» fra Firefox/Chrome og beholder bare det som trengs."""
        text = text.strip()
        if '^"' in text:  # «Kopier som cURL (Windows)» / cmd: ^ er escape-tegnet
            text = re.sub(r"\^\r?\n", " ", text)
            text = re.sub(r"\^(.)", r"\1", text)
        text = text.replace("\\\r\n", " ").replace("\\\n", " ")
        try:
            parts = shlex.split(text)
        except ValueError:
            raise ValueError("Klarte ikke å lese cURL-kommandoen. Kopier den på nytt fra Firefox.")
        url, headers = None, {}
        i = 0
        while i < len(parts):
            p = parts[i]
            if p in ("-H", "--header") and i + 1 < len(parts):
                k, _, v = parts[i + 1].partition(":")
                headers[k.strip().lower()] = v.strip()
                i += 2
                continue
            if p in ("-b", "--cookie") and i + 1 < len(parts):
                headers["cookie"] = parts[i + 1]
                i += 2
                continue
            if p.startswith("http"):
                url = p
            i += 1
        if not url or "gambinomafia" not in url:
            raise ValueError("Fant ingen gambinomafia-adresse i teksten. Bruk «Kopier som cURL» på et kall i Fight club.")
        if not headers.get("cookie"):
            raise ValueError("Fant ingen Cookie i teksten. Kopier som cURL (ikke bare URL-en).")
        u = urlsplit(url)
        base = f"{u.scheme}://{u.netloc}"
        conn = {"base": base, "headers": {k: v for k, v in headers.items() if k in KEEP_HEADERS}}
        ref = headers.get("referer", "")
        if "side=fight_club" not in ref:
            m = re.search(r"[?&]k=([\w-]+)", url + " " + ref)
            conn["headers"]["referer"] = f"{base}/?side=fight_club" + (f"&k={m.group(1)}" if m else "")
        conn["headers"].setdefault("user-agent", "Mozilla/5.0 (X11; Linux x86_64; rv:140.0) Gecko/20100101 Firefox/140.0")
        return conn

    def connect(self, curl_text: str):
        conn = self.parse_curl(curl_text)
        with self.lock:
            self._set("gm_conn", conn)
            self._status(paused=False, error=None)
            self.db.commit()
        self.want_full = True
        self.wake.set()

    def disconnect(self):
        with self.lock:
            # Antibot-stoppen blir liggende også om du kobler fra: bare knappen i det røde feltet opphever den
            keys = ("gm_conn",) if self.antibot else ("gm_conn", "gm_status")
            self.db.execute(f"DELETE FROM settings WHERE key IN ({','.join('?' * len(keys))})", keys)
            self.db.commit()
            if not self.antibot:
                self.stopped = None

    def request_sync(self, full=False):
        if self.antibot:
            raise ValueError("Appen er stoppet fordi spillet ba om antibot-sjekk. Løs sjekken i spillet selv, "
                             "og bruk knappen i det røde feltet for å starte igjen.")
        with self.lock:
            if not self._get("gm_conn"):
                raise ValueError("Ikke koblet til gambinomafia.no.")
            self._status(paused=False, error=None)
            self.db.commit()
        self.want_full = self.want_full or full
        self.wake.set()

    def set_live(self, on):
        """Knappen «Start live»/«Stopp live»: spillets live-strøm av eller på. Huskes etter omstart."""
        with self.lock:
            self._set("gm_live_off", not on)
            self.db.commit()
        self.live_off = not on
        print("gm-live:", "slått på" if on else "slått av", "med knappen", flush=True)
        if not on:
            self._sse_close()
        self.bump()

    def _sse_close(self):
        """Lukk en åpen live-strøm med en gang (ellers først ved neste hjerteslag, opptil 15 s)."""
        r = self._sse_resp
        if r is None:
            return
        try:
            r.fp.raw._sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass

    def resume_after_antibot(self):
        """Brukeren har løst antibot-sjekken i spillet selv og trykket på knappen: start igjen, rolig."""
        with self.lock:
            self.antibot = None
            self._status(paused=False, error=None, antibot=None)
            self.db.commit()
        with self._req_lock:   # start med tom kvote og en pause, så det ikke kommer en bølge med en gang
            self._req_times.clear()
            self._req_last = time.time() + 30
        self.last_sync_mono = time.time()
        print("gm: startet igjen etter antibot (brukeren bekreftet at sjekken er løst)", flush=True)
        self.bump()
        self.wake.set()

    def _stop_unknown(self, where, page):
        """En side vi kjenner ser plutselig helt annerledes ut. Det kan være antibot, så stopp heller enn å mase."""
        if self.antibot:
            return   # antibot-stoppen gjelder allerede
        msg = (f"{where} så ikke ut som vanlig. Appen har stoppet all henting fra spillet for sikkerhets skyld. "
               "Sjekk spillet selv (antibot? utlogget?), og trykk «Synk nå» når alt er i orden.")
        print("gm: stoppet:", msg, flush=True)
        for t in (self._mypage_timer, self._narko_timer, self._fight_timer):
            if t:
                t.cancel()
        with self.lock:
            self._status(error=msg, paused=True)
            self.db.commit()
        if self.snapshot_dir and page:
            try:
                os.makedirs(self.snapshot_dir, exist_ok=True)
                with open(os.path.join(self.snapshot_dir, self.now().strftime("ukjent-%Y%m%d-%H%M%S.html")), "w", encoding="utf-8") as f:
                    f.write(page)
            except OSError:
                pass
        self.bump()

    def _antibot(self, why, path, text=""):
        """Spillet viste antibot: stopp ALT med en gang, lagre det (også etter omstart), og si fra på siden."""
        first = self.antibot is None
        self.antibot = {"at": time.time(), "why": why, "path": path}
        self.stopped = ANTIBOT_MSG
        self._sse_close()   # lukk en åpen live-strøm med en gang, ikke først ved neste hjerteslag
        for t in (self._mypage_timer, self._narko_timer, self._fight_timer):
            if t:
                t.cancel()
        with self.lock:
            self._status(error=ANTIBOT_MSG, paused=True, antibot=self.antibot)
            self.db.commit()
        if first:
            print(f"gm: ANTIBOT ({why}) på {path}. ALL henting fra spillet er stoppet til brukeren starter igjen.", flush=True)
            if self.snapshot_dir and text:
                try:
                    os.makedirs(self.snapshot_dir, exist_ok=True)
                    with open(os.path.join(self.snapshot_dir, self.now().strftime("antibot-%Y%m%d-%H%M%S.html")), "w",
                              encoding="utf-8") as f:
                        f.write(text)
                except OSError:
                    pass
        self.bump()
        self.wake.set()
        self.extra_wake.set()

    # ---------- live mot nettleseren ----------
    def bump(self):
        with self.changed:
            self.version += 1
            self.changed.notify_all()

    def watch(self, delta):
        with self.changed:
            self.watchers += delta
            if self.watchers <= 0:
                self.watchers = 0
                self.watch_until = time.time() + 120  # hold strømmen litt etter at siden lukkes
        if delta > 0:
            self.last_view = time.time()
            self.wake.set()

    def watched(self):
        return self.watchers > 0 or time.time() < self.watch_until

    def wait_change(self, version, timeout):
        with self.changed:
            self.changed.wait_for(lambda: self.version != version, timeout)
            return self.version

    def viewed(self):
        """Kalles når dashbordet hentes: synk oftere mens siden er i bruk."""
        was_idle = time.time() - self.last_view > self.interval_active * 2
        self.last_view = time.time()
        if was_idle and time.time() - (self._last_sync_ts or 0) > self.interval_active:
            self.wake.set()

    _last_sync_ts = 0.0

    # ---------- HTTP mot spillet ----------
    def _gate(self, path):
        """Før HVER forespørsel til spillet: ingenting sendes når appen er stoppet, og alle deler én kvote."""
        with self._req_lock:
            if self.antibot:
                raise AntibotError()
            if self.stopped:
                raise GmError(self.stopped)
            now = time.time()
            while self._req_times and now - self._req_times[0] > 600:
                self._req_times.popleft()
            if len(self._req_times) >= REQ_MAX_10MIN:
                raise GmBusy()
            wait = self._req_last + REQ_MIN_GAP - now
            if wait > 0:
                if wait > 60:
                    raise GmBusy("Appen venter litt før neste forespørsel til spillet.")
                time.sleep(wait * random.uniform(1.0, 1.3))
                if self.antibot:   # stoppet mens vi ventet
                    raise AntibotError()
                if self.stopped:
                    raise GmError(self.stopped)
            self._req_last = time.time()
            self._req_times.append(self._req_last)

    def _http(self, conn, method, path, body=None, accept="application/json, text/plain, */*"):
        self._gate(path)
        h = {"User-Agent": conn["headers"]["user-agent"], "Cookie": conn["headers"]["cookie"],
             "Accept": accept, "Accept-Language": conn["headers"].get("accept-language", "nb-NO,nb;q=0.9,no;q=0.8,en;q=0.5"),
             "Accept-Encoding": "gzip, deflate", "Referer": conn["headers"]["referer"]}
        data = None
        if method == "POST":
            data = json.dumps(body or {}).encode()
            h.update({"Content-Type": "application/json", "Origin": conn["base"]})
            if conn["headers"].get("x-csrf-token"):
                h["X-CSRF-Token"] = conn["headers"]["x-csrf-token"]
        req = urllib.request.Request(conn["base"] + path, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw, code, final = r.read(), r.status, r.geturl()
                enc = r.headers.get("Content-Encoding", "")
        except urllib.error.HTTPError as e:
            raw, code, final, enc = e.read(), e.code, e.geturl(), e.headers.get("Content-Encoding", "")
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise GmError(f"Får ikke kontakt med gambinomafia.no ({e.__class__.__name__}). Prøver igjen senere.", stop=False)
        try:
            if enc == "gzip":
                raw = gzip.decompress(raw)
            elif enc == "deflate":
                raw = zlib.decompress(raw)
        except (OSError, zlib.error, EOFError):
            raise GmError("Klarte ikke å pakke ut svaret fra spillet. Prøver igjen senere.", stop=False)
        text = raw.decode("utf-8", "replace")
        why = antibot_seen(code, text, final)
        if why:
            self._antibot(why, path, text)
            raise AntibotError()
        return code, text, final

    def _refresh_csrf(self, conn):
        code, html, _ = self._http(conn, "GET", urlsplit(conn["headers"]["referer"]).path + "?" +
                                   urlsplit(conn["headers"]["referer"]).query, accept="text/html,*/*")
        m = re.search(r'<meta name="csrf-token" content="([0-9a-f]+)"', html)
        if code != 200 or not m:
            raise GmError("Innloggingen er utløpt. Logg inn i spillet og lim inn en ny cURL.")
        conn["headers"]["x-csrf-token"] = m.group(1)
        with self.lock:
            self._set("gm_conn", conn)
            self.db.commit()

    def _api(self, conn, name, body, retried=False):
        code, text, _ = self._http(conn, "POST", "/api/fightClub/" + name, body)
        if code == 419 and not retried:
            self._refresh_csrf(conn)
            return self._api(conn, name, body, True)
        # (antibot er allerede sjekket i _http, for alle svar)
        if code in (401, 403):
            raise GmError(f"Spillet avviste forespørselen (HTTP {code}). Logg inn på nytt og lim inn en ny cURL.")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            if code >= 500:
                raise GmError(f"Spillet svarte med feil (HTTP {code}). Prøver igjen senere.", stop=False)
            raise GmError("Fikk en nettside i stedet for data, sannsynligvis utlogget. Logg inn og lim inn en ny cURL.")
        if data.get("error") is True:
            msg = re.sub(r"<[^>]+>", "", str(data.get("error_msg") or "ukjent feil"))
            if re.search(r"fengsel|sykehus|bunker|IN_PRISON|IN_HOSPITAL|IN_BUNKER", msg, re.I):
                raise GmError(f"Spillet svarte: {msg} Prøver igjen når du er ute.", stop=False)
            raise GmError(f"Spillet svarte: {msg}")
        return data

    # ---------- fletting ----------
    def _merge(self, m: dict) -> str:
        mid = int(m["matchId"])
        ts = datetime.fromtimestamp(int(m["date"]), self.tz).strftime("%Y-%m-%d %H:%M")
        opp = str(m["opponentNick"]).strip()
        res = "Seier" if m.get("won") else "Tap"
        method = METHODS.get(str(m.get("method") or "").upper())
        rating = m.get("ratingDelta")
        rating = int(rating) if rating is not None else None
        stake = int(m["stake"]) if m.get("stake") is not None else None
        role = "Angrep" if m.get("wasChallenger") else "Forsvar"
        if self.db.execute("SELECT 1 FROM fights WHERE match_id=?", (mid,)).fetchone():
            return "duplicate"
        cand = self.db.execute(
            "SELECT id FROM fights WHERE match_id IS NULL AND opponent=? AND result=?"
            " AND ABS(strftime('%s', ts) - strftime('%s', ?)) <= 1200"
            " ORDER BY ABS(strftime('%s', ts) - strftime('%s', ?)) LIMIT 1",
            (opp, res, ts, ts)).fetchone()
        if cand:
            self.db.execute("UPDATE fights SET match_id=?, ts=?, method=COALESCE(?, method), rating=COALESCE(?, rating),"
                            " stake=COALESCE(?, stake), role=? WHERE id=?",
                            (mid, ts, method, rating, stake, role, cand[0]))
            return "updated"
        self.db.execute(
            "INSERT INTO fights(ts,opponent,result,method,rating,stake,role,source,batch,created_at,match_id)"
            " VALUES(?,?,?,?,?,?,?, 'gm', 'gm', ?, ?)",
            (ts, opp, res, method, rating, stake, role, self.now().isoformat(), mid))
        return "added"

    def _merge_rows(self, rows) -> dict:
        c = {"added": 0, "updated": 0, "duplicate": 0}
        with self.lock:
            for m in sorted(rows, key=lambda r: (int(r["date"]), int(r["matchId"]))):
                c[self._merge(m)] += 1
            self.db.commit()
        return c

    # ---------- selve synken ----------
    def sync_once(self, full=False) -> dict:
        with self.lock:
            conn = self._get("gm_conn")
        if not conn:
            return {}
        data = self._api(conn, "state", {})
        st = data.get("state") or {}
        recent = st.get("recent") or []
        total_remote = st.get("historyTotal") or 0
        counts = self._merge_rows(recent)
        new_in_recent = counts["added"] + counts["updated"]
        # Hent eldre sider hvis alt i «recent» var nytt (hull) eller ved full synk
        if full or (recent and new_in_recent == len(recent)):
            per = 30
            pages = max(1, -(-total_remote // per))
            for p in range(1, pages + 1):
                time.sleep(self.page_delay + random.uniform(0, 2))
                h = (self._api(conn, "history", {"page": p, "matchId": 0}).get("history") or {})
                c = self._merge_rows(h.get("rows") or [])
                for k in counts:
                    counts[k] += c[k]
                if not full and c["added"] + c["updated"] == 0:
                    break
        fighter = st.get("fighter") or {}
        with self.lock:
            if fighter.get("rating") is not None and recent:
                newest = max(recent, key=lambda r: (int(r["date"]), int(r["matchId"])))
                self.db.execute("UPDATE fights SET rating_after=? WHERE match_id=?",
                                (int(fighter["rating"]), int(newest["matchId"])))
            prev_rating = self._get("gm_rating")
            self._set("gm_rating", fighter.get("rating"))
            keep = ("nick", "level", "xp", "xpNextLevel", "xpPercent", "belt", "beltName", "league", "leagueName",
                    "rating", "wins", "losses", "streakCurrent", "streakBest", "specialty", "unspent")
            fsub = {k: fighter.get(k) for k in keep if k in fighter}
            cfg = st.get("config") or {}
            cd = st.get("cooldowns") or {}
            fsub["daily"] = fighter.get("daily") or None
            fsub["cfg"] = {k: cfg.get(k) for k in ("trainingsPerDay", "xpFightsPerDay", "restedPerDay", "fightXpWin",
                                                   "fightXpLoss", "firstWinXp", "dayRolloverClock") if k in cfg}
            fsub["cooldowns"] = {k: cd.get(k) for k in ("trainReadyAt", "fightReadyAt", "goldenHour") if k in cd}
            # Motstandere som ligger ute og kan utfordres (som spillets egen lobby: ikke deg selv)
            fsub["lobby"] = [{k: p.get(k) for k in ("nick", "rating", "stake", "isBot", "temperament", "blocked", "revengeForMe", "level")}
                             for p in (st.get("lobby") or []) if not p.get("isMine")]
            mp = st.get("myPot")
            fsub["myPot"] = {"stake": mp.get("stake"), "revenge": mp.get("revenge")} if isinstance(mp, dict) else None
            if isinstance(st.get("serverTime"), (int, float)):
                fsub["clock_offset"] = round(st["serverTime"] - time.time())
            fsub["xp_today"], fsub["xp_since"] = self._xp_today(fighter.get("xp"), fsub["cfg"].get("dayRolloverClock"))
            cmp_old = dict(self._get("gm_fighter") or {}); cmp_old.pop("clock_offset", None)
            cmp_new = dict(fsub); cmp_new.pop("clock_offset", None)
            fighter_changed = cmp_old != cmp_new
            if fighter:
                self._set("gm_fighter", fsub)
            self._status(last_sync=self.now().strftime("%Y-%m-%d %H:%M"), last_added=counts["added"],
                         total_remote=total_remote, error=None, paused=False)
            self.db.commit()
        self._last_sync_ts = time.time()
        self._schedule_fight_check((st.get("cooldowns") or {}).get("fightReadyAt"), st.get("serverTime"))
        if counts["added"] or counts["updated"] or prev_rating != fighter.get("rating") or fighter_changed:
            self.bump()
        return counts

    def _xp_today(self, xp, rollover):
        """XP siden døgnskiftet: nåværende XP minus første XP vi så etter skiftet."""
        if xp is None:
            return None, None
        now = self.now()
        try:
            hh, mm = (int(x) for x in str(rollover or "00:00").split(":")[:2])
        except ValueError:
            hh, mm = 0, 0
        start = now.replace(hour=hh, minute=mm)
        if now < start:
            start -= timedelta(days=1)
        day = start.strftime("%Y-%m-%d %H:%M")
        base = self._get("gm_xp_day")
        if not base or base.get("day") != day or xp < base.get("xp", 0):
            base = {"day": day, "xp": int(xp), "seen": now.strftime("%Y-%m-%d %H:%M")}
            self._set("gm_xp_day", base)
        late = datetime.strptime(base["seen"], "%Y-%m-%d %H:%M") - start > timedelta(minutes=15)
        return int(xp) - base["xp"], (base["seen"] if late else None)

    _fight_timer = None
    _fight_timer_at = None

    def _schedule_fight_check(self, ready_at, server_time):
        """Hent ny lobby i det kamp-nedtellingen er ferdig, så «klar for kamp» bygger på ferske data."""
        if not ready_at:
            return
        offset = (server_time - time.time()) if isinstance(server_time, (int, float)) else 0
        wait = ready_at - offset - time.time() + 1
        if wait <= 0 or ready_at == self._fight_timer_at:
            return
        if self._fight_timer:
            self._fight_timer.cancel()
        self._fight_timer_at = ready_at
        self._fight_timer = threading.Timer(wait, self.wake.set)
        self._fight_timer.daemon = True
        self._fight_timer.start()

    def _fight_waiting(self):
        """Kamp-nedtellingen er ferdig og noen ligger ute: lobbyen kan endre seg uten varsel fra spillet."""
        with self.lock:
            f = self._get("gm_fighter") or {}
        ready_at = (f.get("cooldowns") or {}).get("fightReadyAt") or 0
        return ready_at and ready_at - (f.get("clock_offset") or 0) <= time.time()

    def _train_waiting(self):
        """Trening er klar og det er treninger igjen i dag: spillet sier ikke fra når du trener, så hent oftere."""
        with self.lock:
            f = self._get("gm_fighter") or {}
        d, cfg = f.get("daily") or {}, f.get("cfg") or {}
        left = d.get("trainingsLeft")
        if left is None and cfg.get("trainingsPerDay") is not None and d.get("trainingsDone") is not None:
            left = cfg["trainingsPerDay"] - d["trainingsDone"]
        if left is not None and left <= 0:
            return False
        ready_at = (f.get("cooldowns") or {}).get("trainReadyAt") or 0
        return ready_at - (f.get("clock_offset") or 0) <= time.time()

    def loop(self):
        while True:
            with self.lock:
                conn = self._get("gm_conn")
                paused = self._get("gm_status", {}).get("paused")
            if conn and not paused and not self.stopped:
                gap = time.time() - self.last_sync_mono
                if gap < SYNC_MIN_GAP:
                    # aldri tettere enn SYNC_MIN_GAP, heller ikke når strømmen sier fra om mange hendelser på rad
                    time.sleep(SYNC_MIN_GAP - gap)
                    if self.stopped:
                        continue
                self.last_sync_mono = time.time()
                with self.busy:
                    full, self.want_full = self.want_full, False
                    try:
                        c = self.sync_once(full)
                        print("gm-synk:", json.dumps(c), flush=True)
                        if self.watched() and not self._mypage_last and not self._mypage_timer:
                            self._mypage_soon(1, "oppstart")  # profil, achievements og nedtellinger uten å vente på live-data
                            threading.Timer(20, self._faq_check).start()
                    except GmBusy as e:
                        print("gm-synk venter:", e, flush=True)   # kvoten er brukt opp: prøv ved neste runde
                    except GmError as e:
                        print("gm-synk feilet:", e, flush=True)
                        with self.lock:
                            self._status(error=str(e), paused=e.stop)
                            self.db.commit()
                        self.bump()
                    except Exception as e:  # uventet format o.l.: stopp heller enn å mase
                        print("gm-synk uventet feil:", repr(e), flush=True)
                        with self.lock:
                            self._status(error=f"Uventet svar fra spillet ({e.__class__.__name__}). Synken er stoppet.", paused=True)
                            self.db.commit()
                        self.bump()
            active = self.watched() or time.time() - self.last_view < self.interval_active * 3
            delay = self.interval_idle
            if active:
                # Med live-strømmen oppe er tidsstyrt henting bare et sikkerhetsnett
                delay = self.interval_active * 3 if self.sse_state == "live" or self.live_off else self.interval_active
                # (Før 19.12.2026: 30 s ved klar kamp og 12 s ved klar trening. Altfor ofte.)
                if self.watched() and self._fight_waiting():
                    delay = min(delay, 120)  # klar for kamp: hold lobbyen noenlunde fersk
                if self.watched() and self._train_waiting():
                    delay = min(delay, 180)  # klar for trening: fang ny nedtelling etter at du har trent
            delay *= random.uniform(0.85, 1.25)
            self.next_at = time.time() + delay
            self.wake.wait(delay)
            self.wake.clear()

    # ---------- live-strøm fra spillet ----------
    def poke(self):
        """En Fight club-hendelse fra spillet: hent ny state med en gang (begrenset i loop)."""
        self.wake.set()

    def _set_sse(self, state, note=None):
        if (state, note) != (self.sse_state, self.sse_note):
            self.sse_state, self.sse_note = state, note
            self.bump()

    def sse_loop(self):
        attempt = 0
        while True:
            with self.lock:
                conn = self._get("gm_conn")
                paused = self._get("gm_status", {}).get("paused")
            # Live-strømmen er bare oppe mens dashbordet er åpent (før 19.12.2026: hele døgnet)
            if (not conn or paused or self.stopped or self.live_off or not self.watched()
                    or time.time() < self.sse_blocked_until):
                if self.sse_state != "sperret" or time.time() >= self.sse_blocked_until:
                    self._set_sse("av")
                attempt = 0
                time.sleep(3)
                continue
            self._set_sse("kobler til")
            try:
                ended = self._sse_stream(conn)
                attempt = 0 if ended in ("closed", "idle") else attempt + 1
            except GmError as e:   # stoppet, kvoten brukt opp, eller strømmen svarte rart
                print("gm-live:", e, flush=True)
                attempt += 1
            except Exception as e:  # nettverk o.l.
                if not self.live_off:   # (lukket med knappen er ikke en feil)
                    print("gm-live feilet:", repr(e), flush=True)
                    attempt += 1
            if self.sse_state not in ("sperret",):
                self._set_sse("av")
            time.sleep(min(60, 2 * (2 ** min(attempt, 5))) * random.uniform(0.8, 1.2))

    def _sse_stream(self, conn):
        h = {"User-Agent": conn["headers"]["user-agent"], "Cookie": conn["headers"]["cookie"],
             "Accept": "text/event-stream", "Cache-Control": "no-cache", "Referer": conn["headers"]["referer"],
             "Accept-Language": conn["headers"].get("accept-language", "nb-NO,nb;q=0.9")}
        tab = self._get("gm_tab")
        if not tab:
            tab = "fightclub-" + "".join(random.choice("abcdef0123456789") for _ in range(8))
            with self.lock:
                self._set("gm_tab", tab)
                self.db.commit()
        url = f"{conn['base']}/sse/LiveStream?ts={int(time.time() * 1000)}&tabId={tab}"
        req = urllib.request.Request(url, headers=h)
        self._gate("/sse/LiveStream")   # også strømmen teller i kvoten, og åpnes aldri når appen er stoppet
        try:
            r = urllib.request.urlopen(req, timeout=45)   # hjerteslag kommer hvert 15. s
        except urllib.error.HTTPError as e:
            r = e
        with r:
            if self.live_off:   # slått av mens vi koblet til
                return "idle"
            if "text/event-stream" not in (r.headers.get("Content-Type") or ""):
                raw = r.read(2_000_000)
                if (r.headers.get("Content-Encoding") or "") == "gzip":
                    try:
                        raw = gzip.decompress(raw)
                    except (OSError, EOFError):
                        pass
                text = raw.decode("utf-8", "replace")
                code = getattr(r, "status", None) or getattr(r, "code", None)
                why = antibot_seen(code, text, r.geturl())
                if why:
                    self._antibot(why, "/sse/LiveStream", text)
                    raise AntibotError()
                raise GmError(f"Live-strømmen svarte ikke som forventet (HTTP {code}).", stop=False)
            self._set_sse("live")
            self._sse_resp = r
            try:
                return self._sse_read(r)
            finally:
                self._sse_resp = None

    def _sse_read(self, r):
        """Les hendelsene fra en åpen live-strøm til den lukkes."""
        event, data = None, []
        for raw in r:
            if self.stopped or self.live_off or not self.watched():
                return "idle"   # appen er stoppet, live er slått av, eller ingen ser på dashbordet: lukk strømmen
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].strip())
            elif line == "":
                if event:
                    if self._sse_event(event, "\n".join(data)) == "stop":
                        return "stopped"
                event, data = None, []
        return "closed"

    GAME_KEYS = ("actionReadyMenu", "health", "cashHand", "cashBank", "cashStatus", "actionReady", "companyPayout", "pokerResult",
                 "points", "bullets", "bcFireBullets", "airRaidMessage", "airRaidMessageText", "airRaidEndTime",
                 "newShotSound")

    def _game_update(self, d):
        new = {k: d.get(k) for k in self.GAME_KEYS if k in d}
        old_ready = (self.game.get("actionReady") or {})
        for k, v in (new.get("actionReady") or {}).items():
            if k not in old_ready or old_ready[k] != v:
                self.game_since[k] = time.time() if old_ready else None
        if "actionReadyMenu" in new and new["actionReadyMenu"] != self.game.get("actionReadyMenu"):
            first = "actionReadyMenu" not in self.game
            self.game_since["_confined"] = None if first else time.time()
            if new["actionReadyMenu"] is False:
                print("gm-live: sperret inne, sjekker hvor", flush=True)
                self.game["confinement"] = {"where": None, "text": None, "checking": True}
                threading.Thread(target=self._watch_confinement, daemon=True).start()
            else:
                if not first:
                    print("gm-live: ute igjen", flush=True)
                self.game["confinement"] = None
        # Min side: les nedtellingene når en handling går fra klar til ikke klar (brukt), eller ved inn/ut av fengsel o.l.
        used = [k for k, v in (new.get("actionReady") or {}).items() if old_ready.get(k) is True and v is False]
        if not old_ready and new.get("actionReady") is not None:
            self._mypage_soon(1, "oppstart")
        elif used:
            self._mypage_soon(1.5, "brukt " + ",".join(used))
        elif "actionReadyMenu" in new and "actionReadyMenu" in self.game and new["actionReadyMenu"] != self.game["actionReadyMenu"]:
            self._mypage_soon(1.5, "sperret" if new["actionReadyMenu"] is False else "ute")
        elif (new.get("cashHand") is not None and self.game.get("cashHand") is not None
              and new["cashHand"] < self.game["cashHand"]):
            self._mypage_soon(1.5, "penger ned")  # kjøp, f.eks. lottolodd
        elif self.watched() and time.time() - self._mypage_last > MYPAGE_EVERY:
            self._mypage_soon(0, "jevnlig")  # mens siden er åpen: lotto o.l. uten egen hendelse
        # Narkotikahandel: les siden etter en reise, og etter kjøp (penger ned) mens du er i Medellin
        old_travel = old_ready.get("travel") if old_ready else None
        new_travel = (new.get("actionReady") or {}).get("travel")
        if not old_ready and new.get("actionReady") is not None:
            self._narko_soon(2, "oppstart")
        elif old_travel is True and new_travel is False:
            self._narko_soon(3, "reise")
            self.extra_refresh("bullets")
        elif (new.get("cashHand") is not None and self.game.get("cashHand") is not None
              and new["cashHand"] < self.game["cashHand"]
              and (self.game.get("city") or "").lower().startswith("medell")
              and not (self.game.get("narko") or {}).get("done")):
            self._narko_soon(2, "kjøp")
        live = {k: v for k, v in d.items() if k not in self.GAME_KEYS and k not in ("timestamp", "cashHandAbbreviated")}
        if live:
            pings = dict(self.game.get("pings") or {})
            for k, v in live.items():
                if v is True and not (self.game.get("live") or {}).get(k):
                    pings[k] = time.time()
            if live != self.game.get("live") or pings != self.game.get("pings"):
                self.game["live"], self.game["pings"] = live, pings
                self.bump()
        if new.get("newShotSound") and not self.game.get("newShotSound"):
            self.game["shot_at"] = time.time()   # noen skjøt på deg
            print("gm-live: noen skjøt på deg", flush=True)
        changed = any(self.game.get(k) != v for k, v in new.items())
        self.game.update(new)
        self.game_seen = time.time()
        if new.get("cashHand") is not None or new.get("cashBank") is not None:
            total = (self.game.get("cashHand") or 0) + (self.game.get("cashBank") or 0)
            self._day_baseline("gm_cash_day", total)
        if changed:
            self.bump()

    snapshot_dir = None

    # ---------- Min side: nøyaktige nedtellinger for alle handlinger ----------
    _mypage_timer = None
    _mypage_last = 0.0

    def _mypage_soon(self, delay, reason):
        if self.stopped:
            return
        if self._mypage_timer:
            self._mypage_timer.cancel()
        wait = max(delay, MYPAGE_MIN_GAP - (time.time() - self._mypage_last))  # aldri tettere enn MYPAGE_MIN_GAP
        self._mypage_timer = threading.Timer(wait, self._mypage_check, args=(reason,))
        self._mypage_timer.daemon = True
        self._mypage_timer.start()

    @staticmethod
    def parse_mypage(page: str):
        import html as htmllib
        a = page.find('<div class="countPlace">')
        if a < 0:
            return None
        b = page.find('<div style="clear: both;">', a)
        region = page[a:b if b > 0 else a + 20000]
        items = []
        for seg in region.split('<div class="box">')[1:]:
            seg = re.sub(r"<script.*?</script>", "", seg, flags=re.S)
            m = re.search(r'class="(m_msg|v_msg)"[^>]*>(.*?)</div>', seg, re.S)
            if not m:
                continue
            text = " ".join(htmllib.unescape(re.sub(r"<[^>]+>", "", m.group(2))).split())
            text = re.sub(r"(\d+) (m|s|t|d)\b", r"\1\2", text)
            sec = re.search(r'datasec="(\d+)"', seg)
            href = re.search(r'href="([^"]+)"', seg)
            label, _, rest = text.partition(":")
            items.append({"label": label.strip() if rest else text, "text": text, "rest": rest.strip(),
                          "sec": int(sec.group(1)) if sec else None, "waiting": m.group(1) == "m_msg",
                          "href": htmllib.unescape(href.group(1)) if href else None})
        return items

    @staticmethod
    def parse_profile(page: str):
        """Rank, level, statistikk («Diverse info»), familie og achievements fra «Min side». Aldri e-post."""
        import html as H
        txt = lambda x: " ".join(H.unescape(re.sub(r"<[^>]+>", " ", x)).split())
        page = re.sub(r"<script.*?</script>", "", page, flags=re.S)
        out = {}
        # Diverse info + Familie: rader med <td>nøkkel:</td><td>verdi</td>
        def table(title, end="</table>"):
            i = page.find(title)
            if i < 0:
                return {}
            seg = page[i:page.find(end, i)]
            d = {}
            pairs = []
            for row in re.findall(r"<tr[^>]*>((?:(?!<tr).)*?)</tr>", seg, re.S):
                cells = [txt(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
                pairs += list(zip(cells[0::2], cells[1::2]))
            for k, v in pairs:
                k = k.rstrip(":").strip()
                if k and "mail" not in k.lower():
                    d[k] = v
            return d
        out["info"] = table(">Diverse info<")
        out["family"] = table(">Familie</th>", "</tbody>")
        # Neste rank / Neste level / ranket i dag / daglig bonus
        m = re.search(r"Neste rank.*?<b>([\d\s]+)/([\d\s]+)EXP</b>\s*til\s*<b>([^<]+)</b>", page, re.S)
        if m:
            out["rank_exp"] = [int(re.sub(r"\D", "", m.group(1))), int(re.sub(r"\D", "", m.group(2)))]
            out["next_rank"] = m.group(3).strip()
        m = re.search(r"LV:\s*(\d+):\s*<b>([\d\s]+)/([\d\s]+)EXP</b>", page)
        if m:
            out["level_next"] = int(m.group(1))
            out["level_exp"] = [int(re.sub(r"\D", "", m.group(2))), int(re.sub(r"\D", "", m.group(3)))]
        m = re.search(r"Idag har du ranket:\s*<b>([^<]+)</b>", page)
        if m:
            out["exp_today"] = int(re.sub(r"\D", "", m.group(1)) or 0)
        m = re.search(r"Daglig bonus har blitt brukt idag", page)
        out["daily_bonus_used"] = bool(m)
        # Spilletid i dag mot kravet for daglig bonus, f.eks. «19<b>m</b> 33<b>s</b> / 45<b>m</b>»
        i = page.find("<p>Daglig bonus</p>")
        if i >= 0:
            box = re.sub(r"<[^>]+>", "", page[i:i + 1500])
            mm = re.search(r"%\s*([\dtms ]+?)\s*/\s*([\dtms ]+?)\s*(?:\n|$|[A-ZÆØÅ])", box)
            def secs(x):
                return sum(int(n) * {"t": 3600, "m": 60, "s": 1}[u] for n, u in re.findall(r"(\d+)\s*([tms])", x))
            if mm:
                out["daily_bonus_play"] = [secs(mm.group(1)), secs(mm.group(2))]
            out["daily_bonus_ready"] = (not out["daily_bonus_used"]) and bool(re.search(r"kan aktiveres nå|Hent daglig bonus|daily_bonus_claim", page)) \
                if not mm else (not out["daily_bonus_used"]) and secs(mm.group(1)) >= secs(mm.group(2))
        rl = page[page.find("rank-list-overview"):]
        rl = rl[:rl.find("</table>")]
        ranks = [(int(n), H.unescape(nm).strip(), bool(ok)) for n, nm, ok in
                 re.findall(r'#(\d+) <b>([^<]+)</b>\s*(<span class="green">✓</span>)?', rl)]
        done = [r for r in ranks if r[2]]
        if done:
            cur = max(done)
            out["rank"] = cur[1]
            out["rank_no"] = cur[0]
            out["rank_total"] = len(ranks)
        # Sidemenyen (på alle sider): utstyr, streak, pålogget, stemmer
        nos = re.sub(r"<script.*?</script>", "", page, flags=re.S)
        side = {}
        for key, pat in (("defence", r'side=defence"(?: title="([^"]*)")?>([^<]+)</a>'), ("residence", r'side=residence"(?: title="([^"]*)")?>([^<]+)</a>'),
                         ("weapon", r'side=weapon"(?: title="([^"]*)")?>([^<]+)</a>')):
            m = re.search(pat, nos)
            if m:
                side[key] = {"name": html.unescape(m.group(2)).strip(), "info": html.unescape(m.group(1) or "").strip()}
        m = re.search(r"Online S\.:\s*<span[^>]*><b>(\d+)", nos)
        if m:
            side["streak"] = int(m.group(1))
        badges = {}
        for m in re.finditer(r'<a href="\??/?\?side=([a-z_]+)[^"]*"[^>]*>((?:(?!</a>).)*?)menu-badge[^>]*>(\d+)<', nos, re.S):
            badges.setdefault(m.group(1), int(m.group(3)))
        side["badges"] = badges
        if "user_online" in badges:
            side["online"] = badges["user_online"]
        # Varselboksene øverst i høyremenyen (familiesøknader, GM Hub-saker o.l., alt kontoen får se)
        notices = []
        i = nos.find("notice-bar-rightnav")
        if i > 0:
            seg = nos[i:nos.find("side-menu-header", i) if nos.find("side-menu-header", i) > 0 else i + 20000]
            tx = lambda x: " ".join(html.unescape(re.sub(r"<[^>]+>", " ", x)).split())
            for m in re.finditer(r'<div class="([a-z]+box)"[^>]*>(.*?)</div>', seg, re.S):
                if m.group(1) == "progressbox":
                    continue
                body = m.group(2)
                t = re.search(r'class="trello-notice-title"[^>]*>(.*?)</span>(?=<span class="trello-notice-sub|</a>)', body, re.S)
                title = tx(t.group(1)) if t else tx(body)
                subs = [tx(x) for x in re.findall(r'class="trello-notice-sub(?:(?!trello-discussion-titles)[^"])*"[^>]*>(.*?)</span>\s*(?=<span|</a>)', body, re.S)]
                items, backlog = [], False
                for mm in re.finditer(r'<span (?:style="white-space:nowrap[^"]*"|class="trello-discussion-divider"[^>]*)>(.*?)</span>', body, re.S):
                    if "trello-discussion-divider" in mm.group(0)[:60]:
                        backlog = True   # «Fra backlog:» skiller backlog-saker fra de vanlige
                        continue
                    items.append({"t": tx(mm.group(1)).lstrip("• ").strip(), "backlog": backlog})
                if title:
                    notices.append({"kind": m.group(1), "title": title[:200], "sub": [x for x in subs if x][:3], "items": items[:20],
                                    "cat": "family" if re.search(r"famili", title, re.I) else "discuss" if re.search(r"diskusjon", title, re.I)
                                    else "test" if re.search(r"klar til test", title, re.I) else "other"})
        side["notices"] = notices
        m = re.search(r'side=vote_for_us"[^>]*>\s*<span>.*?</i>\s*(\d+)/(\d+)', nos, re.S)
        if m:
            side["votes"] = [int(m.group(1)), int(m.group(2))]
        m = re.search(r"data-th-active-players>\((\d+)\)", nos)
        if m:
            side["holdem"] = int(m.group(1))
        out["side"] = side
        # Brukernavnet i Gambino Mafia (kan være et annet enn navnet på fighteren i Fight club)
        m = re.search(r'Brukernavn:\s*<b>.*?<a[^>]*href="\?side=user&(?:amp;)?id=(\d+)"[^>]*>([^<]+)</a>', page, re.S)
        if m:
            out["user"] = {"id": int(m.group(1)), "name": html.unescape(m.group(2)).strip()}
        # Wanted-nivå fra sidemenyen (mangler helt når du ikke er ettersøkt)
        m = re.search(r"wanted level på:\s*(\d+)[^\"]*?ligger på\s*(\d+)\s*%", page)
        out["wanted"] = {"level": int(m.group(1)), "chance": int(m.group(2))} if m else {"level": 0, "chance": 0}
        # Achievements
        cats = []
        for blk in page.split('<div class="achievement-category')[1:]:
            name = re.search(r"class='title-text'>(.*?)</span>", blk, re.S)
            cnt = re.search(r"class='completion-count'>\[(\d+)/(\d+)\]", blk)
            if not name or not cnt:
                continue
            items = []
            for it in re.split(r'<div class="achievements-container', blk)[1:]:
                head = re.search(r"<p>(.*?)</p>(.*?)<br\s*/?>\s*Pengepremie:\s*<b>([^<]+)</b>", it, re.S)
                if not head:
                    continue
                prog = re.search(r'class="progress" style="width:\s*([\d.]+)%', it)
                ptxt = re.search(r"</div>\s*</div>\s*<span>([^<]+)</span>", it)
                items.append({"title": txt(head.group(1)), "desc": txt(head.group(2)), "prize": txt(head.group(3)) + " €",
                              "done": it.startswith(' complete'), "pct": float(prog.group(1)) if prog else None,
                              "progress": txt(ptxt.group(1)) if ptxt else None})
            cats.append({"name": txt(name.group(1)), "done": int(cnt.group(1)), "total": int(cnt.group(2)), "items": items})
        out["achievements"] = cats
        return out if (out["info"] or cats) else None

    def _mypage_check(self, reason):
        self._mypage_last = time.time()
        with self.lock:
            conn = self._get("gm_conn")
        if not conn or self.stopped:
            return
        try:
            code, page, _ = self._http(conn, "GET", "/?side=my_page", accept="text/html,*/*")
        except GmBusy:
            return
        except GmError as e:
            print("gm-minside: feilet:", e, flush=True)
            return
        items = self.parse_mypage(page)
        if items is None:
            print("gm-minside: fant ikke nedtellingene (HTTP", code, ")", flush=True)
            if code == 200:
                # Min side er plutselig en annen side (kanskje antibot). Stopp heller enn å spørre igjen.
                self._stop_unknown("Min side", page)
            return
        self.game["timers"] = {"fetched": time.time(), "items": items}
        self.game["killtime"] = bool(re.search(r'class="important-msg">\s*NB! DRAPSTID', page))   # spillets eget merke i drapstiden
        self._page_counters(page)
        try:
            prof = self.parse_profile(page)
        except Exception as e:  # sideoppsettet endret: hopp over, resten virker
            print("gm-minside: klarte ikke å lese profil/achievements:", e, flush=True)
            prof = None
        if prof and prof != {k: v for k, v in (self.game.get("profile") or {}).items() if k != "fetched"}:
            old_sig = [(n.get("cat"), n.get("title")) for n in ((self.game.get("profile") or {}).get("side") or {}).get("notices") or []]
            new_sig = [(n.get("cat"), n.get("title")) for n in (prof.get("side") or {}).get("notices") or []]
            if old_sig and new_sig != old_sig:   # GM Hub-boksene endret seg: hent sakene på nytt
                self.extra_refresh("hubtest"); self.extra_refresh("hubdiscuss")
            old_k = ((self.game.get("profile") or {}).get("info") or {}).get("Drap")
            if old_k is not None and (prof.get("info") or {}).get("Drap") != old_k:   # du har drept noen: hent drapssiden nå
                self.extra_refresh("drap", now=True)
            self.game["profile"] = {**prof, "fetched": time.time()}
        threading.Thread(target=self._faq_check, daemon=True).start()  # gjør bare noe én gang i døgnet
        if reason != "jevnlig":
            print(f"gm-minside ({reason}):", " · ".join(i["text"] for i in items), flush=True)
        self.bump()

    def _page_counters(self, page):
        """Menytellerne (fengsel, sykehus, poker …) står i hver spillside: <span data-menu-counter="prison">(3)</span>.
        Skjult (display: none) = 0."""
        c = {}
        for m in re.finditer(r'<span[^>]*data-menu-counter="(\w+)"([^>]*)>\s*(?:\((\d+)\))?', page):
            c[m.group(1)] = 0 if "display: none" in m.group(2) or not m.group(3) else int(m.group(3))
        if c and any(self.counters.get(k) != v for k, v in c.items()):
            self.counters.update(c)
            self.bump()

    # ---------- Ekstra spillersider (uten handlingsnøkkel), én om gangen, bare mens dashbordet er åpent ----------
    # Hentes bare mens dashbordet er åpent. Tidene ble satt kraftig opp 19.12.2026 (var 5–30 min).
    EXTRA = {   # navn: (side, sekunder mellom hver henting)
        "firma": ("firma", 1800), "lotto": ("lotto", 1800), "assets": ("assets", 3600), "season": ("season", 3600),
        "vote": ("vote_for_us", 3600), "poker": ("poker", 3600), "bullets": ("buy_bullets", 1800),
        # GM Hub (bare for kontoer med crew-tilgang; svarer spillet med feil, prøves det igjen om 6 timer). Bare lesing.
        "hubtest": ("api:trelloHub/getMyCards", 1800), "hubdiscuss": ("api:trelloHub/getDiscussionCards", 1800),
        # Standard detektiv: pågående søk og søkehistorikken (side 1). Hentes også rett etter at spillets strøm sier at et søk
        # er ferdig (standardDetectiveEvent). Siden leses bare: appen starter aldri søk.
        "detective": ("detective_search", 1800),
        # Organiser drap: dine vellykkede drap og de 10 siste i hele spillet (drap i dag). Hentes også med en gang
        # drapstallet på Min side endrer seg. Talentet «Drap+» (+1 drap per dag) leses fra talenttreet. Bare lesing.
        "drap": ("drap", 1800),
        "talent": ("apiget:talentTree/getTalentTrees", 6 * 3600),
    }
    HUB_KEYS = ("shortGmId", "name", "priority", "priorityTitle", "envLabel", "envState", "checkItemsDone", "checkItemsTotal", "commentsCount",
                "unreadCommentCount", "unreadMentionCount", "testWaitDays", "listName", "isBacklog", "votes", "epicShortGmId", "epicName",
                "dateLastActivity", "dueLabelShort", "dueState", "isFavorite", "isStale", "staleDays")
    _extra_last = None

    @staticmethod
    def _lines(page):
        import html as H
        c = page.find('<div class="content">')
        b = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page[max(c, 0):], flags=re.S)
        b = re.sub(r"</(tr|div|h1|h2|h3|h4|h5|p|li|th|td|summary)>|<br\s*/?>", "\n", b)
        x = H.unescape(re.sub(r"<[^>]+>", " ", b))
        L = [" ".join(l.split()) for l in x.split("\n")]
        L = [l for l in L if l]
        end = next((i for i, l in enumerate(L) if "Gå i bunker" in l or l == "Daglig bonus"), len(L))
        return L[:end]

    @staticmethod
    def _dur(txt):
        """«4 t 3 m 37 s» / «2 d 1 t» -> sekunder"""
        sec, n = 0, 0
        for v, u in re.findall(r"(\d+)\s*(d|t|m|s)\b", txt or ""):
            sec += int(v) * {"d": 86400, "t": 3600, "m": 60, "s": 1}[u]; n += 1
        return sec if n else None

    @staticmethod
    def _num(txt):
        m = re.search(r"(-\s*)?\d[\d ]*", (txt or "").replace("\xa0", " "))
        return int(m.group(0).replace(" ", "")) if m else None

    def _parse_extra(self, name, page):
        if name in ("hubtest", "hubdiscuss"):
            d = json.loads(page)
            if d.get("error"):
                return None
            cards = []
            for c in d.get("cards") or []:
                x = {k: c.get(k) for k in self.HUB_KEYS if c.get(k) not in (None, "")}
                x["labels"] = [l.get("name") for l in c.get("labels") or [] if l.get("name")]
                cards.append(x)
            return {"cards": cards}
        if name == "detective":
            return self._parse_detective(page)
        if name == "drap":
            return self._parse_drap(page)
        if name == "talent":
            d = json.loads(page)
            if d.get("error") or not isinstance(d.get("talentTrees"), dict):
                return None
            nodes = []
            for t in d["talentTrees"].values():
                n = (t or {}).get("nodes") or {}
                nodes += list(n.values()) if isinstance(n, dict) else list(n)
            ke = next((x for x in nodes if isinstance(x, dict) and x.get("id") == "MURDER_KILL_EXTRA"), None)
            return {"kill_extra": bool(ke and ke.get("activated")), "points": d.get("talentPoints")}
        L = self._lines(page)
        val = lambda key: next((L[i + 1] for i, l in enumerate(L[:-1]) if l == key), None)
        pre = lambda key: next((l[len(key):].strip() for l in L if l.startswith(key)), None)
        if name == "firma":
            rows = []
            for i, l in enumerate(L):
                if not (l.startswith("Per ") and ":" in l and i >= 2):
                    continue
                j = i + 1
                per = l
                if l.endswith(":") and j < len(L):   # «Per 3 m :» og beløpet på neste linje
                    per, j = l + " " + L[j], j + 1
                if j >= len(L) or not L[j].isdigit():
                    continue
                r = {"name": L[i - 2], "rank": L[i - 1], "per": per.replace(" :", ":"), "count": int(L[j])}
                if j + 2 < len(L) and L[j + 1].startswith("Neste utbetaling"):
                    r["next"] = self._dur(L[j + 2])
                rows.append(r)
            if not rows:
                return None
            pant = [l for l in L if "satt i pant" in l]
            return {"owned": [r for r in rows if r["count"]], "pant": pant[0] if pant else None}
        if name == "lotto":
            t = pre("Neste lottotrekning:")
            if t is None:
                return None
            m = next((re.search(r"\((\d[\d ]*) stk\)", l) for l in L if l.startswith("Dine innsendte lottokuponger")), None)
            return {"next": self._dur(t), "pot": self._num(pre("Akkumulert pott Eurojackpot:")), "first": self._num(pre("Førstepremietopp:")),
                    "tickets": int(m.group(1).replace(" ", "")) if m else 0,
                    "ticket": self._num(val("Lotto")), "eurojackpot": next((l for l in L if l.startswith("Vi kjører Eurojackpot")), None)}
        if name == "season":
            try:
                i0 = next(i for i, l in enumerate(L) if l.startswith("Sesong:"))
            except StopIteration:
                return None
            i1 = next((i for i in range(i0 + 1, len(L)) if L[i].startswith("Sesong:")), len(L))
            seg = L[i0:i1]
            out = {"no": seg[0].split(":", 1)[1].strip(), "dates": seg[1] if len(seg) > 1 else "", "top": [], "cats": []}
            m = re.search(r"Slutt dato:\s*(\d\d)\.(\d\d)\.(\d{4}) (\d\d):(\d\d)", out["dates"])
            if m:
                import datetime as dt
                out["end"] = dt.datetime(int(m.group(3)), int(m.group(2)), int(m.group(1)), int(m.group(4)), int(m.group(5)), tzinfo=self.tz).timestamp()
            for j in range(2, len(seg) - 2):
                if seg[j] in ("1", "2", "3") and seg[j + 1].startswith("•") and seg[j + 2].startswith("Score:"):
                    out["top"].append({"pos": int(seg[j]), "name": seg[j + 1].lstrip("• ").strip(), "score": seg[j + 2].split(":", 1)[1].strip()})
            heads = [j for j, l in enumerate(seg) if l.endswith("❓")]
            for n, j in enumerate(heads):
                end = heads[n + 1] if n + 1 < len(heads) else len(seg)
                part = seg[j:end]
                g = lambda k: next((l.split(":", 1)[1].strip() for l in part if l.startswith(k)), None)
                lead = next(({"name": part[k + 1].lstrip("• ").strip(), "stat": part[k + 2]} for k in range(len(part) - 2) if part[k] == "#1"), None)
                out["cats"].append({"name": part[0].rstrip("❓ ").strip(), "place": g("Din plassering"), "stat": g("Din stat"), "factor": g("Scorefaktor"), "leader": lead})
            return out
        if name == "assets":
            try:
                i0 = next(i for i, l in enumerate(L) if l == "Dine eiendeler")
            except StopIteration:
                return None
            body = L[i0 + 1:]
            if body[:4] == ["Type", "By", "Detaljer", "Handling"]:
                body = body[4:]
            items, cur = [], []
            for l in body:
                if re.fullmatch(r"Administrer|Se firma|Se|Behandle|Gå til", l):
                    if len(cur) >= 3:
                        items.append({"type": cur[-3], "city": cur[-2], "detail": cur[-1]})
                    cur = []
                else:
                    cur.append(l)
            return {"items": items}
        if name == "vote":
            sm = next((l for l in L if re.search(r"\d+ av \d+ lister stemt i dag", l)), None)
            if not sm:
                return None
            m = re.search(r"(\d+) av (\d+) lister", sm)
            streak = pre("Fulle runder på rad:")
            return {"done": int(m.group(1)), "total": int(m.group(2)), "text": sm, "streak": int(streak) if streak and streak.isdigit() else None}
        if name == "poker":
            if val("Balanse:") is None:
                return None
            return {"profit": self._num(val("Fortjeneste:")), "loss": self._num(val("Tap:")), "balance": self._num(val("Balanse:").replace("- ", "-")),
                    "played": self._num(val("Du har spilt totalt"))}
        if name == "bullets":
            if val("Tilgjengelig kuler:") is None:
                return None
            i = next((i for i, l in enumerate(L) if l.startswith("Pris per kule")), None)
            pv = None
            if i is not None:
                for l in L[i:i + 3]:
                    if re.search(r"\d[\d ]* €", l):
                        pv = self._num(l); break
            owner = pre("Kulefabrikkeier:")
            # «Oversikt over alle kulefabrikker»: by, navn, eier, kuler, backfire og priser (vanlig / familiepris)
            facs = []
            try:
                k = L.index("Oversikt over alle kulefabrikker")
            except ValueError:
                k = -1
            if k >= 0:
                for j in range(k, len(L) - 3):
                    if L[j + 2].startswith("Eier:"):
                        f = {"city": L[j], "name": L[j + 1], "owner": L[j + 2].split(":", 1)[1].lstrip(" •").strip()}
                        seg = L[j + 3:j + 13]
                        g2 = lambda key: next((seg[i + 1] for i in range(len(seg) - 1) if seg[i] == key), None)
                        f["bullets"] = self._num(g2("Tilgjengelige kuler:"))
                        f["backfire"] = self._num(g2("Tilgjengelige backfirekuler:"))
                        pr = [self._num(x) for x in re.findall(r"\d[\d ]*\d €|\d €", g2("Pris pr. kule:") or "")]
                        f["price"], f["price_family"] = (pr[0] if pr else None), (pr[1] if len(pr) > 1 else None)
                        bp = [self._num(x) for x in re.findall(r"\d[\d ]*\d €|\d €", g2("Pris pr. backfirekule:") or "")]
                        f["bprice"] = bp[0] if bp else None
                        facs.append(f)
            return {"available": self._num(val("Tilgjengelig kuler:")), "price": pv, "owner": (owner or "").lstrip("• ").strip() or None,
                    "factories": facs}
        return None

    # ---------- Standard detektiv (?side=detective_search), bare lesing ----------
    DET_KEEP = 25   # hele første side av historikken, så kortet finner både siste informasjons- og bysøk på en spiller

    @staticmethod
    def _det_lines(frag):
        """HTML-bit fra detektivsiden -> tekstlinjer, uten pålogget-prikken spillet setter foran navn."""
        b = re.sub(r"<script.*?</script>", " ", frag or "", flags=re.S)
        b = re.sub(r"<i[^>]*>\s*(?:&#8226;|•)\s*</i>", "", b)
        b = re.sub(r"</span>\s*<span", "</span> <span", b)
        b = re.sub(r"</div>|<br\s*/?>", "\n", b)
        x = html.unescape(re.sub(r"<[^>]+>", "", b))
        return [s for s in (" ".join(p.split()) for p in x.split("\n")) if s]

    def _det_when(self, txt):
        """«Idag 20:10», «Igår 18:55», «15.12.2026 22:10» eller «Sist sett 29.10.2026 13:06» (spillets tid) -> unix"""
        m = re.search(r"(Idag|Igår|(\d\d)\.(\d\d)\.(\d{4}))\s+(\d\d):(\d\d)(?::(\d\d))?", txt or "")
        if not m:
            return None
        if m.group(2):
            d = datetime(int(m.group(4)), int(m.group(3)), int(m.group(2)))
        else:
            d = self.now() - timedelta(days=1 if m.group(1) == "Igår" else 0)
        return datetime(d.year, d.month, d.day, int(m.group(5)), int(m.group(6)), int(m.group(7) or 0), tzinfo=self.tz).timestamp()

    @staticmethod
    def _det_noun(s):
        """«en Pansret hummer» -> «Pansret hummer»"""
        s = " ".join(html.unescape(s).split())
        return re.sub(r"^(en|et|ei) ", "", s)

    def _det_item(self, when, msg):
        L = self._det_lines(msg)
        t = " ".join(L)
        wl = " ".join(self._det_lines(when))
        it = {"at": self._det_when(wl), "when": wl, "lines": L[:24]}
        m = re.match(r"(Informasjonssøk|Bysøk|Crate [^:]{1,40}):", t)
        typ = m.group(1) if m else None
        it["type"] = typ
        it["kind"] = "info" if typ == "Informasjonssøk" else "city" if typ == "Bysøk" else "crate" if typ else "other"
        m = re.search(r"Detektiv (.+?) - søket etter (.+?) (lyktes|mislyktes)\.", t)
        if m:
            it.update(detective=m.group(1), target=m.group(2), ok=m.group(3) == "lyktes")
        elif it["kind"] == "other":
            m = re.match(r"(.+?) har blitt drept eller deaktivert", t)
            if m:
                it.update(target=m.group(1), dead=True)
        m = re.search(r'href="\?side=user&(?:amp;)?id=(\d+)"', msg)
        if m and it.get("target"):
            it["target_id"] = int(m.group(1))
        if it["kind"] == "info" and it.get("ok"):
            it["bunker"] = "sist observert i bunker" in t
            it["nothing"] = "ingen bosted eller forsvar" in t
            m = re.search(r"<b>([^<]+)</b>\s*som bosted", msg)
            if m:
                it["residence"] = self._det_noun(m.group(1))
            m = re.search(r"<b>([^<]+)</b>\s*\((\d[\d ]*) kuler\)\s*som forsvar", msg)
            if m:
                it["defence"], it["bullets"] = self._det_noun(m.group(1)), int(m.group(2).replace(" ", ""))
            m = re.search(r"forsvar på (\d[\d ]*) kuler pga\. familiemedlemskap i ([^.]+)", t)
            if m:
                it["family_bullets"], it["family"] = int(m.group(1).replace(" ", "")), m.group(2).strip()
            m = re.search(r"skade spilleren er på (\d+) ?%", t)
            if m:
                it["chance"] = int(m.group(1))
            m = re.search(r"Vedkommende har (\d+|ingen) (?:aktive )?\w+(?: \((.+?)\))?\.", t)
            if m:
                it["cs"] = 0 if m.group(1) == "ingen" else int(m.group(1))
                if m.group(2):
                    it["cs_names"] = m.group(2)
            m = re.search(r"Forsinkelse før hendelser oppdages: ([\d dtms]+)", t)
            if m:
                it["delay"] = self._dur(m.group(1))
        if it["kind"] == "city" and it.get("ok"):
            cities = []
            for c, seen in re.findall(r'<span class="city-name">([^<]+?):?</span>\s*<span class="city-last-seen">(.*?)</span>\s*</div>', msg, re.S):
                s = " ".join(self._det_lines(seen))
                cities.append({"city": " ".join(html.unescape(c).split()), "seen": self._det_when(s), "never": "Aldri" in s})
            it["cities"] = cities
            m = re.search(r"mest sannsynlig at brukeren befinner seg i (.+?)\s*\.", t)
            it["likely"] = m.group(1) if m else None
            m = re.search(r"Detektiv ([^.:\-]+?) (?:mener det er|kan ikke fastslå)", t)
            if m:
                it["by"] = m.group(1)
            it["unsure"] = "kan ikke fastslå" in t
            m = re.search(r"[Kk]ollega (.+?) (?:er ikke enig, .+?|sier at .+?) er i (.+?)\s*\.", t)
            if m:
                it["second"] = {"name": m.group(1), "city": m.group(2)}
        return it

    def _parse_detective(self, page):
        if "detective-search-history" not in page and "detective-active-searches" not in page and "Søks alternativer" not in page:
            return None   # en annen side (f.eks. sperret inne): behold forrige
        now = time.time()
        active = []
        for sid, msg in re.findall(r'data-search-id="(\d+)"[^>]*>\s*<div class="msg"[^>]*>(.*?)</div>', page, re.S):
            t = " ".join(self._det_lines(msg))
            m = re.search(r'initializeCountdownNoRefresh\("[^"]*",\s*(\d+)\)', msg)
            left = int(m.group(1)) if m else None
            mt = re.match(r"(\w+):", t)
            mn = re.search(r"Søket etter (.+?) utføres", t)
            active.append({"id": int(sid), "type": mt.group(1) if mt else None, "target": mn.group(1) if mn else None, "left": left,
                           "ends_at": now + left if left is not None else self._det_when(t), "text": t})
        items = []
        j = page.find('id="detective-search-history-body"')
        body = page[j:page.find("</tbody>", j)] if j >= 0 else ""
        for when, msg in re.findall(r"<tr[^>]*>\s*<td[^>]*>(.*?)</td>\s*<td[^>]*>(.*?)</td>\s*</tr>", body, re.S)[:self.DET_KEEP]:
            try:
                items.append(self._det_item(when, msg))
            except Exception as e:   # en rad vi ikke forstår skal ikke stoppe resten
                print("gm-detektiv: kunne ikke lese en rad:", e, flush=True)
                items.append({"kind": "other", "when": " ".join(self._det_lines(when)), "lines": self._det_lines(msg)[:24]})
        num = lambda rx: (lambda m: int(m.group(1)) if m else None)(re.search(rx, page))
        return {"active": active, "items": items, "total": num(r'id="detective-search-count">(\d+)<'),
                "detectives": num(r"Du har <b>(\d+) aktive detektiver"),
                "chance_info": num(r"sjanse for informasjonssøk:</b>\s*(\d+)\s*%"), "chance_city": num(r"sjanse for bysøk:</b>\s*(\d+)\s*%")}

    # ---------- Organiser drap (?side=drap), bare lesing ----------
    def _parse_drap(self, page):
        c = page.find('<div class="content">')
        q = page[c:] if c >= 0 else page
        if "last-kill-table" not in q and "Utfør drap" not in q:
            return None   # en annen side (f.eks. sperret inne): behold forrige
        now = time.time()

        def table(title):
            m = re.search(r"<th[^>]*>\s*" + title + r"\s*</th>", q)
            if not m:
                return []
            out = []
            for r in re.findall(r'<tr class="sebra">(.*?)</tr>', q[m.end():q.find("</table>", m.end())], re.S):
                u = re.search(r'<a class="([^"]*)" href="\?side=user&(?:amp;)?id=(\d+)"[^>]*>([^<]+)</a>', r)
                tds = re.findall(r"<td[^>]*>(.*?)</td>", r, re.S)
                if not u or not tds:
                    continue
                ago = self._dur(re.sub(r"<[^>]+>", " ", tds[-1]))
                # Bottene (Kill The Bot: Mario Cassarino, Imani Ashgar …) har egen navnefarge S20 og teller ikke som spillerdrap
                out.append({"name": html.unescape(u.group(3)).strip(), "id": int(u.group(2)), "bot": u.group(1) == "S20",
                            "at": now - ago if ago is not None else None})
            return out
        return {"mine": table("Dine vellykkede drap"), "latest": table("10 siste drap")}

    def _extra_tick(self):
        """Kalles jevnlig: henter den siden som har ventet lengst over sin tid (maks én side per gang)."""
        with self.lock:
            conn = self._get("gm_conn")
            paused = (self._get("gm_status") or {}).get("paused")
        if not conn or paused or self.stopped:   # stoppet (antibot, utlogget o.l.): ikke hent noe
            return
        if self._extra_last is None:
            self._extra_last = {}
        watched = self.watched()
        now = time.time()
        # Uten åpent dashbord: bare sider som aldri er hentet (én runde ved oppstart)
        ex = self.game.get("extra") or {}
        def overdue(n, iv):
            o = now - self._extra_last.get(n, 0) - iv
            ra = (ex.get(n) or {}).get("refresh_at")   # f.eks. rett etter lottotrekning eller firmautbetaling
            if ra and now >= ra and self._extra_last.get(n, 0) < ra:
                o = max(o, now - ra)
            return o
        # Bare mens dashbordet er åpent (før 19.12.2026 også én runde ved oppstart uten at noen så på)
        due = sorted(((overdue(n, iv), n) for n, (side, iv) in self.EXTRA.items() if watched), reverse=True)
        if not due:
            return
        over, name = due[0]
        if over < 0:
            return
        before = self._extra_last.get(name, 0)
        self._extra_last[name] = now
        side = self.EXTRA[name][0]
        try:
            if side.startswith("apiget:"):   # lese-kall med GET (det samme spillets egen side gjør når den lastes)
                code, page, _ = self._http(conn, "GET", "/api/" + side[7:])
                if code == 200 and page.lstrip().startswith("<"):
                    self._stop_unknown(name, page)   # en nettside der det skulle vært data: stopp
                    return
                if code != 200 or not page.lstrip().startswith("{"):
                    self._extra_last[name] = now + 6 * 3600   # ingen tilgang: prøv igjen om 6 timer
                    return
            elif side.startswith("api:"):
                code, page, _ = self._http(conn, "POST", "/api/" + side[4:], {})
                if code == 419:
                    self._refresh_csrf(conn)
                    code, page, _ = self._http(conn, "POST", "/api/" + side[4:], {})
                if code == 200 and page.lstrip().startswith("<"):
                    self._stop_unknown(name, page)
                    return
                if code != 200 or not page.lstrip().startswith("{"):
                    self._extra_last[name] = now + 6 * 3600   # ingen tilgang: prøv igjen om 6 timer
                    return
            else:
                _, page, _ = self._http(conn, "GET", "/?side=" + side, accept="text/html,*/*")
        except GmBusy:
            self._extra_last[name] = before   # ikke sendt: prøv igjen når det er plass i kvoten
            return
        except GmError as e:
            print("gm-ekstra", name, "feilet:", e, flush=True)
            return
        try:
            data = self._parse_extra(name, page)
        except Exception as e:
            print("gm-ekstra", name, "kunne ikke leses:", e, flush=True)
            data = None
        if data is None:
            return   # f.eks. sperret inne: behold forrige
        data["fetched"] = now
        nxt = [data.get("next")] if name == "lotto" else [r.get("next") for r in data.get("owned", [])] if name == "firma" \
            else [a.get("left") for a in data.get("active", [])] if name == "detective" else []
        nxt = [x for x in nxt if x]
        if nxt:
            data["refresh_at"] = now + min(nxt) + 20
        ex = dict(self.game.get("extra") or {})
        ex[name] = data
        self.game["extra"] = ex
        self.bump()

    def extra_refresh(self, name, now=False):
        """Hent en side snart (f.eks. kuler etter reise). now=True: med en gang, hvis dashbordet er åpent."""
        if self._extra_last is not None:
            self._extra_last[name] = 0
            if now:
                self.extra_wake.set()

    def _extra_loop(self):
        time.sleep(30)
        while True:
            try:
                self._extra_tick()
            except Exception as e:
                print("gm-ekstra feil:", e, flush=True)
            if self.extra_wake.wait(30):
                self.extra_wake.clear()
                time.sleep(3)   # gi spillet et øyeblikk til å lagre det som skjedde

    # ---------- FAQ og Wanted-forklaring fra spillet (krav til achievements), hentes maks én gang i døgnet ----------
    FAQ_IDS = ("achievements", "onlineStreak", "crime", "weaponsTraining", "fightclub", "privateClinicRaid", "crates",
               "drugTrafficking", "slotMachine", "killEXP", "organizeKill", "hospital", "bunker")
    _faq_busy = False

    def _faq_check(self):
        with self.lock:
            cur = self._get("gm_faq") or {}
            conn = self._get("gm_conn")
        if self._faq_busy or not conn or self.stopped or time.time() - (cur.get("fetched") or 0) < 86400:
            return
        self._faq_busy = True
        try:
            import html as H
            txt = lambda x: " ".join(H.unescape(re.sub(r"<[^>]+>", " ", x)).split())
            _, page, _ = self._http(conn, "GET", "/?side=faq", accept="text/html,*/*")
            page = re.sub(r"<script.*?</script>|<style.*?</style>", "", page, flags=re.S)
            secs = {}
            heads = list(re.finditer(r'<h2[^>]*id="([^"]+)"[^>]*>(.*?)</h2>', page, re.S))
            for i, h in enumerate(heads):
                if h.group(1) not in self.FAQ_IDS:
                    continue
                body = page[h.end():heads[i + 1].start() if i + 1 < len(heads) else len(page)]
                body = re.sub(r"<table.*?</table>", " ", body, flags=re.S)
                paras = [txt(p) for p in re.findall(r"<p[^>]*>(.*?)</p>", body, re.S)]
                text = " ".join(p for p in paras if p)
                secs[h.group(1)] = {"title": txt(h.group(2)), "text": text[:900]}
            _, wp, _ = self._http(conn, "GET", "/?side=wanted", accept="text/html,*/*")   # (kvoten holder avstanden)
            wp = re.sub(r"<script.*?</script>|<style.*?</style>", "", wp, flags=re.S)
            c = wp.find("Wanted level baseres")
            if c > 0:
                w = txt(wp[c:wp.find("</table>", c) if wp.find("</table>", c) > 0 else c + 3000])
                w = w.split(" Wanted Bruker")[0]
                secs["wanted"] = {"title": "Wanted", "text": w[:900], "link": "?side=wanted"}
            with self.lock:
                self._set("gm_faq", {"fetched": time.time(), "sections": secs})
                self.db.commit()
            print(f"gm-faq: {len(secs)} avsnitt lest", flush=True)
            self.bump()
        except GmError as e:
            print("gm-faq feilet:", e, flush=True)
        finally:
            self._faq_busy = False

    # ---------- Narkotikahandel: varsle når alt er kjøpt i Medellin ----------
    _narko_timer = None
    _narko_last = 0.0

    def _narko_soon(self, delay, reason):
        if self.stopped or not self.watched():
            return
        if self._narko_timer:
            self._narko_timer.cancel()
        wait = max(delay, 60 - (time.time() - self._narko_last))  # aldri tettere enn hvert minutt (var 5 s)
        self._narko_timer = threading.Timer(wait, self._narko_check, args=(reason,))
        self._narko_timer.daemon = True
        self._narko_timer.start()

    def _narko_check(self, reason):
        import html as htmllib
        self._narko_last = time.time()
        with self.lock:
            conn = self._get("gm_conn")
        if not conn or self.stopped:
            return
        try:
            code, page, _ = self._http(conn, "GET", "/?side=drug_trafficking", accept="text/html,*/*")
        except GmError as e:
            print("gm-narko: feilet:", e, flush=True)
            return
        m = re.search(r'By:\s*<a href="/\?side=travel">([^<]+)</a>', page)
        city = htmllib.unescape(m.group(1)).strip() if m else None
        btn = re.search(r'<input[^>]*name="action\[buy\]"[^>]*>', page)
        disabled = None if not btn else bool(re.search(r"\sdisabled(\s|>|=|/)", btn.group(0)))
        body = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page, flags=re.S | re.I)
        text = " ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", body)).split())
        hm = re.search(r"Du har:\s*(.{0,200}?)\s*(?:Statistikk|$)", text)
        in_medellin = bool(city) and city.lower().startswith("medell")
        prev = self.game.get("narko") or {}
        done = bool(in_medellin and disabled is True)
        narko = {"city": city, "buy_disabled": disabled, "have": hm.group(1) if hm else None,
                 "done": done, "checked": time.time(),
                 "done_since": (prev.get("done_since") if prev.get("done") and prev.get("city") == city else time.time()) if done else None}
        print(f"gm-narko ({reason}): by={city} kjøp-knapp={'grå' if disabled else 'aktiv' if disabled is False else 'mangler'} "
              f"har={narko['have']} -> {'ALT KJØPT' if done else 'ikke ferdig'}", flush=True)
        if city:
            self.game["city"] = city
        self.game["narko"] = narko
        self.bump()

    # Spillets egne sperretekster (shell.ACCESS_DENIED_*), slik de står i HTML-en til en låst side
    CONFINED_TEXTS = (("fengsel", "under fengseloppholdet"), ("sykehus", "under sykehusoppholdet"),
                      ("privatklinikk", "under privatklinikk oppholdet"), ("bunker", "under bunkeroppholdet"),
                      ("helbreding", "mens skadene dine blir helbredet"), ("svak", "du er for svak til å gjøre kriminelle handlinger"))
    _confine_watch = False

    def _watch_confinement(self):
        """Mens strømmen sier sperret inne: les en låst side (Fight club) hvert 2. min og vis spillets egen tekst."""
        if self._confine_watch:
            return
        self._confine_watch = True
        try:
            time.sleep(1.5)
            while self.game.get("actionReadyMenu") is False and not self.stopped and self.watched():
                info = self._read_confinement()
                if self.game.get("actionReadyMenu") is not False:
                    break
                self.game["confinement"] = info
                self.bump()
                for _ in range(600):   # hvert 10. min (var hvert 2. min før 19.12.2026)
                    if self.game.get("actionReadyMenu") is not False or self.stopped:
                        break
                    time.sleep(1)
        finally:
            self._confine_watch = False

    def _read_confinement(self) -> dict:
        import html as htmllib
        import os
        with self.lock:
            conn = self._get("gm_conn")
        if not conn:
            return {"where": None, "text": None, "error": "Ikke koblet til."}
        ref = urlsplit(conn["headers"]["referer"])
        try:
            code, page, _ = self._http(conn, "GET", ref.path + "?" + ref.query, accept="text/html,*/*")
        except GmError as e:
            return {"where": None, "text": None, "error": str(e)}
        if self.snapshot_dir:
            try:
                os.makedirs(self.snapshot_dir, exist_ok=True)
                with open(os.path.join(self.snapshot_dir, self.now().strftime("sperret-%Y%m%d-%H%M.html")), "w", encoding="utf-8") as f:
                    f.write(page)
                old = sorted(x for x in os.listdir(self.snapshot_dir) if x.startswith("sperret-"))
                for x in old[:-10]:
                    os.remove(os.path.join(self.snapshot_dir, x))
            except OSError:
                pass
        body = re.sub(r"<script.*?</script>|<style.*?</style>|<!--.*?-->", " ", page, flags=re.S | re.I)
        text = " ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", body)).split())
        for where, phrase in self.CONFINED_TEXTS:
            i = text.find(phrase)
            if i >= 0:
                start = max(text.rfind("Denne funksjonen", 0, i), text.rfind("Du må vente", 0, i), text.rfind("Din helse", 0, i))
                start = start if start >= 0 and i - start < 120 else i
                end = i + len(phrase) + 1
                snippet = text[start:end].strip()
                # ta med neste setning hvis den har et tall (f.eks. gjenværende tid)
                m = re.match(r"\s*([^.!?]{0,160}\d[^.!?]{0,160}[.!?]?)", text[end:end + 320])
                if m:
                    snippet += " " + m.group(1).strip()
                print("gm-live: sperret:", where, "|", snippet[:200], flush=True)
                return {"where": where, "text": snippet, "checked": time.time()}
        print("gm-live: sperret, men fant ingen kjent sperretekst (HTTP", code, ")", flush=True)
        return {"where": None, "text": None, "checked": time.time()}

    def _day_baseline(self, key, value):
        now = self.now()
        day = now.strftime("%Y-%m-%d")
        with self.lock:
            base = self._get(key)
            if not base or base.get("day") != day:
                self._set(key, {"day": day, "value": value, "seen": now.strftime("%H:%M")})
                self.db.commit()

    def _game_view(self):
        g = dict(self.game)
        base = self._get("gm_cash_day")  # kalles fra stats(), som allerede holder låsen
        total = (g.get("cashHand") or 0) + (g.get("cashBank") or 0)
        if base and base.get("day") == self.now().strftime("%Y-%m-%d") and (g.get("cashHand") is not None or g.get("cashBank") is not None):
            g["cash_today"] = total - base["value"]
            g["cash_since"] = base["seen"] if base["seen"] > "00:15" else None
        g["since"] = self.game_since
        g.pop("airRaidMessageText", None) if not g.get("airRaidMessage") else None
        g["counters"] = self.counters
        g["faq"] = (self._get("gm_faq") or {}).get("sections")
        g["seen"] = self.game_seen
        return g

    def _sse_event(self, event, data):
        if "antibot" in event.lower() or re.search(r'"\w*anti_?bot\w*"\s*:\s*(?!false|null|0\b|""|\[\]|\{\})', data, re.I):
            self._antibot(f"live-strømmen ({event})", "/sse/LiveStream", data[:5000])
            return "stop"
        if event in ("heartbeat",) or self.sse_state != "live":
            if event not in ("authFailed", "tooManyConnections"):
                self._set_sse("live")
        if event == "heartbeat" and self.watched() and time.time() - self._mypage_last > MYPAGE_EVERY:
            self._mypage_soon(0, "jevnlig")  # også når spillet ikke sender live-data (du er ikke aktiv i spillet)
        if event == "fightClubUpdate":
            print("gm-live:", event, data[:160], flush=True)
            self.poke()
        elif event == "menuCountersUpdate":
            try:
                c = (json.loads(data) or {}).get("counters") or {}
            except ValueError:
                return
            if any(self.counters.get(k) != v for k, v in c.items()):
                self.counters.update(c)
                self.bump()
        elif event == "liveDataUpdate":
            # Kommer ofte uten endring; hent Fight club bare når pengene faktisk har endret seg (f.eks. etter egen kamp)
            try:
                d = json.loads(data)
                self._game_update(d)
                cash = (d.get("cashHand"), d.get("cashBank"))
            except (ValueError, AttributeError):
                return
            if cash == (None, None):
                return
            if getattr(self, "_last_cash", None) is not None and cash != self._last_cash:
                print("gm-live: penger endret", self._last_cash, "->", cash, flush=True)
                self.poke()
            self._last_cash = cash
        elif event == "standardDetectiveEvent":
            # Et detektivsøk (eller en crate) er ferdig: hent detektivsiden med en gang, så resultatet kommer på siden
            print("gm-live:", event, data[:300], flush=True)
            self.extra_refresh("detective", now=True)
        elif event == "authFailed":
            self.sse_blocked_until = time.time() + 600
            self._set_sse("sperret", "Spillet avviste live-strømmen (utlogget?). Bruker vanlig henting.")
            self.wake.set()
            return "stop"
        elif event == "tooManyConnections":
            self.sse_blocked_until = time.time() + 900
            self._set_sse("sperret", "Spillet har for mange åpne faner for brukeren din. Live er av i 15 min, vanlig henting brukes.")
            return "stop"

    # ---------- Auksjoner (bare lesing) ----------
    # Spillets egen auksjonsside spør POST api/auction/getAuctions hvert 5. s. Vi spør bare når menytelleren «auction»
    # viser aktive auksjoner, eller når vi selv vet om en som ikke er ferdig, og mye sjeldnere. api/auction/addBid
    # brukes aldri: appen byr ikke. Spillet viser bare aktive auksjoner, så alt vi ser lagres i tabellen auctions.
    # (Satt opp 19.12.2026: var 60 / 300 / 15 / 900 s.)
    AUC_EVERY = 300           # aktive auksjoner og dashbordet er åpent
    AUC_EVERY_IDLE = 1800     # aktive auksjoner, ingen åpen side
    AUC_EVERY_END = 60        # siste 30 min av en auksjon du er med i og siden er åpen (AUC_EVERY_END_IDLE ellers)
    AUC_EVERY_END_IDLE = 600
    AUC_EVERY_UNKNOWN = 1800  # menytelleren er ikke lest ennå
    AUC_TAX = 0.15            # «Staten krever 15% skatt av vinnerbudet»
    _auc_last = 0.0
    _auc_backoff = 0.0
    _auc_cnt = None
    _AUC_MINE = "(you_bid=1 OR my_bid IS NOT NULL OR (me IS NOT NULL AND lower(coalesce(enlister,''))=lower(me)))"

    @staticmethod
    def _amount(v):
        """Beløp fra spillet: tall, eller tekst som «1 500 000 €» / «1.500.000». None hvis det ikke er et tall."""
        if v is None or isinstance(v, bool):
            return None
        if isinstance(v, (int, float)):
            return int(v)
        s = re.sub(r"(?<=\d)[ .  ](?=\d{3}(?!\d))", "", str(v))
        m = re.search(r"-?\d+", s)
        return int(m.group(0)) if m else None

    @staticmethod
    def _same(a, b):
        return bool(a) and bool(b) and str(a).strip().lower() == str(b).strip().lower()

    def _me(self):
        """Brukernavnet ditt i spillet (fra «Min side»), for å kjenne igjen dine bud og dine auksjoner."""
        return (((self.game.get("profile") or {}).get("user") or {}).get("name") or "").strip() or None

    def _auction_wait(self):
        """Sekunder til neste henting av auksjonene, eller None når det ikke trengs nå."""
        now = time.time()
        if now < self._auc_backoff:
            return self._auc_backoff - now
        if not self._auc_last:
            return 0   # én gang etter oppstart
        since = now - self._auc_last
        cnt = self.counters.get("auction")
        with self.lock:
            open_ = self.db.execute("SELECT end_at, " + self._AUC_MINE + " FROM auctions WHERE gone_at IS NULL AND ended=0").fetchall()
        if cnt is not None and cnt != self._auc_cnt:
            return max(0, 60 - since)   # telleren endret seg: ny auksjon, eller en er ferdig
        if not cnt and not open_:
            return None if cnt == 0 else max(0, self.AUC_EVERY_UNKNOWN - since)
        watched = self.watched()
        iv = self.AUC_EVERY if watched else self.AUC_EVERY_IDLE
        for end_at, mine in open_:
            if not end_at:
                continue
            if mine and end_at - now < 1800:
                iv = min(iv, self.AUC_EVERY_END if watched else self.AUC_EVERY_END_IDLE)
            if self._auc_last < end_at + 3 <= now:
                iv = 0   # rett etter slutt: hent sluttresultatet
        return max(0, iv - since, 60 - since)

    def _auction_loop(self):
        time.sleep(40)   # la Fight club, Min side og de andre sidene gå først etter oppstart
        try:
            self._auction_publish()   # historikken fra databasen før første henting
        except Exception as e:
            print("gm-auksjon: kunne ikke lese databasen:", repr(e), flush=True)
        while True:
            try:
                with self.lock:
                    conn = self._get("gm_conn")
                    paused = (self._get("gm_status") or {}).get("paused")
                wait = None if not conn or paused or self.stopped else self._auction_wait()
                if wait is not None and wait <= 0:
                    self._auction_fetch(conn)
            except Exception as e:   # uventet format o.l.: vent 10 min i stedet for å mase
                print("gm-auksjon feil:", repr(e), flush=True)
                self._auc_backoff = time.time() + 600
            time.sleep(5)

    def _auction_fetch(self, conn):
        prev_last = self._auc_last
        self._auc_last = time.time()
        self._auc_cnt = self.counters.get("auction")
        try:
            code, text, _ = self._http(conn, "POST", "/api/auction/getAuctions", {})
            if code == 419:
                self._refresh_csrf(conn)
                code, text, _ = self._http(conn, "POST", "/api/auction/getAuctions", {})
        except GmBusy:
            self._auc_last = prev_last   # ikke sendt: prøv igjen når det er plass i kvoten
            self._auc_backoff = time.time() + 60
            return
        except GmError as e:
            print("gm-auksjon: feilet:", e, flush=True)
            self._auc_backoff = time.time() + 600
            return
        # (antibot er allerede sjekket i _http)
        if code == 200 and text.lstrip().startswith("<"):
            self._stop_unknown("Auksjoner", text)   # en nettside der det skulle vært data: stopp
            return
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        results = data.get("results") if isinstance(data, dict) and data.get("error") is not True else None
        if code != 200 or not isinstance(results, list):
            print("gm-auksjon: uventet svar (HTTP", code, "):", text[:160].replace("\n", " "), flush=True)
            self._auc_backoff = time.time() + 600
            return
        self._auction_merge(results, time.time())
        self._auction_publish()

    def _auction_merge(self, results, now):
        me = self._me()
        with self.lock:
            off = (self._get("gm_fighter") or {}).get("clock_offset") or 0
            seen = []
            for a in results:
                if not isinstance(a, dict) or a.get("id") is None:
                    continue
                aid = int(a["id"])
                seen.append(aid)
                old = self.db.execute("SELECT you_bid, my_bid, lead, outbid_at, me FROM auctions WHERE id=?", (aid,)).fetchone()
                who = me or (old[4] if old else None)
                bids = [{"user": b.get("username"), "bid": self._amount(b.get("bid")), "date": b.get("date")}
                        for b in (a.get("bids") or []) if isinstance(b, dict)]
                mine = [b["bid"] for b in bids if b["bid"] is not None and self._same(b["user"], who)]
                if old and old[1] is not None:
                    mine.append(old[1])
                my_bid = max(mine) if mine else None
                you_bid = 1 if a.get("youHaveGivenBid") or my_bid is not None or (old and old[0]) else 0
                high_user = a.get("higestBidUser") or None
                lead = None if not who else (1 if self._same(high_user, who) else 0)
                outbid_at = old[3] if old else None
                if old and old[2] == 1 and lead == 0 and you_bid:
                    outbid_at = now
                    print(f"gm-auksjon: {high_user} bød over deg på «{a.get('title')}»", flush=True)
                sec, unix = a.get("endDateSec"), a.get("endDateUnix")
                if isinstance(sec, (int, float)) and not isinstance(sec, bool) or (isinstance(sec, str) and sec.strip().isdigit()):
                    end_at = now + float(sec)
                elif isinstance(unix, (int, float, str)) and str(unix).strip().replace(".", "", 1).isdigit():
                    u = float(unix)
                    end_at = (u / 1000 if u > 1e12 else u) - off
                else:
                    end_at = None
                if not old:
                    print(f"gm-auksjon: ny: {aid} «{a.get('title')}» | felt: {','.join(sorted(a))}", flush=True)
                self.db.execute(
                    """INSERT INTO auctions(id, title, enlister, bid_start, bid_increase, suggestion, end_at, renew, total_bids, high_bid,
                       high_user, you_bid, my_bid, lead, outbid_at, bids, ended, force_stopped, me, first_seen, last_seen, gone_at, raw)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?)
                       ON CONFLICT(id) DO UPDATE SET title=excluded.title, enlister=excluded.enlister, bid_start=excluded.bid_start,
                       bid_increase=excluded.bid_increase, suggestion=excluded.suggestion, end_at=excluded.end_at, renew=excluded.renew,
                       total_bids=excluded.total_bids, high_bid=excluded.high_bid, high_user=excluded.high_user, you_bid=excluded.you_bid,
                       my_bid=excluded.my_bid, lead=excluded.lead, outbid_at=excluded.outbid_at, bids=excluded.bids, ended=excluded.ended,
                       force_stopped=excluded.force_stopped, me=excluded.me, last_seen=excluded.last_seen, gone_at=NULL, raw=excluded.raw""",
                    (aid, a.get("title"), a.get("enlister") or None, self._amount(a.get("bidStart")), self._amount(a.get("bidIncrease")),
                     self._amount(a.get("bidSuggestion")), end_at, None if a.get("renewTime") in (None, "") else str(a.get("renewTime")),
                     self._amount(a.get("totalBids")), self._amount(a.get("higestBid")), high_user, you_bid, my_bid, lead, outbid_at,
                     json.dumps(bids[-30:], ensure_ascii=False), 1 if a.get("auctionEnded") else 0, 1 if a.get("forceStoppedByCrew") else 0,
                     who, now, now, json.dumps({k: v for k, v in a.items() if k != "bids"}, ensure_ascii=False)))
            # Borte fra listen = ferdig (spillet viser bare aktive auksjoner)
            self.db.execute("UPDATE auctions SET gone_at=? WHERE gone_at IS NULL" +
                            (f" AND id NOT IN ({','.join('?' * len(seen))})" if seen else ""), (now, *seen))
            # Andres auksjoner trenger vi ikke å huske lenge
            self.db.execute("DELETE FROM auctions WHERE gone_at < ? AND NOT " + self._AUC_MINE, (now - 7 * 86400,))
            self.db.commit()

    def _auction_publish(self):
        """Lager game['auctions'] til dashbordet: dine åpne, andres åpne og dine ferdige (siste 20)."""
        me_now = self._me()
        with self.lock:
            cur = self.db.execute("SELECT * FROM auctions ORDER BY coalesce(end_at, last_seen)")
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        mine_open, others, hist = [], [], []
        for x in rows:
            me = x["me"] or me_now
            seller = self._same(x["enlister"], me)
            bidder = bool(x["you_bid"] or x["my_bid"] is not None)
            lead = (self._same(x["high_user"], me) if me else None) if bidder else None
            try:
                raw = json.loads(x["raw"] or "{}")
            except ValueError:
                raw = {}
            item = {k: x[k] for k in ("id", "title", "enlister", "my_bid", "high_bid", "high_user", "bid_start", "bid_increase",
                                      "suggestion", "total_bids", "end_at", "renew", "outbid_at", "gone_at", "last_seen")}
            # Beløp som ikke kunne leses som tall: vis spillets egen tekst
            item["txt"] = {k: raw[r] for k, r in (("high_bid", "higestBid"), ("bid_start", "bidStart"))
                           if x[k] is None and isinstance(raw.get(r), str) and raw.get(r)}
            item.update(seller=seller, bidder=bidder, lead=lead, ended=bool(x["ended"]), force_stopped=bool(x["force_stopped"]))
            closed = bool(x["ended"] or x["gone_at"])
            if not closed:
                if seller or bidder:
                    try:
                        item["bids"] = json.loads(x["bids"] or "[]")[-10:]
                    except ValueError:
                        item["bids"] = []
                    if seller and x["high_bid"]:
                        item["net"] = round(x["high_bid"] * (1 - self.AUC_TAX))
                    mine_open.append(item)
                else:
                    others.append(item)
            elif seller or bidder:
                if x["force_stopped"]:
                    res = "stopped"
                elif not x["ended"] and x["end_at"] and x["gone_at"] and x["gone_at"] < x["end_at"] - 60:
                    res = "removed"   # forsvant lenge før sluttid
                elif seller:
                    res = "sold" if (x["total_bids"] or 0) > 0 and x["high_bid"] else "unsold"
                else:
                    res = "won" if lead else "lost" if lead is False else "unknown"
                item.update(result=res, confirmed=bool(x["ended"]), closed_at=x["gone_at"] or x["end_at"] or x["last_seen"])
                if res == "sold":
                    item["net"] = round(x["high_bid"] * (1 - self.AUC_TAX))
                hist.append(item)
        hist.sort(key=lambda i: i["closed_at"] or 0, reverse=True)
        self.game["auctions"] = {"fetched": self._auc_last or None, "me": me_now, "count": len(mine_open) + len(others),
                                 "mine": mine_open, "others": others, "history": hist[:20]}
        self.bump()

    def start(self):
        threading.Thread(target=self.loop, daemon=True, name="gm-sync").start()
        threading.Thread(target=self.sse_loop, daemon=True, name="gm-live").start()
        threading.Thread(target=self._extra_loop, daemon=True, name="gm-ekstra").start()
        threading.Thread(target=self._auction_loop, daemon=True, name="gm-auksjon").start()
