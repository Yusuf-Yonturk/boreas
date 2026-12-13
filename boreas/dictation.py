"""Dictation: speech to text with whisper.cpp, entirely on this computer. Stdlib only and without Qt so it
can be tested; the GUI (boreas/gui/dictation.py) records, calls these and types the text.
The audio is kept in memory, written to a private temporary WAV only while whisper-cli reads it and then
deleted. Neither the audio nor the text is logged. The network is used only to download a model, and only
when the user presses Download."""

from __future__ import annotations

import array
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import wave

from . import __version__

RATE = 16000
BASE_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/"
# name --> (file, sha256, size in bytes), from the Git LFS pointers of ggerganov/whisper.cpp
MODELS = {
    "base": ("ggml-base.bin", "60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe", 147951465),
    "small": ("ggml-small.bin", "1be3a9b2063867b937e64e2ec7483364a79917e157fa98c5d94b5c1fffea987b", 487601967),
}
# whisper.cpp's command line program; older builds called it main or whisper-cpp
BINARIES = ("whisper-cli", "whisper-cpp")
WHISPER_TIMEOUT = 120
SILENCE_DBFS = -45.0
SILENCE_SECONDS = 1.5
_LANG = re.compile(r"^[a-z]{2}$")
# Boreas interface codes that whisper names differently (it has one Chinese, Norwegian as no, Tagalog as tl)
WHISPER_CODES = {"zh_TW": "zh", "nb": "no", "fil": "tl"}
_SOURCE = re.compile(r"^[A-Za-z0-9_.:@-]{1,200}$")
_TAGS = re.compile(r"\[[^\]]*\]|\([^)]*\)|\*[^*]*\*")


def default_threads() -> int:
    return max(1, min(8, os.cpu_count() or 1))


DEFAULTS = {
    "dictation_enabled": False,
    "dictation_mode": "hold",
    "dictation_model": "base",
    "dictation_language": "ui",
    "dictation_source": "default",
    "dictation_max_seconds": 30,
    "dictation_threads": None,   # filled by sanitize: default_threads()
}


def _bool(v, default: bool) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.lower() in ("true", "1", "false", "0"):
        return v.lower() in ("true", "1")
    if isinstance(v, int):
        return v != 0
    return default


def _int(v, lo: int, hi: int, default: int) -> int:
    try:
        n = int(str(v).strip()) if not isinstance(v, bool) else default
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def sanitize(raw: dict) -> dict:
    """The dictation settings, each checked; a wrong value falls back to its default, numbers are clamped."""
    raw = raw or {}
    mode = raw.get("dictation_mode")
    model = raw.get("dictation_model")
    lang = str(raw.get("dictation_language") or "ui")
    source = str(raw.get("dictation_source") or "default")
    return {
        "dictation_enabled": _bool(raw.get("dictation_enabled"), False),
        "dictation_mode": mode if mode in ("hold", "toggle") else "hold",
        "dictation_model": model if model in MODELS else "base",
        "dictation_language": lang if lang in ("ui", "auto") or _LANG.match(lang) else "ui",
        "dictation_source": source if source == "default" or (_SOURCE.match(source) and ".." not in source)
        else "default",
        "dictation_max_seconds": _int(raw.get("dictation_max_seconds"), 5, 120, 30),
        "dictation_threads": _int(raw.get("dictation_threads"), 1, 16, default_threads()),
    }


def language(setting: str, ui: str) -> str:
    """The whisper language code: the interface language for 'ui', otherwise the setting."""
    code = ui if setting == "ui" else setting
    code = WHISPER_CODES.get(code, code)
    return code if code == "auto" or _LANG.match(code or "") else "auto"


def model_dir() -> str:
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, "boreas", "asr")


def model_path(name: str) -> str:
    return os.path.join(model_dir(), MODELS[name][0])


def installed(name: str) -> bool:
    try:
        return os.path.getsize(model_path(name)) == MODELS[name][2]
    except OSError:
        return False


def find_binary() -> str | None:
    for name in BINARIES:
        found = shutil.which(name)
        if found:
            return found
    return None


def record_command(source: str, program: str = "pw-record") -> list:
    """pw-record writing raw 16 kHz mono s16 to stdout. The default source is used when no target is given."""
    argv = [program, "--rate", str(RATE), "--channels", "1", "--format", "s16", "--raw"]
    if source != "default" and _SOURCE.match(source):
        argv += ["--target", source]
    return argv + ["-"]


def build_command(binary: str, model: str, wav: str, lang: str, threads: int) -> list:
    """The whisper-cli argument list. Never run through a shell."""
    lang = lang if lang == "auto" or _LANG.match(lang or "") else "auto"
    threads = max(1, min(16, int(threads)))
    return [binary, "-m", model, "-f", wav, "-l", lang, "-nt", "-np", "-t", str(threads)]


def parse_output(stdout: str) -> str:
    """The recognised text: whisper's tags like [BLANK_AUDIO] or (music) removed, spaces tidied."""
    lines = []
    for line in (stdout or "").splitlines():
        line = _TAGS.sub("", line).strip()
        if line:
            lines.append(line)
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


def rms_dbfs(pcm: bytes) -> float:
    """The loudness of 16 bit samples in dBFS; silence is -inf (returned as -120)."""
    samples = array.array("h")
    samples.frombytes(pcm[:len(pcm) - len(pcm) % 2])
    if sys.byteorder != "little":
        samples.byteswap()
    if not samples:
        return -120.0
    power = sum(s * s for s in samples) / len(samples)
    if power <= 0:
        return -120.0
    return max(-120.0, 10 * math.log10(power / (32768.0 ** 2)))


def runtime_dir() -> str:
    path = os.environ.get("XDG_RUNTIME_DIR")
    return path if path and os.path.isdir(path) else tempfile.gettempdir()


def write_wav(pcm: bytes, path: str | None = None) -> str:
    """Writes 16 kHz mono s16 audio to a new file only the user can read; returns its path."""
    if path is None:
        fd, path = tempfile.mkstemp(prefix="boreas-dictation-", suffix=".wav", dir=runtime_dir())
    else:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "wb") as f, wave.open(f, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm[:len(pcm) - len(pcm) % 2])
    return path


def transcribe(pcm: bytes, binary: str, model: str, lang: str, threads: int, run=subprocess.run,
               timeout: float = WHISPER_TIMEOUT) -> str:
    """Speech in pcm --> text. The temporary WAV is always deleted."""
    wav = write_wav(pcm)
    try:
        res = run(build_command(binary, model, wav, lang, threads), capture_output=True, text=True,
                  timeout=timeout, shell=False)
        if res.returncode != 0:
            detail = (res.stderr or "").strip().splitlines()
            raise RuntimeError(detail[-1] if detail else f"whisper-cli exited with {res.returncode}")
        return parse_output(res.stdout)
    finally:
        try:
            os.unlink(wav)
        except OSError:
            pass


def parse_sources(dump: str) -> list:
    """[(node.name, description)] of the microphones in pw-dump's JSON; monitors and Boreas's own are left out."""
    try:
        objects = json.loads(dump)
    except ValueError:
        return []
    out = []
    for obj in objects if isinstance(objects, list) else []:
        props = ((obj or {}).get("info") or {}).get("props") or {}
        name = props.get("node.name")
        if props.get("media.class") != "Audio/Source" or not isinstance(name, str):
            continue
        if not _SOURCE.match(name) or name.startswith("boreas_") or name.endswith(".monitor"):
            continue
        out.append((name, str(props.get("node.description") or props.get("node.nick") or name)))
    return out


def list_sources(run=subprocess.run) -> list:
    try:
        res = run(["pw-dump"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_sources(res.stdout) if res.returncode == 0 else []


# ---- model download ----

class ChecksumError(Exception):
    pass


def allowed_url(url: str) -> bool:
    """Only HTTPS to Hugging Face and its download hosts (huggingface.co and hf.co with subdomains)."""
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and any(host == d or host.endswith("." + d)
                                           for d in ("huggingface.co", "hf.co"))


class _Redirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, check):
        super().__init__()
        self.check = check

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.check(newurl):
            raise urllib.error.URLError("redirect to an unexpected host")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url: str, dest: str, sha256: str, progress=None, check=allowed_url, timeout: float = 60.0,
             cancelled=None) -> str:
    """Downloads url to dest through dest.part; the file only appears when its SHA-256 matches."""
    if not check(url):
        raise ValueError("unexpected download address")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    part = dest + ".part"
    opener = urllib.request.build_opener(_Redirects(check))
    req = urllib.request.Request(url, headers={"User-Agent": f"boreas/{__version__}"})
    digest = hashlib.sha256()
    try:
        with opener.open(req, timeout=timeout) as r, open(part, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            while True:
                if cancelled and cancelled():
                    raise InterruptedError("cancelled")
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        if digest.hexdigest() != sha256.lower():
            raise ChecksumError("Download failed: the file did not match its checksum")
        os.replace(part, dest)
    finally:
        if os.path.exists(part):
            os.unlink(part)
    return dest


def download_model(name: str, progress=None, cancelled=None) -> str:
    file, sha, _size = MODELS[name]
    return download(BASE_URL + file, model_path(name), sha, progress, cancelled=cancelled)
