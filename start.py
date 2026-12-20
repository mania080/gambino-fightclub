#!/usr/bin/env python3
"""Start Fight club på denne maskinen (Windows, macOS og Linux).

Første gang lages et eget Python-miljø i .venv og Pillow + tzdata installeres der.
Dataene lagres i mappen data/ ved siden av denne filen. Siden åpnes i nettleseren.

  python start.py            bare denne maskinen (http://localhost:8090)
  python start.py --lan      også andre på hjemmenettet
  python start.py --port 8091
  python start.py --no-browser
"""
import argparse
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import venv
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
VENV = os.path.join(HERE, ".venv")
REQ = os.path.join(HERE, "requirements.txt")
STAMP = os.path.join(VENV, ".installert")


def say(msg=""):
    print(msg, flush=True)


def venv_python():
    if os.name == "nt":
        return os.path.join(VENV, "Scripts", "python.exe")
    return os.path.join(VENV, "bin", "python")


def ensure_env():
    """Lag .venv og installer pakkene (bare når requirements.txt er endret)."""
    py = venv_python()
    if not os.path.exists(py):
        say("Lager eget Python-miljø (første gang) …")
        try:
            venv.create(VENV, with_pip=True)
        except Exception as e:
            say(f"Klarte ikke å lage Python-miljøet: {e}")
            say("Python-installasjonen mangler modulen venv. Installer Python på nytt fra https://www.python.org/downloads/")
            say("eller følg instruksjonene for ditt system der, og kjør på nytt.")
            sys.exit(1)
    req = open(REQ, encoding="utf-8").read()
    if not os.path.exists(STAMP) or open(STAMP, encoding="utf-8").read() != req:
        say("Installerer pakker (Pillow, tzdata) …")
        r = subprocess.run([py, "-m", "pip", "install", "--disable-pip-version-check", "-q", "-r", REQ])
        if r.returncode != 0:
            say("Installasjonen feilet. Sjekk internettforbindelsen og prøv igjen.")
            sys.exit(1)
        open(STAMP, "w", encoding="utf-8").write(req)
    return py


def find_tesseract():
    if os.environ.get("TESSERACT") and os.path.exists(os.environ["TESSERACT"]):
        return os.environ["TESSERACT"]
    found = shutil.which("tesseract")
    if found:
        return found
    for c in (r"C:\Program Files\Tesseract-OCR\tesseract.exe", r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
              os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"),
              "/opt/homebrew/bin/tesseract", "/usr/local/bin/tesseract"):
        if os.path.exists(c):
            return c
    return None


def tesseract_hint():
    return "se https://tesseract-ocr.github.io/tessdoc/Installation.html"


def port_free(port, host):
    with socket.socket() as s:
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def already_running(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=2) as r:
            return r.status in (200, 401)
    except urllib.error.HTTPError as e:
        return e.code == 401
    except Exception:
        return False


def lan_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.0.1", 9))  # sender ingenting, finner bare riktig nettverkskort
            return s.getsockname()[0]
    except OSError:
        return None


def main():
    ap = argparse.ArgumentParser(description="Start Fight club")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8090")))
    ap.add_argument("--lan", action="store_true", help="la andre på hjemmenettet åpne siden")
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()

    if sys.version_info < (3, 9):
        say("Fight club trenger Python 3.9 eller nyere. Siste versjon: https://www.python.org/downloads/")
        sys.exit(1)

    url = f"http://localhost:{a.port}"
    if already_running(a.port):
        say(f"Fight club kjører allerede: {url}")
        if not a.no_browser:
            webbrowser.open(url)
        return
    host = "0.0.0.0" if a.lan else "127.0.0.1"
    if not port_free(a.port, host):
        say(f"Port {a.port} er i bruk av et annet program. Prøv:  python start.py --port {a.port + 1}")
        sys.exit(1)

    py = ensure_env()
    env = dict(os.environ)
    env.update(DATA_DIR=env.get("DATA_DIR", os.path.join(HERE, "data")), PORT=str(a.port), HOST=host,
               PYTHONUNBUFFERED="1", PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    tess = find_tesseract()
    if tess:
        env["TESSERACT"] = tess

    say("")
    say("  Fight club")
    say(f"  Åpne:   {url}")
    if a.lan:
        ip = lan_ip()
        say(f"  Hjemmenettet: http://{ip or '<maskinens-ip>'}:{a.port}")
    say(f"  Data:   {env['DATA_DIR']}")
    say("  Stopp:  lukk dette vinduet eller trykk Ctrl+C")
    say("")

    proc = subprocess.Popen([py, os.path.join(HERE, "app", "server.py")], env=env, cwd=os.path.join(HERE, "app"))

    def open_when_ready():
        for _ in range(60):
            if proc.poll() is not None:
                return
            if already_running(a.port):
                webbrowser.open(url)
                return
            time.sleep(0.5)
    if not a.no_browser:
        threading.Thread(target=open_when_ready, daemon=True).start()
    try:
        sys.exit(proc.wait())
    except KeyboardInterrupt:
        say("\nStopper …")
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    main()
