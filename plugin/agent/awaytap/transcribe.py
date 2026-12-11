"""Transcription vocale locale avec whisper.cpp.

L'audio ne quitte jamais la machine : on appelle le binaire `whisper-cli`
(Homebrew : `brew install whisper-cpp`) avec un modèle stocké dans
~/.awaytap/models/.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import wave
from pathlib import Path
from typing import Optional

from .registry import awaytap_home

MIN_DURATION_S = 0.5

# Modèles par ordre de préférence (qualité en français → vitesse).
MODEL_CANDIDATES = [
    "ggml-large-v3-turbo-q5_0.bin",
    "ggml-large-v3-turbo.bin",
    "ggml-small.bin",
    "ggml-base.bin",
]

# Pas de --prompt (vocabulaire soufflé) : mesuré, il contamine la sortie
# (« composant React » → « composant README ») ou est recraché tel quel.

# Fenêtre d'encodage : Whisper encode toujours 30 s (1500) par défaut. On la
# réduit à la durée réelle pour aller ~2x plus vite, mais jamais sous 512 :
# en dessous, Whisper boucle (même phrase répétée). Mesures dans le README.
AUDIO_CTX_MIN = 512
AUDIO_CTX_MAX = 1500

# Phrases que Whisper « invente » sur du silence ou du bruit (biais des sous-titres).
HALLUCINATIONS = [
    "sous-titres réalisés",
    "sous-titrage",
    "amara.org",
    "merci d'avoir regardé",
    "abonnez-vous",
    "thanks for watching",
    "thank you for watching",
    "please subscribe",
]
HALLUCINATION_EXACT = {"merci", "merci.", "merci !", "you", "you.", "thank you.", "...", "."}


class TranscribeError(Exception):
    pass


def find_whisper() -> str:
    for candidate in (os.environ.get("AWAYTAP_WHISPER_BIN"), shutil.which("whisper-cli"),
                      "/opt/homebrew/bin/whisper-cli", "/usr/local/bin/whisper-cli"):
        if candidate and os.path.exists(candidate):
            return candidate
    raise TranscribeError("whisper-cli not found. Install it: brew install whisper-cpp")


def find_model() -> str:
    override = os.environ.get("AWAYTAP_WHISPER_MODEL")
    if override:
        return override
    models = awaytap_home() / "models"
    for name in MODEL_CANDIDATES:
        if (models / name).exists():
            return str(models / name)
    raise TranscribeError(f"No Whisper model in {models}. Voice dictation is optional: see the README to set it up.")


def duration_s(wav_path: str) -> float:
    try:
        with wave.open(wav_path) as w:
            return w.getnframes() / float(w.getframerate() or 1)
    except (wave.Error, OSError, EOFError):
        return 0.0


def _collapse_repeats(text: str) -> str:
    """« A. A. A. B. » → « A. B. » : supprime les boucles de répétition de Whisper."""
    sentences = re.findall(r"[^.!?]+[.!?]*", text)
    out = []
    for s in sentences:
        s = s.strip()
        if s and (not out or s.lower() != out[-1].lower()):
            out.append(s)
    return " ".join(out)


# Paliers mesurés : certaines tailles intermédiaires (520–640) donnent du charabia
# avec whisper-server sur puce Apple ; 512 / 768 / 1024 / 1500 sont fiables.
AUDIO_CTX_STEPS = (512, 768, 1024, 1500)
CTX_PER_SECOND = 50  # 1500 positions = 30 s


def audio_ctx(duration: float) -> int:
    """Plus petit palier qui couvre la durée + 1 s de marge (sinon la fin serait coupée)."""
    needed = (duration + 1.0) * CTX_PER_SECOND
    return next((s for s in AUDIO_CTX_STEPS if s >= needed), AUDIO_CTX_MAX)


def clean(raw: str) -> str:
    """Nettoie la sortie de Whisper ; renvoie "" si rien d'utile n'a été dit."""
    text = " ".join(line.strip() for line in raw.splitlines() if line.strip())
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", text)  # [Musique], (rires), [BLANK_AUDIO]
    text = " ".join(text.split())
    text = _collapse_repeats(text)
    low = text.lower()
    if not re.search(r"\w", text):
        return ""
    if low in HALLUCINATION_EXACT or any(h in low for h in HALLUCINATIONS):
        return ""
    return text


SERVER_PORT = 47801


def server_url() -> str:
    return os.environ.get("AWAYTAP_WHISPER_URL", f"http://127.0.0.1:{SERVER_PORT}")


def server_argv(port: int = SERVER_PORT) -> list:
    """whisper-server gardé en mémoire (lancé par Awaytap.app) : ~0,8 s par prompt au lieu de 1,1–1,6 s,
    et plus de chargement à froid de ~14 s. Écoute uniquement sur 127.0.0.1."""
    return [find_whisper().replace("whisper-cli", "whisper-server"), "-m", find_model(),
            "--host", "127.0.0.1", "--port", str(port),
            "-l", os.environ.get("AWAYTAP_LANG", "auto"), "-mc", "0", "-nt"]


def _via_server(wav_path: str, lang: str, ctx: int) -> Optional[str]:
    """Transcrit via le serveur ; None s'il ne répond pas (on passe alors par whisper-cli)."""
    import urllib.error
    import urllib.request
    import uuid

    boundary = uuid.uuid4().hex
    fields = {"response_format": "json", "language": lang, "audio_ctx": str(ctx),
              "max_context": "0", "no_timestamps": "true"}
    body = b"".join(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        for k, v in fields.items())
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
             f"Content-Type: audio/wav\r\n\r\n").encode() + Path(wav_path).read_bytes()
    body += f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(server_url() + "/inference", data=body, method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return str(json.loads(r.read()).get("text", ""))
    except (urllib.error.URLError, OSError, ValueError):
        return None


def transcribe(wav_path: str, lang: Optional[str] = None) -> str:
    if not os.path.exists(wav_path):
        raise TranscribeError(f"Audio file not found: {wav_path}")
    duration = duration_s(wav_path)
    if duration < MIN_DURATION_S:
        return ""  # appui trop court : on ignore plutôt que de laisser Whisper inventer
    language = lang or os.environ.get("AWAYTAP_LANG", "auto")
    if os.environ.get("AWAYTAP_WHISPER_SERVER", "1") != "0":
        raw = _via_server(wav_path, language, audio_ctx(duration))
        if raw is not None:
            return clean(raw)
    cmd = [
        find_whisper(), "-m", find_model(), "-f", wav_path,
        "-l", lang or os.environ.get("AWAYTAP_LANG", "auto"),
        "-nt", "-np", "-mc", "0", "-ac", str(audio_ctx(duration)),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise TranscribeError(f"whisper-cli failed: {proc.stderr.strip()[-300:]}")
    return clean(proc.stdout)


def status() -> dict:
    """État de l'installation, pour `awaytap doctor`."""
    out = {}
    for key, fn in (("whisper", find_whisper), ("model", find_model)):
        try:
            out[key] = fn()
        except TranscribeError as e:
            out[key] = None
            out[key + "_error"] = str(e)
    return out


__all__ = ["transcribe", "clean", "status", "TranscribeError", "Path"]
