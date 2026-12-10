"""Self-update from GitHub releases.

check()   asks the GitHub API for the latest release and returns it if it is newer than this version.
install() downloads the release .deb, verifies it against the release's SHA256SUMS and installs it:
  * system install (/usr/share/hicast, from the .deb): `pkexec apt-get install <deb>` (password dialog);
  * user install (~/.local/share/hicast, from install.sh): the new code is unpacked from the .deb and
    swapped in place, no password needed.
The running app keeps the old code in memory until it restarts (restart()).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import __version__

log = logging.getLogger(__name__)

REPO = "gaybullayevumid/screen-share"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "hicast" / "updates"
APP_DIR = Path(__file__).resolve().parent          # .../hicast (the package)
SYSTEM_PREFIX = Path("/usr/share/hicast")


class UpdateError(Exception):
    pass


@dataclass
class Release:
    version: str
    deb_url: str
    deb_name: str
    sums_url: str
    page_url: str


def _vtuple(v: str) -> tuple[int, ...]:
    parts = []
    for p in v.lstrip("v").split("."):
        num = "".join(ch for ch in p if ch.isdigit())
        parts.append(int(num) if num else 0)
    return tuple(parts)


def is_newer(remote: str, local: str = __version__) -> bool:
    return _vtuple(remote) > _vtuple(local)


def _get(url: str, timeout: float = 15) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": f"hicast/{__version__}",
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _latest_tag_via_redirect() -> str:
    """github.com/<repo>/releases/latest answers 302 -> .../releases/tag/<tag>.

    Unlike api.github.com (60 requests/hour per IP, easily used up on a shared network) this page is
    not rate-limited for normal use.
    """
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(f"https://github.com/{REPO}/releases/latest", method="HEAD",
                                 headers={"User-Agent": f"hicast/{__version__}"})
    try:
        opener.open(req, timeout=15)
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location", "") if e.code in (301, 302, 303, 307, 308) else ""
        if "/releases/tag/" in loc:
            return loc.rsplit("/releases/tag/", 1)[1].strip("/")
        raise UpdateError(f"update check failed: HTTP {e.code}") from e
    raise UpdateError("update check failed: no redirect to the latest release")


def check() -> Release | None:
    """Latest release if newer than the running version, else None. Raises UpdateError on failure."""
    try:
        tag = _latest_tag_via_redirect()
    except (OSError, UpdateError) as e:
        log.info("%s; trying the GitHub API", e)
        return _check_api()
    if not tag or not is_newer(tag):
        return None
    ver = tag.lstrip("v")
    deb = f"hicast_{ver}_all.deb"
    base = f"https://github.com/{REPO}/releases/download/{tag}"
    return Release(ver, f"{base}/{deb}", deb, f"{base}/SHA256SUMS", f"https://github.com/{REPO}/releases/tag/{tag}")


def _check_api() -> Release | None:
    try:
        data = json.loads(_get(API))
    except (OSError, ValueError) as e:
        raise UpdateError(f"update check failed: {e}") from e
    tag = data.get("tag_name", "")
    if not tag or data.get("draft") or data.get("prerelease") or not is_newer(tag):
        return None
    assets = {a["name"]: a["browser_download_url"] for a in data.get("assets", [])}
    deb = next((n for n in assets if n.endswith("_all.deb")), None)
    if not deb or "SHA256SUMS" not in assets:
        log.info("release %s has no .deb/SHA256SUMS; ignoring", tag)
        return None
    return Release(tag.lstrip("v"), assets[deb], deb, assets["SHA256SUMS"], data.get("html_url", ""))


def ensure_launcher_icon() -> None:
    """User installs (install.sh) are updated in place, but their launcher lives outside the
    package: copy the app icon into ~/.local/share/icons and point the .desktop file at it.

    The launcher names the icon by its full path: GNOME Shell does not notice a ~/.local/share/icons
    folder created while it runs, so "Icon=hicast" kept the old icon until the next login."""
    if install_kind() != "user":
        return
    prefix = APP_DIR.parent.parent.parent                     # ~/.local
    src = APP_DIR / "icons" / "hicast.svg"
    dst = prefix / "share/icons/hicolor/scalable/apps/hicast.svg"
    if src.is_file() and (not dst.is_file() or dst.read_bytes() != src.read_bytes()):
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        log.info("installed launcher icon %s", dst)
    desktop = prefix / "share/applications/hicast.desktop"
    if not desktop.is_file():
        return
    text = desktop.read_text()
    lines = [f"Icon={dst}" if ln.startswith("Icon=") else ln for ln in text.splitlines()]
    if not any(ln.startswith("StartupWMClass=") for ln in lines):
        lines.append("StartupWMClass=io.github.hicast")
    new = "\n".join(lines) + "\n"
    if new != text:
        desktop.write_text(new)
        log.info("updated launcher %s", desktop)


def install_kind() -> str:
    """'system' for the .deb install, 'user' for a writable install.sh install, '' if not updatable."""
    if APP_DIR.parent == SYSTEM_PREFIX:
        return "system"
    if (APP_DIR.parent / "packaging").is_dir():
        return ""  # the source tree: never overwrite it with a downloaded package
    if os.access(APP_DIR.parent, os.W_OK) and (APP_DIR.parent / "hicast").is_dir():
        return "user"
    return ""


def _download(rel: Release) -> Path:
    CACHE.mkdir(parents=True, exist_ok=True)
    try:
        sums = _get(rel.sums_url).decode()
        blob = _get(rel.deb_url, timeout=120)
    except OSError as e:
        raise UpdateError(f"download failed: {e}") from e
    want = next((ln.split()[0] for ln in sums.splitlines() if ln.strip().endswith(rel.deb_name)), None)
    if not want or hashlib.sha256(blob).hexdigest() != want.lower():
        raise UpdateError("downloaded package failed the SHA-256 check; not installing")
    path = CACHE / rel.deb_name
    path.write_bytes(blob)
    path.chmod(0o644)
    return path


def _install_user(deb: Path) -> None:
    root = APP_DIR.parent
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        subprocess.run(["dpkg-deb", "-x", str(deb), tmp], check=True, capture_output=True, timeout=60)
        new = Path(tmp) / "usr/share/hicast/hicast"
        if not (new / "__init__.py").is_file():
            raise UpdateError("package layout not recognised")
        staged = root / "hicast.new"
        old = root / "hicast.old"
        shutil.rmtree(staged, ignore_errors=True)
        shutil.rmtree(old, ignore_errors=True)
        shutil.copytree(new, staged)
        (root / "hicast").rename(old)
        staged.rename(root / "hicast")
        shutil.rmtree(old, ignore_errors=True)


def _install_system(deb: Path) -> None:
    if not shutil.which("pkexec"):
        raise UpdateError(f"pkexec not found; install it manually: sudo apt install {deb}")
    r = subprocess.run(["pkexec", "apt-get", "install", "-y", "--allow-downgrades", str(deb)],
                       capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        tail = (r.stderr or r.stdout).strip().splitlines()[-1:] or [f"exit {r.returncode}"]
        if r.returncode in (126, 127):
            raise UpdateError("update cancelled (password not given)")
        raise UpdateError(f"apt failed: {tail[0]}")


def install(rel: Release) -> None:
    """Download, verify and install rel. Blocking: call from a worker thread."""
    kind = install_kind()
    if not kind:
        raise UpdateError("this copy of hicast cannot update itself (running from the source tree?)")
    deb = _download(rel)
    log.info("installing %s (%s install)", deb.name, kind)
    try:
        (_install_system if kind == "system" else _install_user)(deb)
    except (OSError, subprocess.SubprocessError) as e:
        raise UpdateError(f"install failed: {e}") from e


def restart() -> None:
    """Replace this process with a fresh hicast (same interpreter, same environment)."""
    os.execv(sys.executable, [sys.executable, "-m", "hicast", *sys.argv[1:]])
