"""排队抢锁 · 红测甲：时锁表同提案双行正式并存必须被锁死。

失败测甲的定义（本枪交班口径）：同提案两行 `queued` 正式时锁并存即见红。
另含两条同案旁证：

- ``test_alpha_proposal_scoped``：换一个提案号仍可入队，证明互斥只按提案号收窄，
  不是整表串行化的假绿。
- ``test_alpha_stale_gate_does_not_double_write``：同 holder 的幽灵闸不得让资源闸
  空转成「已持有」；正式表才是唯一事实来源，入队仍须只剩一笔正式行。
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

DB = ROOT / "data" / "test_enq_write.db"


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


def _login(client, user="admin", password="admin123"):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _active_rows(proposal_id: int):
    with dbmod.connect() as conn:
        return conn.execute(
            "SELECT id, code, status FROM timelock_queue "
            "WHERE proposal_id=? AND status IN ('queued','ready') ORDER BY id",
            (proposal_id,),
        ).fetchall()


def _gates(proposal_id: int):
    with dbmod.connect() as conn:
        return conn.execute(
            "SELECT resource_key, holder FROM resource_locks WHERE resource_key=?",
            (f"timelock-enqueue:{proposal_id}",),
        ).fetchall()


def _unique_code(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def test_alpha_single_official_row(client):
    h = _login(client)
    # 种子 PROP-PASSED id=2；种子库内该提案尚无活跃时锁
    first = _unique_code("TL-ALPHA")
    r1 = client.post(
        "/api/timelock/enqueue",
        headers=h,
        json={"code": first, "proposal_id": 2, "note": "甲路首笔"},
    )
    assert r1.status_code == 200, r1.text
    assert r1.json()["status"] == "queued"

    r2 = client.post(
        "/api/timelock/enqueue",
        headers=h,
        json={"code": _unique_code("TL-ALPHA"), "proposal_id": 2, "note": "甲路重复"},
    )
    assert r2.status_code == 409, f"同提案第二笔正式时锁被放行：{r2.status_code} {r2.text}"

    rows = _active_rows(2)
    assert len(rows) == 1, f"正式时锁表出现双行：{[dict(r) for r in rows]}"
    assert rows[0]["code"] == first

    prop = client.get("/api/proposals/2", headers=h).json()
    assert prop["status"] == "queued"


def test_alpha_proposal_scoped(client):
    h = _login(client)
    # 另造一个过会提案，证明互斥只按提案号收窄
    snap = client.post(
        "/api/snapshots",
        headers=h,
        json={"code": _unique_code("SNAP-ALPHA"), "council_id": 1, "block_label": "alpha-scope"},
    ).json()
    client.post(f"/api/snapshots/{snap['id']}/freeze", headers=h)
    prop = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": _unique_code("PROP-ALPHA"),
            "council_id": 1,
            "title": "甲路旁证提案",
            "body": "用于验证锁按提案号收窄",
            "calldata_digest": "cd_alpha_scope",
        },
    ).json()
    client.post(
        f"/api/proposals/{prop['id']}/publish",
        headers=h,
        json={"snapshot_id": snap["id"], "voting_secs": 60},
    )
    with dbmod.connect() as conn:
        conn.execute("UPDATE proposals SET status='passed' WHERE id=?", (prop["id"],))
        conn.commit()

    r = client.post(
        "/api/timelock/enqueue",
        headers=h,
        json={"code": _unique_code("TL-ALPHA-SCOPE"), "proposal_id": prop["id"], "note": "旁证"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "queued"
    assert len(_active_rows(prop["id"])) == 1


def test_alpha_stale_gate_does_not_double_write(client):
    h = _login(client)
    with dbmod.connect() as conn:
        conn.execute("UPDATE proposals SET status='passed' WHERE id=2")
        conn.execute("DELETE FROM timelock_queue WHERE proposal_id=2")
        conn.execute("DELETE FROM resource_locks WHERE resource_key=?", ("timelock-enqueue:2",))
        # 前一路会话留下的幽灵闸：同 holder，正式表却无对应行
        conn.execute(
            "INSERT INTO resource_locks(resource_key,holder,reason,created_at) VALUES(?,?,?,?)",
            ("timelock-enqueue:2", "admin#deadbeef", "幽灵闸", 1.0),
        )
        conn.commit()

    r = client.post(
        "/api/timelock/enqueue",
        headers=h,
        json={"code": _unique_code("TL-ALPHA-GHOST"), "proposal_id": 2, "note": "幽灵闸下入队"},
    )
    assert r.status_code == 200, f"幽灵闸把资源闸空转：{r.status_code} {r.text}"
    rows = _active_rows(2)
    assert len(rows) == 1, f"幽灵闸下出现双行：{[dict(r) for r in rows]}"
    assert len([x for x in _gates(2)]) == 1, "幽灵闸未被接管而残留"


def test_alpha_cancel_releases_gate(client):
    h = _login(client)
    # 上一测留下的提案 2 活跃行：取消后资源闸须同事务摘除，不留孤儿闸
    with dbmod.connect() as conn:
        row = conn.execute(
            "SELECT id FROM timelock_queue WHERE proposal_id=2 AND status IN ('queued','ready')"
        ).fetchone()
    assert row is not None, "前提被破坏：提案 2 无活跃时锁"
    r = client.post(f"/api/timelock/{row['id']}/cancel", headers=h)
    assert r.status_code == 200, r.text

    assert _active_rows(2) == [], "取消后仍有活跃正式行"
    assert _gates(2) == [], "取消后资源闸残留，两表不同册"
    with dbmod.connect() as conn:
        integrity = dbmod.timelock_integrity(conn)
    assert integrity["orphan_gates"] == [], f"出现孤儿资源闸：{integrity}"
