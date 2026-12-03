"""ropeyard-12 · 失败测乙：破断检台页不得把未结批影子映成「可升正」假绿。

盯点有两处且必须同时落：
  1. 数据源 /api/proof/desk 必须随影子行联查捻绳机次结批戳，给出 can_promote /
     run_closed / promote_blocked 真值；未结批影子 can_promote 必须为 False。
  2. 破断检台页 proof_desk.js 的升正按钮必须按该投影结构性禁用/标注，
     而不是对所有影子恒亮可点（禁止只改按钮文案）。

只改一处校验不算修复：写口（ry_f12_promo_need_close）与假绿联查（本文件）分落，
本文件同时钉 API 契约与前端结构。
"""
from __future__ import annotations

import re
import shutil
import tempfile
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
PROOF_DESK_JS = ROOT / "frontend" / "js" / "views" / "proof_desk.js"

OPEN_REEL_ID = 4   # RUN-2402 未结批
CLOSED_REEL_ID = 2  # RUN-2401 已结批且无正式检


@pytest.fixture()
def env():
    import app as app_module
    tmp_dir = tempfile.mkdtemp(prefix="ry12_mirage_")
    db_path = Path(tmp_dir) / "ry12_mirage.db"
    from backend.db import bootstrap

    conn = bootstrap(db_path)  # 显式隔离库，不依赖 ROPEYARD_DB 环境变量
    old_conn = app_module._conn
    app_module._conn = conn
    client = TestClient(app_module.app, raise_server_exceptions=False)
    with client:
        yield types.SimpleNamespace(app=app_module, client=client, conn=conn, db_path=db_path)
    app_module._conn = old_conn
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass
    shutil.rmtree(tmp_dir, ignore_errors=True)


def _login(client: TestClient) -> dict[str, str]:
    r = client.post("/api/login", json={"username": "foreman", "password": "rope-demo"})
    assert r.status_code == 200, r.text
    return {"X-Token": r.json()["token"]}


def _shadow(client: TestClient, h: dict[str, str], code: str, reel_id: int) -> dict:
    r = client.post(
        "/api/proof/tests",
        headers=h,
        json={
            "test_code": code,
            "reel_id": reel_id,
            "break_kn": 41.0,
            "elongation_pct": 11.0,
            "mode": "shadow",
        },
    )
    assert r.status_code == 200, r.text
    return r.json()["item"]


def test_desk_projects_close_stamp_for_every_shadow(env):
    """desk 影子行必须带结批戳联查字段，且未结批 = 不可升正。"""
    h = _login(env.client)
    open_shadow = _shadow(env.client, h, "RY12-MIRAGE-OPEN-1", OPEN_REEL_ID)
    closed_shadow = _shadow(env.client, h, "RY12-MIRAGE-CLOSED-1", CLOSED_REEL_ID)
    env.conn.commit()

    desk = env.client.get("/api/proof/desk", headers=h).json()["data"]
    by_id = {int(t["id"]): t for t in desk["shadow"]}

    open_row = by_id[int(open_shadow["id"])]
    assert "run_closed" in open_row and "can_promote" in open_row and "promote_blocked" in open_row
    assert int(open_row["run_closed"]) == 0
    assert open_row["can_promote"] is False
    assert "未结批" in open_row["promote_blocked"]

    closed_row = by_id[int(closed_shadow["id"])]
    assert int(closed_row["run_closed"]) == 1
    assert closed_row["can_promote"] is True
    assert not closed_row["promote_blocked"]


def test_unclosed_shadow_is_fake_green_in_page_payload(env):
    """失败测乙核心：未结批影子在台页数据源里不得被映成可升正假绿。"""
    h = _login(env.client)
    _shadow(env.client, h, "RY12-MIRAGE-FAKEGREEN-1", OPEN_REEL_ID)
    env.conn.commit()
    desk = env.client.get("/api/proof/desk", headers=h).json()["data"]
    open_rows = [t for t in desk["shadow"] if int(t["reel_id"]) == OPEN_REEL_ID]
    assert open_rows, "夹具应存在挂在未结批机次卷盘上的影子"
    for t in open_rows:
        assert t["can_promote"] is False, "未结批影子不得给台页可升正真值"
        assert t["promote_blocked"], "必须回传拦截原因供台页显红"


def test_shadow_becomes_promotable_only_after_close_stamp(env):
    """结批戳落库后，同一影子的台页投影才翻为可升正（联查随库实时变化）。"""
    from backend import twist_svc

    h = _login(env.client)
    shadow = _shadow(env.client, h, "RY12-MIRAGE-OPEN-THEN-CLOSE", OPEN_REEL_ID)
    sid = int(shadow["id"])
    env.conn.commit()

    desk = env.client.get("/api/proof/desk", headers=h).json()["data"]
    row = next(t for t in desk["shadow"] if int(t["id"]) == sid)
    assert row["can_promote"] is False

    twist_svc.add_reading(env.conn, 2, 10.8, 112.0, "twister", "人工")
    env.conn.commit()
    twist_svc.close_run(env.conn, 2, "foreman")
    env.conn.commit()

    desk = env.client.get("/api/proof/desk", headers=h).json()["data"]
    row = next(t for t in desk["shadow"] if int(t["id"]) == sid)
    assert int(row["run_closed"]) == 1 and row["can_promote"] is True


def test_proof_desk_page_gates_promote_button_structurally():
    """前端结构契约：升正按钮必须由 can_promote/promote_blocked 驱动禁用与标注。

    防止「只改升正按钮文案」式假修复：这里检查按钮标签本身的禁用绑定与原因渲染。
    """
    src = PROOF_DESK_JS.read_text(encoding="utf-8")
    assert "can_promote" in src, "台页必须消费 desk 的 can_promote 联查字段"
    assert "promote_blocked" in src, "台页必须渲染结批拦截原因"

    # 抽出所有升正按钮标签（含属性），必须存在由 can_promote 控制的禁用绑定
    button_tags = re.findall(r"<button\b[^>]*>升正</button>", src, flags=re.S)
    assert button_tags, "影子草案表必须保留升正按钮（写口仍在，只是被门禁）"
    gated = [b for b in button_tags if "promote(t.id)" in b and ":disabled" in b and "can_promote" in b]
    assert gated, "升正按钮必须 :disabled 绑定 can_promote，禁止恒亮可点"
    # 拦截原因必须在模板中按未结批条件渲染（显红而非仅换文案）
    assert re.search(r"v-if=\"[^\"]*!t\.can_promote[^\"]*\"", src), "未结批行必须条件渲染拦截标记"
    assert "未结批" in src, "台页必须出现未结批拦截文案"


def test_proof_desk_asset_served_and_syntax_valid():
    """台页资产可由服务静态挂载读取，且 JS 语法合法（node --check 可用时）。"""
    import shutil as _shutil
    import subprocess

    assert PROOF_DESK_JS.exists()
    node = _shutil.which("node")
    if node:
        proc = subprocess.run(
            [node, "--check", str(PROOF_DESK_JS)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"proof_desk.js 语法错误: {proc.stderr}"
