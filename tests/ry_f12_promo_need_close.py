"""ropeyard-12 · 失败测甲：未结批影子检升正必须被写口拒绝。

题号 ropeyard-12 ｜ 能力主链：影子破断检升正必须机次已结批。
钉死写法（甲）：结批校验与影子升正必须同一数据库事务；未结批时正式检定区零新增行。

本文件先以夹具「未结批却升正影子检进正式」复现事故场景，再逐项钉死：
  * 升正核 12-0 … 12-10：未结批影子不得进正式检定栏（11 个参数化核）；
  * 独核 12：影子与正式分栏，未结批升正时正式检定行数保持原值；
  * 同事务原子性：升正落库途中失败必须整体回滚，不得留下 formal 翻转；
  * 正向对照：机次补读数结批后，影子升正成功且只增一笔正式。
"""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SEED_FOREMAN = ("foreman", "rope-demo")
SEED_TWISTER = ("twister", "twist123")

# 种子夹具锚点：run 2 = RUN-2402 未结批（closed=0），reel 4 = REEL-2402-A 隶属 run 2；
# run 1 = RUN-2401 已结批，reel 2 = REEL-2401-B 隶属 run 1 且尚无正式检定。
OPEN_RUN_ID = 2
OPEN_REEL_ID = 4
CLOSED_RUN_ID = 1
CLOSED_REEL_ID = 2


def _fresh_env() -> tuple[str, Path, object]:
    tmp_dir = tempfile.mkdtemp(prefix="ry12_nc_")
    db_path = Path(tmp_dir) / "ry12_need_close.db"
    from backend.db import bootstrap

    conn = bootstrap(db_path)  # 显式隔离库，不依赖 ROPEYARD_DB 环境变量
    return tmp_dir, db_path, conn


def _file_formal_count(db_path: Path) -> int:
    c = sqlite3.connect(str(db_path))
    try:
        return int(c.execute("SELECT COUNT(*) FROM proof_tests WHERE is_shadow=0").fetchone()[0])
    finally:
        c.close()


def _file_shadow_row(db_path: Path, test_id: int) -> dict:
    c = sqlite3.connect(str(db_path))
    c.row_factory = sqlite3.Row
    try:
        row = c.execute("SELECT id,test_code,reel_id,run_id,is_shadow,status FROM proof_tests WHERE id=?", (test_id,)).fetchone()
        return dict(row) if row else {}
    finally:
        c.close()


@pytest.fixture()
def env():
    import app as app_module

    tmp_dir, db_path, conn = _fresh_env()
    old_conn = app_module._conn
    app_module._conn = conn  # 让路由与本测试共用同一隔离连接
    client = TestClient(app_module.app, raise_server_exceptions=False)
    with client:
        yield types.SimpleNamespace(
            app=app_module,
            client=client,
            conn=conn,
            db_path=db_path,
            tmp_dir=tmp_dir,
        )
    app_module._conn = old_conn
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass
    shutil.rmtree(tmp_dir, ignore_errors=True)


def _login(client: TestClient, user: str = SEED_FOREMAN[0], password: str = SEED_FOREMAN[1]) -> dict[str, str]:
    r = client.post("/api/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"X-Token": r.json()["token"]}


def _create_shadow(client: TestClient, headers: dict[str, str], code: str, reel_id: int,
                   break_kn: float = 42.3, elongation_pct: float = 11.5) -> dict:
    r = client.post(
        "/api/proof/tests",
        headers=headers,
        json={
            "test_code": code,
            "reel_id": reel_id,
            "break_kn": break_kn,
            "elongation_pct": elongation_pct,
            "mode": "shadow",
        },
    )
    assert r.status_code == 200, r.text
    return r.json()["item"]


def _promote(client: TestClient, headers: dict[str, str], test_id: int):
    return client.post(f"/api/proof/tests/{test_id}/promote", headers=headers)


def test_fixture_unclosed_shadow_promote_incident_reproduced(env):
    """夹具「未结批却升正影子检进正式」：先落影子，再尝试升正，事故必须被闸死。"""
    h = _login(env.client)
    run = env.conn.execute("SELECT id,run_code,closed,status FROM twist_runs WHERE id=?", (OPEN_RUN_ID,)).fetchone()
    assert int(run["closed"]) == 0  # 夹具前提：机次未结批

    before_formal = _file_formal_count(env.db_path)
    shadow = _create_shadow(env.client, h, "RY12-NC-REPRO-01", OPEN_REEL_ID)
    sid = int(shadow["id"])
    env.conn.commit()

    r = _promote(env.client, h, sid)
    assert r.status_code == 400, r.text
    assert "未结批" in r.json()["error"]

    after_formal = _file_formal_count(env.db_path)
    assert after_formal == before_formal, "未结批升正不得给正式检定区新增行（含翻转）"

    row = _file_shadow_row(env.db_path, sid)
    assert int(row["is_shadow"]) == 1 and row["status"] == "影子"
    reel = env.conn.execute("SELECT status FROM reels WHERE id=?", (OPEN_REEL_ID,)).fetchone()
    assert reel["status"] == "待检"
    audits = env.conn.execute(
        "SELECT COUNT(*) c FROM audit_log WHERE action='proof_promote' AND entity=?",
        ("RY12-NC-REPRO-01",),
    ).fetchone()["c"]
    assert audits == 0, "被拒升正不得写 proof_promote 审计"
    locks = env.conn.execute("SELECT COUNT(*) c FROM yard_locks WHERE lock_key=?", (f"twist-run:{OPEN_RUN_ID}",)).fetchone()["c"]
    assert locks == 0, "失败升正不得残留争用锁"


@pytest.mark.parametrize("check_no", [f"12-{i}" for i in range(11)])
def test_unclosed_shadow_never_enters_formal_column(env, check_no: str):
    """升正核 12-0 ~ 12-10：每条核都是同一钉点——未结批影子不得进正式检定栏。"""
    h = _login(env.client)
    code = f"RY12-NC-CHECK-{check_no}"
    before_formal = _file_formal_count(env.db_path)

    shadow = _create_shadow(env.client, h, code, OPEN_REEL_ID)
    sid = int(shadow["id"])
    env.conn.commit()

    r = _promote(env.client, h, sid)
    assert r.status_code == 400, f"[{check_no}] 未结批升正必须 400，实际 {r.status_code}: {r.text}"
    assert "未结批" in r.json()["error"], f"[{check_no}] 拒绝原因必须指向结批戳"

    # 独核口径：正式检定栏（is_shadow=0）行数保持攻击前原值
    assert _file_formal_count(env.db_path) == before_formal, f"[{check_no}] 正式检定行数被改动"

    desk = env.client.get("/api/proof/desk", headers=h).json()["data"]
    assert all(int(t["is_shadow"]) == 0 for t in desk["formal"]), f"[{check_no}] 正式栏混入影子"
    assert any(int(t["id"]) == sid and int(t["is_shadow"]) == 1 for t in desk["shadow"]), (
        f"[{check_no}] 影子必须仍在影子栏"
    )
    row = _file_shadow_row(env.db_path, sid)
    assert int(row["is_shadow"]) == 1, f"[{check_no}] 库内行被翻正"


def test_sole_check_12_columns_split_and_rowcount_untouched(env):
    """独核12：影子与正式分栏；未结批升正时正式检定行数保持原值。"""
    h = _login(env.client)
    before = _file_formal_count(env.db_path)
    s1 = _create_shadow(env.client, h, "RY12-SOLE-1", OPEN_REEL_ID)
    s2 = _create_shadow(env.client, h, "RY12-SOLE-2", OPEN_REEL_ID, break_kn=36.0, elongation_pct=13.0)
    env.conn.commit()

    for sid in (int(s1["id"]), int(s2["id"])):
        r = _promote(env.client, h, sid)
        assert r.status_code == 400 and "未结批" in r.json()["error"]

    desk = env.client.get("/api/proof/desk", headers=h).json()["data"]
    formal_ids = {int(t["id"]) for t in desk["formal"]}
    shadow_ids = {int(t["id"]) for t in desk["shadow"]}
    assert int(s1["id"]) in shadow_ids and int(s2["id"]) in shadow_ids
    assert int(s1["id"]) not in formal_ids and int(s2["id"]) not in formal_ids
    assert _file_formal_count(env.db_path) == before


def test_promote_rejects_run_stamp_chain_misalignment(env):
    """盯点深化：影子行自报 run_id 与卷盘所属机次错位时，以卷盘结批戳为权威拒绝升正。

    构造账实错位：reel 4 实属于未结批 run 2，影子行却挂已结批 run 1。
    旧实现只信 proof_tests.run_id 会把该影子升成正式（评审独立复现 C3）；
    甲口径要求卷盘—机次—检定三方对齐。
    """
    h = _login(env.client)
    before_formal = _file_formal_count(env.db_path)
    env.conn.execute(
        "INSERT INTO proof_tests(test_code,reel_id,run_id,break_kn,elongation_pct,grade,status,is_shadow,created_at,operator) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            "RY12-NC-MISMATCH-1", OPEN_REEL_ID, CLOSED_RUN_ID,
            45.0, 10.0, "一级", "影子", 1,
            "2026-12-03T00:00:00Z", "foreman",
        ),
    )
    env.conn.commit()
    sid = env.conn.execute("SELECT last_insert_rowid() AS i").fetchone()["i"]

    r = _promote(env.client, h, sid)
    assert r.status_code == 400, r.text
    assert "不一致" in r.json()["error"], r.json()
    assert _file_formal_count(env.db_path) == before_formal
    row = _file_shadow_row(env.db_path, sid)
    assert int(row["is_shadow"]) == 1 and row["status"] == "影子"

    # 台页联查同样以卷盘机次为准：错位行不得借 run1 的已结批戳显示可升正假绿
    desk = env.client.get("/api/proof/desk", headers=h).json()["data"]
    proj = next(t for t in desk["shadow"] if int(t["id"]) == sid)
    assert proj["can_promote"] is False
    assert int(proj["run_closed"]) == 0
    assert "未结批" in proj["promote_blocked"]


def test_promote_failure_midway_rolls_back_whole_transaction(env, monkeypatch):
    """甲·同一事务：升正落库途中审计写入失败，翻正必须整体回滚（红闸：旧实现无回滚）。"""
    from backend import audit_svc
    from backend.rules import RuleError

    real_write = audit_svc.write

    def _maybe_boom(conn, actor, action, entity, detail):
        # 只在升正审计写入处注入故障；影子落库等其它审计照常
        if action == "proof_promote":
            raise RuleError("注入审计失败：升正事务必须回滚")
        return real_write(conn, actor, action, entity, detail)

    monkeypatch.setattr(audit_svc, "write", _maybe_boom)

    h = _login(env.client)
    # 已结批机次 run1 的 reel2 影子：门禁通过，进入真实落库段
    shadow = _create_shadow(env.client, h, "RY12-NC-ROLLBACK-1", CLOSED_REEL_ID)
    sid = int(shadow["id"])
    env.conn.commit()
    before_formal = _file_formal_count(env.db_path)

    r = _promote(env.client, h, sid)
    assert r.status_code == 400, r.text
    assert "注入审计失败" in r.json()["error"]

    # 路由使用的同一连接不得残留未提交事务，更不得在同连接可见翻正
    assert env.app.conn().in_transaction is False, "失败升正事务必须回滚结束"
    same_conn_row = env.conn.execute(
        "SELECT is_shadow,status FROM proof_tests WHERE id=?", (sid,)
    ).fetchone()
    assert int(same_conn_row["is_shadow"]) == 1 and same_conn_row["status"] == "影子"
    assert _file_formal_count(env.db_path) == before_formal


def test_close_run_then_promote_shadow_succeeds_atomically(env):
    """正向链路：未结批机次补够两笔读数并结批（结批戳落库）后，影子升正成功且仅增一笔正式。"""
    from backend import twist_svc

    h = _login(env.client)
    shadow = _create_shadow(env.client, h, "RY12-NC-THEN-CLOSE-1", OPEN_REEL_ID)
    sid = int(shadow["id"])
    env.conn.commit()
    before_formal = _file_formal_count(env.db_path)

    # run2 种子仅有 1 笔读数，补一笔合规读数（目标 10.8 TPI）后方可结批
    twist_svc.add_reading(env.conn, OPEN_RUN_ID, 10.9, 115.0, "twister", "人工")
    env.conn.commit()
    closed = twist_svc.close_run(env.conn, OPEN_RUN_ID, "foreman")
    env.conn.commit()
    assert int(closed["closed"]) == 1 and closed["closed_at"]

    r = _promote(env.client, h, sid)
    assert r.status_code == 200, r.text
    item = r.json()["item"]
    assert int(item["is_shadow"]) == 0 and item["status"] == "正式"

    assert _file_formal_count(env.db_path) == before_formal + 1
    desk = env.client.get("/api/proof/desk", headers=h).json()["data"]
    assert any(int(t["id"]) == sid and int(t["is_shadow"]) == 0 for t in desk["formal"])
    assert not any(int(t["id"]) == sid for t in desk["shadow"])
    audit_n = env.conn.execute(
        "SELECT COUNT(*) c FROM audit_log WHERE action='proof_promote' AND entity=?",
        ("RY12-NC-THEN-CLOSE-1",),
    ).fetchone()["c"]
    assert audit_n == 1


def test_only_one_proof_promote_write_port_exists():
    """写口禁第三路：升正只允许走 /api/proof/tests/{id}/promote 与 proof_svc.promote_shadow。"""
    app_src = (ROOT / "app.py").read_text(encoding="utf-8")
    proof_src = (ROOT / "backend" / "proof_svc.py").read_text(encoding="utf-8")
    assert app_src.count("/api/proof/tests/{test_id}/promote") == 1
    assert app_src.count("proof_svc.promote_shadow(") == 1
    # 库内把 is_shadow 翻为 0 的 UPDATE 只允许出现在 promote_shadow 一处
    assert proof_src.count("UPDATE proof_tests SET is_shadow=0") == 1
