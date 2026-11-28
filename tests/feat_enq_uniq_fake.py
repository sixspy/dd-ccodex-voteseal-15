"""排队抢锁 · 红测乙：时锁页不得把双入队伪装成单队列合规。

失败测乙的定义（本枪交班口径）：正式表里同提案两行 `queued` 并存时，
`GET /api/timelock` 若原样返回两行、且不带任何同提案重复标记，即见红。
判据必须落在服务端响应上，改页角标闪烁不算数。
"""
from __future__ import annotations

import os
import pathlib
import sys
import uuid

import pytest
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "backend"))

import db as dbmod  # noqa: E402

from app import app  # noqa: E402

DB = ROOT / "data" / "test_enq_fake.db"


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


def _login(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_beta_fake_green_is_red(client):
    h = _login(client)
    # 模拟缺闸时期落库的历史脏数据：先摘掉后来补的库级唯一索引
    with dbmod.connect() as conn:
        conn.execute("DROP INDEX IF EXISTS ux_timelock_active")
        tag = uuid.uuid4().hex[:8]
        cur = conn.execute(
            "INSERT INTO timelock_queue(code,proposal_id,council_id,status,eta_at,queued_at,note) "
            "VALUES(?,?,?,?,?,?,?)",
            (f"TL-FAKE-A-{tag}", 4, 1, "queued", 9_999_999_999.0, 1.0, "种入甲"),
        )
        conn.execute(
            "INSERT INTO timelock_queue(code,proposal_id,council_id,status,eta_at,queued_at,note) "
            "VALUES(?,?,?,?,?,?,?)",
            (f"TL-FAKE-B-{tag}", 4, 1, "queued", 9_999_999_999.0, 1.0, "种入乙"),
        )
        conn.commit()
        first_id = cur.lastrowid

    rows = client.get("/api/timelock", headers=h).json()
    seeded = [r for r in rows if r["id"] in (first_id, first_id + 1)]
    assert len(seeded) == 2, "前提被破坏：种入双行没有读回两行"
    for r in seeded:
        assert r.get("duplicate") is True, (
            f"时锁页把双入队当成单队列合规：id={r['id']} 无 duplicate 标记 -> {r}"
        )


def test_beta_waterline_and_dashboard_are_cross_checkable(client):
    h = _login(client)
    water = client.get("/api/reports/timelock-waterline", headers=h).json()
    dup = water.get("duplicate_proposals") or []
    assert any(item["proposal_id"] == 4 and item["count"] >= 2 for item in dup), (
        f"时锁水位未点名提案 4 的双行：{water}"
    )

    dash = client.get("/api/dashboard", headers=h).json()
    assert dash.get("timelock_duplicates") == len(dup), (
        f"总览计数与正式表不同册：{dash.get('timelock_duplicates')} vs {len(dup)}"
    )
    # 资源闸与正式表须同册可核
    assert "enqueue_gate_gap" in dash, f"总览缺资源闸/正式表对账字段：{dash}"
