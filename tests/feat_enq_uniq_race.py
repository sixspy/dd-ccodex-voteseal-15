"""排队抢锁 · 红测丙：两路会话同时抢「同提案入队互斥」不得双成。

失败测丙的定义（本枪交班口径）：两路会话对同一过会提案同时 enqueue，
若无锁双成（两笔 200 且正式表双行），即见红。

测法：把 winner 的第一笔入队事务拖长（在事务内 audit 处停 0.6s），
等它进入写事务后再放第二路会话进来，制造确定性的重叠窗口。
"""
from __future__ import annotations

import os
import pathlib
import sys
import threading
import uuid

import pytest
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "backend"))

import db as dbmod  # noqa: E402

from app import app  # noqa: E402
import timelock_svc  # noqa: E402

DB = ROOT / "data" / "test_enq_race.db"


@pytest.fixture(scope="module")
def client():
    old = dbmod.DB_PATH
    dbmod.DB_PATH = DB
    if DB.exists():
        DB.unlink()
    dbmod.init_db()
    with TestClient(app) as c:
        yield c
    dbmod.DB_PATH = old


def _login(client, user):
    password = {"admin": "admin123", "delegate": "delegate123"}[user]
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}, r.json()


def _winner_in_tx(monkeypatch):
    real_audit = timelock_svc.audit
    entered = threading.Event()

    def slow_audit(conn, actor, action, target, detail):
        if action == "timelock.enqueue":
            entered.set()
            if not getattr(slow_audit, "slept", False):
                slow_audit.slept = True
                import time

                time.sleep(0.6)
        return real_audit(conn, actor, action, target, detail)

    monkeypatch.setattr(timelock_svc, "audit", slow_audit)
    return entered


def test_gamma_concurrent_enqueue_single_winner(client, monkeypatch):
    h_admin, u_admin = _login(client, "admin")
    h_delegate, u_delegate = _login(client, "delegate")
    entered = _winner_in_tx(monkeypatch)

    tag = uuid.uuid4().hex[:8]
    results: dict[str, tuple[int, dict]] = {}

    def fire(name, headers, code):
        r = client.post(
            "/api/timelock/enqueue",
            headers=headers,
            json={"code": code, "proposal_id": 2, "note": name},
        )
        try:
            payload = r.json()
        except Exception:  # noqa: BLE001
            payload = {"detail": r.text}
        results[name] = (r.status_code, payload)

    a = threading.Thread(target=fire, args=("A", h_admin, f"TL-GAMMA-A-{tag}"))
    a.start()
    assert entered.wait(5), "winner 未进入写事务，测法失效"
    b = threading.Thread(target=fire, args=("B", h_delegate, f"TL-GAMMA-B-{tag}"))
    b.start()
    a.join(15)
    b.join(15)
    assert not a.is_alive() and not b.is_alive(), "两路会话有一路未在时限内收口"

    codes = {name: status for name, (status, _) in results.items()}
    winners = [n for n, s in codes.items() if s == 200]
    losers = [n for n, s in codes.items() if s == 409]
    assert len(winners) == 1, f"无锁双成或全灭：{codes} / {results}"
    assert len(losers) == 1, f"落败会话未按 409 整笔拒写：{codes} / {results}"

    with dbmod.connect() as conn:
        active = conn.execute(
            "SELECT id, code FROM timelock_queue WHERE proposal_id=2 AND status IN ('queued','ready')"
        ).fetchall()
        assert len(active) == 1, f"正式时锁表双行：{[dict(r) for r in active]}"
        prop = conn.execute("SELECT status FROM proposals WHERE id=2").fetchone()
        assert prop["status"] == "queued"

        traces = conn.execute(
            "SELECT * FROM enqueue_contention WHERE proposal_id=2 ORDER BY id DESC"
        ).fetchall()
        assert len(traces) == 1, f"争用痕迹应恰一笔：{[dict(t) for t in traces]}"
        trace = dict(traces[0])
        loser_name = losers[0]
        loser_user = u_admin if loser_name == "A" else u_delegate
        assert trace["attempt_code"] == f"TL-GAMMA-{loser_name}-{tag}"
        assert trace["actor"].startswith(loser_user["username"] + "#"), (
            f"争用痕迹未记录落败会话标识：{trace}"
        )
        assert trace["holder"].startswith(
            (u_admin["username"] if loser_name == "B" else u_delegate["username"]) + "#"
        ), f"争用痕迹未记录持锁会话标识：{trace}"

    # 落败会话正式计数不得增加：该提案正式表仅一笔，总览与水位均无重复
    dash = client.get("/api/dashboard", headers=h_admin).json()
    assert dash["timelock_duplicates"] == 0
    assert dash["enqueue_gate_gap"] == 0
    assert dash["enqueue_contention"] == 1
    water = client.get("/api/reports/timelock-waterline", headers=h_admin).json()
    assert water["duplicate_proposals"] == []
    assert water["gates_missing"] == [] and water["orphan_gates"] == []
    assert water["contention"][0]["proposal_id"] == 2
    assert water["contention"][0]["c"] == 1

    # 争用痕迹页可查，且点名提案号 / 锁名 / 两路会话
    traces_api = client.get("/api/timelock/contention", headers=h_admin).json()
    assert len(traces_api) == 1
    row = traces_api[0]
    assert row["proposal_id"] == 2
    assert row["lock_key"] == "timelock-enqueue:2"
    assert "#" in row["actor"] and "#" in row["holder"]
