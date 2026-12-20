from __future__ import annotations

import sqlite3

import pytest

import restore_db


def _make_db(path, n):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE photos (uid TEXT PRIMARY KEY)")
    conn.executemany("INSERT INTO photos VALUES (?)", [(f"u{i}",) for i in range(n)])
    conn.commit()
    conn.close()


def test_restore_moves_live_files_aside_including_wal(tmp_path):
    backup = tmp_path / "backup.sqlite3"
    _make_db(backup, 3)
    dest = tmp_path / "data" / "index.sqlite3"
    dest.parent.mkdir()
    _make_db(dest, 10)
    (tmp_path / "data" / "index.sqlite3-wal").write_bytes(b"stale wal")
    (tmp_path / "data" / "index.sqlite3-shm").write_bytes(b"stale shm")

    moved = restore_db.restore(backup, dest, stamp="T")

    assert {p.name for p in moved} == {
        "index.sqlite3.pre-restore-T",
        "index.sqlite3-wal.pre-restore-T",
        "index.sqlite3-shm.pre-restore-T",
    }
    assert not (tmp_path / "data" / "index.sqlite3-wal").exists()
    assert not (tmp_path / "data" / "index.sqlite3-shm").exists()
    conn = sqlite3.connect(dest)
    assert conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == 3
    conn.close()


def test_restore_refuses_a_file_that_is_not_an_index(tmp_path):
    backup = tmp_path / "junk.sqlite3"
    backup.write_bytes(b"not a database at all" * 100)
    dest = tmp_path / "index.sqlite3"
    _make_db(dest, 2)
    with pytest.raises(sqlite3.DatabaseError):
        restore_db.restore(backup, dest)
    conn = sqlite3.connect(dest)
    assert conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == 2
    conn.close()


def test_restore_missing_backup(tmp_path):
    with pytest.raises(FileNotFoundError):
        restore_db.restore(tmp_path / "nope.sqlite3", tmp_path / "index.sqlite3")


def test_main_usage():
    assert restore_db.main(["restore_db.py"]) == 2
