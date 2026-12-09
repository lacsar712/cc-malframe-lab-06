# -*- coding: utf-8 -*-
"""跨工序闸口 · 校验主册 → 对抗报告边 → 签发预挂边 的唯一权威对账与写口锁。

设计要点（malframe-06 事故加固）：
1. 校验齐套只有一个判定来源 ``chk_state``：摘要格非空、期望/实测 hex 一致、
   校验状态已闭环（通过态）。任何下游写口（报告、签发）都必须先过这里。
2. 报告出报与签发推进都是“检查 + 抢锁 + 主行/锁台账同事务提交”，
   进程内按业务键条纹锁 + SQLite ``UNIQUE`` 锁表双保险，
   并发抢同一核验单时只有一台胜出，败者得到 409 且主边不双写、不撕裂。
3. ``reconcile`` 输出每个键“唯一一种当前可推进态 + 唯一徽标 + 唯一动作”，
   缺摘要键只呈现缺项阻断态，绝不与“可出报”绿徽并写。
4. 存量影子行（种子 RPT-01/REL-01 或事故注入行）照常可见、边仍绑定，
   但被显式标注为 shadow / false_green，永远不得当正式、不得刷成可签发。
"""
from __future__ import annotations

import secrets
import threading
import time
from collections import deque
from typing import Any

import sqlite3

from db import connect, now_iso

# ---------------------------------------------------------------------------
# 词汇表：与 services/policy.py 的状态白名单保持同一套中文工序态
# ---------------------------------------------------------------------------

BAD_TOKENS = ("失败", "截断", "坏魔数", "越界", "异常", "错误")
OPEN_TOKENS = ("未", "待", "草稿", "试解", "试用", "进行中")
PASS_TOKENS = ("完成", "正式", "通过", "成功", "齐套", "已封", "签发", "核验一致")

REPORT_ISSUED_STATUSES = {"正式", "已完成", "已封", "已签发", "已出报", "出报"}
RELEASE_SIGNED_STATUSES = {"已签发", "已封", "正式"}


class GateError(Exception):
    """闸口拒绝。``http_status`` 决定 HTTP 映射，``code`` 是稳定机器码。"""

    def __init__(self, http_status: int, code: str, message: str, detail: dict | None = None):
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.message = message
        self.detail = detail or {}

    def to_dict(self) -> dict[str, Any]:
        return {"error": self.message, "code": self.code, "detail": self.detail}


# ---------------------------------------------------------------------------
# 进程内按业务键的条纹锁（同进程双台/多线程抢出报的第一道串行化）
# ---------------------------------------------------------------------------

_registry_guard = threading.Lock()
_key_locks: dict[str, threading.Lock] = {}


def key_lock(key: str) -> threading.Lock:
    with _registry_guard:
        lk = _key_locks.get(key)
        if lk is None:
            lk = threading.Lock()
            _key_locks[key] = lk
        return lk


# ---------------------------------------------------------------------------
# 吞吐指标（进程内滑动窗口，供界面“吞吐指示”与压测自检读数）
# ---------------------------------------------------------------------------

_metrics_guard = threading.Lock()
_events: deque[tuple[float, str, str]] = deque()
_totals: dict[str, dict[str, int]] = {
    "checksum": {},
    "report": {},
    "release": {},
}


def record_write(kind: str, outcome: str) -> None:
    now = time.monotonic()
    with _metrics_guard:
        _events.append((now, kind, outcome))
        bucket = _totals.setdefault(kind, {})
        bucket[outcome] = bucket.get(outcome, 0) + 1
        # 顺手裁剪 5 分钟前的事件
        cutoff = now - 300.0
        while _events and _events[0][0] < cutoff:
            _events.popleft()


def throughput() -> dict[str, Any]:
    now = time.monotonic()
    with _metrics_guard:
        while _events and _events[0][0] < now - 60.0:
            _events.popleft()
        recent10 = [e for e in _events if e[0] >= now - 10.0]
        recent60 = list(_events)
        by_kind_10: dict[str, int] = {}
        for _, kind, _ in recent10:
            by_kind_10[kind] = by_kind_10.get(kind, 0) + 1
        totals = {k: dict(v) for k, v in _totals.items()}
    total_ok = sum(v.get("success", 0) for v in totals.values())
    total_blocked = sum(v.get("blocked", 0) for v in totals.values())
    total_conflict = sum(v.get("conflict", 0) for v in totals.values())
    return {
        "rate_per_sec_10s": round(len(recent10) / 10.0, 2),
        "rate_per_sec_60s": round(len(recent60) / 60.0, 2),
        "write_rate_10s_by_kind": {k: round(v / 10.0, 2) for k, v in by_kind_10.items()},
        "events_10s": len(recent10),
        "events_60s": len(recent60),
        "totals": totals,
        "total_success": total_ok,
        "total_blocked": total_blocked,
        "total_conflict": total_conflict,
        "updated_at": now_iso(),
    }


# ---------------------------------------------------------------------------
# 纯判定辅助
# ---------------------------------------------------------------------------

def norm_hex(value: Any) -> str:
    if value is None:
        return ""
    s = str(value).strip().lower().replace(" ", "")
    if s.startswith("0x"):
        s = s[2:]
    return s


def status_is_pass(status: Any) -> bool:
    """工序态是否表示“已闭环通过”。摘要一致性是硬条件，这里只判状态口径。"""
    s = str(status or "").strip()
    if not s:
        return False
    if s in REPORT_ISSUED_STATUSES or s in {"已完成", "正式", "已封", "已签发"}:
        return True
    if any(tok in s for tok in BAD_TOKENS + OPEN_TOKENS):
        return False
    return any(tok in s for tok in PASS_TOKENS)


def status_is_signed(status: Any) -> bool:
    s = str(status or "").strip()
    return s in RELEASE_SIGNED_STATUSES or ("签发" in s and "未签" not in s)


def _finite_score(value: Any) -> tuple[bool, float | None]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return False, None
    if f != f or f in (float("inf"), float("-inf")):  # NaN / Inf
        return False, None
    return True, f


# ---------------------------------------------------------------------------
# 校验主册：缺摘要判定（唯一权威）
# ---------------------------------------------------------------------------

def checksum_rows_for(conn: sqlite3.Connection, chk_no: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM checksum_verify WHERE chk_no=? ORDER BY id ASC", (chk_no,)
    ).fetchall()


def chk_state_conn(conn: sqlite3.Connection, chk_no: str) -> dict[str, Any]:
    rows = checksum_rows_for(conn, chk_no)
    if not rows:
        return {
            "chk_no": chk_no,
            "complete": False,
            "reason": f"校验主册无核验单 {chk_no} 的记录，缺整格校验摘要",
            "code": "CHECKSUM_MISSING_KEY",
            "missing_cells": ["checksum_verify.chk_no"],
            "rows": 0,
            "row_id": None,
            "status": "",
            "expect_hex": "",
            "got_hex": "",
            "latest": None,
        }
    latest = dict(rows[-1])
    missing: list[str] = []
    expect = norm_hex(latest.get("expect_hex"))
    got = norm_hex(latest.get("got_hex"))
    if not expect:
        missing.append("expect_hex（期望摘要）")
    if not got:
        missing.append("got_hex（实测摘要）")
    mismatch = bool(expect and got and expect != got)
    if mismatch:
        missing.append("digest_match（期望/实测摘要须一致）")
    status = str(latest.get("status") or "").strip()
    status_open = not status_is_pass(status)
    if status_open:
        missing.append(f"status（校验闭环态，当前={status or '空'}）")

    complete = not missing
    if complete:
        reason = f"核验单 {chk_no} 摘要齐套：{len(expect)}位hex一致且状态={status}"
        code = "CHECKSUM_COMPLETE"
    else:
        parts = []
        if not expect:
            parts.append("期望摘要为空")
        if not got:
            parts.append("实测摘要为空（缺摘要格）")
        if mismatch:
            parts.append(f"摘要不一致：期望 {expect[:16]}… 实测 {got[:16]}…")
        if status_open:
            parts.append(f"校验状态未闭环（{status or '空'}）")
        reason = f"核验单 {chk_no} 校验未齐，缺：" + "；".join(parts)
        code = "CHECKSUM_INCOMPLETE"
    return {
        "chk_no": chk_no,
        "complete": complete,
        "reason": reason,
        "code": code,
        "missing_cells": missing,
        "rows": len(rows),
        "row_id": latest.get("id"),
        "status": status,
        "expect_hex": latest.get("expect_hex") or "",
        "got_hex": latest.get("got_hex") or "",
        "latest": latest,
    }


def chk_state(chk_no: str) -> dict[str, Any]:
    with connect() as conn:
        return chk_state_conn(conn, chk_no)


def ensure_reportable(chk_no: str) -> dict[str, Any]:
    key = str(chk_no or "").strip()
    if not key:
        raise GateError(400, "BAD_REQUEST", "chk_no（核验单号）不能为空")
    cs = chk_state(key)
    if not cs["complete"]:
        record_write("report", "blocked")
        raise GateError(400, "CHECKSUM_INCOMPLETE", cs["reason"],
                        {"chk_no": key, "missing_cells": cs["missing_cells"], "state": cs})
    return cs


# ---------------------------------------------------------------------------
# 报告边 / 签发边判定
# ---------------------------------------------------------------------------

def _report_lock_map(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {r["chk_no"]: r for r in conn.execute("SELECT * FROM report_issue_lock").fetchall()}


def _release_lock_map(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {r["rpt_no"]: r for r in conn.execute("SELECT * FROM release_sign_lock").fetchall()}


def report_identity(conn: sqlite3.Connection, report: sqlite3.Row | dict) -> dict[str, Any]:
    """判定一条报告行是否为其核验单的“主出报边”。"""
    r = dict(report)
    chk_no = r.get("chk_no")
    lock = conn.execute(
        "SELECT * FROM report_issue_lock WHERE chk_no=? OR rpt_no=?",
        (chk_no, r.get("rpt_no")),
    ).fetchone()
    has_lock = lock is not None
    lock_bound = bool(lock and lock["status"] == "bound" and lock["rpt_no"] == r.get("rpt_no"))
    claims_issued = status_is_pass(r.get("status"))
    score_ok, score = _finite_score(r.get("score"))
    official = lock_bound or (claims_issued and score_ok and not has_lock is False and True)
    # 无锁台账时，只有“声明正式/已出报且分数有效”的行才被承认为正式主边；
    # 草稿/候补行永远是影子。
    if not has_lock:
        official = bool(claims_issued and score_ok)
    return {
        "official": bool(official),
        "lock_bound": bool(lock_bound),
        "lock": dict(lock) if lock else None,
        "score_ok": score_ok,
        "score": score,
        "claims_issued": claims_issued,
    }


def signability(conn: sqlite3.Connection, rpt_no: str) -> dict[str, Any]:
    rpt_no = str(rpt_no or "").strip()
    if not rpt_no:
        raise GateError(400, "BAD_REQUEST", "rpt_no（报告单号）不能为空")
    report = conn.execute("SELECT * FROM fight_report WHERE rpt_no=? ORDER BY id DESC LIMIT 1", (rpt_no,)).fetchone()
    if not report:
        raise GateError(400, "REPORT_NOT_FOUND",
                        f"报告单 {rpt_no} 不存在，签发无对抗报告与对抗分可读", {"rpt_no": rpt_no})
    rd = dict(report)
    cs = chk_state_conn(conn, rd["chk_no"])
    ident = report_identity(conn, report)
    reasons: list[str] = []
    if not cs["complete"]:
        reasons.append(cs["reason"])
    if not ident["score_ok"]:
        reasons.append(f"报告 {rpt_no} 对抗分为空或非数值，签发读空对抗分")
    if not ident["official"]:
        reasons.append(f"报告 {rpt_no} 仍是草稿/候补影子行（status={rd.get('status')}），未绑定正式出报边，不得当正式签发")
    sign_lock = conn.execute("SELECT * FROM release_sign_lock WHERE rpt_no=?", (rpt_no,)).fetchone()
    signed_row = conn.execute(
        "SELECT * FROM release_sign WHERE rpt_no=? ORDER BY id DESC LIMIT 1", (rpt_no,)
    ).fetchone()
    already_signed = bool(sign_lock and sign_lock["status"] == "bound") or (
        signed_row is not None and status_is_signed(signed_row["status"])
    )
    signable = not reasons
    return {
        "rpt_no": rpt_no,
        "report": rd,
        "checksum": cs,
        "identity": ident,
        "signable": signable,
        "already_signed": already_signed,
        "reason": "；".join(reasons) if reasons else f"报告 {rpt_no} 链齐套，可推进签发",
        "release": dict(signed_row) if signed_row else None,
        "sign_lock": dict(sign_lock) if sign_lock else None,
    }


def ensure_signable(rpt_no: str) -> dict[str, Any]:
    with connect() as conn:
        info = signability(conn, rpt_no)
    if not info["signable"]:
        record_write("release", "blocked")
        raise GateError(400, "CHAIN_NOT_SIGNABLE", info["reason"],
                        {"rpt_no": rpt_no, "missing_cells": info["checksum"]["missing_cells"]})
    return info


def signability_safe(rpt_no: str) -> dict[str, Any]:
    """供状态提拔等场景使用：不抛异常，返回 signable/reason。"""
    try:
        with connect() as conn:
            return signability(conn, rpt_no)
    except GateError as exc:
        return {"signable": False, "reason": exc.message, "code": exc.code}
    except Exception as exc:  # 读模型异常不得伪装成可签发
        return {"signable": False, "reason": f"对账读取失败：{exc}", "code": "RECONCILE_ERROR"}


# ---------------------------------------------------------------------------
# 写口：报告出报（原子主行 + 出报锁）
# ---------------------------------------------------------------------------

_REPORT_COLS = ["rpt_no", "chk_no", "score", "verdict", "status", "note",
                "actor", "created_at", "updated_at"]


def _normalize_report_payload(payload: dict[str, Any]) -> dict[str, Any]:
    data = dict(payload or {})
    out: dict[str, Any] = {}
    for k in ("rpt_no", "chk_no", "verdict"):
        v = str(data.get(k) or "").strip()
        if not v:
            raise GateError(400, "BAD_REQUEST", f"{k} 不能为空")
        out[k] = v
    score_ok, score = _finite_score(data.get("score"))
    if not score_ok:
        raise GateError(400, "BAD_REQUEST", "score（对抗得分）必须是数值")
    out["score"] = score
    status = str(data.get("status") or "").strip() or "正式"
    out["status"] = status
    out["note"] = str(data.get("note") or "")
    out["holder"] = str(data.get("holder") or data.get("source") or "api").strip()[:32] or "api"
    return out


def issue_report(payload: dict[str, Any], actor: str) -> dict[str, Any]:
    """校验齐套后，为一个核验单原子落一条正式对抗报告主行并抢出报锁。"""
    data = _normalize_report_payload(payload)
    chk_no = data["chk_no"]
    actor = actor or "system"

    # 锁外先做一次权威校验，给出精确拒因（锁内事务里会再验一次）。
    cs = chk_state(chk_no)
    if not cs["complete"]:
        record_write("report", "blocked")
        raise GateError(400, "CHECKSUM_INCOMPLETE", cs["reason"],
                        {"chk_no": chk_no, "missing_cells": cs["missing_cells"], "state": cs})

    lk = key_lock("report-issue:" + chk_no)
    with lk:
        conn = connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            # 事务内复核：压测/并发下校验态与锁状态都可能刚被别的台改变。
            cs2 = chk_state_conn(conn, chk_no)
            if not cs2["complete"]:
                conn.rollback()
                record_write("report", "blocked")
                raise GateError(400, "CHECKSUM_INCOMPLETE", cs2["reason"],
                                {"chk_no": chk_no, "missing_cells": cs2["missing_cells"]})
            held = conn.execute(
                "SELECT * FROM report_issue_lock WHERE chk_no=? AND status='bound'", (chk_no,)
            ).fetchone()
            if held is not None:
                conn.rollback()
                record_write("report", "conflict")
                raise GateError(
                    409, "REPORT_LOCKED",
                    f"核验单 {chk_no} 的出报锁已被 {held['holder'] or '另一台'} 持有"
                    f"（主报告 {held['rpt_no']}）；同单双台抢出报仅一台胜出，本次不双写报告行",
                    {"chk_no": chk_no, "held_rpt_no": held["rpt_no"], "lock_id": held["id"]},
                )

            ts = now_iso()
            cur = conn.execute(
                "INSERT INTO fight_report (" + ", ".join(_REPORT_COLS) + ") VALUES (" +
                ", ".join("?" for _ in _REPORT_COLS) + ")",
                [data["rpt_no"], chk_no, data["score"], data["verdict"], data["status"],
                 data["note"], actor, ts, ts],
            )
            report_id = int(cur.lastrowid)
            token = secrets.token_hex(8)
            conn.execute(
                "INSERT INTO report_issue_lock(chk_no, rpt_no, report_id, holder, lock_token, status, actor, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (chk_no, data["rpt_no"], report_id, data["holder"], token, "bound", actor, ts, ts),
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            # 跨进程/绕过进程锁的并发：UNIQUE(chk_no) 兜底。事务回滚 → 报告主行一并撤销，主边不撕裂。
            try:
                conn.rollback()
            except Exception:
                pass
            msg = str(exc)
            record_write("report", "conflict")
            if "report_issue_lock" in msg or "UNIQUE" in msg:
                raise GateError(
                    409, "REPORT_LOCKED",
                    f"核验单 {chk_no} 并发抢出报撞出报锁唯一约束，仅一台落主边；本台写入已回滚",
                    {"chk_no": chk_no, "sqlite": msg},
                ) from exc
            raise GateError(400, "WRITE_INTEGRITY", f"报告写入主键/约束冲突：{msg}", {"sqlite": msg}) from exc
        except GateError:
            raise
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            record_write("report", "error")
            raise GateError(500, "WRITE_FAILED", f"报告写入失败：{exc}") from exc
        finally:
            conn.close()

    record_write("report", "success")
    from db import audit as _audit
    _audit("fight_report", report_id, "issue_report",
           f"出报锁绑定 chk={chk_no} rpt={data['rpt_no']} holder={data['holder']} token={token}", actor)
    with connect() as conn:
        row = conn.execute("SELECT * FROM fight_report WHERE id=?", (report_id,)).fetchone()
        item = dict(row) if row else {"id": report_id}
        lr = conn.execute("SELECT * FROM report_issue_lock WHERE report_id=?", (report_id,)).fetchone()
    item["issue_lock"] = dict(lr) if lr else {"chk_no": chk_no, "status": "bound"}
    item["gate_state"] = "issued"
    return item


# ---------------------------------------------------------------------------
# 写口：签发推进（原子签发主行 + 签发锁）
# ---------------------------------------------------------------------------

_RELEASE_COLS = ["rel_no", "rpt_no", "signer", "seal", "status", "note",
                 "actor", "created_at", "updated_at"]


def _normalize_release_payload(payload: dict[str, Any]) -> dict[str, Any]:
    data = dict(payload or {})
    out: dict[str, Any] = {}
    for k in ("rel_no", "rpt_no", "signer", "seal"):
        v = str(data.get(k) or "").strip()
        if not v:
            raise GateError(400, "BAD_REQUEST", f"{k} 不能为空")
        out[k] = v
    out["status"] = str(data.get("status") or "").strip() or "已签发"
    out["note"] = str(data.get("note") or "")
    out["holder"] = str(data.get("holder") or data.get("source") or "api").strip()[:32] or "api"
    return out


def issue_release(payload: dict[str, Any], actor: str) -> dict[str, Any]:
    data = _normalize_release_payload(payload)
    rpt_no = data["rpt_no"]
    actor = actor or "system"

    info = ensure_signable(rpt_no)  # 锁外权威校验（缺摘要/影子/空分一律拒）
    if info["already_signed"]:
        raise GateError(409, "RELEASE_LOCKED",
                        f"报告 {rpt_no} 已有正式签发边，不可重复签发", {"rpt_no": rpt_no})

    lk = key_lock("release-sign:" + rpt_no)
    with lk:
        conn = connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            info2 = signability(conn, rpt_no)
            if not info2["signable"]:
                conn.rollback()
                record_write("release", "blocked")
                raise GateError(400, "CHAIN_NOT_SIGNABLE", info2["reason"],
                                {"rpt_no": rpt_no, "missing_cells": info2["checksum"]["missing_cells"]})
            held = conn.execute(
                "SELECT * FROM release_sign_lock WHERE rpt_no=? AND status='bound'", (rpt_no,)
            ).fetchone()
            if held is not None:
                conn.rollback()
                record_write("release", "conflict")
                raise GateError(409, "RELEASE_LOCKED",
                                f"报告 {rpt_no} 的签发锁已被 {held['holder'] or '另一台'} 持有"
                                f"（签发单 {held['rel_no']}），不重复签发",
                                {"rpt_no": rpt_no, "held_rel_no": held["rel_no"]})
            ts = now_iso()
            cur = conn.execute(
                "INSERT INTO release_sign (" + ", ".join(_RELEASE_COLS) + ") VALUES (" +
                ", ".join("?" for _ in _RELEASE_COLS) + ")",
                [data["rel_no"], rpt_no, data["signer"], data["seal"], data["status"],
                 data["note"], actor, ts, ts],
            )
            release_id = int(cur.lastrowid)
            token = secrets.token_hex(8)
            conn.execute(
                "INSERT INTO release_sign_lock(rel_no, rpt_no, release_id, holder, lock_token, status, actor, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (data["rel_no"], rpt_no, release_id, data["holder"], token, "bound", actor, ts, ts),
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            record_write("release", "conflict")
            msg = str(exc)
            if "release_sign_lock" in msg or "UNIQUE" in msg:
                raise GateError(409, "RELEASE_LOCKED",
                                f"报告 {rpt_no} 并发签发撞签发锁唯一约束，本台写入已回滚",
                                {"rpt_no": rpt_no, "sqlite": msg}) from exc
            raise GateError(400, "WRITE_INTEGRITY", f"签发写入约束冲突：{msg}", {"sqlite": msg}) from exc
        except GateError:
            raise
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            record_write("release", "error")
            raise GateError(500, "WRITE_FAILED", f"签发写入失败：{exc}") from exc
        finally:
            conn.close()

    record_write("release", "success")
    from db import audit as _audit
    _audit("release_sign", release_id, "issue_release",
           f"签发锁绑定 rpt={rpt_no} rel={data['rel_no']} holder={data['holder']}", actor)
    with connect() as conn:
        row = conn.execute("SELECT * FROM release_sign WHERE id=?", (release_id,)).fetchone()
        item = dict(row) if row else {"id": release_id}
        lr = conn.execute("SELECT * FROM release_sign_lock WHERE release_id=?", (release_id,)).fetchone()
    item["sign_lock"] = dict(lr) if lr else {"rpt_no": rpt_no, "status": "bound"}
    item["gate_state"] = "signed"
    return item


def complete_checksum(chk_no: str, actor: str) -> dict[str, Any]:
    """界面“补齐摘要” remediation：把该核验单最新一行的实测摘要对齐期望摘要并闭环。"""
    key = str(chk_no or "").strip()
    if not key:
        raise GateError(400, "BAD_REQUEST", "chk_no 不能为空")
    actor = actor or "system"
    with key_lock("checksum-complete:" + key):
        conn = connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = checksum_rows_for(conn, key)
            if not rows:
                conn.rollback()
                raise GateError(404, "CHECKSUM_MISSING_KEY", f"核验单 {key} 不存在，无法补齐", {"chk_no": key})
            latest = rows[-1]
            expect = norm_hex(latest["expect_hex"])
            if not expect:
                conn.rollback()
                raise GateError(400, "SUMMARY_CELL_EMPTY", f"核验单 {key} 期望摘要为空，无法对齐补齐")
            ts = now_iso()
            conn.execute(
                "UPDATE checksum_verify SET got_hex=?, status='已完成', note=COALESCE(note,'')||?, updated_at=? WHERE id=?",
                (expect, f" | 补齐摘要@{ts} by {actor}", ts, latest["id"]),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM checksum_verify WHERE id=?", (latest["id"],)).fetchone()
            cs = chk_state_conn(conn, key)
        except GateError:
            raise
        finally:
            conn.close()
    record_write("checksum", "success")
    from db import audit as _audit
    _audit("checksum_verify", int(latest["id"]), "complete_summary", f"补齐 {key} 摘要并闭环", actor)
    item = dict(row)
    item["gate"] = cs
    return item


# ---------------------------------------------------------------------------
# 对账读模型：校验主册 ↔ 报告边 ↔ 签发预挂边
# ---------------------------------------------------------------------------

def _build_key_view(conn: sqlite3.Connection, chk_no: str,
                    rpt_by_chk: dict[str, list[sqlite3.Row]],
                    rel_by_rpt: dict[str, list[sqlite3.Row]],
                    rpt_locks: dict[str, sqlite3.Row],
                    rel_locks: dict[str, sqlite3.Row]) -> dict[str, Any]:
    cs = chk_state_conn(conn, chk_no)
    reports = [dict(r) for r in rpt_by_chk.get(chk_no, [])]
    report_views: list[dict[str, Any]] = []
    canonical_rpt: dict[str, Any] | None = None
    for r in reports:
        ident = report_identity(conn, r)
        rels = [dict(x) for x in rel_by_rpt.get(r["rpt_no"], [])]
        is_false_green = bool(ident["claims_issued"] and not cs["complete"])
        view = {
            "id": r["id"], "rpt_no": r["rpt_no"], "chk_no": r["chk_no"],
            "score": r["score"], "verdict": r.get("verdict"), "status": r.get("status"),
            "note": r.get("note"), "actor": r.get("actor"),
            "created_at": r.get("created_at"), "updated_at": r.get("updated_at"),
            "edge_bound": bool(r.get("chk_no")),
            "official": ident["official"], "lock_bound": ident["lock_bound"],
            "shadow": (not cs["complete"]),
            "false_green": is_false_green,
            "score_ok": ident["score_ok"],
            "releases": rels,
        }
        report_views.append(view)
        if canonical_rpt is None:
            if ident["lock_bound"]:
                canonical_rpt = view
            elif ident["official"]:
                canonical_rpt = view
    # 若没有显式正式边，取最新一条报告作为“挂靠边”展示，但不承认其可推进。
    latest_report = report_views[-1] if report_views else None
    if canonical_rpt is None and report_views:
        canonical_rpt = None  # 保持 None：缺正式主边时键处于可出报态

    releases: list[dict[str, Any]] = []
    signed_view: dict[str, Any] | None = None
    for rv in report_views:
        for rel in rv["releases"]:
            rel_lock = rel_locks.get(rel["rpt_no"])
            stored_signed = status_is_signed(rel.get("status"))
            chain_ok = cs["complete"] and rv["official"] and rv["score_ok"]
            rel_false_green = bool(stored_signed and not chain_ok)
            rview = {
                "id": rel["id"], "rel_no": rel["rel_no"], "rpt_no": rel["rpt_no"],
                "signer": rel.get("signer"), "seal": rel.get("seal"), "status": rel.get("status"),
                "note": rel.get("note"), "actor": rel.get("actor"),
                "created_at": rel.get("created_at"), "updated_at": rel.get("updated_at"),
                "edge_bound": bool(rel.get("rpt_no")),
                "signable": bool(chain_ok and not rel_lock),
                "stored_signed": stored_signed,
                "false_green": rel_false_green,
                "lock_bound": rel_lock is not None and rel_lock["status"] == "bound",
            }
            releases.append(rview)
            if stored_signed or rview["lock_bound"]:
                signed_view = rview

    rpt_lock = rpt_locks.get(chk_no)
    sign_lock_for_canon = None
    if canonical_rpt:
        sign_lock_for_canon = rel_locks.get(canonical_rpt["rpt_no"])

    # ---- 唯一状态机：每个键只有一种可推进现行态、一个徽标、一个动作 ----
    if not cs["complete"]:
        state = "missing_summary"
        badge = {"tone": "block", "text": "缺摘要·拒出报"}
        action = None
        reason = cs["reason"]
    elif canonical_rpt is None:
        state = "ready_to_report"
        badge = {"tone": "go", "text": "摘要齐·可出报"}
        action = {"name": "issue_report", "label": "对该核验单出报",
                  "endpoint": "/api/reports", "method": "POST", "chk_no": chk_no}
        reason = f"核验单 {chk_no} 摘要已齐，尚无正式出报锁主边，可抢出报"
    elif not canonical_rpt["score_ok"]:
        state = "score_empty"
        badge = {"tone": "block", "text": "对抗分空·拒签发"}
        action = None
        reason = f"主报告 {canonical_rpt['rpt_no']} 对抗分为空，签发将读空对抗分"
    elif signed_view is not None or (sign_lock_for_canon is not None):
        state = "signed"
        badge = {"tone": "ok", "text": "已签发·账实一致"}
        action = None
        reason = f"核验单 {chk_no} 全链齐套并已签发"
    else:
        state = "ready_to_sign"
        badge = {"tone": "go", "text": "报告已出·可签发"}
        action = {"name": "sign_release", "label": f"推进签发（{canonical_rpt['rpt_no']}）",
                  "endpoint": "/api/releases", "method": "POST", "rpt_no": canonical_rpt["rpt_no"]}
        reason = f"核验单 {chk_no} 摘要齐、主报告 {canonical_rpt['rpt_no']} 已绑出报锁且对抗分有效，可推进签发"

    false_green = any(rv["false_green"] for rv in report_views) or any(rv["false_green"] for rv in releases)

    return {
        "chk_no": chk_no,
        "state": state,
        "badge": badge,
        "action": action,
        "reason": reason,
        "missing_cells": cs["missing_cells"],
        "checksum": {k: cs[k] for k in ("complete", "code", "status", "expect_hex", "got_hex", "row_id", "rows")},
        "reports": report_views,
        "latest_report_rpt_no": latest_report["rpt_no"] if latest_report else None,
        "canonical_rpt_no": canonical_rpt["rpt_no"] if canonical_rpt else None,
        "releases": releases,
        "issue_lock": dict(rpt_lock) if rpt_lock else None,
        "sign_lock": dict(sign_lock_for_canon) if sign_lock_for_canon else None,
        "false_green": false_green,
    }


def ledger_check(conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    own = conn is None
    if own:
        conn = connect()
    try:
        chk_keys = {r["chk_no"] for r in conn.execute("SELECT DISTINCT chk_no FROM checksum_verify").fetchall()}
        rpt_rows = conn.execute("SELECT id, rpt_no, chk_no, status FROM fight_report").fetchall()
        rel_rows = conn.execute("SELECT id, rel_no, rpt_no, status FROM release_sign").fetchall()
        rpt_keys = {r["rpt_no"] for r in rpt_rows}
        rel_rpt_keys = {r["rpt_no"] for r in rel_rows}
        rpt_locks = conn.execute("SELECT * FROM report_issue_lock").fetchall()
        rel_locks = conn.execute("SELECT * FROM release_sign_lock").fetchall()

        orphan_report_edges = [
            {"report_id": r["id"], "rpt_no": r["rpt_no"], "chk_no": r["chk_no"]}
            for r in rpt_rows if r["chk_no"] not in chk_keys
        ]
        orphan_release_edges = [
            {"release_id": r["id"], "rel_no": r["rel_no"], "rpt_no": r["rpt_no"]}
            for r in rel_rows if r["rpt_no"] not in rpt_keys
        ]
        broken_report_locks = [
            {"lock_id": l["id"], "chk_no": l["chk_no"], "rpt_no": l["rpt_no"]}
            for l in rpt_locks
            if l["chk_no"] not in chk_keys or l["rpt_no"] not in rpt_keys
        ]
        broken_release_locks = [
            {"lock_id": l["id"], "rpt_no": l["rpt_no"], "rel_no": l["rel_no"]}
            for l in rel_locks
            if l["rpt_no"] not in rpt_keys
        ]
        # 缺摘要键上的报告边 = 影子报告，必须显式登记，不得当正式。
        shadow_reports = []
        for r in rpt_rows:
            cs = chk_state_conn(conn, r["chk_no"]) if r["chk_no"] in chk_keys else None
            if cs is not None and not cs["complete"]:
                shadow_reports.append({"report_id": r["id"], "rpt_no": r["rpt_no"],
                                       "chk_no": r["chk_no"], "status": r["status"]})
        consistent = not (orphan_report_edges or orphan_release_edges
                         or broken_report_locks or broken_release_locks)
        return {
            "consistent": consistent,
            "checksum_master_rows": conn.execute("SELECT COUNT(*) AS c FROM checksum_verify").fetchone()["c"],
            "report_edge_rows": len(rpt_rows),
            "release_edge_rows": len(rel_rows),
            "report_issue_locks": len(rpt_locks),
            "release_sign_locks": len(rel_locks),
            "distinct_chk_keys": len(chk_keys),
            "orphan_report_edges": orphan_report_edges,
            "orphan_release_edges": orphan_release_edges,
            "broken_report_locks": broken_report_locks,
            "broken_release_locks": broken_release_locks,
            "shadow_reports": shadow_reports,
            "note": ("校验主册/报告边/签发预挂边账实一致；缺项报告已登记为影子，未计正式"
                     if consistent else "发现悬空边或断裂锁，页面对账必须标红"),
        }
    finally:
        if own:
            conn.close()


def reconcile() -> dict[str, Any]:
    with connect() as conn:
        chk_rows = conn.execute("SELECT * FROM checksum_verify ORDER BY id ASC").fetchall()
        rpt_rows = conn.execute("SELECT * FROM fight_report ORDER BY id ASC").fetchall()
        rel_rows = conn.execute("SELECT * FROM release_sign ORDER BY id ASC").fetchall()
        rpt_locks = _report_lock_map(conn)
        rel_locks = _release_lock_map(conn)

        rpt_by_chk: dict[str, list[sqlite3.Row]] = {}
        for r in rpt_rows:
            rpt_by_chk.setdefault(r["chk_no"], []).append(r)
        rel_by_rpt: dict[str, list[sqlite3.Row]] = {}
        for r in rel_rows:
            rel_by_rpt.setdefault(r["rpt_no"], []).append(r)

        keys_set: list[str] = []
        seen: set[str] = set()
        for r in chk_rows:
            if r["chk_no"] not in seen:
                seen.add(r["chk_no"]); keys_set.append(r["chk_no"])
        for r in rpt_rows:
            if r["chk_no"] not in seen:
                seen.add(r["chk_no"]); keys_set.append(r["chk_no"])

        keys = [_build_key_view(conn, k, rpt_by_chk, rel_by_rpt, rpt_locks, rel_locks) for k in keys_set]
        ledger = ledger_check(conn)

    state_counts: dict[str, int] = {}
    false_greens: list[dict[str, Any]] = []
    for kv in keys:
        state_counts[kv["state"]] = state_counts.get(kv["state"], 0) + 1
        if kv["false_green"]:
            for rv in kv["reports"]:
                if rv["false_green"]:
                    false_greens.append({"layer": "report", "chk_no": kv["chk_no"],
                                         "ref": rv["rpt_no"], "stored_status": rv["status"],
                                         "reason": kv["reason"]})
            for rv in kv["releases"]:
                if rv["false_green"]:
                    false_greens.append({"layer": "release", "chk_no": kv["chk_no"],
                                         "ref": rv["rel_no"], "rpt_no": rv["rpt_no"],
                                         "stored_status": rv["status"], "reason": kv["reason"]})
        # 校验层假绿：状态自称通过但摘要客观不齐
        cs = kv["checksum"]
        if cs["status"] and status_is_pass(cs["status"]) and not cs["complete"]:
            false_greens.append({"layer": "checksum", "chk_no": kv["chk_no"],
                                 "ref": kv["chk_no"], "stored_status": cs["status"],
                                 "reason": kv["reason"]})

    return {
        "generated_at": now_iso(),
        "title": "校验主册 → 对抗报告 → 签发预挂 对账闸口",
        "keys": keys,
        "summary": {
            "keys": len(keys),
            **{k: state_counts.get(k, 0) for k in
               ("missing_summary", "ready_to_report", "ready_to_sign", "signed", "score_empty")},
            "shadow_reports": len(ledger["shadow_reports"]),
            "false_greens": len(false_greens),
            "issue_locks": ledger["report_issue_locks"],
            "sign_locks": ledger["release_sign_locks"],
        },
        "false_greens": false_greens,
        "ledger": ledger,
        "throughput": throughput(),
    }


def checksum_queue() -> dict[str, Any]:
    rec = reconcile()
    return {"title": "校验列表·齐套闸口", "keys": rec["keys"], "ledger": rec["ledger"],
            "summary": rec["summary"], "throughput": rec["throughput"]}


def report_queue() -> dict[str, Any]:
    rec = reconcile()
    return {"title": "报告详情·出报候补闸口", "keys": rec["keys"], "ledger": rec["ledger"],
            "summary": rec["summary"], "false_greens": rec["false_greens"],
            "throughput": rec["throughput"]}


def release_queue() -> dict[str, Any]:
    rec = reconcile()
    return {"title": "签发预挂·对账闸口", "keys": rec["keys"], "ledger": rec["ledger"],
            "summary": rec["summary"], "false_greens": rec["false_greens"],
            "throughput": rec["throughput"]}


# ---------------------------------------------------------------------------
# 列表行注解：让既有 GET /api/checksums|reports|releases 也自带红/绿判定
# ---------------------------------------------------------------------------

def annotate_checksum(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    cs = chk_state(str(row.get("chk_no") or ""))
    item["gate_complete"] = cs["complete"]
    item["gate_code"] = cs["code"]
    item["gate_reason"] = cs["reason"] if not cs["complete"] else ""
    item["missing_cells"] = cs["missing_cells"]
    return item


def annotate_report(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    with connect() as conn:
        cs = chk_state_conn(conn, str(row.get("chk_no") or ""))
        ident = report_identity(conn, row)
    item["chk_complete"] = cs["complete"]
    item["official_edge"] = ident["official"]
    item["lock_bound"] = ident["lock_bound"]
    item["shadow"] = not cs["complete"]
    item["false_green"] = bool(ident["claims_issued"] and not cs["complete"])
    item["gate_reason"] = cs["reason"] if not cs["complete"] else ""
    if not cs["complete"]:
        item["gate_state"] = "missing_summary"
    elif ident["official"]:
        item["gate_state"] = "issued"
    else:
        item["gate_state"] = "ready_to_report"
    return item


def annotate_release(row: dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    with connect() as conn:
        try:
            info = signability(conn, str(row.get("rpt_no") or ""))
            item["signable"] = info["signable"]
            item["gate_reason"] = info["reason"] if not info["signable"] else ""
            item["false_green"] = bool(status_is_signed(row.get("status")) and not info["signable"])
            item["gate_state"] = "signable" if info["signable"] else "blocked"
        except GateError as exc:
            item["signable"] = False
            item["gate_reason"] = exc.message
            item["false_green"] = bool(status_is_signed(row.get("status")))
            item["gate_state"] = "blocked"
    return item
