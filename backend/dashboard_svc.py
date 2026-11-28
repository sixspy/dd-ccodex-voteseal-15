"""总览。"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from auth import current_user
from db import PRODUCT_META, connect, timelock_integrity

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])


@router.get("")
def dashboard(user=Depends(current_user)):
    with connect() as conn:
        def c(sql: str) -> int:
            return conn.execute(sql).fetchone()[0]

        by_status = {
            r["status"]: r["c"]
            for r in conn.execute(
                "SELECT status, COUNT(*) c FROM proposals GROUP BY status"
            ).fetchall()
        }
        queue_ready = c("SELECT COUNT(*) FROM timelock_queue WHERE status='ready'")
        queue_queued = c("SELECT COUNT(*) FROM timelock_queue WHERE status='queued'")
        frozen_snaps = c("SELECT COUNT(*) FROM power_snapshots WHERE status='frozen'")
        active_delegates = c("SELECT COUNT(*) FROM delegates WHERE status='active'")
        integrity = timelock_integrity(conn)
        contention = c("SELECT COUNT(*) FROM enqueue_contention")
        return {
            "product": PRODUCT_META["name"],
            "domain": PRODUCT_META["domain"],
            "sub": PRODUCT_META["sub"],
            "skeleton": PRODUCT_META["skeleton"],
            "councils": c("SELECT COUNT(*) FROM councils"),
            "active_delegates": active_delegates,
            "frozen_snapshots": frozen_snaps,
            "proposals_by_status": by_status,
            "timelock_queued": queue_queued,
            "timelock_ready": queue_ready,
            "timelock_duplicates": len(integrity["duplicate_proposals"]),
            "duplicate_proposals": integrity["duplicate_proposals"],
            "enqueue_gate_gap": len(integrity["gates_missing"]) + len(integrity["orphan_gates"]),
            "gates_missing": len(integrity["gates_missing"]),
            "orphan_gates": len(integrity["orphan_gates"]),
            "enqueue_contention": contention,
            "receipts": c("SELECT COUNT(*) FROM execution_receipts"),
            "vetoes": c("SELECT COUNT(*) FROM veto_records"),
            "open_locks": c("SELECT COUNT(*) FROM resource_locks"),
        }
