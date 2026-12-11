"""Shared local-daemon authorization helpers (no third-party dependencies).

The daemon writes a fresh random token on every start to
``<settings dir>/daemon.token`` (file 0600, directory 0700).  Official clients
(Decky backend bridge, desktop app) read it and send it in ``TOKEN_HEADER``.
Browsers cannot read the file and cannot attach the custom header cross-origin
without a CORS preflight, which the daemon never grants.
"""

from __future__ import annotations

import os
import secrets
import stat
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

TOKEN_FILENAME = "daemon.token"
TOKEN_HEADER = "X-JSAUX-EINK-Token"
TOKEN_FILE_ENV = "JSAUX_EINK_TOKEN_FILE"
SETTINGS_DIR_ENV = "JSAUX_EINK_SETTINGS_DIR"
PLUGIN_DIR_NAME = "jsaux-eink-display"
MAX_TOKEN_LENGTH = 512
LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})


def default_settings_dir() -> Path:
    """Resolve the settings directory shared by the daemon and every client."""
    configured = os.environ.get(SETTINGS_DIR_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    # Inside Decky the backend knows the exact plugin settings directory, even
    # when the process HOME differs from the desktop user's home.
    decky = sys.modules.get("decky")
    decky_dir = str(getattr(decky, "DECKY_PLUGIN_SETTINGS_DIR", "") or "").strip()
    if decky_dir:
        return Path(decky_dir).expanduser()
    user_home = os.environ.get("DECKY_USER_HOME", "").strip()
    home = Path(user_home).expanduser() if user_home else Path.home()
    return home / "homebrew" / "settings" / PLUGIN_DIR_NAME


def token_path(settings_dir: Optional[Path] = None) -> Path:
    override = os.environ.get(TOKEN_FILE_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path(settings_dir or default_settings_dir()) / TOKEN_FILENAME


def _restrict_directory(directory: Path) -> None:
    """Make the settings directory private when this process owns it."""
    try:
        info = os.lstat(directory)
    except OSError:
        return
    if stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid():
        if stat.S_IMODE(info.st_mode) & 0o077:
            try:
                os.chmod(directory, 0o700)
            except OSError:
                pass


def write_new_token(settings_dir: Optional[Path] = None) -> str:
    """Generate, atomically persist (0600, no symlink follow) and return a token."""
    path = token_path(settings_dir)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _restrict_directory(path.parent)
    token = secrets.token_urlsafe(32)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(temporary, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(token)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    return token


def read_token(path: Optional[Path] = None) -> Optional[str]:
    """Read the token only if it is a private regular file we can trust."""
    target = Path(path) if path is not None else token_path()
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        euid = os.geteuid()
        if not stat.S_ISREG(info.st_mode):
            return None
        # Root (e.g. a privileged Decky loader) may read the user's token.
        if info.st_uid != euid and euid != 0:
            return None
        if stat.S_IMODE(info.st_mode) & 0o077:
            return None
        data = os.read(fd, MAX_TOKEN_LENGTH + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_TOKEN_LENGTH:
        return None
    token = data.decode("ascii", errors="ignore").strip()
    return token or None


def allowed_host_headers(port: int) -> frozenset[str]:
    return frozenset(
        {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
    )


def is_loopback_url(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host in LOOPBACK_HOSTNAMES
