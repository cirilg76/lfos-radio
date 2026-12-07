#!/usr/bin/env python3
"""Petit serveur web pour réécouter les enregistrements de la fréquence LFOS.

Les fichiers sont produits par rtl_airband dans
  recordings/AAAA/MM/JJ/LFOS_AAAAMMJJ_HHMMSS.mp3

Deux modes :
  - visiteur (sans connexion) : direct + transmissions de la journée en cours ;
  - admin (mot de passe) : tout l'historique.
Mot de passe admin : `python3 server.py --passwd` pour le choisir. S'il n'existe pas
au démarrage, un mot de passe aléatoire est créé dans mot-de-passe-admin.txt.
"""
import getpass
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import sys
import subprocess
import threading
import time
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse
from urllib.request import urlopen

BASE = Path(__file__).resolve().parent
REC_DIR = Path(os.environ.get("LFOS_REC_DIR", BASE.parent / "recordings")).resolve()
PORT = int(os.environ.get("LFOS_WEB_PORT", "8080"))
CACHE_FILE = REC_DIR / ".durees.json"
NAME_RE = re.compile(r"_(\d{8})_(\d{6})\.mp3$")

_lock = threading.Lock()
_cache = {}

# ------------------------------------------------------------------ mode admin
AUTH_FILE = BASE.parent / "admin.json"          # hachage du mot de passe (non versionné)
SESS_FILE = BASE.parent / "sessions.json"       # sessions ouvertes (non versionné)
INIT_PW_FILE = BASE.parent / "mot-de-passe-admin.txt"
COOKIE = "lfos_admin"
SESSION_DAYS = 30
_sessions = {}                 # jeton -> expiration (epoch)
_fails = {}                    # ip -> [nombre d'échecs, début]
MAX_FAILS, BLOCK_S = 5, 600    # 5 essais ratés -> 10 min de blocage pour cette IP


def _hash(pw: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 200_000).hex()


def set_password(pw: str):
    salt = secrets.token_bytes(16)
    AUTH_FILE.write_text(json.dumps({"salt": salt.hex(), "hash": _hash(pw, salt)}))
    os.chmod(AUTH_FILE, 0o600)
    _sessions.clear()          # changer le mot de passe déconnecte tout le monde
    save_sessions()


def check_password(pw: str) -> bool:
    try:
        a = json.loads(AUTH_FILE.read_text())
        return hmac.compare_digest(_hash(pw, bytes.fromhex(a["salt"])), a["hash"])
    except Exception:
        return False


def ensure_password():
    if AUTH_FILE.exists():
        return
    pw = secrets.token_urlsafe(9)
    set_password(pw)
    INIT_PW_FILE.write_text(pw + "\n")
    os.chmod(INIT_PW_FILE, 0o600)
    print(f"mot de passe admin initial écrit dans {INIT_PW_FILE}", flush=True)


def load_sessions():
    global _sessions
    try:
        _sessions = {k: v for k, v in json.loads(SESS_FILE.read_text()).items() if v > time.time()}
    except Exception:
        _sessions = {}


def save_sessions():
    tmp = SESS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(_sessions))
    os.chmod(tmp, 0o600)
    tmp.replace(SESS_FILE)


def today_key() -> str:
    return datetime.now().strftime("%Y%m%d")


def load_cache():
    global _cache
    try:
        _cache = json.loads(CACHE_FILE.read_text())
    except Exception:
        _cache = {}


def save_cache():
    tmp = CACHE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(_cache))
    tmp.replace(CACHE_FILE)


def duration_of(path: Path) -> float:
    """Durée en secondes (ffprobe), mise en cache par chemin + taille."""
    st = path.stat()
    key = str(path.relative_to(REC_DIR))
    sig = f"{st.st_size}:{int(st.st_mtime)}"
    with _lock:
        hit = _cache.get(key)
        if hit and hit[0] == sig:
            return hit[1]
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=10).stdout.strip()
        dur = round(float(out), 1)
    except Exception:
        dur = 0.0
    with _lock:
        _cache[key] = [sig, dur]
    return dur


def transcript_of(path: Path):
    """Texte écrit par transcribe.py, ou None si pas encore transcrit."""
    try:
        return json.loads(path.with_suffix(".json").read_text()).get("text", "")
    except FileNotFoundError:
        return None
    except Exception:
        return ""


ICECAST = os.environ.get("LFOS_ICECAST", "http://127.0.0.1:8000")
STATS_FILE = Path(os.environ.get("LFOS_STATS", BASE.parent / "stats.txt"))
STAT_RE = re.compile(r"^(\w+)\{[^}]*\}\s+(\S+)$", re.M)
_status = {"t": 0, "data": None}


def service_state(name: str) -> str:
    try:
        return subprocess.run(["systemctl", "is-active", name], capture_output=True,
                              text=True, timeout=5).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def receiver_status():
    """État du récepteur, de la diffusion et de la transcription (mis en cache 3 s)."""
    now = time.time()
    if _status["data"] and now - _status["t"] < 3:
        return _status["data"]

    rx = {"service": service_state("lfos-airband"), "stats_age": None}
    try:
        st = STATS_FILE.stat()
        vals = {k: float(v) for k, v in STAT_RE.findall(STATS_FILE.read_text())}
        rx.update({
            "stats_age": round(now - st.st_mtime),
            "noise_dbfs": vals.get("channel_dbfs_noise_level"),
            "signal_dbfs": vals.get("channel_dbfs_signal_level"),
            "squelch_open": vals.get("channel_signal_level", 0) > vals.get("channel_squelch_level", 1e9),
            "openings": int(vals.get("channel_squelch_counter", 0)),
            "overflows": int(vals.get("buffer_overflow_count", 0)),
        })
    except Exception:
        pass

    stream = {"online": False, "listeners": 0}
    try:
        with urlopen(ICECAST + "/status-json.xsl", timeout=2) as r:
            src = json.load(r)["icestats"].get("source", [])
        for s in src if isinstance(src, list) else [src]:
            if s.get("listenurl", "").endswith("/lfos"):
                stream = {"online": True, "listeners": s.get("listeners", 0)}
    except Exception:
        pass

    last = None
    newest = max(REC_DIR.glob("*/*/*/*.mp3"), key=lambda p: p.name, default=None)
    if newest and (m := NAME_RE.search(newest.name)):
        d, t = m.groups()
        last = f"{d[:4]}-{d[4:6]}-{d[6:]}T{t[:2]}:{t[2:4]}:{t[4:]}"
    queue = sum(1 for f in REC_DIR.glob("*/*/*/*.mp3") if not f.with_suffix(".json").exists())

    data = {"receiver": rx, "stream": stream, "last_recording": last,
            "transcription": {"service": service_state("lfos-transcribe"), "queue": queue}}
    _status.update(t=now, data=data)
    return data


class LiveHub:
    """Une seule connexion à Icecast, ouverte en permanence et partagée par tous les auditeurs.

    Au branchement, Icecast envoie d'un coup sa réserve (« burst », ~64 Ko, soit
    près d'une minute d'audio à ce débit) : le navigateur la joue et reste ensuite
    une minute en retard. Ici on jette cette réserve, et chaque auditeur reçoit le
    flux en temps réel, en commençant par le dernier paquet reçu (≈ 1 s).
    """

    def __init__(self):
        self.subs, self.last, self.lock = set(), b"", threading.Lock()

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()

    def subscribe(self):
        q = queue.Queue(maxsize=64)
        with self.lock:
            if self.last:
                q.put(mp3_sync(self.last))
            self.subs.add(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            self.subs.discard(q)

    def broadcast(self, chunk):
        with self.lock:
            self.last = chunk
            for q in list(self.subs):
                try:
                    q.put_nowait(chunk)
                except queue.Full:          # auditeur trop lent : on le lâche
                    self.subs.discard(q)

    def run(self):
        while True:
            try:
                with urlopen(ICECAST + "/lfos", timeout=15) as up:
                    t0 = t_last = time.time()
                    got, live = 0, False
                    while True:
                        chunk = up.read1(16384)
                        if not chunk:
                            break
                        now = time.time()
                        # la réserve arrive d'un bloc ; le 1er paquet après une pause est du temps réel
                        if not live and ((got >= 8192 and now - t_last > 0.4) or now - t0 > 15):
                            live = True
                        got += len(chunk)
                        t_last = now
                        if live:
                            self.broadcast(chunk)
            except Exception:
                pass
            with self.lock:                     # coupure : prévenir les auditeurs, puis on se rebranche
                self.last = b""
                for q in list(self.subs):
                    try:
                        q.put_nowait(None)
                    except queue.Full:
                        pass
                self.subs.clear()
            time.sleep(3)


def mp3_sync(b: bytes) -> bytes:
    """Coupe le début du paquet jusqu'à un en-tête de trame MP3."""
    for i in range(len(b) - 1):
        if b[i] == 0xFF and (b[i + 1] & 0xE0) == 0xE0:
            return b[i:]
    return b""


LIVE = LiveHub()


def list_days(admin=True):
    days = {}
    for f in REC_DIR.glob("*/*/*/*.mp3"):
        m = NAME_RE.search(f.name)
        if m and (admin or m.group(1) == today_key()):
            d = m.group(1)
            days[d] = days.get(d, 0) + 1
    return [{"day": f"{d[:4]}-{d[4:6]}-{d[6:]}", "count": n}
            for d, n in sorted(days.items(), reverse=True)]


def list_day(day: str):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        return []
    y, m, d = day.split("-")
    folder = REC_DIR / y / m / d
    items = []
    for f in sorted(folder.glob("*.mp3")):
        mm = NAME_RE.search(f.name)
        if not mm:
            continue
        t = mm.group(2)
        items.append({
            "time": f"{t[:2]}:{t[2:4]}:{t[4:]}",
            "url": "/rec/" + str(f.relative_to(REC_DIR)),
            "duration": duration_of(f),
            "text": transcript_of(f),
        })
    with _lock:
        save_cache()
    return items


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(BASE / "static"), **kw)

    def log_message(self, *a):
        pass

    # ---------------------------------------------------------------- session
    def token(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                return v
        return ""

    def is_admin(self) -> bool:
        t = self.token()
        with _lock:
            return bool(t) and _sessions.get(t, 0) > time.time()

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 4096:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def send_json(self, data, code=200, cookie=None):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path = urlparse(self.path).path
        ip = self.client_address[0]
        if path == "/api/login":
            now = time.time()
            with _lock:
                n, t0 = _fails.get(ip, [0, now])
                if n >= MAX_FAILS and now - t0 < BLOCK_S:
                    return self.send_json({"error": f"Trop d'essais, réessaie dans {int((BLOCK_S - (now - t0)) / 60) + 1} min"}, 429)
            if not check_password(str(self.read_json().get("password", ""))):
                time.sleep(1)
                with _lock:
                    n, t0 = _fails.get(ip, [0, now])
                    _fails[ip] = [n + 1, t0] if now - t0 < BLOCK_S else [1, now]
                return self.send_json({"error": "Mot de passe incorrect"}, 403)
            tok = secrets.token_urlsafe(32)
            with _lock:
                _fails.pop(ip, None)
                _sessions[tok] = now + SESSION_DAYS * 86400
                save_sessions()
            return self.send_json({"admin": True}, cookie=f"{COOKIE}={tok}; Max-Age={SESSION_DAYS * 86400}; Path=/; HttpOnly; SameSite=Strict")
        if path == "/api/logout":
            with _lock:
                if _sessions.pop(self.token(), None):
                    save_sessions()
            return self.send_json({"admin": False}, cookie=f"{COOKIE}=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict")
        return self.send_error(404)

    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        admin = self.is_admin()
        if path == "/api/me":
            t = today_key()
            return self.send_json({"admin": admin, "today": f"{t[:4]}-{t[4:6]}-{t[6:]}"})
        if path == "/api/days":
            return self.send_json(list_days(admin))
        if path == "/api/status":
            return self.send_json(receiver_status())
        if path == "/live":
            return self.relay_live()
        if path.startswith("/api/day/"):
            day = path[len("/api/day/"):]
            if not admin and day.replace("-", "") != today_key():
                return self.send_json({"error": "admin"}, 403)
            return self.send_json(list_day(day))
        if path.startswith("/rec/"):
            target = (REC_DIR / path[len("/rec/"):]).resolve()
            if REC_DIR not in target.parents or target.suffix != ".mp3" or not target.is_file():
                return self.send_error(404)
            m = NAME_RE.search(target.name)
            if not admin and (not m or m.group(1) != today_key()):
                return self.send_error(403)
            return self.send_file(target)
        return super().do_GET()

    def relay_live(self):
        """Relaie le direct sur le port de la page (un seul port à ouvrir), sans retard."""
        q = LIVE.subscribe()
        try:
            first = q.get(timeout=12)
        except queue.Empty:
            LIVE.unsubscribe(q)
            return self.send_error(503, "Flux direct indisponible")
        if first is None:
            LIVE.unsubscribe(q)
            return self.send_error(503, "Flux direct indisponible")
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            chunk = first
            while chunk is not None:
                if chunk:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                chunk = q.get(timeout=30)
        except (queue.Empty, BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass  # l'auditeur a fermé la page, ou plus rien ne vient d'Icecast
        finally:
            LIVE.unsubscribe(q)

    def send_file(self, target: Path):
        size = target.stat().st_size
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng or "")
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            else:
                start = max(0, size - int(m.group(2)))
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        with open(target, "rb") as fh:
            fh.seek(start)
            self.wfile.write(fh.read(end - start + 1))


if __name__ == "__main__":
    if "--passwd" in sys.argv:
        pw = getpass.getpass("Nouveau mot de passe admin : ")
        if len(pw) < 6 or pw != getpass.getpass("Encore une fois : "):
            sys.exit("Mots de passe différents ou trop courts (6 caractères minimum).")
        set_password(pw)
        INIT_PW_FILE.unlink(missing_ok=True)
        sys.exit("Mot de passe admin changé. Redémarre la page : systemctl restart lfos-web")
    REC_DIR.mkdir(parents=True, exist_ok=True)
    load_cache()
    ensure_password()
    load_sessions()
    LIVE.start()
    print(f"{datetime.now():%F %T} LFOS web : http://0.0.0.0:{PORT}  (enregistrements : {REC_DIR})")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
