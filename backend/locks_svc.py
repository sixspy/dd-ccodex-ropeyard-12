"""争用锁：机次结批、卷盘裁切、配组锁定互斥。"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone

from backend.db import row_dict, rows_dict
from backend.rules import RuleError

# ropeyard-12：进程内锁注册表（按 lock_key 复用 RLock）。
# 数据库 yard_locks 行锁负责跨连接/跨进程互斥，进程内 RLock 负责把同一服务进程
# （FastAPI 线程池共用单条 sqlite 连接）上的争用临界区串行化，避免游标交错。
_PROCESS_LOCKS: dict[str, threading.RLock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


def process_lock(lock_key: str) -> threading.RLock:
    with _PROCESS_LOCKS_GUARD:
        lk = _PROCESS_LOCKS.get(lock_key)
        if lk is None:
            lk = threading.RLock()
            _PROCESS_LOCKS[lock_key] = lk
        return lk


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def acquire(conn: sqlite3.Connection, lock_key: str, holder: str, reason: str) -> dict:
    existing = conn.execute("SELECT * FROM yard_locks WHERE lock_key=?", (lock_key,)).fetchone()
    if existing:
        row = row_dict(existing)
        if row and row["holder"] != holder:
            raise RuleError(f"锁被占用: {lock_key} / {row['holder']}")
        return row  # type: ignore[return-value]
    try:
        conn.execute(
            "INSERT INTO yard_locks(lock_key,holder,reason,created_at) VALUES(?,?,?,?)",
            (lock_key, holder, reason, _now()),
        )
    except sqlite3.IntegrityError as e:
        # 并发双请求同时穿过上面的 SELECT 时，UNIQUE(lock_key) 是最终仲裁；
        # 必须翻译成业务拒绝（400），不能让败方漏成 500。
        raced = conn.execute(
            "SELECT * FROM yard_locks WHERE lock_key=?", (lock_key,)
        ).fetchone()
        raced_row = row_dict(raced) if raced else None
        holder_now = (raced_row or {}).get("holder", "其他请求")
        raise RuleError(f"锁被占用: {lock_key} / {holder_now}") from e
    return row_dict(conn.execute("SELECT * FROM yard_locks WHERE lock_key=?", (lock_key,)).fetchone())  # type: ignore[return-value]


def release(conn: sqlite3.Connection, lock_key: str, holder: str) -> None:
    row = conn.execute("SELECT * FROM yard_locks WHERE lock_key=?", (lock_key,)).fetchone()
    if not row:
        return
    if row["holder"] != holder:
        raise RuleError("无权释放他人锁")
    conn.execute("DELETE FROM yard_locks WHERE lock_key=?", (lock_key,))


def list_locks(conn: sqlite3.Connection) -> list[dict]:
    return rows_dict(conn.execute("SELECT * FROM yard_locks ORDER BY id").fetchall())


def run_lock_key(run_id: int) -> str:
    return f"twist-run:{run_id}"


def reel_lock_key(reel_id: int) -> str:
    return f"reel-cut:{reel_id}"


def lot_lock_key(lot_id: int) -> str:
    return f"yarn-lot:{lot_id}"
