"""BIOS list from ASUS: which BIOS builds ASUS offers for this model, compared with the installed one.

Runs in the window and boreasctl as the user, only when the user opens or refreshes the list. The request
carries the model code (G713PV) and nothing else. Boreas never downloads or flashes a BIOS: a download
link opens in the browser, and only https links to asus.com are offered.

The endpoint is ASUS's unofficial support web API: it can change without notice, so every answer
that does not look as expected becomes "cannot check" or an error, never a guess.
"""

from __future__ import annotations

import html
import json
import random
import re
import urllib.parse
import urllib.request

from . import __version__, hw

BIOS_URL = "https://rog.asus.com/support/webapi/product/GetPDBIOS?website=global&model={m}&cpu={m}{rog}"
ROG_SUPPORT = "https://rog.asus.com/support/"
ASUS_SUPPORT = "https://www.asus.com/support/"
MAX_ANSWER = 2 * 1024 * 1024
MODEL_RX = re.compile(r"[A-Za-z0-9_-]{3,16}", re.ASCII)
BIOS_RX = re.compile(r"([A-Z0-9]{3,12})\.(\d{1,5})", re.ASCII)
SHA_RX = re.compile(r"[0-9a-f]{64}", re.ASCII)

UP_TO_DATE, UPDATE, OLDER, UNKNOWN = "ok", "update", "older", "unknown"


def identity() -> tuple[str | None, int | None]:
    """(model code, installed build) from the BIOS version: 'G713PV.336' --> ('G713PV', 336).
    Another form: the board name and no build; a name that is not a plain code: (None, None)."""
    bios = (hw.read("/sys/class/dmi/id/bios_version") or "").strip()
    m = BIOS_RX.fullmatch(bios)
    if m:
        model, build = m.group(1), int(m.group(2))
    else:
        model, build = (hw.read("/sys/class/dmi/id/board_name") or "").strip(), None
    return (model, build) if MODEL_RX.fullmatch(model or "") else (None, None)


def is_rog(product: str | None = None) -> bool:
    product = hw.model() if product is None else product
    return "ROG" in product or "Strix" in product


def support_page(rog: bool) -> str:
    return ROG_SUPPORT if rog else ASUS_SUPPORT


def bios_url(model: str, rog: bool, tag: int | None = None) -> str:
    if not MODEL_RX.fullmatch(model or ""):
        raise ValueError(f"Not a model code: {model!r}")
    url = BIOS_URL.format(m=urllib.parse.quote(model), rog="&systemCode=rog" if rog else "")
    return url + (f"&tag={tag}" if tag is not None else "")


def safe_url(url) -> str | None:
    """Only https links to asus.com (or a host under it)."""
    if not isinstance(url, str):
        return None
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not (host == "asus.com" or host.endswith(".asus.com")):
        return None
    return url.strip()


def plain(text, limit: int = 600) -> str:
    """Remote HTML as plain text: tags out, entities decoded, spaces folded."""
    text = re.sub(r"(?i)<br\s*/?>|</p>|</li>", "\n", str(text or ""))
    text = html.unescape(re.sub(r"<[^>]*>", "", text))
    lines = [" ".join(line.split()) for line in text.splitlines()]
    text = "\n".join(line for line in lines if line)
    return text[:limit].rstrip() + ("…" if len(text) > limit else "")


def _build(version) -> int | None:
    v = str(version or "").strip()
    return int(v) if re.fullmatch(r"\d{1,5}", v) else None


def parse(data) -> list[dict]:
    """Entries of the BIOS and Firmware groups, newest first, the newest of each group marked."""
    try:
        groups = data["Result"]["Obj"]
    except (KeyError, TypeError):
        return []
    if not isinstance(groups, list):
        return []
    out = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        name = str(group.get("Name") or "")
        if "BIOS" not in name and name != "Firmware":
            continue
        for f in group.get("Files") or []:
            if not isinstance(f, dict):
                continue
            url = safe_url((f.get("DownloadUrl") or {}).get("Global") if isinstance(f.get("DownloadUrl"), dict)
                           else None)
            if url is None:
                continue
            version = str(f.get("Version") or "").strip()
            sha = str(f.get("sha256") or f.get("SHA256") or "").strip().lower()
            out.append({
                "group": name,
                "firmware": name == "Firmware",          # keyboard tools and the like: never compared
                # a program for Windows (firmware tools are .exe too): not for this system
                "windows": "Windows" in name or urllib.parse.urlsplit(url).path.lower().endswith(".exe"),
                "title": plain(f.get("Title"), 120),
                "version": version,
                "build": None if name == "Firmware" else _build(version),
                "date": str(f.get("ReleaseDate") or "").strip(),
                "size": str(f.get("FileSize") or "").strip(),
                "url": url,
                "sha256": sha if SHA_RX.fullmatch(sha) else "",
                "notes": plain(f.get("Description")),
            })
    # EZ Flash BIOS first, then the Windows installer, then firmware tools; newest first in each
    out.sort(key=lambda e: e["date"], reverse=True)
    out.sort(key=lambda e: (e["firmware"], e["windows"], -(e["build"] if e["build"] is not None else -1)))
    seen = set()
    for e in out:
        e["latest"] = e["group"] not in seen
        seen.add(e["group"])
    return out


def state(entry: dict, installed: int | None) -> str:
    if entry.get("firmware") or entry.get("build") is None or installed is None:
        return UNKNOWN
    if entry["build"] > installed:
        return UPDATE
    return UP_TO_DATE if entry["build"] == installed else OLDER


def _get(url: str, timeout: float):
    req = urllib.request.Request(url, headers={"User-Agent": f"boreas/{__version__}",
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(MAX_ANSWER + 1)
    if len(raw) > MAX_ANSWER:
        raise ValueError("The answer from ASUS is too large")
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        raise ValueError("The answer from ASUS is not JSON") from None


def _has_groups(data) -> bool:
    try:
        return isinstance(data["Result"]["Obj"], list) and bool(data["Result"]["Obj"])
    except (KeyError, TypeError):
        return False


def fetch_bios(model: str, rog: bool | None = None, timeout: float = 10.0) -> list[dict]:
    """The BIOS list of a model. OSError when ASUS cannot be reached, ValueError for an odd answer.
    The API sometimes answers an empty list: one retry with a tag, never a loop."""
    rog = is_rog() if rog is None else rog
    data = _get(bios_url(model, rog), timeout)
    if not _has_groups(data):
        data = _get(bios_url(model, rog, tag=random.randint(10, 99)), timeout)
    return parse(data)
