"""Restore the search index from a backup.

Run with the stack stopped, from the app image so it sees the data volume:

  docker compose down
  docker compose run --rm --no-deps app python restore_db.py /data/_backups/<file>.sqlite3
  docker compose up -d

The backup must pass `PRAGMA integrity_check`. The live index is moved aside
(never deleted) together with its -wal / -shm files: an old -wal left next to
the restored file would let SQLite replay pages of the previous database onto
it.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

_SUFFIXES = ("", "-wal", "-shm")


def check_backup(path: Path) -> None:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
        conn.execute("SELECT COUNT(*) FROM photos").fetchone()
    finally:
        conn.close()
    if result != "ok":
        raise ValueError(f"backup failed integrity_check: {result}")


def restore(backup: Path, dest: Path, stamp: str | None = None) -> list[Path]:
    """Copy `backup` over `dest`; return the paths the old files were moved to."""
    if not backup.is_file():
        raise FileNotFoundError(f"backup not found: {backup}")
    check_backup(backup)
    stamp = stamp or time.strftime("%Y%m%d-%H%M%S")
    moved: list[Path] = []
    for suffix in _SUFFIXES:
        current = Path(f"{dest}{suffix}")
        if current.exists():
            target = Path(f"{dest}{suffix}.pre-restore-{stamp}")
            current.rename(target)
            moved.append(target)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(f"{dest}.restoring")
    shutil.copyfile(backup, tmp)
    os.chmod(tmp, 0o600)
    tmp.rename(dest)
    return moved


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python restore_db.py <backup.sqlite3>", file=sys.stderr)
        return 2
    sys.path.insert(0, str(Path(__file__).parent))
    from config import settings

    dest = Path(settings.db_path)
    try:
        moved = restore(Path(argv[1]), dest)
    except (OSError, ValueError, sqlite3.DatabaseError) as exc:
        print(f"restore failed: {exc}", file=sys.stderr)
        return 1
    print(f"restored {argv[1]} -> {dest}")
    for path in moved:
        print(f"previous file kept as {path} (delete it once the restore looks right)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
