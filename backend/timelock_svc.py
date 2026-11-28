"""时锁队列。"""
from __future__ import annotations

import sqlite3
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list, tx_immediate
from locks import enqueue_key, release_enqueue_gate, session_holder
from policies import assert_proposal_status, assert_queue_status

router = APIRouter(prefix="/api/timelock", tags=["timelock"])


class QueueIn(BaseModel):
    code: str
    proposal_id: int
    note: str = ""


@router.get("")
def list_queue(user=Depends(current_user)):
    with connect() as conn:
        rows = rows_to_list(
            conn.execute("SELECT * FROM timelock_queue ORDER BY id DESC").fetchall()
        )
        dups = {
            d["proposal_id"]
            for d in conn.execute(
                "SELECT proposal_id FROM timelock_queue "
                "WHERE status IN ('queued','ready') GROUP BY proposal_id HAVING COUNT(*) > 1"
            ).fetchall()
        }
    for r in rows:
        r["duplicate"] = r["status"] in ("queued", "ready") and r["proposal_id"] in dups
    return rows


@router.get("/contention")
def list_contention(user=Depends(current_user)):
    """同提案入队争用痕迹：只记落败会话，不入正式表。"""
    with connect() as conn:
        return rows_to_list(
            conn.execute(
                "SELECT * FROM enqueue_contention ORDER BY id DESC LIMIT 200"
            ).fetchall()
        )


@router.get("/{queue_id}")
def get_queue(queue_id: int, user=Depends(current_user)):
    with connect() as conn:
        row = conn.execute("SELECT * FROM timelock_queue WHERE id=?", (queue_id,)).fetchone()
        if not row:
            raise HTTPException(404, "时锁条目不存在")
        return row_to_dict(row)


class _Contended(Exception):
    """争用拒写：痕迹已在事务内落库并提交，正式时锁表一行未动。"""

    def __init__(self, detail: str, holder: str = ""):
        self.detail = detail
        self.holder = holder


def _contend(conn, body: QueueIn, actor: str, holder: str, detail: str) -> None:
    """落败会话只留痕：正式时锁表一行不动，正式计数不增。"""
    conn.execute(
        "INSERT INTO enqueue_contention"
        "(attempt_code,proposal_id,lock_key,actor,holder,detail,created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (
            body.code,
            body.proposal_id,
            enqueue_key(body.proposal_id),
            actor,
            holder,
            detail,
            time.time(),
        ),
    )
    conn.execute("COMMIT")
    raise _Contended(detail, holder)


def _contention_message(detail: str) -> str:
    """争用痕迹保留机器码，对外文案明确「本会话未入队」。"""
    if detail == "resource-gate-held":
        return "入队争用：同提案入队资源闸已被占用"
    if detail.startswith("already-queued:"):
        return f"未入队：同提案已有正式时锁 {detail.split(':', 1)[1]}"
    if detail == "code-taken":
        return "未入队：时锁编号已存在"
    if detail == "unique-index":
        return "未入队：同提案已有正式时锁"
    return f"入队争用：{detail}"


def _record_unique_contention(body: QueueIn, holder: str) -> None:
    """库级唯一索引兜底拒写后，另起一笔只写争用痕迹。"""
    try:
        with tx_immediate() as conn:
            _contend(conn, body, holder, "", "unique-index")
    except _Contended:
        pass


@router.post("/enqueue")
def enqueue(body: QueueIn, user=Depends(require_roles("admin", "delegate"))):
    key = enqueue_key(body.proposal_id)
    holder = session_holder(user)
    contended = ""
    try:
        # 入口资源闸与正式表同事务：BEGIN IMMEDIATE 先拿写锁再判再写，
        # 两路会话不可能同时穿过；资源闸行只作跨表对账，正式表才是唯一事实来源。
        with tx_immediate() as conn:
            gate = conn.execute(
                "SELECT holder FROM resource_locks WHERE resource_key=?", (key,)
            ).fetchone()
            prop = conn.execute(
                "SELECT * FROM proposals WHERE id=?", (body.proposal_id,)
            ).fetchone()
            if prop is None:
                raise HTTPException(404, "提案不存在")
            existing = conn.execute(
                "SELECT code FROM timelock_queue WHERE proposal_id=? "
                "AND status IN ('queued','ready')",
                (body.proposal_id,),
            ).fetchone()
            if existing:
                contended = f"already-queued:{existing['code']}"
            elif conn.execute(
                "SELECT 1 FROM timelock_queue WHERE code=?", (body.code,)
            ).fetchone():
                contended = "code-taken"
            else:
                assert_proposal_status(prop, "passed")
                council = conn.execute(
                    "SELECT * FROM councils WHERE id=?", (prop["council_id"],)
                ).fetchone()
                now = time.time()
                eta = now + council["timelock_secs"]
                cur = conn.execute(
                    "INSERT INTO timelock_queue(code,proposal_id,council_id,status,eta_at,queued_at,note) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (body.code, body.proposal_id, prop["council_id"], "queued", eta, now, body.note),
                )
                qid = cur.lastrowid
                # 资源闸接管：幽灵闸（正式行已不在）可由本笔接管，不留第二行
                conn.execute(
                    "INSERT INTO resource_locks(resource_key,holder,reason,created_at) "
                    "VALUES(?,?,?,?) ON CONFLICT(resource_key) DO UPDATE SET holder=excluded.holder",
                    (key, holder, "enqueue", now),
                )
                conn.execute("UPDATE proposals SET status='queued' WHERE id=?", (body.proposal_id,))
                audit(conn, user["username"], "timelock.enqueue", body.code, f"eta={eta}")
    except _Contended as exc:
        raise HTTPException(409, _contention_message(exc.detail)) from exc
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc).upper():
            _record_unique_contention(body, holder)
        raise
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower():
            raise HTTPException(409, "入队争用中：稍后重试") from exc
        raise

    if contended:
        # 拒写已回滚：另起一笔只写争用痕迹，正式时锁表一行不动、正式计数不增。
        try:
            with tx_immediate() as conn:
                gate = conn.execute(
                    "SELECT holder FROM resource_locks WHERE resource_key=?", (key,)
                ).fetchone()
                _contend(conn, body, holder, gate["holder"] if gate else "", contended)
        except _Contended as exc:
            raise HTTPException(409, _contention_message(exc.detail)) from exc
    return get_queue(qid, user)


@router.post("/{queue_id}/mark-ready")
def mark_ready(queue_id: int, user=Depends(require_roles("admin", "delegate"))):
    with connect() as conn:
        row = conn.execute("SELECT * FROM timelock_queue WHERE id=?", (queue_id,)).fetchone()
        assert_queue_status(row, "queued")
        if time.time() < row["eta_at"]:
            raise HTTPException(409, "时锁未到期")
        conn.execute("UPDATE timelock_queue SET status='ready' WHERE id=?", (queue_id,))
        audit(conn, user["username"], "timelock.ready", row["code"], "到期可执行")
        conn.commit()
        return get_queue(queue_id, user)


@router.post("/{queue_id}/cancel")
def cancel_queue(queue_id: int, user=Depends(require_roles("admin", "guardian"))):
    with tx_immediate() as conn:
        row = conn.execute("SELECT * FROM timelock_queue WHERE id=?", (queue_id,)).fetchone()
        assert_queue_status(row, "queued", "ready")
        conn.execute("UPDATE timelock_queue SET status='cancelled' WHERE id=?", (queue_id,))
        conn.execute(
            "UPDATE proposals SET status='cancelled' WHERE id=? AND status='queued'",
            (row["proposal_id"],),
        )
        # 正式行离开活跃态：同事务摘除入队资源闸，两表同册
        release_enqueue_gate(conn, row["proposal_id"])
        audit(conn, user["username"], "timelock.cancel", row["code"], "取消时锁")
    return get_queue(queue_id, user)
