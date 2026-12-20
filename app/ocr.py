"""Leser Fight club-skjermbilder (resultat-popup og Historikk-tabell) med Tesseract."""
import difflib
import io
import os
import re
import subprocess
import tempfile
from datetime import datetime, timedelta

from PIL import Image, ImageChops, ImageOps

PLAYER = os.environ.get("FC_PLAYER", "")   # settes til kontoen som er koblet til (server.py)
METHODS = {"KO": "KO", "PA POENG": "Poeng", "SUBMISSION": "Submission"}


# ---------- bildebehandling ----------

def _load(data: bytes) -> Image.Image:
    im = Image.open(io.BytesIO(data))
    im.load()
    if im.width > 2600:  # store skjermbilder skaleres ned før vi dobler
        im = im.resize((2600, int(im.height * 2600 / im.width)), Image.LANCZOS)
    return im.convert("RGB")


def _prep_max(im: Image.Image) -> Image.Image:
    """Lyseste fargekanal -> farget tekst (grønn/rød/blå) blir like tydelig som hvit."""
    r, g, b = im.split()
    m = ImageChops.lighter(ImageChops.lighter(r, g), b)
    m = m.resize((m.width * 2, m.height * 2), Image.LANCZOS)
    return ImageOps.autocontrast(ImageOps.invert(m))


def _prep_threshold(im: Image.Image, t: int = 150) -> Image.Image:
    """Bare lys tekst blir igjen -> popupen skiller seg ut fra den mørklagte bakgrunnen."""
    g = im.convert("L")
    g = g.resize((g.width * 2, g.height * 2), Image.LANCZOS)
    return g.point(lambda v: 0 if v > t else 255)


class TesseractMissing(RuntimeError):
    pass


def _tesseract_cmd() -> str:
    """TESSERACT (full sti), ellers PATH, ellers vanlige installasjonssteder på Windows/macOS."""
    import shutil
    env = os.environ.get("TESSERACT")
    if env and os.path.exists(env):
        return env
    found = shutil.which("tesseract")
    if found:
        return found
    for c in (r"C:\Program Files\Tesseract-OCR\tesseract.exe", r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
              os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"),
              "/opt/homebrew/bin/tesseract", "/usr/local/bin/tesseract"):
        if os.path.exists(c):
            return c
    raise TesseractMissing()


def _tesseract(im: Image.Image) -> str:
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        im.save(f, "PNG")
        path = f.name
    try:
        out = subprocess.run(
            [_tesseract_cmd(), path, "-", "--psm", "6", "-l", "eng"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        return out.stdout
    finally:
        os.unlink(path)


# ---------- navn ----------

def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def match_name(raw: str, known: list[str]) -> str | None:
    """Finn kjent motstander i en tekstbit (tåler manglende mellomrom og små OCR-feil)."""
    raw_n = _norm(raw)
    if not raw_n:
        return None
    best, score = None, 0.0
    for k in known:
        kn = _norm(k)
        if kn and kn in raw_n:
            s = 1.0 + len(kn) / 100  # lengste eksakte treff vinner
        else:
            s = difflib.SequenceMatcher(None, raw_n, kn).ratio()
        if s > score:
            best, score = k, s
    return best if score >= 0.8 else None


def _clean_new_name(raw: str) -> str | None:
    words = [w for w in re.split(r"\s+", raw.strip()) if re.fullmatch(r"[A-Za-zÆØÅæøå][A-Za-zÆØÅæøå.'-]*", w)]
    if not words:
        return None
    name = " ".join(words[:3])
    return name.title() if name.isupper() else name


# ---------- popup ----------

def _num(s: str) -> int:
    return int(re.sub(r"\D", "", s))


def parse_popup(text: str, known: list[str]) -> dict | None:
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    res_i, result = None, None
    for i, l in enumerate(lines):
        u = l.upper().replace(" ", "")
        if re.search(r"DUVAN[TI]", u):
            res_i, result = i, "Seier"
            break
        if re.search(r"DUTAP[TI]", u):
            res_i, result = i, "Tap"
            break
    if result is None:
        return None

    out = {"result": result, "opponent": None, "method": None, "rating": None,
           "rating_before": None, "rating_after": None, "amount": None, "stake": None}

    # motstander: overskriften "SPILLER MOT NAVN" eller linja "Spiller deg Navn" (SPILLER = deg selv)
    head = lines[:res_i]
    pl = PLAYER.upper()
    candidates = []
    for l in head:
        if pl and pl in l.upper().replace(" ", ""):
            after = re.split(re.escape(PLAYER), l, flags=re.I)[-1]
            after = re.sub(r"^\W*(mot|mor|m0t|deg)\b", "", after.strip(), flags=re.I)
            after = re.sub(r"^\W*(deg)\b", "", after.strip(), flags=re.I)
            candidates.append(after)
    others = [k for k in known if _norm(k) != _norm(PLAYER)]
    for c in candidates:
        m = match_name(c, others)
        if m:
            out["opponent"] = m
            break
    if not out["opponent"] and candidates:
        out["opponent"] = _clean_new_name(candidates[0])

    # metode: linja rett under DU VANT/TAPTE
    for l in lines[res_i + 1:res_i + 3]:
        u = re.sub(r"[^A-Z ]", "", l.upper().replace("Å", "A")).strip()
        if not u or u.startswith("DU HADDE") or u.startswith("RATING"):
            continue
        scores = {v: difflib.SequenceMatcher(None, u, k).ratio() for k, v in METHODS.items()}
        best = max(scores, key=scores.get)
        if scores[best] >= 0.6:
            out["method"] = best
            break

    tail = "\n".join(lines[res_i:])
    m = re.search(r"([+\-–−~])\s?(\d{1,3}(?:[ .,]\d{3})+|\d{3,})\s*€", tail)
    if m:
        out["amount"] = _num(m.group(2))
        out["stake"] = out["amount"] // 2 if result == "Seier" else out["amount"]
    m = re.search(r"Rat\w*\s+(\d{3,4})\D{1,6}?(\d{3,4})", tail)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        if abs(b - a) <= 60:
            out["rating_before"], out["rating_after"], out["rating"] = a, b, b - a
    return out


# ---------- historikk ----------

ROW = re.compile(
    r"^(?P<name>.+?)\s+\W*\s*(?P<role>Angrep|Forsvar)\s+(?P<res>Seier|Tap\w*|Ta\w)\s+"
    r"(?P<method>KO|p\w\s*po\w+|su\w*ission|sub\w*)\s+(?P<amt>\d[\d\s.,/]*)\s*€?\s*"
    r"(?P<rating>[+\-–−]?\s?\d{1,2})?\s*(?P<day>I\s?dag|Ig\w+|\d{2}\.\d{2}\.\d{4})?\s*(?P<time>\d{1,2}:\d{2})",
    re.I,
)


def parse_history(text: str, known: list[str], now: datetime) -> list[dict]:
    rows = []
    for l in text.splitlines():
        m = ROW.search(l.strip())
        if not m:
            continue
        name = match_name(m.group("name"), known) or _clean_new_name(re.sub(r"[^\w\s]", " ", m.group("name")))
        if not name:
            continue
        meth = m.group("method").lower()
        method = "KO" if meth.startswith("ko") else ("Poeng" if "po" in meth else "Submission")
        day = (m.group("day") or "").lower().replace(" ", "")
        if day.startswith("idag"):
            d = now.date()
        elif day.startswith("ig"):
            d = (now - timedelta(days=1)).date()
        elif day:
            d = datetime.strptime(day, "%d.%m.%Y").date()
        else:
            d = None  # fylles inn fra naboradene under
        rt = m.group("rating")
        rating = None
        if rt:
            rt = rt.replace(" ", "").replace("–", "-").replace("−", "-")
            if rt[0] in "+-":
                rating = int(rt)
        res = "Seier" if m.group("res").lower().startswith("s") else "Tap"
        if rating is not None and ((res == "Seier") != (rating >= 0)):
            rating = None  # fortegn stemmer ikke med resultatet -> OCR-feil
        rows.append({
            "opponent": name, "role": m.group("role").capitalize(), "result": res,
            "method": method, "stake": _num(m.group("amt")), "rating": rating,
            "date": d, "time": m.group("time"),
        })
    # rader uten lesbar dato: arv fra raden under (lista er sortert nyest først)
    for i in range(len(rows) - 1, -1, -1):
        if rows[i]["date"] is None:
            later = next((r["date"] for r in rows[i + 1:] if r["date"]), None)
            earlier = next((r["date"] for r in reversed(rows[:i]) if r["date"]), None)
            rows[i]["date"] = earlier if earlier and (not later or earlier == later) else (later or now.date())
    for r in rows:
        h, mi = r.pop("time").split(":")
        r["ts"] = f"{r.pop('date').isoformat()} {int(h):02d}:{mi}"
    return rows


# ---------- hovedinngang ----------

def read_screenshot(data: bytes, known: list[str], now: datetime) -> dict:
    im = _load(data)
    text_a = _tesseract(_prep_max(im))
    hist = parse_history(text_a, known, now)
    pop_a = parse_popup(text_a, known)
    if len(hist) >= 2 or (hist and not pop_a):
        return {"kind": "history", "fights": hist, "text": text_a}

    best = pop_a
    if not _complete(best):
        text_b = _tesseract(_prep_threshold(im, 150))
        pop_b = parse_popup(text_b, known)
        best = _merge(best, pop_b)
        if not _complete(best):
            best = _merge(best, parse_popup(_tesseract(_prep_threshold(im, 115)), known))
    if best:
        return {"kind": "popup", "fights": [best], "text": text_a, "complete": _complete(best)}
    return {"kind": "unknown", "fights": [], "text": text_a}


def _complete(p: dict | None) -> bool:
    return bool(p and p["opponent"] and p["method"] and p["rating"] is not None and p["amount"])


def _merge(a: dict | None, b: dict | None) -> dict | None:
    if not a:
        return b
    if not b or b["result"] != a["result"]:
        return a
    return {k: (a[k] if a[k] is not None else b[k]) for k in a}
