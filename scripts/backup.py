"""Back the platform up into one zip file — the database and the skill library — and keep the newest few; or
restore a backup next to the live data, for checking before anything is switched over.

    python -m scripts.backup                       # into .local/backups, keeping the last 7 days (max 7)
    python -m scripts.backup --dir D:/aipm-backups --keep-days 7 --keep 7
    python -m scripts.backup restore <backup.zip> --database aipm_restored

The database is dumped inside its Docker container (`pg_dump -f`, then `docker cp`), so no text passes through
a shell pipe that could mangle it. Restoring never touches the live database or skill library: it loads into a
new database and unpacks the skills into a new folder; how to switch over is in docs/deployment.md.
Settings come from `.local/env` like the platform's own: AIPM_BACKUP_DIR, AIPM_BACKUP_KEEP_DAYS, AIPM_BACKUP_KEEP,
AIPM_DB_CONTAINER, AIPM_SKILLS_DIR.
"""

import argparse
import datetime
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from hub import local, skills

PREFIX = "aipm-backup-"
NAME = re.compile(rf"{PREFIX}(\d{{8}}-\d{{6}})\.zip")
PARTIAL = re.compile(rf"\.{PREFIX}\d{{8}}-\d{{6}}\.zip\.partial")
DEFAULT_KEEP = 7
DEFAULT_KEEP_DAYS = 7
PARTIAL_MAX_AGE = datetime.timedelta(hours=24)
DUMP = "database.sql"
DUMP_END = b"-- PostgreSQL database dump complete"
CONTAINER = "aipm-hub-local-db-1"
USER = "aipm"
DATABASE_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")
# Started without a console (a scheduled task), docker must not flash a window of its own.
QUIET = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}


def docker(*args: str) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", **QUIET)
    if done.returncode:
        raise SystemExit(f"docker {args[0]} 失败：{done.stderr.strip() or done.stdout.strip()}")
    return done.stdout


def backups(directory: Path) -> list[Path]:
    """This tool's backups in `directory`, oldest first (the names sort by time)."""
    return sorted(path for path in directory.glob(f"{PREFIX}*.zip") if NAME.fullmatch(path.name))


def _backup_time(path: Path) -> datetime.datetime:
    match = NAME.fullmatch(path.name)
    if match:
        try:
            return datetime.datetime.strptime(match.group(1), "%Y%m%d-%H%M%S")
        except ValueError:
            pass
    return datetime.datetime.fromtimestamp(path.stat().st_mtime)


def _prune_partials(directory: Path, now: datetime.datetime) -> list[Path]:
    """Delete abandoned `.aipm-backup-*.zip.partial` files older than PARTIAL_MAX_AGE."""
    cutoff = (now - PARTIAL_MAX_AGE).timestamp()
    removed: list[Path] = []
    for path in sorted(directory.glob(f".{PREFIX}*.zip.partial")):
        if not PARTIAL.fullmatch(path.name):
            continue
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed.append(path)
        except OSError:
            pass
    return removed


def prune(
    directory: Path,
    keep: int,
    *,
    keep_days: int | None = None,
    now: datetime.datetime | None = None,
) -> list[Path]:
    """Delete backups older than `keep_days` and beyond the newest `keep` (always keeping at least the newest 1).
    Other files are never touched."""
    found = backups(directory)
    moment = now or datetime.datetime.now()
    _prune_partials(directory, moment)
    if not found:
        return []

    gone: list[Path] = []
    surviving = found
    if keep_days is not None and keep_days > 0:
        cutoff = moment - datetime.timedelta(days=keep_days)
        # Always preserve at least the single newest backup even if none ran within `keep_days`.
        latest = found[-1]
        kept_by_age: list[Path] = []
        for path in found:
            if path == latest or _backup_time(path) >= cutoff:
                kept_by_age.append(path)
            else:
                gone.append(path)
        surviving = kept_by_age

    if keep > 0 and len(surviving) > keep:
        gone.extend(surviving[:-keep])

    for path in gone:
        path.unlink()
    return gone


def check(archive: Path) -> None:
    """A backup is usable when it holds a dump that pg_dump finished writing."""
    with zipfile.ZipFile(archive) as packed:
        if packed.testzip() is not None:
            raise SystemExit(f"{archive} 已损坏")
        with packed.open(DUMP) as dump:
            size = packed.getinfo(DUMP).file_size
            dump.seek(max(0, size - 4096))
            if DUMP_END not in dump.read():
                raise SystemExit(f"{archive} 里的数据库没导完整")


def dump_database(container: str, database: str, into: Path) -> None:
    inside = f"/tmp/aipm-backup-{os.getpid()}.sql"
    try:
        docker("exec", container, "pg_dump", "-U", USER, "-f", inside, database)
        docker("cp", f"{container}:{inside}", str(into))
    finally:
        subprocess.run(["docker", "exec", container, "rm", "-f", inside], capture_output=True, **QUIET)


def back_up(
    directory: Path,
    keep: int,
    container: str,
    database: str,
    library: Path,
    *,
    keep_days: int = DEFAULT_KEEP_DAYS,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    archive = directory / f"{PREFIX}{stamp}.zip"
    with tempfile.TemporaryDirectory() as work:
        dump = Path(work) / DUMP
        dump_database(container, database, dump)
        pending = directory / f".{archive.name}.partial"
        try:
            with zipfile.ZipFile(pending, "w", zipfile.ZIP_DEFLATED) as packed:
                packed.write(dump, DUMP)
                if library.is_dir():
                    for path in sorted(library.rglob("*")):
                        if path.is_file():
                            packed.write(path, Path("skills") / path.relative_to(library))
            check(pending)
            os.replace(pending, archive)
        except BaseException:
            if pending.exists():
                pending.unlink(missing_ok=True)
            raise
    prune(directory, keep, keep_days=keep_days)
    return archive


def restore(archive: Path, container: str, database: str, skills_to: Path) -> None:
    if not DATABASE_NAME.fullmatch(database):
        raise SystemExit("新库名只用小写字母、数字和下划线")
    check(archive)
    if skills_to.exists():
        raise SystemExit(f"{skills_to} 已经存在，换一个目录")
    found = docker("exec", container, "psql", "-U", USER, "-d", "postgres", "-tAc",
                   f"select 1 from pg_database where datname = '{database}'")
    if found.strip():
        raise SystemExit(f"库 {database} 已经存在。恢复只往新库里放，换一个名字")
    inside = f"/tmp/aipm-restore-{os.getpid()}.sql"
    with tempfile.TemporaryDirectory() as work:
        with zipfile.ZipFile(archive) as packed:
            dump = Path(packed.extract(DUMP, work))
            members = [name for name in packed.namelist() if name.startswith("skills/") and not name.endswith("/")]
            skills_to.mkdir(parents=True)
            for name in members:
                target = (skills_to / name.removeprefix("skills/")).resolve()
                if skills_to.resolve() not in target.parents:
                    raise SystemExit(f"备份里有不该有的路径：{name}")
                target.parent.mkdir(parents=True, exist_ok=True)
                with packed.open(name) as source, open(target, "wb") as copy:
                    shutil.copyfileobj(source, copy)
        docker("exec", container, "createdb", "-U", USER, database)
        try:
            docker("cp", str(dump), f"{container}:{inside}")
            docker("exec", container, "psql", "-U", USER, "-d", database, "-v", "ON_ERROR_STOP=1", "-q", "-f", inside)
        finally:
            subprocess.run(["docker", "exec", container, "rm", "-f", inside], capture_output=True, **QUIET)
    revision = docker("exec", container, "psql", "-U", USER, "-d", database, "-tAc",
                      "select version_num from alembic_version").strip()
    print(f"已恢复到新库 {database}（数据库结构 {revision}），技能 {len(members)} 个文件在 {skills_to}")


def main() -> None:
    local.local_settings()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", nargs="?", choices=["backup", "restore"], default="backup")
    parser.add_argument("archive", nargs="?", help="restore 时要恢复的备份文件")
    default_keep = int(os.environ.get("AIPM_BACKUP_KEEP") or DEFAULT_KEEP)
    default_keep_days = int(os.environ.get("AIPM_BACKUP_KEEP_DAYS") or DEFAULT_KEEP_DAYS)
    parser.add_argument("--dir", default=os.environ.get("AIPM_BACKUP_DIR") or ".local/backups",
                        help="备份放哪（默认 .local/backups，最好放到另一块盘）")
    parser.add_argument("--keep", type=int, default=default_keep, help=f"最多留最新的几份，默认 {DEFAULT_KEEP}")
    parser.add_argument("--keep-days", type=int, default=default_keep_days,
                        help=f"只保留最近几天的备份，默认 {DEFAULT_KEEP_DAYS} 天")
    parser.add_argument("--container", default=os.environ.get("AIPM_DB_CONTAINER") or CONTAINER)
    parser.add_argument("--database", help="备份哪个库（默认 aipm）；restore 时是要新建的库名")
    parser.add_argument("--skills-to", help="restore 时技能解到哪个新目录，默认 .local/restored-skills-<时间>")
    parser.add_argument("--log-file", help="把输出追加到这个文件（计划任务没有控制台时用）")
    args = parser.parse_args()
    if args.log_file:
        log = local.setting_path(args.log_file)
        log.parent.mkdir(parents=True, exist_ok=True)
        if log.is_file() and log.stat().st_size > local.LOG_ROLLOVER:
            log.replace(log.with_name(log.name + ".1"))
        sys.stdout = sys.stderr = open(log, "a", encoding="utf-8", buffering=1)
    else:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), args.action)
    if args.keep < 1:
        parser.error("--keep 至少是 1")
    if args.keep_days < 1:
        parser.error("--keep-days 至少是 1")
    if args.action == "backup":
        if args.archive:
            parser.error("备份不需要文件参数")
        archive = back_up(
            local.setting_path(args.dir), args.keep, args.container, args.database or "aipm",
            skills.library(), keep_days=args.keep_days,
        )
        print(f"已备份：{archive}（{archive.stat().st_size // 1024} KB）")
        return
    if not args.archive or not args.database:
        parser.error("restore 要给备份文件和 --database 新库名")
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    restore(Path(args.archive), args.container, args.database,
            local.setting_path(args.skills_to or f".local/restored-skills-{stamp}"))


if __name__ == "__main__":
    main()
