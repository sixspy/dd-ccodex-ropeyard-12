#!/usr/bin/env python3
"""ropeyard-12 · race_ry_f12_promo —— 影子破断检升正并发双请求争用脚本。

题号：ropeyard-12
能力主链：影子破断检升正必须机次已结批（结批戳）。
钉死写法（甲）：结批校验与影子升正必须在同一数据库事务内完成；
未结批时正式检定区保持零新增行。写口只有 POST /api/proof/tests/{id}/promote，
本脚本不触碰任何第三路写路径。

两个场景：
  A. 未结批攻击：种子未结批机次 RUN-2402(id=2) / 卷盘 REEL-2402-A(id=4) 上落一笔影子检，
     用 foreman / twister 两个令牌并发双请求升正。
     预期：两请求均被拒（4xx，结批门禁），正式检定行数保持攻击前原值，影子行不翻正。
  B. 令牌争用对照：已结批机次 RUN-2401(id=1) / 卷盘 REEL-2401-B(id=2) 上落一笔影子检，
     并发双请求升正同一影子。
     预期：恰一个请求 200 升正成功，败方被锁/重复门禁拒绝；正式行数仅 +1，
     proof_promote 审计恰一笔，争用锁全部释放。

用法：
  python scripts/race_ry_f12_promo.py                 # 自起隔离 uvicorn + 临时库
  python scripts/race_ry_f12_promo.py --base-url http://127.0.0.1:12840
  python scripts/race_ry_f12_promo.py --port 12852  # 自起服务端口
退出码：0 全部断言通过；1 争用 invariant 失败；2 脚本自身异常。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]


class RaceAssertionError_(AssertionError):
    """争用断言失败。"""


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def wait_health(base_url: str, timeout: float = 25.0) -> None:
    deadline = time.time() + timeout
    last: Exception | None = None
    while time.time() < deadline:
        try:
            r = httpx.get(base_url + "/api/health", timeout=2.0)
            if r.status_code == 200 and r.json().get("ok"):
                return
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.4)
    raise RuntimeError(f"服务健康检查超时: {base_url} last={last!r}")


def start_server(db_path: Path, port: int, log_path: Path) -> tuple[subprocess.Popen, Any, str]:
    env = dict(os.environ)
    env["ROPEYARD_DB"] = str(db_path)
    log_f = log_path.open("wb")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=str(ROOT),
        env=env,
        stdout=log_f,
        stderr=subprocess.STDOUT,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        wait_health(base_url)
    except Exception:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
        tail = log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
        log_f.close()
        raise RuntimeError(f"uvicorn 启动失败，日志尾部:\n{tail}")
    return proc, log_f, base_url


def stop_server(proc: subprocess.Popen | None, log_f: Any) -> None:
    if proc is not None:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    if log_f is not None:
        log_f.close()


def login(base_url: str, username: str, password: str) -> str:
    r = httpx.post(
        base_url + "/api/login",
        json={"username": username, "password": password},
        timeout=10.0,
    )
    if r.status_code != 200:
        raise RuntimeError(f"登录失败 {username}: {r.status_code} {r.text[:200]}")
    return str(r.json()["token"])


def auth_headers(token: str) -> dict[str, str]:
    return {"X-Token": token}


def create_shadow(
    base_url: str,
    headers: dict[str, str],
    code: str,
    reel_id: int,
    break_kn: float = 42.0,
    elongation_pct: float = 11.0,
) -> dict[str, Any]:
    r = httpx.post(
        base_url + "/api/proof/tests",
        headers=headers,
        json={
            "test_code": code,
            "reel_id": reel_id,
            "break_kn": break_kn,
            "elongation_pct": elongation_pct,
            "mode": "shadow",
        },
        timeout=15.0,
    )
    if r.status_code != 200:
        raise RuntimeError(f"影子检创建失败 {code}: {r.status_code} {r.text[:200]}")
    return dict(r.json()["item"])


def get_desk(base_url: str, headers: dict[str, str]) -> dict[str, Any]:
    r = httpx.get(base_url + "/api/proof/desk", headers=headers, timeout=10.0)
    r.raise_for_status()
    return dict(r.json()["data"])


def file_formal_count(db_path: Path | None) -> int | None:
    if db_path is None:
        return None
    conn = sqlite3.connect(str(db_path))
    try:
        return int(conn.execute("SELECT COUNT(*) FROM proof_tests WHERE is_shadow=0").fetchone()[0])
    finally:
        conn.close()


def file_audit_promotes(db_path: Path | None, code: str) -> list[dict[str, Any]]:
    if db_path is None:
        return []
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT actor, action, entity, detail FROM audit_log WHERE action='proof_promote' AND entity=?",
            (code,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def file_locks(db_path: Path | None) -> list[dict[str, Any]]:
    if db_path is None:
        return []
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT lock_key, holder, reason FROM yard_locks").fetchall()]
    finally:
        conn.close()


def api_audit_promotes(base_url: str, headers: dict[str, str], code: str) -> list[dict[str, Any]]:
    """--base-url 模式下经审计 API 取本单号的 proof_promote 记录。"""
    r = httpx.get(
        base_url + "/api/audit",
        headers=headers,
        params={"action": "proof_promote", "entity": code},
        timeout=10.0,
    )
    r.raise_for_status()
    items = r.json().get("items", [])
    return [dict(a) for a in items if a.get("action") == "proof_promote" and a.get("entity") == code]


def api_locks(base_url: str, headers: dict[str, str]) -> list[dict[str, Any]]:
    r = httpx.get(base_url + "/api/locks", headers=headers, timeout=10.0)
    r.raise_for_status()
    return [dict(x) for x in r.json().get("items", [])]


def collect_promote_audits(
    db_path: Path | None, base_url: str, headers: dict[str, str], code: str
) -> list[dict[str, Any]]:
    if db_path is not None:
        return file_audit_promotes(db_path, code)
    return api_audit_promotes(base_url, headers, code)


def collect_locks(
    db_path: Path | None, base_url: str, headers: dict[str, str]
) -> list[dict[str, Any]]:
    if db_path is not None:
        return file_locks(db_path)
    return api_locks(base_url, headers)


def fire_dual_promote(
    base_url: str,
    token_a: str,
    token_b: str,
    test_id: int,
) -> list[dict[str, Any]]:
    """两个令牌在同一屏障后并发打同一升正写口。"""
    barrier = threading.Barrier(2)

    def one(token: str, label: str) -> dict[str, Any]:
        headers = auth_headers(token)
        barrier.wait(timeout=10)
        started = time.time()
        try:
            resp = httpx.post(
                f"{base_url}/api/proof/tests/{test_id}/promote",
                headers=headers,
                timeout=20.0,
            )
            ctype = resp.headers.get("content-type", "")
            body: Any
            if "application/json" in ctype:
                body = resp.json()
            else:
                body = resp.text[:300]
            return {
                "label": label,
                "status": resp.status_code,
                "body": body,
                "elapsed_s": round(time.time() - started, 3),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "label": label,
                "status": -1,
                "body": repr(exc),
                "elapsed_s": round(time.time() - started, 3),
            }

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(one, token_a, "令牌A(foreman)"),
            pool.submit(one, token_b, "令牌B(twister)"),
        ]
        return [f.result() for f in futures]


def _error_text(result: dict[str, Any]) -> str:
    body = result.get("body")
    if isinstance(body, dict):
        return str(body.get("error") or body)
    return str(body)


def run_race(base_url: str | None = None, keep: bool = False) -> dict[str, Any]:
    """执行完整争用攻击，返回结构化报告；任何 invariant 破坏都抛 RaceAssertionError_。"""
    own_server = base_url is None
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    db_path: Path | None = None
    proc: subprocess.Popen | None = None
    log_f: Any = None
    if own_server:
        tmp_dir = tempfile.TemporaryDirectory(prefix="ry12_race_")
        db_path = Path(tmp_dir.name) / "race_ropeyard.db"
        port = free_port()
        log_path = Path(tmp_dir.name) / "uvicorn.log"
        proc, log_f, base_url = start_server(db_path, port, log_path)
    assert base_url is not None

    report: dict[str, Any] = {
        "issue": "ropeyard-12",
        "base_url": base_url,
        "db_path": str(db_path) if db_path else None,
        "ok": False,
        "scenarios": {},
    }
    try:
        token_fore = login(base_url, "foreman", "rope-demo")
        token_tw = login(base_url, "twister", "twist123")
        h_fore = auth_headers(token_fore)

        stamp = f"{int(time.time() * 1000) % 1_000_000}-{os.getpid()}"

        # ---------- 场景 A：未结批影子检双请求升正 ----------
        code_a = f"RY12-RACE-OPEN-{stamp}"
        shadow_a = create_shadow(base_url, h_fore, code_a, reel_id=4)  # reel4 -> run2 未结批
        sid_a = int(shadow_a["id"])
        desk_before_a = get_desk(base_url, h_fore)
        formal_desk_before_a = len(desk_before_a["formal"])
        formal_file_before_a = file_formal_count(db_path)
        results_a = fire_dual_promote(base_url, token_fore, token_tw, sid_a)
        time.sleep(0.25)
        desk_after_a = get_desk(base_url, h_fore)
        formal_desk_after_a = len(desk_after_a["formal"])
        formal_file_after_a = file_formal_count(db_path)
        target_a = next(
            (t for t in desk_after_a["shadow"] if int(t["id"]) == sid_a),
            None,
        )
        audits_a = collect_promote_audits(db_path, base_url, h_fore, code_a)
        locks_a = collect_locks(db_path, base_url, h_fore)

        checks_a: dict[str, bool] = {}
        checks_a["both_rejected_4xx"] = all(int(r["status"]) == 400 for r in results_a)
        checks_a["both_carry_close_gate"] = all(
            "未结批" in _error_text(r) or "锁被占用" in _error_text(r) for r in results_a
        )
        checks_a["no_success"] = all(int(r["status"]) != 200 for r in results_a)
        checks_a["desk_formal_rowcount_preserved"] = (
            formal_desk_after_a == formal_desk_before_a
        )
        checks_a["file_formal_rowcount_preserved"] = (
            formal_file_before_a is None or formal_file_after_a == formal_file_before_a
        )
        checks_a["shadow_still_in_shadow_column"] = target_a is not None
        checks_a["shadow_projection_not_promotable"] = (
            target_a is not None and target_a.get("can_promote") is False
            and int(target_a.get("run_closed") or 0) == 0
        )
        checks_a["no_promote_audit"] = len(audits_a) == 0
        checks_a["no_lock_residue"] = len(locks_a) == 0

        scenario_a = {
            "code": code_a,
            "shadow_id": sid_a,
            "results": results_a,
            "formal_desk_before": formal_desk_before_a,
            "formal_desk_after": formal_desk_after_a,
            "formal_file_before": formal_file_before_a,
            "formal_file_after": formal_file_after_a,
            "target_projection": target_a,
            "promote_audits": audits_a,
            "locks": locks_a,
            "checks": checks_a,
            "passed": all(checks_a.values()),
        }
        report["scenarios"]["A_unclosed_dual_attack"] = scenario_a

        # ---------- 场景 B：已结批同影双升正（令牌败方对照） ----------
        code_b = f"RY12-RACE-CLOSED-{stamp}"
        shadow_b = create_shadow(base_url, h_fore, code_b, reel_id=2)  # reel2 -> run1 已结批
        sid_b = int(shadow_b["id"])
        desk_before_b = get_desk(base_url, h_fore)
        formal_desk_before_b = len(desk_before_b["formal"])
        formal_file_before_b = file_formal_count(db_path)
        results_b = fire_dual_promote(base_url, token_fore, token_tw, sid_b)
        time.sleep(0.35)
        desk_after_b = get_desk(base_url, h_fore)
        formal_desk_after_b = len(desk_after_b["formal"])
        formal_file_after_b = file_formal_count(db_path)
        target_b_formal = next(
            (t for t in desk_after_b["formal"] if int(t["id"]) == sid_b),
            None,
        )
        target_b_shadow = next(
            (t for t in desk_after_b["shadow"] if int(t["id"]) == sid_b),
            None,
        )
        audits_b = collect_promote_audits(db_path, base_url, h_fore, code_b)
        locks_b = collect_locks(db_path, base_url, h_fore)
        statuses_b = sorted(int(r["status"]) for r in results_b)

        checks_b: dict[str, bool] = {}
        checks_b["exactly_one_success"] = statuses_b.count(200) == 1
        checks_b["loser_rejected_4xx"] = any(int(r["status"]) == 400 for r in results_b)
        checks_b["winner_landed_in_formal_column"] = (
            target_b_formal is not None and target_b_shadow is None
            and int(target_b_formal.get("is_shadow", 1)) == 0
        )
        checks_b["desk_formal_delta_exactly_one"] = (
            formal_desk_after_b == formal_desk_before_b + 1
        )
        checks_b["file_formal_delta_exactly_one"] = (
            formal_file_before_b is None
            or formal_file_after_b == formal_file_before_b + 1
        )
        checks_b["exactly_one_promote_audit"] = len(audits_b) == 1
        checks_b["locks_released"] = len(locks_b) == 0

        scenario_b = {
            "code": code_b,
            "shadow_id": sid_b,
            "results": results_b,
            "statuses": statuses_b,
            "formal_desk_before": formal_desk_before_b,
            "formal_desk_after": formal_desk_after_b,
            "formal_file_before": formal_file_before_b,
            "formal_file_after": formal_file_after_b,
            "target_formal": target_b_formal,
            "promote_audits": audits_b,
            "locks": locks_b,
            "checks": checks_b,
            "passed": all(checks_b.values()),
        }
        report["scenarios"]["B_closed_token_contention"] = scenario_b

        report["ok"] = bool(scenario_a["passed"] and scenario_b["passed"])
        return report
    finally:
        if own_server and not keep:
            stop_server(proc, log_f)
            if tmp_dir is not None:
                import shutil

                shutil.rmtree(tmp_dir.name, ignore_errors=True)
        elif own_server:
            # keep：保留临时目录与服务由调用方处理；这里仅关闭日志句柄
            if log_f is not None:
                log_f.close()


def format_report(report: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("=" * 72)
    lines.append("ropeyard-12 · 影子升正并发双请求争用报告")
    lines.append(f"base_url = {report['base_url']}")
    if report.get("db_path"):
        lines.append(f"db       = {report['db_path']}")
    for key, title in (
        ("A_unclosed_dual_attack", "场景A 未结批双请求升正（必须零升正）"),
        ("B_closed_token_contention", "场景B 已结批同影令牌争用（必须恰一次）"),
    ):
        sc = report["scenarios"][key]
        lines.append("-" * 72)
        lines.append(title)
        lines.append(f"  code={sc['code']} shadow_id={sc['shadow_id']}")
        for r in sc["results"]:
            body = r["body"]
            body_s = json.dumps(body, ensure_ascii=False) if isinstance(body, dict) else str(body)
            lines.append(f"  [{r['label']}] HTTP {r['status']} {r['elapsed_s']}s :: {body_s[:160]}")
        for name, ok in sc["checks"].items():
            lines.append(f"  {'PASS' if ok else 'FAIL'}  {name}")
        if "formal_desk_before" in sc:
            lines.append(
                f"  formal rows desk {sc['formal_desk_before']} -> {sc['formal_desk_after']}"
                f" | file {sc['formal_file_before']} -> {sc['formal_file_after']}"
            )
        if sc.get("promote_audits") is not None:
            lines.append(f"  proof_promote audits: {len(sc['promote_audits'])} -> {sc['promote_audits']}")
        if sc.get("locks") is not None:
            lines.append(f"  residual locks: {sc['locks']}")
    lines.append("=" * 72)
    lines.append("VERDICT: " + ("ALL RACE INVARIANTS HOLD ✅" if report["ok"] else "RACE GATE RED ❌"))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ropeyard-12 影子升正并发双请求争用脚本")
    parser.add_argument("--base-url", default=None, help="已运行服务地址；缺省自起隔离 uvicorn")
    parser.add_argument("--keep", action="store_true", help="自起服务时保留临时库/日志目录")
    args = parser.parse_args(argv)
    try:
        report = run_race(base_url=args.base_url, keep=args.keep)
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        print("RACE SCRIPT ERROR ❌", file=sys.stderr)
        return 2
    print(format_report(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
