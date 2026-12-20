"""Fight club-logg: lim inn skjermbilde -> kampen lagres og statistikken oppdateres."""
import base64
import csv
import io
import json
import os
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

import ocr
from ocr import read_screenshot
from gm_sync import GmSync

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(HERE, "data"))
PORT = int(os.environ.get("PORT", "8090"))
PASSWORD = os.environ.get("FC_PASSWORD", "")
TZ = ZoneInfo(os.environ.get("FC_TZ", "Europe/Oslo"))
LEAGUES = [("Amatør", 0), ("Proff", 580), ("Mester", 700)]
MAX_IMAGE = 15 * 1024 * 1024

os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "fightclub.db")
lock = threading.Lock()
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
gm = None  # GmSync, settes opp i main


def now() -> datetime:
    return datetime.now(TZ).replace(tzinfo=None, second=0, microsecond=0)


def setup():
    db.execute("""CREATE TABLE IF NOT EXISTS fights(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL, opponent TEXT NOT NULL, result TEXT NOT NULL,
        method TEXT, rating INTEGER, stake INTEGER, role TEXT DEFAULT 'Angrep',
        rating_after INTEGER, source TEXT, batch TEXT, created_at TEXT)""")
    # Startdata fra seed.csv bare når FC_SEED=1 er satt og filen finnes, så nye installasjoner starter tomme
    if os.environ.get("FC_SEED") == "1" and db.execute("SELECT COUNT(*) FROM fights").fetchone()[0] == 0:
        seed = os.path.join(HERE, "seed.csv")
        if os.path.exists(seed):
            with open(seed, newline="", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    db.execute(
                        "INSERT INTO fights(ts,opponent,result,method,rating,stake,role,rating_after,source,created_at)"
                        " VALUES(?,?,?,?,?,?,?,?, 'seed', ?)",
                        (r["ts"], r["opponent"], r["result"], r["method"] or None,
                         int(r["rating"]) if r["rating"] else None,
                         int(r["stake"]) if r["stake"] else None, r["role"] or "Angrep",
                         int(r["rating_after"]) if r["rating_after"] else None, now().isoformat()))
    db.commit()


def known_names() -> list[str]:
    return [r[0] for r in db.execute("SELECT opponent FROM fights GROUP BY opponent ORDER BY COUNT(*) DESC")]


def _ts(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%d %H:%M")


# ---------- lagring ----------

def save_popup(f: dict, batch: str) -> tuple[str, dict]:
    """Returnerer ('added'|'duplicate', rad)."""
    t = now()
    if f["rating_after"] is not None:
        dup = db.execute(
            "SELECT * FROM fights WHERE opponent=? AND result=? AND rating_after=? AND rating=? AND ts>=?",
            (f["opponent"], f["result"], f["rating_after"], f["rating"],
             (t - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M"))).fetchone()
        if dup:
            return "duplicate", dict(dup)
    # allerede registrert fra et historikk-bilde?
    for r in db.execute("SELECT * FROM fights WHERE opponent=? AND result=? AND ts>=? AND source IN ('history','gm')",
                        (f["opponent"], f["result"], (t - timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M"))):
        if r["stake"] == f["stake"] or r["rating"] == f["rating"]:
            db.execute("UPDATE fights SET rating_after=COALESCE(rating_after, ?) WHERE id=?", (f["rating_after"], r["id"]))
            return "duplicate", dict(r)
    cur = db.execute(
        "INSERT INTO fights(ts,opponent,result,method,rating,stake,role,rating_after,source,batch,created_at)"
        " VALUES(?,?,?,?,?,?, 'Angrep', ?, 'popup', ?, ?)",
        (t.strftime("%Y-%m-%d %H:%M"), f["opponent"], f["result"], f["method"], f["rating"],
         f["stake"], f["rating_after"], batch, t.isoformat()))
    return "added", dict(db.execute("SELECT * FROM fights WHERE id=?", (cur.lastrowid,)).fetchone())


def save_history_row(f: dict, batch: str) -> str:
    """Returnerer 'added', 'updated' eller 'duplicate'."""
    if db.execute("SELECT 1 FROM fights WHERE opponent=? AND ts=?", (f["opponent"], f["ts"])).fetchone():
        db.execute("UPDATE fights SET rating=COALESCE(rating, ?) WHERE opponent=? AND ts=?",
                   (f["rating"], f["opponent"], f["ts"]))
        return "duplicate"
    t = _ts(f["ts"])
    lo, hi = (t - timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M"), (t + timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M")
    for r in db.execute("SELECT * FROM fights WHERE opponent=? AND result=? AND ts BETWEEN ? AND ? AND source NOT IN ('history','gm')",
                        (f["opponent"], f["result"], lo, hi)):
        if r["stake"] in (None, f["stake"]) or r["source"] in ("popup", "manual"):
            db.execute("UPDATE fights SET ts=?, role=?, stake=?, method=COALESCE(method, ?), rating=COALESCE(rating, ?),"
                       " source='history' WHERE id=?",
                       (f["ts"], f["role"], f["stake"], f["method"], f["rating"], r["id"]))
            return "updated"
    db.execute(
        "INSERT INTO fights(ts,opponent,result,method,rating,stake,role,source,batch,created_at)"
        " VALUES(?,?,?,?,?,?,?, 'history', ?, ?)",
        (f["ts"], f["opponent"], f["result"], f["method"], f["rating"], f["stake"], f["role"], batch, now().isoformat()))
    return "added"


# ---------- statistikk ----------

def stats() -> dict:
    rows = [dict(r) for r in db.execute("SELECT * FROM fights ORDER BY ts, id")]
    total = len(rows)
    wins = sum(r["result"] == "Seier" for r in rows)
    rated = [r["rating"] for r in rows if r["rating"] is not None]
    today = now().strftime("%Y-%m-%d")
    td = [r for r in rows if r["ts"].startswith(today)]

    rating = next((r["rating_after"] for r in reversed(rows) if r["rating_after"] is not None), None)
    league = next_league = None
    if rating is not None:
        league = [n for n, lim in LEAGUES if rating >= lim][-1]
        nxt = [(n, lim) for n, lim in LEAGUES if lim > rating]
        next_league = {"name": nxt[0][0], "needed": nxt[0][1] - rating} if nxt else None
    mester = max(0, 700 - rating) if rating is not None else None

    streak = 0
    if rows:
        last = rows[-1]["result"]
        for r in reversed(rows):
            if r["result"] != last:
                break
            streak += 1
        streak = streak if last == "Seier" else -streak

    by = {}
    for r in rows:
        by.setdefault(r["opponent"], []).append(r)
    opponents = []
    for name, fs in by.items():
        w = sum(f["result"] == "Seier" for f in fs)
        rt = [f["rating"] for f in fs if f["rating"] is not None]
        last20 = fs[-20:]
        w20 = sum(f["result"] == "Seier" for f in last20)
        win_g = [f["rating"] for f in last20 if f["result"] == "Seier" and f["rating"] is not None]
        loss_g = [f["rating"] for f in last20 if f["result"] == "Tap" and f["rating"] is not None]
        p20 = w20 / len(last20)
        ev = None
        if win_g and loss_g:
            ev = p20 * (sum(win_g) / len(win_g)) + (1 - p20) * (sum(loss_g) / len(loss_g))
        opponents.append({
            "name": name, "fights": len(fs), "wins": w, "losses": len(fs) - w,
            "pct": w / len(fs), "net": sum(rt), "per_fight": (sum(rt) / len(rt)) if rt else None,
            "last20": p20, "last20_n": len(last20), "ev": ev,
            "form": "".join("S" if f["result"] == "Seier" else "T" for f in fs[-5:]),
            "last": fs[-1]["ts"],
        })
    opponents.sort(key=lambda o: (o["fights"] >= 5, o["pct"]), reverse=True)
    pool = [o for o in opponents if o["fights"] >= 5 and o["ev"] is not None]
    best = max(pool, key=lambda o: o["ev"]) if pool else None
    worst = min(pool, key=lambda o: o["ev"]) if pool else None

    return {
        "now": now().strftime("%Y-%m-%d %H:%M"),
        "total": {"fights": total, "wins": wins, "losses": total - wins,
                  "pct": wins / total if total else 0, "net": sum(rated),
                  "per_fight": sum(rated) / len(rated) if rated else None},
        "today": {"wins": sum(r["result"] == "Seier" for r in td), "losses": sum(r["result"] == "Tap" for r in td),
                  "net": sum(r["rating"] or 0 for r in td)},
        "rating": rating, "league": league, "next_league": next_league, "to_mester": mester,
        "streak": streak, "opponents": opponents, "best": best, "worst": worst,
        "recent": list(reversed(rows)),
        "names": known_names(),
        "gm": gm.status() if gm else None,
    }


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    server_version = "FightClub/1.0"

    def log_message(self, fmt, *args):
        pass

    def _auth(self) -> bool:
        if not PASSWORD:
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                if base64.b64decode(h[6:]).decode().split(":", 1)[1] == PASSWORD:
                    return True
            except Exception:
                pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Fight club"')
        self.end_headers()
        return False

    def _send(self, code: int, body, ctype="application/json; charset=utf-8", extra=None):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length", 0))
        if n > MAX_IMAGE:
            raise ValueError("Bildet er for stort (maks 15 MB).")
        return self.rfile.read(n)

    def do_GET(self):
        if not self._auth():
            return
        if self.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if self.path == "/api/state":
            if gm:
                gm.viewed()
            with lock:
                return self._send(200, stats())
        if self.path == "/api/events":
            return self._events()
        if self.path == "/api/export.csv":
            with lock:
                rows = db.execute("SELECT ts,opponent,result,method,rating,stake,role,rating_after,source FROM fights ORDER BY ts,id").fetchall()
            out = io.StringIO()
            w = csv.writer(out)
            w.writerow(["ts", "opponent", "result", "method", "rating", "stake", "role", "rating_after", "source"])
            w.writerows(rows)
            return self._send(200, out.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8",
                              {"Content-Disposition": "attachment; filename=fightclub.csv"})
        self._send(404, {"error": "Finnes ikke"})

    def do_POST(self):
        if not self._auth():
            return
        try:
            if self.path == "/api/upload":
                return self._upload()
            if self.path == "/api/fights":
                return self._manual()
            if self.path == "/api/gm/connect":
                f = json.loads(self._body() or b"{}")
                gm.connect(f.get("curl") or "")
                with lock:
                    return self._send(200, {"ok": True, "state": stats()})
            if self.path == "/api/gm/sync":
                f = json.loads(self._body() or b"{}")
                gm.request_sync(full=bool(f.get("full")))
                with lock:
                    return self._send(200, {"ok": True, "state": stats()})
            if self.path == "/api/gm/antibot-solved":
                # Bare fra knappen i det røde feltet, etter at brukeren selv har løst antibot-sjekken i spillet
                f = json.loads(self._body() or b"{}")
                if f.get("confirm") != "løst":
                    raise ValueError("Bekreft at du har løst antibot-sjekken i spillet selv.")
                gm.resume_after_antibot()
                with lock:
                    return self._send(200, {"ok": True, "state": stats()})
            if self.path == "/api/gm/live":
                # Knappen «Start live»/«Stopp live» i toppstripen: bare spillets live-strøm, resten av appen går som før
                f = json.loads(self._body() or b"{}")
                if not isinstance(f.get("on"), bool):
                    raise ValueError("Mangler on: true/false.")
                gm.set_live(f["on"])
                with lock:
                    return self._send(200, {"ok": True, "state": stats()})
            self._send(404, {"error": "Finnes ikke"})
        except ValueError as e:
            self._send(400, {"error": str(e)})

    def do_DELETE(self):
        if not self._auth():
            return
        if self.path == "/api/gm":
            gm.disconnect()
            with lock:
                return self._send(200, {"ok": True, "state": stats()})
        m = re.fullmatch(r"/api/fights/(\d+)", self.path)
        if m:
            with lock:
                db.execute("DELETE FROM fights WHERE id=?", (int(m.group(1)),))
                db.commit()
                return self._send(200, {"ok": True, "state": stats()})
        m = re.fullmatch(r"/api/batch/([\w-]+)", self.path)
        if m:
            with lock:
                n = db.execute("DELETE FROM fights WHERE batch=?", (m.group(1),)).rowcount
                db.commit()
                return self._send(200, {"ok": True, "removed": n, "state": stats()})
        self._send(404, {"error": "Finnes ikke"})

    def _events(self):
        """Server-sent events: sier fra til nettleseren straks noe er endret."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        gm.watch(+1)
        print("live: nettleser koblet til", self.client_address[0], flush=True)
        try:
            v = gm.version
            self.wfile.write(b"retry: 3000\n\n")
            self.wfile.flush()
            while True:
                nv = gm.wait_change(v, 15)
                if nv != v:
                    v = nv
                    self.wfile.write(f"event: change\ndata: {v}\n\n".encode())
                else:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            gm.watch(-1)
            print("live: nettleser koblet fra", self.client_address[0], flush=True)

    def _upload(self):
        data = self._body()
        if not data:
            raise ValueError("Fikk ikke noe bilde.")
        with lock:
            names = known_names()
        # Spillernavnet (for å skille deg fra motstanderen): FC_PLAYER, ellers kontoen som er koblet til
        nick = os.environ.get("FC_PLAYER") or ((gm.status().get("fighter") or {}).get("nick") if gm else None)
        if nick:
            ocr.PLAYER = nick
        try:
            r = read_screenshot(data, names, now())
        except ocr.TesseractMissing:
            raise ValueError("Tesseract er ikke installert, så skjermbilder kan ikke leses. Live-henting fra spillet virker uten.")
        except Exception as e:  # ødelagt bilde o.l.
            raise ValueError(f"Klarte ikke å lese bildet ({e.__class__.__name__}).")
        batch = uuid.uuid4().hex[:12]
        out = {"kind": r["kind"], "batch": batch}
        with lock:
            if r["kind"] == "popup":
                f = r["fights"][0]
                if not r.get("complete"):
                    out.update(status="incomplete", parsed=f)
                else:
                    status, row = save_popup(f, batch)
                    out.update(status=status, fight=row)
            elif r["kind"] == "history":
                counts = {"added": 0, "updated": 0, "duplicate": 0}
                for f in r["fights"]:
                    counts[save_history_row(f, batch)] += 1
                out.update(status="history", **counts, read=len(r["fights"]))
            else:
                out.update(status="unknown")
            db.commit()
            out["state"] = stats()
        info = {k: out.get(k) for k in ("status", "added", "updated", "duplicate", "read") if out.get(k) is not None}
        if "fight" in out:
            info["fight"] = {k: out["fight"].get(k) for k in ("ts", "opponent", "result", "rating", "rating_after")}
        if out.get("status") in ("unknown", "incomplete"):
            os.makedirs(os.path.join(DATA_DIR, "uleste"), exist_ok=True)
            fn = os.path.join(DATA_DIR, "uleste", now().strftime("%Y%m%d-%H%M%S-") + batch + ".png")
            with open(fn, "wb") as fh:
                fh.write(data)
            info["lagret"] = fn
            info["tekst"] = (r.get("text") or "")[:300]
        print("opplasting:", json.dumps(info, ensure_ascii=False), flush=True)
        self._send(200, out)

    def _manual(self):
        try:
            f = json.loads(self._body() or b"{}")
        except json.JSONDecodeError:
            raise ValueError("Ugyldige data.")
        opp = (f.get("opponent") or "").strip()
        if not opp or f.get("result") not in ("Seier", "Tap"):
            raise ValueError("Motstander og resultat må fylles ut.")
        ts = (f.get("ts") or "").replace("T", " ")[:16] or now().strftime("%Y-%m-%d %H:%M")
        try:
            _ts(ts)
        except ValueError:
            raise ValueError("Ugyldig tidspunkt.")

        def num(k):
            v = str(f.get(k) or "").replace(" ", "").replace("+", "")
            return int(v) if re.fullmatch(r"-?\d+", v) else None
        rating = num("rating")
        if rating is not None and f["result"] == "Tap" and rating > 0:
            rating = -rating
        batch = uuid.uuid4().hex[:12]
        with lock:
            db.execute(
                "INSERT INTO fights(ts,opponent,result,method,rating,stake,role,rating_after,source,batch,created_at)"
                " VALUES(?,?,?,?,?,?,?,?, 'manual', ?, ?)",
                (ts, opp, f["result"], f.get("method") or None, rating, num("stake"),
                 f.get("role") or "Angrep", num("rating_after"), batch, now().isoformat()))
            db.commit()
            self._send(200, {"ok": True, "batch": batch, "state": stats()})


if __name__ == "__main__":
    setup()
    gm = GmSync(db, lock, TZ, now,
                interval_active=int(os.environ.get("GM_INTERVAL", "60")),
                interval_idle=int(os.environ.get("GM_INTERVAL_IDLE", "900")))
    gm.snapshot_dir = os.path.join(DATA_DIR, "sider")
    gm.start()
    host = os.environ.get("HOST", "0.0.0.0")
    print(f"Fight club kjører på http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{PORT}", flush=True)
    ThreadingHTTPServer((host, PORT), Handler).serve_forever()
