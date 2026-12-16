"""Start the database, migrate it, and serve AIPM: on loopback for one person, over HTTPS for a team.

How a team server is set up is in `docs/deployment.md`.
"""

import argparse
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import uvicorn
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import URL

from hub.public import loopback, public_address

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ROOT / ".local"
# At start and during long-running service, a log file bigger than this rolls over to `<name>.1` (at most 2 files).
LOG_ROLLOVER = 10 * 2**20
LOG_KEEP_DAYS = 7
# Where everything goes when AIPM_LOG_FILE is set (a platform started without a console); children write there too.
_log = None


class _RotatingLog:
    """Thread-safe size-bounded log stream (active + 1 rolled copy, hard cap ~2 * max_bytes)."""

    def __init__(self, path: Path, max_bytes: int = LOG_ROLLOVER, keep_days: int = LOG_KEEP_DAYS):
        self.path = path
        self.max_bytes = max_bytes
        self.keep_days = keep_days
        self._lock = threading.Lock()
        self._prune_old_archive()
        if path.is_file() and path.stat().st_size > max_bytes:
            path.replace(path.with_name(path.name + ".1"))
        self._file = open(path, "a", encoding="utf-8", buffering=1)
        self._size = path.stat().st_size if path.is_file() else 0

    @property
    def encoding(self) -> str:
        return self._file.encoding

    @property
    def errors(self) -> str | None:
        return self._file.errors

    def isatty(self) -> bool:
        return False

    def writable(self) -> bool:
        return True

    def fileno(self) -> int:
        return self._file.fileno()

    def _prune_old_archive(self) -> None:
        archive = self.path.with_name(self.path.name + ".1")
        if archive.is_file():
            cutoff = time.time() - self.keep_days * 86400
            if archive.stat().st_mtime < cutoff:
                archive.unlink(missing_ok=True)

    def _rollover_unlocked(self) -> None:
        self._file.flush()
        self._file.close()
        if self.path.is_file():
            self.path.replace(self.path.with_name(self.path.name + ".1"))
        self._file = open(self.path, "a", encoding="utf-8", buffering=1)
        self._size = 0

    def write(self, data: str) -> int:
        if not data:
            return 0
        encoded_len = len(data.encode("utf-8", errors="replace"))
        with self._lock:
            if self._size > 0 and self._size + encoded_len > self.max_bytes:
                self._rollover_unlocked()
            written = self._file.write(data)
            self._size += encoded_len
            return written

    def flush(self) -> None:
        with self._lock:
            if not self._file.closed:
                self._file.flush()

    def close(self) -> None:
        with self._lock:
            if not self._file.closed:
                self._file.flush()
                self._file.close()


def local_secret(name: str) -> str:
    """Publish each generated secret exactly once, including simultaneous first starts."""
    path = LOCAL / name
    if not path.exists():
        LOCAL.mkdir(mode=0o700, exist_ok=True)
        with NamedTemporaryFile(dir=LOCAL, delete=False) as pending:
            pending.write(secrets.token_urlsafe(32).encode("ascii"))
        try:
            os.link(pending.name, path)
        except FileExistsError:
            pass
        finally:
            Path(pending.name).unlink()
    value = path.read_text(encoding="ascii").strip()
    if not value:
        raise ValueError(f"Local secret is empty: {path}")
    return value


def compose(*args, password: str):
    quiet = {}
    if _log is not None:
        quiet = {"stdout": _log, "stderr": _log}
        if sys.platform == "win32":
            quiet["creationflags"] = subprocess.CREATE_NO_WINDOW
    subprocess.run(
        ["docker", "compose", *args], cwd=ROOT,
        env={**os.environ, "AIPM_PG_PASSWORD": password}, check=True, **quiet,
    )


def database_url(password: str, database: str = "aipm") -> str:
    """Address of a database on this checkout's Compose PostgreSQL."""
    url = URL.create(
        "postgresql+psycopg", username="aipm", password=password,
        host="127.0.0.1", port=15432, database=database,
    )
    return url.render_as_string(hide_password=False)


def local_settings() -> None:
    """Take this checkout's optional settings from `.local/env`: one `AIPM_NAME=value` per line, `#` for comments.

    This is where a local platform is told, for example, which SVN branches to read. A value already in the
    environment wins, so one run can still be started differently.
    """
    path = LOCAL / "env"
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, separator, value = line.partition("=")
        name = name.strip()
        if separator and name.startswith("AIPM_"):
            os.environ.setdefault(name, value.strip())


def setting_path(value: str) -> Path:
    """A relative path in a setting is read from the checkout, wherever the platform was started from."""
    path = Path(value).expanduser()
    return path if path.is_absolute() else ROOT / path


def log_to_file() -> None:
    """With AIPM_LOG_FILE set (or --log-file), everything the platform prints goes to that file instead of a
    console, rolling over at LOG_ROLLOVER both at start and at runtime so disk usage stays bounded."""
    global _log
    value = os.environ.get("AIPM_LOG_FILE", "").strip()
    if not value or _log is not None:
        return
    path = setting_path(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    _log = _RotatingLog(path, max_bytes=LOG_ROLLOVER, keep_days=LOG_KEEP_DAYS)
    sys.stdout = sys.stderr = _log


def serve_options() -> dict[str, Any]:
    """Where uvicorn listens: loopback HTTP unless told otherwise. Any other address only over HTTPS and with
    AIPM_PUBLIC_URL, so tokens never cross the network in clear and MCP accepts the name people use."""
    host = os.environ.get("AIPM_BIND", "").strip() or "127.0.0.1"
    try:
        port = int(os.environ.get("AIPM_PORT", "").strip() or 18765)
    except ValueError:
        raise SystemExit("AIPM_PORT 要写端口号，比如 18765") from None
    cert, key = (os.environ.get(name, "").strip() for name in ("AIPM_TLS_CERT", "AIPM_TLS_KEY"))
    if bool(cert) != bool(key):
        raise SystemExit("AIPM_TLS_CERT 和 AIPM_TLS_KEY 要一起设置")
    options: dict[str, Any] = {"host": host, "port": port}
    if cert:
        for value in (cert, key):
            if not setting_path(value).is_file():
                raise SystemExit(f"找不到证书文件：{value}")
        options |= {"ssl_certfile": str(setting_path(cert)), "ssl_keyfile": str(setting_path(key))}
    try:
        public = public_address()
    except ValueError as problem:
        raise SystemExit(str(problem)) from None
    if not loopback(host):
        if not cert:
            raise SystemExit("让别的机器访问前先配好 HTTPS：设置 AIPM_TLS_CERT 和 AIPM_TLS_KEY")
        if public is None:
            raise SystemExit("让别的机器访问还要设置 AIPM_PUBLIC_URL：大家打开平台用的地址，比如 https://aipm.example.lan:18765")
    return options


def prepare():
    local_settings()
    log_to_file()
    if not os.environ.get("AIPM_DATABASE_URL"):
        password = local_secret("pg-password")
        compose("up", "-d", "--wait", "--wait-timeout", "90", "db", password=password)
        os.environ["AIPM_DATABASE_URL"] = database_url(password)
    if not os.environ.get("AIPM_TOKEN"):
        os.environ["AIPM_TOKEN"] = local_secret("token")
    command.upgrade(Config(str(ROOT / "alembic.ini")), "head")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["serve", "stop-db"], nargs="?", default="serve")
    parser.add_argument("--log-file", help="写日志的文件，代替控制台（同 AIPM_LOG_FILE）")
    args = parser.parse_args()
    if args.log_file:
        os.environ["AIPM_LOG_FILE"] = args.log_file
    if args.action == "stop-db":
        # Compose interpolates its configuration even for stop; no password is used.
        compose("stop", "db", password="unused-for-stop")
        return
    local_settings()
    log_to_file()
    options = serve_options()  # a wrong setting stops here, before the database is touched
    prepare()
    uvicorn.run("hub.app:app", **options)


if __name__ == "__main__":
    main()
