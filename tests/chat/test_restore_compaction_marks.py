"""`scripts/restore_compaction_marks.py`：从旧副本回填压缩 marks 的校验与写入

2026-12-04 换提供方事故的修复工具：指纹漂移清空摘要 marks 后，消息行（append-only）
与旧副本仍逐字节一致，可原样回填。这里用最小 schema 覆盖「预演不改库 / 校验失败拒绝 /
回填成功且保留更新的消息行」。
"""

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "restore_compaction_marks.py"
_spec = importlib.util.spec_from_file_location("restore_compaction_marks", SCRIPT)
assert _spec is not None and _spec.loader is not None
restore_marks = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = restore_marks  # dataclass 解析注解需要
_spec.loader.exec_module(restore_marks)

PINNED = '{"trigger_fraction":0.7,"keep_pairs":3,"context_window":1048576}'
"""事故前的指纹（窗口由 DeepSeek /models 固化为 1M）"""

UNKNOWN = '{"trigger_fraction":0.7,"keep_pairs":3,"context_window":null}'
"""事故后写入的指纹（窗口解析失败）"""

BLOB_HASH = "a" * 64

SCHEMA = """
CREATE TABLE messages (
    seq INTEGER NOT NULL PRIMARY KEY, payload BLOB NOT NULL, created_at REAL NOT NULL);
CREATE TABLE compaction_marks (
    id INTEGER PRIMARY KEY AUTOINCREMENT, strategy TEXT NOT NULL, params TEXT NOT NULL,
    result BLOB, fingerprint TEXT NOT NULL DEFAULT '', applied_at REAL NOT NULL,
    up_to_seq INTEGER NOT NULL DEFAULT -1);
CREATE TABLE blobs (hash TEXT PRIMARY KEY, mime TEXT NOT NULL, data BLOB NOT NULL, created_at REAL NOT NULL);
"""

SUMMARY_MARK = (
    6,
    "summarizing",
    '{"context_window": 1048576}',
    json.dumps(
        [
            {
                "parts": [
                    {"part_kind": "user-prompt", "content": f"$kanade-blob:{BLOB_HASH}:image/png"}
                ]
            }
        ]
    ).encode(),
    PINNED,
    0.0,
    7,
)
"""备份里的摘要 mark：覆盖 seq 0..7，快照引用一张图"""

INCIDENT_MARK = (13, "clear_tool_results", '{"context_window": null}', None, UNKNOWN, 0.0, 11)
"""事故后现行库里的漂移重放 mark：覆盖全部"""


def _create(path: Path, *, rows: int, marks: list[tuple], blobs: tuple[str, ...] = ()) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        conn.executemany(
            "INSERT INTO messages (seq, payload, created_at) VALUES (?, ?, 0)",
            [(i, f"payload-{i}".encode()) for i in range(rows)],
        )
        conn.executemany(
            "INSERT INTO blobs (hash, mime, data, created_at) VALUES (?, 'image/png', ?, 0)",
            [(h, b"img") for h in blobs],
        )
        conn.executemany(
            "INSERT INTO compaction_marks "
            "(id, strategy, params, result, fingerprint, applied_at, up_to_seq) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            marks,
        )


def _marks(path: Path) -> list[tuple]:
    with sqlite3.connect(path) as conn:
        return conn.execute(
            "SELECT id, strategy, params, result, fingerprint, applied_at, up_to_seq "
            "FROM compaction_marks ORDER BY id"
        ).fetchall()


def _dbs(tmp_path: Path, *, live_rows: int = 12, live_blobs: tuple[str, ...] = (BLOB_HASH,)):
    """备份（事故前，10 行 + 摘要 mark）与现行库（更新：12 行 + 漂移 mark）"""
    backup = tmp_path / "old" / "s.sqlite3"
    live = tmp_path / "live" / "s.sqlite3"
    _create(backup, rows=10, blobs=(BLOB_HASH,), marks=[SUMMARY_MARK])
    _create(live, rows=live_rows, blobs=live_blobs, marks=[INCIDENT_MARK])
    return backup, live


def test_dry_run_changes_nothing(tmp_path):
    backup, live = _dbs(tmp_path)
    before = live.read_bytes()

    assert restore_marks.restore_session(live, backup, apply=False, expect_window=1048576)

    assert live.read_bytes() == before
    assert _marks(live) == [INCIDENT_MARK]


def test_apply_restores_marks_and_keeps_newer_rows(tmp_path):
    backup, live = _dbs(tmp_path)

    assert restore_marks.restore_session(live, backup, apply=True, expect_window=1048576)

    assert _marks(live) == [SUMMARY_MARK]
    with sqlite3.connect(live) as conn:
        assert conn.execute("SELECT COUNT(*), MAX(seq) FROM messages").fetchone() == (12, 11)
    backups = list((tmp_path / "live").glob("s.sqlite3.before-marks-restore-*.bak"))
    assert len(backups) == 1, "写库前必须自动备份现行库"
    assert _marks(backups[0]) == [INCIDENT_MARK]


def test_rerun_is_noop(tmp_path):
    backup, live = _dbs(tmp_path)
    restore_marks.restore_session(live, backup, apply=True, expect_window=None)

    assert restore_marks.restore_session(live, backup, apply=True, expect_window=None)
    assert _marks(live) == [SUMMARY_MARK]


@pytest.mark.parametrize("case", ["payload_diff", "live_older", "missing_blob", "window_mismatch"])
def test_verification_failure_refuses_to_write(tmp_path, case):
    backup, live = _dbs(tmp_path, live_blobs=() if case == "missing_blob" else (BLOB_HASH,))
    expect_window = 200_000 if case == "window_mismatch" else 1048576
    if case == "payload_diff":
        with sqlite3.connect(live) as conn:
            conn.execute("UPDATE messages SET payload = 'tampered' WHERE seq = 3")
    elif case == "live_older":
        with sqlite3.connect(live) as conn:
            conn.execute("DELETE FROM messages WHERE seq >= 5")
    before = live.read_bytes()

    assert not restore_marks.restore_session(live, backup, apply=True, expect_window=expect_window)

    assert live.read_bytes() == before, "校验未通过时不得写库"
    assert not list((tmp_path / "live").glob("*.bak"))


def test_main_directory_mode_reports_pending_session(tmp_path, capsys):
    backup, live = _dbs(tmp_path)
    with sqlite3.connect(live) as conn:
        conn.execute("UPDATE messages SET payload = 'tampered' WHERE seq = 1")

    assert restore_marks.main(["--live", str(live.parent), "--backup", str(backup.parent)]) == 1
    assert "需要人工处理的会话： s.sqlite3" in capsys.readouterr().out

    with sqlite3.connect(live) as conn:
        conn.execute("UPDATE messages SET payload = ? WHERE seq = 1", (b"payload-1",))
    assert restore_marks.main(["--live", str(live.parent), "--backup", str(backup.parent)]) == 0
    assert _marks(live) == [INCIDENT_MARK], "未加 --apply 时 main 只预演"
