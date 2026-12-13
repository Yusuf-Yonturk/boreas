"""Updates: checks the latest release on GitHub and, on request, downloads and installs it.

The check only asks GitHub for the latest published release; nothing about the system is sent.
A version is offered once its release is published. Installing happens only when the user presses
"Update": pkexec asks for the administrator password and starts data/boreas-update, which downloads
the source archive of that release's tag into a folder only root can reach and runs its install.sh.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.parse
import urllib.request

from . import __version__

REPO = "Yusuf-Yonturk/boreas"
RELEASE_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
# the beta channel: the last releases, prereleases included
RELEASES_URL = f"https://api.github.com/repos/{REPO}/releases?per_page=10"
CHANGELOG_URL = f"https://github.com/{REPO}/blob/main/CHANGELOG.md"
# Written by a distribution package (install.sh, BOREAS_PACKAGED): the package manager updates
# that copy, and installing over it from here would overwrite files the package owns.
PACKAGED_MARK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "packaged")
PKEXEC_CANCEL = 126  # the user closed the password dialog
PKEXEC_DENIED = 127  # not authorized: no password dialog (polkit agent) or permission denied


class UpdateCancelled(Exception):
    pass


class NoAuthorization(Exception):
    pass


_RX = re.compile(r"""^__version__\s*=\s*["']([^"']+)["']""", re.M)


def packaged() -> str | None:
    """The name of the package this copy belongs to; None for a copy installed by install.sh."""
    try:
        with open(PACKAGED_MARK) as f:
            return f.read().strip() or "package"
    except OSError:
        return None


def parse_version(text: str) -> str | None:
    m = _RX.search(text or "")
    return m.group(1).strip() if m else None


BETA_RX = re.compile(r"(\d+(?:\.\d+)*)-beta\.(\d+)", re.ASCII)


def version_key(v: str) -> tuple:
    """'0.10.0' --> ((0, 10), 1, 0); trailing zeros are dropped, non-numeric parts count as 0.
    A beta 'X-beta.N' --> (X, 0, N): it sorts after the release before X and before X itself."""
    text = str(v).strip().lstrip("vV")
    rank, n = 1, 0
    beta = BETA_RX.fullmatch(text)
    if beta:
        text, rank, n = beta.group(1), 0, int(beta.group(2))
    parts = []
    for p in re.split(r"[.+-]", text):
        m = re.match(r"\d+", p)
        parts.append(int(m.group()) if m else 0)
    while parts and parts[-1] == 0:
        parts.pop()
    return (tuple(parts), rank, n)


def is_beta(v: str | None) -> bool:
    return bool(v) and BETA_RX.fullmatch(str(v).strip().lstrip("vV")) is not None


def is_newer(remote: str | None, local: str = __version__) -> bool:
    return bool(remote) and version_key(remote) > version_key(local)


def tarball_url(version: str) -> str:
    """The source archive of a release tag."""
    if not re.fullmatch(r"\d+(\.\d+)*(-beta\.\d+)?", version or "", re.ASCII):
        raise ValueError(f"Not a release version: {version}")
    return f"https://codeload.github.com/{REPO}/tar.gz/refs/tags/v{version}"


def parse_release(text: str) -> str | None:
    """The version of a published stable release; None for anything else."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
        return None
    tag = data.get("tag_name")
    if not isinstance(tag, str) or not re.fullmatch(r"v\d+(\.\d+)*", tag):
        return None
    return tag[1:]


def parse_releases(text: str, beta: bool = False) -> str | None:
    """The newest version in a /releases list: published stable releases, and with beta also
    prereleases tagged vX.Y.Z-beta.N. Drafts and any other tag are skipped."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, list):
        return None
    best = None
    for rel in data:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        tag = rel.get("tag_name")
        if not isinstance(tag, str) or not re.fullmatch(r"v\d+(\.\d+)*(-beta\.\d+)?", tag, re.ASCII):
            continue
        version = tag[1:]
        if rel.get("prerelease") or is_beta(version):
            # a prerelease counts only as a beta, and a beta tag only as a prerelease
            if not (beta and rel.get("prerelease") and is_beta(version)):
                continue
        if best is None or version_key(version) > version_key(best):
            best = version
    return best


def fetch_latest(timeout: float = 5.0, beta: bool = False) -> str | None:
    req = urllib.request.Request(RELEASES_URL if beta else RELEASE_URL,
                                 headers={"User-Agent": f"boreas/{__version__}",
                                          "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        text = r.read(1024 * 1024).decode("utf-8", "replace")
    return parse_releases(text, beta=True) if beta else parse_release(text)


def release_page(version: str) -> str:
    """Where the notes of a release are: a beta has no CHANGELOG entry yet."""
    if is_beta(version):
        tarball_url(version)  # a beta version and nothing else goes into the URL
        return f"https://github.com/{REPO}/releases/tag/v{version}"
    return CHANGELOG_URL


def _safe_extract(tar: tarfile.TarFile, dest: str) -> None:
    """Regular files and folders only; absolute paths and paths leading outside are rejected."""
    root = os.path.realpath(dest)
    for m in tar.getmembers():
        target = os.path.realpath(os.path.join(dest, m.name))
        if not (m.isfile() or m.isdir()) or os.path.isabs(m.name) or \
                os.path.commonpath([root, target]) != root:
            raise ValueError(f"Unsafe file in the update archive: {m.name}")
    for m in tar.getmembers():
        tar.extract(m, dest, set_attrs=False)
        if m.isfile() and m.mode & 0o111:  # keep install.sh etc. executable
            os.chmod(os.path.join(dest, m.name), 0o755)


def download_source(dest: str, version: str, timeout: float = 60.0) -> str:
    """Downloads and extracts the source archive of a release; returns the project root folder."""
    req = urllib.request.Request(tarball_url(version), headers={"User-Agent": f"boreas/{__version__}"})
    path = os.path.join(dest, "boreas.tar.gz")
    with urllib.request.urlopen(req, timeout=timeout) as r, open(path, "wb") as f:
        shutil.copyfileobj(r, f)
    with tarfile.open(path, "r:gz") as tar:
        _safe_extract(tar, dest)
    roots = [d for d in os.listdir(dest) if os.path.isfile(os.path.join(dest, d, "install.sh"))]
    if len(roots) != 1:
        raise ValueError("The update archive does not contain install.sh")
    return os.path.join(dest, roots[0])


def source_version(root: str) -> str | None:
    with open(os.path.join(root, "boreas", "__init__.py"), encoding="utf-8") as f:
        return parse_version(f.read())


# Started by pkexec. It is the installed copy (root's files, under root's folders), so nothing the
# user account can write runs as root; it downloads the release itself into root's own folder.
HELPER = "/usr/lib/boreas/boreas-update"
PYTHON = "/usr/bin/python3"
# userinfo: RFC 3986 unreserved, percent-encoded and sub-delims characters (the value travels on
# the helper's stdin, never through a shell or a command line)
PROXY_RX = re.compile(r"https?://(?:[A-Za-z0-9._~!$&'()*+,;=:%-]+@)?"
                      r"(?:[A-Za-z0-9._%-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]+)?/?", re.ASCII)


def _root_only(path: str) -> bool:
    """True when the file and every folder above it belong to root and only root can change them."""
    p = os.path.realpath(path)
    while True:
        try:
            st = os.stat(p)
        except OSError:
            return False
        if st.st_uid != 0 or st.st_mode & 0o022:
            return False
        parent = os.path.dirname(p)
        if parent == p:
            return True
        p = parent


def _root_tree(folder: str) -> bool:
    """_root_only for a folder and everything in it: the code the helper imports."""
    if not _root_only(folder):
        return False
    for top, dirs, files in os.walk(os.path.realpath(folder)):
        for name in dirs + files:
            try:
                st = os.lstat(os.path.join(top, name))
            except OSError:
                return False
            if st.st_uid != 0 or st.st_mode & 0o022:
                return False
    return True


def normalize_proxy(url: str) -> str:
    """Accept HTTP(S) proxies with an optional scheme, credentials and bracketed IPv6 host."""
    scheme, separator, address = url.partition("://")
    url = scheme.lower() + separator + address if separator else "http://" + url
    try:
        if not PROXY_RX.fullmatch(url):
            raise ValueError("Invalid proxy syntax")
        urllib.parse.urlsplit(url).port  # validate the IPv6 address and port range too
    except ValueError:
        raise RuntimeError("Invalid HTTPS proxy address. Use an HTTP or HTTPS proxy.") from None
    return url


def _proxy_url() -> str:
    """pkexec clears the environment, so the user's HTTPS proxy is handed over on stdin.
    It only carries the download: the archive still comes over TLS from GitHub."""
    url = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or ""
    return normalize_proxy(url) if url else ""


def run_update(expected: str) -> str:
    """Installs the release `expected` through pkexec and the root helper; returns that version.
    UpdateCancelled if the password dialog is closed."""
    owner = packaged()
    if owner:
        raise RuntimeError(f"Boreas was installed as a package ({owner}); update it with your package manager.")
    tarball_url(expected)  # ValueError for anything that is not a release version, before any password
    pkexec = shutil.which("pkexec")
    if not pkexec:
        raise RuntimeError("pkexec not found. Update manually: git pull && sudo ./install.sh")
    if not (_root_only(HELPER) and _root_only(PYTHON)
            and _root_tree(os.path.join(os.path.dirname(HELPER), "boreas"))):
        raise RuntimeError("The update helper is missing or not protected. "
                           "Update manually: git pull && sudo ./install.sh")
    # -I: no user site folder, no PYTHONPATH and no current folder on the import path.
    # 126 and 127 mean "cancelled" and "not authorized" only when pkexec itself says so:
    # the helper folds its own failures into 1.
    # No timeout here: once the password is given the process is root's and cannot be killed from
    # this side, and the download and install.sh carry their own time limits.
    proxy = _proxy_url()
    proxy_args = ["--proxy-stdin"] if proxy else []
    r = subprocess.run([pkexec, PYTHON, "-I", HELPER, *proxy_args, expected],
                       input=proxy + "\n" if proxy else "", capture_output=True, text=True)
    if r.returncode == PKEXEC_CANCEL:
        raise UpdateCancelled()
    if r.returncode == PKEXEC_DENIED:
        raise NoAuthorization()
    if r.returncode != 0:
        tail = (r.stderr or r.stdout).strip().splitlines()[-1:] or [f"exit code {r.returncode}"]
        raise RuntimeError(tail[0])
    return expected


def install_release(expected: str) -> None:
    """Runs as root (the helper): downloads the release `expected` into a folder only root can
    reach, checks its version and runs its install.sh."""
    # mkdtemp's 0700 stays: the folder is root's, and no other user may touch what root installs
    tmp = tempfile.mkdtemp(prefix="boreas-update-")
    try:
        root = download_source(tmp, expected)
        got = source_version(root)
        if not got or version_key(got) != version_key(expected):
            raise ValueError(f"Unexpected version in the update archive: {got}")
        r = subprocess.run(["/bin/sh", os.path.join(root, "install.sh")], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            tail = (r.stderr or r.stdout).strip().splitlines()[-1:] or [f"exit code {r.returncode}"]
            raise RuntimeError(tail[0])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
