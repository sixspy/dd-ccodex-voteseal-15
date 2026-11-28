#!/usr/bin/env python3
"""排队抢锁对打命令行：race_enq_unique。

两路会话对同一过会提案同时 enqueue，验证：
  - 只许一路成功，另一路 409 整笔拒写；
  - 正式时锁表同提案仅一笔；
  - 落败会话只留争用痕迹，正式计数不增。

用法：python scripts/race_enq_unique.py [--proposal-id 2] [--rounds 20]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402
import timelock_svc  # noqa: E402
from app import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

DB = ROOT / "data" / "race_enq_unique.db"
SESSIONS = (("admin", "admin123"), ("delegate", "delegate123"))


def _login(client, user, password):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    r.raise_for_status()
    token = r.json()["token"]
    return {"Authorization": f"Bearer {token}"}, f"{user}#{token[:8]}"


def _reset(conn, proposal_id: int) -> None:
    conn.execute(
        "DELETE FROM timelock_queue WHERE proposal_id=? AND status IN ('queued','ready')",
        (proposal_id,),
    )
    conn.execute(
        "DELETE FROM resource_locks WHERE resource_key=?", (f"timelock-enqueue:{proposal_id}",)
    )
    conn.execute("UPDATE proposals SET status='passed' WHERE id=?", (proposal_id,))
    conn.commit()


class _SlowWinnerAudit:
    """把 winner 的写事务拖长，制造确定性的两路重叠窗口。"""

    def __init__(self, delay: float):
        self.real = timelock_svc.audit
        self.delay = delay
        self.entered = threading.Event()

    def __enter__(self):
        timelock_svc.audit = self._slow
        return self

    def __exit__(self, *exc):
        timelock_svc.audit = self.real
        return False

    def _slow(self, conn, actor, action, target, detail):
        if action == "timelock.enqueue" and not self.entered.is_set():
            self.entered.set()
            time.sleep(self.delay)
        return self.real(conn, actor, action, target, detail)


def race_once(client, proposal_id: int, round_no: int) -> dict:
    # 逐年轮换先到会话，两路都可能成为 winner / loser
    first, second = SESSIONS[round_no % 2], SESSIONS[(round_no + 1) % 2]
    h_first, sid_first = _login(client, *first)
    h_second, sid_second = _login(client, *second)
    sids = {"first": sid_first, "second": sid_second}
    with dbmod.connect() as conn:
        _reset(conn, proposal_id)

    tag = uuid.uuid4().hex[:8]
    out: dict[str, int] = {}

    def fire(name, headers):
        r = client.post(
            "/api/timelock/enqueue",
            headers=headers,
            json={"code": f"RACE-{tag}-{name}", "proposal_id": proposal_id, "note": name},
        )
        out[name] = r.status_code

    with _SlowWinnerAudit(0.25) as slow:
        a = threading.Thread(target=fire, args=("first", h_first))
        a.start()
        overlapped = slow.entered.wait(5)
        b = threading.Thread(target=fire, args=("second", h_second))
        b.start()
        a.join(20)
        b.join(20)

    with dbmod.connect() as conn:
        active = conn.execute(
            "SELECT COUNT(*) c FROM timelock_queue WHERE proposal_id=? "
            "AND status IN ('queued','ready')",
            (proposal_id,),
        ).fetchone()["c"]
        traces = conn.execute(
            "SELECT attempt_code, actor, holder FROM enqueue_contention "
            "WHERE proposal_id=? AND attempt_code LIKE ?",
            (proposal_id, f"RACE-{tag}-%"),
        ).fetchall()

    codes = sorted(out.values())
    ok = codes == [200, 409] and active == 1 and len(traces) == 1 and overlapped
    return {
        "round": round_no,
        "overlapped": overlapped,
        "codes": out,
        "sessions": sids,
        "active_rows": active,
        "contentions": len(traces),
        "trace": dict(traces[0]) if traces else None,
        "ok": ok,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="同提案并发入队互斥对打")
    ap.add_argument("--proposal-id", type=int, default=2)
    ap.add_argument("--rounds", type=int, default=20)
    args = ap.parse_args()

    old = dbmod.DB_PATH
    dbmod.DB_PATH = DB
    if DB.exists():
        DB.unlink()
    dbmod.init_db()
    failures = 0
    try:
        with TestClient(app) as client:
            for i in range(1, args.rounds + 1):
                res = race_once(client, args.proposal_id, i)
                mark = "OK " if res["ok"] else "BAD"
                win = next((k for k, v in res["codes"].items() if v == 200), "-")
                lose = next((k for k, v in res["codes"].items() if v == 409), "-")
                win_sid = res["sessions"].get(win, "-")
                lose_sid = res["sessions"].get(lose, "-")
                print(
                    f"[{mark}] round {i} · 提案 {args.proposal_id} · "
                    f"锁名 timelock-enqueue:{args.proposal_id} · "
                    f"胜 {win_sid} · 败 {lose_sid} · "
                    f"active={res['active_rows']} traces={res['contentions']} "
                    f"overlap={res['overlapped']}"
                )
                if not res["ok"]:
                    failures += 1
                    print("   detail:", json.dumps(res, ensure_ascii=False, default=str))
    finally:
        dbmod.DB_PATH = old
    total = args.rounds
    print(f"\n{total - failures}/{total} rounds OK · 落败零正式 · 争用留痕")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
