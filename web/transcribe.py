#!/usr/bin/env python3
"""Transcription automatique des enregistrements LFOS (Whisper, local, CPU).

Pour chaque recordings/.../LFOS_AAAAMMJJ_HHMMSS.mp3 sans transcription, écrit
à côté un fichier LFOS_AAAAMMJJ_HHMMSS.json : {"text": "...", "model": "..."}.
Les plus récents sont traités en premier, pour suivre le trafic en direct.

Notification téléphone (ntfy) : chaque transmission de plus de LFOS_NTFY_MIN_S
secondes (défaut 3) avec du texte reconnu envoie une alerte, au plus une toutes
les LFOS_NTFY_COOLDOWN secondes (défaut 1800 = 30 min). URL du sujet ntfy dans la variable
LFOS_NTFY_URL ou dans le fichier ntfy_url à la racine du dépôt (non versionné),
ex. https://ntfy.sh/mon-sujet. Sans URL, pas de notification.
Lien ouvert en touchant l'alerte : LFOS_WEB_URL ou fichier web_url (non versionné).
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from urllib.parse import urlsplit
from pathlib import Path

import numpy as np
from faster_whisper import WhisperModel

BASE = Path(__file__).resolve().parent
REC_DIR = Path(os.environ.get("LFOS_REC_DIR", BASE.parent / "recordings")).resolve()
MODEL = os.environ.get("LFOS_WHISPER_MODEL", "medium")
THREADS = int(os.environ.get("LFOS_WHISPER_THREADS", "3"))
PROMPT = "Saint-Valery Vittefleur."
NAME_RE = re.compile(r"^LFOS_\d{8}_\d{6}\.mp3$")
MIN_AGE = 5          # s : on attend que rtl_airband ait fini d'écrire le fichier
MIN_DURATION = 0.6   # s : en dessous, c'est un parasite, pas une phrase

NTFY_MIN_S = float(os.environ.get("LFOS_NTFY_MIN_S", "3"))
NTFY_COOLDOWN = float(os.environ.get("LFOS_NTFY_COOLDOWN", "1800"))
NTFY_MAX_AGE = 15 * 60   # s : pas d'alerte pour les vieux fichiers rattrapés après un redémarrage

# Phrases que Whisper « invente » sur du bruit ou du silence
HALLUCINATIONS = re.compile(
    r"sous-titr|amara\.org|merci d'avoir regard|abonnez-vous|radio-canada|"
    r"merci de votre attention|^\W*(merci|musique)\W*$", re.I)


def log(msg):
    print(f"{datetime.now():%F %T} {msg}", flush=True)


def load_audio(path: Path):
    raw = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path),
         "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
        capture_output=True, check=True, timeout=60).stdout
    return np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0


def clean(text: str) -> str:
    text = " ".join(text.split())
    if HALLUCINATIONS.search(text) or text.strip(" .") == PROMPT.strip(" ."):
        return ""
    return text


def pending():
    now = time.time()
    out = []
    for f in REC_DIR.glob("*/*/*/*.mp3"):
        if not NAME_RE.match(f.name) or f.with_suffix(".json").exists():
            continue
        try:
            if now - f.stat().st_mtime < MIN_AGE:
                continue
        except FileNotFoundError:
            continue
        out.append(f)
    return sorted(out, key=lambda p: p.name, reverse=True)


def write_result(mp3: Path, text: str):
    side = mp3.with_suffix(".json")
    tmp = side.with_suffix(".tmp")
    tmp.write_text(json.dumps({"text": text, "model": MODEL}, ensure_ascii=False))
    tmp.replace(side)


def ntfy_url():
    url = os.environ.get("LFOS_NTFY_URL", "")
    f = BASE.parent / "ntfy_url"
    if not url and f.exists():
        url = f.read_text().strip()
    return url


def web_url():
    f = BASE.parent / "web_url"
    return os.environ.get("LFOS_WEB_URL") or (f.read_text().strip() if f.exists() else "")


def notify(mp3: Path, duration: float, text: str):
    url = ntfy_url()
    if not url:
        return
    t = datetime.strptime(mp3.stem[5:], "%Y%m%d_%H%M%S")
    try:
        u = urlsplit(url)
        payload = {"topic": u.path.strip("/"), "title": f"📻 LFOS 119.510 — {t:%H:%M} ({duration:.0f} s)",
                   "message": text, "tags": ["radio", "airplane"]}
        if web_url():
            payload["click"] = web_url()
            payload["actions"] = [{"action": "view", "label": "Écouter", "url": web_url()}]
        req = urllib.request.Request(f"{u.scheme}://{u.netloc}", json.dumps(payload).encode(),
                                     {"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10).close()
        log(f"notification envoyée ({duration:.1f} s)")
    except Exception as e:
        log(f"ntfy : {e}")


def main():
    try:
        os.nice(10)  # laisse la priorité à la réception radio
    except OSError:
        pass
    log(f"chargement du modèle Whisper « {MODEL} »…")
    model = WhisperModel(MODEL, device="cpu", compute_type="int8", cpu_threads=THREADS)
    log(f"prêt — surveillance de {REC_DIR}" + (" — alertes ntfy actives" if ntfy_url() else ""))
    last_notif = 0.0
    while True:
        todo = pending()
        if not todo:
            time.sleep(10)
            continue
        mp3 = todo[0]
        t0 = time.time()
        duration = 0.0
        try:
            audio = load_audio(mp3)
            duration = len(audio) / 16000
            if len(audio) < MIN_DURATION * 16000:
                text = ""
            else:
                segs, _ = model.transcribe(
                    audio, language="fr", beam_size=5, vad_filter=True,
                    initial_prompt=PROMPT, condition_on_previous_text=False)
                text = clean(" ".join(s.text.strip() for s in segs))
        except Exception as e:  # fichier abîmé, etc. : on note et on passe
            log(f"erreur sur {mp3.name} : {e}")
            text = ""
        if mp3.exists():
            write_result(mp3, text)
        if (text and duration > NTFY_MIN_S and time.time() - last_notif >= NTFY_COOLDOWN
                and time.time() - mp3.stat().st_mtime < NTFY_MAX_AGE if mp3.exists() else False):
            last_notif = time.time()
            notify(mp3, duration, text)
        log(f"{mp3.name} ({time.time() - t0:.0f} s, reste {len(todo) - 1}) : {text or '—'}")


if __name__ == "__main__":
    sys.exit(main())
