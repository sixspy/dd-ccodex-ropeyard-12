"""破断拉力检定：正式检 vs 影子草案升正。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from backend import audit_svc, locks_svc, twist_svc
from backend.db import row_dict, rows_dict
from backend.rules import (
    RuleError,
    assert_reel_belongs_run,
    assert_run_closed_for_proof,
    grade_from_break,
)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def list_tests(conn: sqlite3.Connection, include_shadow: bool = True) -> list[dict]:
    if include_shadow:
        return rows_dict(conn.execute("SELECT * FROM proof_tests ORDER BY id DESC").fetchall())
    return rows_dict(
        conn.execute("SELECT * FROM proof_tests WHERE is_shadow=0 ORDER BY id DESC").fetchall()
    )


def get_test(conn: sqlite3.Connection, test_id: int) -> dict | None:
    return row_dict(conn.execute("SELECT * FROM proof_tests WHERE id=?", (test_id,)).fetchone())


def _reel(conn: sqlite3.Connection, reel_id: int) -> dict | None:
    return row_dict(conn.execute("SELECT * FROM reels WHERE id=?", (reel_id,)).fetchone())


def create_formal(
    conn: sqlite3.Connection,
    test_code: str,
    reel_id: int,
    break_kn: float,
    elongation_pct: float,
    actor: str,
) -> dict:
    """路径甲：机次已结批则同事务写正式检定；未结批整笔拒绝。"""
    reel = _reel(conn, reel_id)
    if not reel:
        raise RuleError("卷盘不存在")
    run = twist_svc.get_run(conn, int(reel["run_id"]))
    assert_run_closed_for_proof(run)
    assert_reel_belongs_run(reel, int(run["id"]))  # type: ignore[index]
    if break_kn <= 0 or elongation_pct < 0:
        raise RuleError("检定数值无效")
    existing = conn.execute(
        "SELECT id FROM proof_tests WHERE reel_id=? AND is_shadow=0",
        (reel_id,),
    ).fetchone()
    if existing:
        raise RuleError("该卷盘已有正式检定")
    grade = grade_from_break(float(break_kn), float(elongation_pct))
    key = locks_svc.run_lock_key(int(run["id"]))  # type: ignore[index]
    locks_svc.acquire(conn, key, actor, "正式破断检定")
    try:
        conn.execute(
            "INSERT INTO proof_tests(test_code,reel_id,run_id,break_kn,elongation_pct,grade,status,is_shadow,created_at,operator) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                test_code.strip(),
                reel_id,
                int(run["id"]),  # type: ignore[index]
                float(break_kn),
                float(elongation_pct),
                grade,
                "正式",
                0,
                _now(),
                actor,
            ),
        )
        status = "已检合格" if grade != "不合格" else "已检不合格"
        conn.execute("UPDATE reels SET status=? WHERE id=?", (status, reel_id))
        tid = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]
        audit_svc.write(
            conn,
            actor,
            "proof_formal",
            test_code,
            f"reel={reel_id} grade={grade} kn={break_kn}",
        )
    finally:
        locks_svc.release(conn, key, actor)
    return get_test(conn, tid)  # type: ignore[return-value]


def create_shadow(
    conn: sqlite3.Connection,
    test_code: str,
    reel_id: int,
    break_kn: float,
    elongation_pct: float,
    actor: str,
) -> dict:
    """路径乙：允许在未结批时落影子草案；升正时再校验结批。"""
    reel = _reel(conn, reel_id)
    if not reel:
        raise RuleError("卷盘不存在")
    if break_kn <= 0 or elongation_pct < 0:
        raise RuleError("检定数值无效")
    grade = grade_from_break(float(break_kn), float(elongation_pct))
    try:
        conn.execute(
            "INSERT INTO proof_tests(test_code,reel_id,run_id,break_kn,elongation_pct,grade,status,is_shadow,created_at,operator) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                test_code.strip(),
                reel_id,
                int(reel["run_id"]),
                float(break_kn),
                float(elongation_pct),
                grade,
                "影子",
                1,
                _now(),
                actor,
            ),
        )
    except sqlite3.IntegrityError as e:
        raise RuleError("检定号已存在") from e
    tid = conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]
    audit_svc.write(conn, actor, "proof_shadow", test_code, f"reel={reel_id}")
    return get_test(conn, tid)  # type: ignore[return-value]


def promote_shadow(conn: sqlite3.Connection, test_id: int, actor: str) -> dict:
    """影子升正（ropeyard-12 钉死写法甲）。

    结批校验与影子升正必须在同一数据库事务、同一把机次锁临界区内完成：
      1. 前置快查捻绳机次结批戳，未结批在任何写动作之前整笔拒绝；
      2. 获取 twist-run 争用锁后，在锁内、同事务中经 twist_svc.assert_run_close_stamp
         重读结批戳，钉死「影子升正与结批戳错位」；
      3. 卷盘无既有正式检时，用 ``UPDATE ... WHERE is_shadow=1`` 条件翻正并核对 rowcount；
      4. 卷盘状态与升正审计同事务写入；任何 RuleError 整笔 rollback，
         未结批/争用失败时正式检定区保持零新增行。
    本函数是影子破断检升正的唯一写口，不存在第二/第三路升正路径。
    """
    test = get_test(conn, test_id)
    if not test or not int(test["is_shadow"]):
        raise RuleError("不是影子检定")
    reel_id = int(test["reel_id"])
    reel = _reel(conn, reel_id)
    if not reel:
        raise RuleError("卷盘不存在")
    # 三方对齐（ropeyard-12 盯点：影子升正与结批戳不得错位）：结批戳以卷盘所属
    # 机次为权威，影子行登记的 run_id 必须与卷盘一致，防止影子挂到已结批机次、
    # 而卷盘实属于未结批机次的错位升正。
    authoritative_run_id = int(reel["run_id"])
    if int(test["run_id"]) != authoritative_run_id:
        raise RuleError("影子检定机次与卷盘所属机次不一致，禁止升正")
    run_id = authoritative_run_id

    # 前置结批联查：与锁内复核共用 twist_svc 的唯一结批戳口径（以卷盘机次为准）
    twist_svc.assert_run_close_stamp(conn, run_id)

    key = locks_svc.run_lock_key(run_id)
    locks_svc.acquire(conn, key, actor, "影子检定升正")
    try:
        # 同一事务 + 同一机次锁临界区：重读结批戳后才允许落升正
        run = twist_svc.assert_run_close_stamp(conn, run_id)
        formal = conn.execute(
            "SELECT id FROM proof_tests WHERE reel_id=? AND is_shadow=0",
            (reel_id,),
        ).fetchone()
        if formal:
            raise RuleError("卷盘已有正式检定，影子不得升正")
        cur = conn.execute(
            "UPDATE proof_tests SET is_shadow=0, status=? WHERE id=? AND is_shadow=1",
            ("正式", test_id),
        )
        if cur.rowcount != 1:
            raise RuleError("影子检定状态已变更，升正中止")
        status = "已检合格" if test["grade"] != "不合格" else "已检不合格"
        conn.execute("UPDATE reels SET status=? WHERE id=?", (status, reel_id))
        audit_svc.write(
            conn,
            actor,
            "proof_promote",
            test["test_code"],
            f"run={run['run_code']} closed_at={run['closed_at']} grade={test['grade']}",
        )
    except RuleError:
        # 甲口径：门禁/落库任一失败整笔回滚，正式检定区不得留下翻转或新增
        conn.rollback()
        raise
    finally:
        # 成功路径锁随路由提交一并终结；失败路径事务已回滚，此处尽力释放本连接可见锁
        try:
            locks_svc.release(conn, key, actor)
        except RuleError:
            pass
    return get_test(conn, test_id)  # type: ignore[return-value]


def _run_close_map(conn: sqlite3.Connection) -> dict[int, dict]:
    return {
        int(r["id"]): r
        for r in rows_dict(
            conn.execute(
                "SELECT id, run_code, status, closed, closed_at FROM twist_runs"
            ).fetchall()
        )
    }


def _formal_reel_ids(conn: sqlite3.Connection) -> set[int]:
    return {
        int(r["reel_id"])
        for r in conn.execute(
            "SELECT DISTINCT reel_id FROM proof_tests WHERE is_shadow=0"
        ).fetchall()
    }


def _project_shadow(
    t: dict,
    run_map: dict[int, dict],
    formal_reel_ids: set[int],
    reel_run_map: dict[int, int] | None = None,
) -> dict:
    """把影子行与捻绳机次结批戳联查，产出台页可直接消费的升正真值（消灭假绿）。

    结批戳一律以卷盘所属机次为权威（reel_run_map），不盲信影子行自报的 run_id，
    与 promote_shadow 的三方对齐口径保持一致。
    """
    reel_id = int(t["reel_id"])
    if reel_run_map is not None and reel_id in reel_run_map:
        run_id = int(reel_run_map[reel_id])
    else:
        run_id = int(t["run_id"])
    run = run_map.get(run_id) or {}
    stamped = (
        int(run.get("closed") or 0) == 1
        and bool(str(run.get("closed_at") or "").strip())
    )
    has_formal = reel_id in formal_reel_ids
    if not stamped:
        blocked = "机次未结批，影子检禁止升正"
    elif has_formal:
        blocked = "该卷盘已有正式检定，影子不得升正"
    else:
        blocked = ""
    view = dict(t)
    view.update(
        {
            "run_code": run.get("run_code", ""),
            "run_status": run.get("status", ""),
            "run_closed": 1 if stamped else 0,
            "run_closed_at": run.get("closed_at", ""),
            "can_promote": bool(stamped and not has_formal),
            "promote_blocked": blocked,
        }
    )
    return view


def desk(conn: sqlite3.Connection) -> dict[str, Any]:
    tests = list_tests(conn)
    run_map = _run_close_map(conn)
    reel_run_map = {
        int(r["id"]): int(r["run_id"])
        for r in rows_dict(conn.execute("SELECT id, run_id FROM reels").fetchall())
    }
    formal_reel_ids = _formal_reel_ids(conn)
    return {
        "formal": [t for t in tests if not int(t["is_shadow"])],
        "shadow": [
            _project_shadow(t, run_map, formal_reel_ids, reel_run_map)
            for t in tests
            if int(t["is_shadow"])
        ],
        "fail_count": sum(1 for t in tests if t["grade"] == "不合格" and not int(t["is_shadow"])),
        "gate": "shadow_promote_requires_closed_run_same_transaction",
    }
