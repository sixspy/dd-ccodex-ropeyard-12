"""ropeyard-12 · 争用失败测：影子升正令牌并发双请求。

钉点：并发双请求打同一升正写口时，败方不得把任何 formal 行写入正式检定栏；
未结批攻击下正式检定行数保持攻击前原值；已结批同影争用恰一次升正成功。

本文件直接驱动规定脚本 scripts/race_ry_f12_promo.py：
  * test_race_engine_inprocess：以 importlib 加载脚本引擎，自起隔离 uvicorn + 临时库跑双请求；
  * test_race_script_cli_gate：以子进程运行脚本本体，退出码必须为 0。
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RACE_SCRIPT = ROOT / "scripts" / "race_ry_f12_promo.py"


def _load_race_module():
    spec = importlib.util.spec_from_file_location("race_ry_f12_promo_under_test", RACE_SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_race_script_file_present_and_double_request():
    assert RACE_SCRIPT.exists(), "必须交付并发双请求脚本 scripts/race_ry_f12_promo.py"
    src = RACE_SCRIPT.read_text(encoding="utf-8")
    assert "ThreadPoolExecutor" in src and "Barrier" in src, "脚本必须真正并发双请求"
    # 脚本只允许对唯一升正写口发 POST（f-string 中的 {test_id} 是脚本变量占位）
    assert src.count('"/api/proof/tests/{test_id}/promote"') == 1 or (
        "f\"{base_url}/api/proof/tests/{test_id}/promote\"" in src
    )
    assert "/api/proof/tests/" in src and "/promote" in src
    assert "fire_dual_promote" in src


def test_race_engine_unclosed_attack_keeps_formal_rowcount():
    mod = _load_race_module()
    report = mod.run_race()
    if not report["ok"]:
        pytest.fail("\n" + mod.format_report(report))

    a = report["scenarios"]["A_unclosed_dual_attack"]
    # 未结批双请求：两个令牌全部被闸死
    assert a["checks"]["both_rejected_4xx"]
    assert a["checks"]["no_success"]
    assert a["checks"]["both_carry_close_gate"]
    # 争用核心：败方（及锁赢家）都不得落 formal —— 正式行数保持攻击前原值
    assert a["formal_desk_before"] == a["formal_desk_after"]
    assert a["formal_file_before"] == a["formal_file_after"]
    assert a["formal_file_after"] == a["formal_file_before"]
    assert a["target_projection"] is not None
    assert a["target_projection"]["can_promote"] is False
    assert int(a["target_projection"]["run_closed"]) == 0
    assert a["checks"]["no_promote_audit"]
    assert a["checks"]["no_lock_residue"]
    # 每个请求都必须有明确 HTTP 结果（不得是连接异常吞掉）
    assert all(r["status"] in (400, 401, 403, 409) for r in a["results"])


def test_race_engine_closed_contention_exactly_one_winner():
    mod = _load_race_module()
    report = mod.run_race()
    assert report["ok"], "\n" + mod.format_report(report)
    b = report["scenarios"]["B_closed_token_contention"]
    assert b["checks"]["exactly_one_success"]
    assert b["checks"]["loser_rejected_4xx"]
    assert b["checks"]["winner_landed_in_formal_column"]
    assert b["checks"]["desk_formal_delta_exactly_one"]
    assert b["checks"]["file_formal_delta_exactly_one"]
    assert b["checks"]["exactly_one_promote_audit"]
    assert b["checks"]["locks_released"]


def test_race_script_cli_gate_exit_zero():
    proc = subprocess.run(
        [sys.executable, str(RACE_SCRIPT)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=240,
    )
    print(proc.stdout)
    if proc.returncode != 0:
        print("STDOUT:", proc.stdout)
        print("STDERR:", proc.stderr)
    assert proc.returncode == 0, f"race 脚本必须全绿退出，实际 {proc.returncode}"
    assert "ALL RACE INVARIANTS HOLD" in proc.stdout
