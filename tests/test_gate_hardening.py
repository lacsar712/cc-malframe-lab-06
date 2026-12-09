# -*- coding: utf-8 -*-
"""malframe-06 事故加固回归测试。

覆盖任务书的三个具名失败测与账实/压测要求：
- 失败测甲：报告主行已落、挂靠边已绑，但校验仍缺项；新出报写口同拒且不新增行。
- 失败测乙：签发预挂对账不得把缺项报告刷成可签发假绿；注入假绿后三层（校验/报告/签发）均被标红。
- 争用失败测：同一核验单两台（校验列表页 / 报告详情页）并发抢出报，仅一台落主边，败者 409。
- 徽标唯一取舍：missing_summary → ready_to_report → ready_to_sign → signed 单徽单动作翻转。
- 账实对账：主册/报告边/签发边/锁台账一致，悬空边与影子报告可被检出。
- 写入压测（有界）：多键并发零撞车、单键风暴仅一胜。
- HTTP 路由（进程内 handle）三队列同拒、补齐翻转全链路、observer 只读 403。
- 界面标记：三页含缺摘要拒因/出报锁/吞吐/对账/看板元素，common.js 提供对应渲染器。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import pytest

from services import reports_svc, releases_svc, checksums_svc

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 隔离数据库 fixture：每个用例一个全新 tmp 库并播入种子事故链
# ---------------------------------------------------------------------------

@pytest.fixture()
def cg(tmp_path, monkeypatch):
    import db
    monkeypatch.setattr(db, "DATA", tmp_path)
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "malframe.sqlite3")
    monkeypatch.setenv("MALFRAME_DATA", str(tmp_path))
    db.ensure_db()
    import seed
    seed.seed_data()
    from services import chain_gate
    return chain_gate


def _insert_complete_chk(cg, chk_no: str, hex_byte: str = "ab", status: str = "已完成") -> None:
    h = hex_byte * 32
    with cg.connect() as conn:
        conn.execute(
            "INSERT INTO checksum_verify(chk_no,arc_no,algo,expect_hex,got_hex,status,note,actor,created_at,updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,datetime('now'),datetime('now'))",
            (chk_no, "ARC-T", "sha256", h, h, status, "test", "pytest"),
        )
        conn.commit()


def _login(token_user: str = "admin", password: str = "admin123") -> str:
    import http_core
    st, raw, _ct, _set, _del, _redir = http_core.handle(
        "POST", "/api/login", {"username": token_user, "password": password}, {}, {}
    )
    assert st == 200, raw
    return json.loads(raw)["token"]


def _http(method: str, path: str, token: str | None = None, body: dict | None = None):
    import http_core
    headers = {"X-Malframe-Token": token} if token else {}
    st, raw, _ct, *_ = http_core.handle(method, path, body or {}, {}, headers)
    try:
        return st, json.loads(raw)
    except (ValueError, TypeError):
        return st, raw.decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# 失败测甲
# ---------------------------------------------------------------------------

def test_jia_shadow_report_main_row_persists_but_checksum_missing(cg):
    cs = cg.chk_state("CHK-01")
    assert cs["complete"] is False
    assert cs["code"] == "CHECKSUM_INCOMPLETE"
    assert "摘要不一致" in cs["reason"]

    # 事故面加厚：对抗报告主行仍在，且报告挂靠边（chk_no）已绑；签发预挂边也在。
    with cg.connect() as conn:
        rpt = conn.execute("SELECT * FROM fight_report WHERE rpt_no='RPT-01'").fetchone()
        rel = conn.execute("SELECT * FROM release_sign WHERE rel_no='REL-01'").fetchone()
    assert rpt is not None and rpt["chk_no"] == "CHK-01"
    assert rel is not None and rel["rpt_no"] == "RPT-01"

    # 新出报写口必须拒绝，且不得新增报告行/锁行。
    with pytest.raises(cg.GateError) as ei:
        cg.issue_report(
            {"rpt_no": "RPT-JIA-NEW", "chk_no": "CHK-01", "score": 12,
             "verdict": "x", "status": "正式"}, "pytest")
    assert ei.value.http_status == 400
    assert ei.value.code == "CHECKSUM_INCOMPLETE"
    with cg.connect() as conn:
        n_rep = conn.execute("SELECT COUNT(*) AS c FROM fight_report WHERE chk_no='CHK-01'").fetchone()["c"]
        n_lk = conn.execute("SELECT COUNT(*) AS c FROM report_issue_lock WHERE chk_no='CHK-01'").fetchone()["c"]
    assert n_rep == 1 and n_lk == 0

    rec = cg.reconcile()
    k = next(k for k in rec["keys"] if k["chk_no"] == "CHK-01")
    assert k["state"] == "missing_summary"
    assert k["badge"] == {"tone": "block", "text": "缺摘要·拒出报"}
    assert k["action"] is None  # 缺项意图不得再点出报
    rv = next(r for r in k["reports"] if r["rpt_no"] == "RPT-01")
    assert rv["edge_bound"] is True
    assert rv["shadow"] is True
    assert rv["official"] is False
    # 账实一致且影子报告被登记，不得当正式。
    assert rec["ledger"]["consistent"] is True
    assert "RPT-01" in {s["rpt_no"] for s in rec["ledger"]["shadow_reports"]}


def test_jia_three_queues_all_reject_missing_key(cg):
    for queue_fn in (cg.checksum_queue, cg.report_queue, cg.release_queue):
        q = queue_fn()
        k = next(k for k in q["keys"] if k["chk_no"] == "CHK-01")
        assert k["state"] == "missing_summary"
        assert k["action"] is None
        assert k["badge"]["tone"] == "block"


# ---------------------------------------------------------------------------
# 失败测乙：假绿分属校验 / 报告 / 签发，且签发侧独立守红
# ---------------------------------------------------------------------------

def test_yi_release_queue_never_marks_missing_chain_signable(cg):
    info = cg.signability_safe("RPT-01")
    assert info["signable"] is False
    assert "CHK-01" in info["reason"] or "未齐" in info["reason"] or "影子" in info["reason"]

    with pytest.raises(cg.GateError) as ei:
        cg.issue_release(
            {"rel_no": "REL-YI-NEW", "rpt_no": "RPT-01", "signer": "u",
             "seal": "s", "status": "已签发"}, "pytest")
    assert ei.value.http_status == 400
    assert ei.value.code == "CHAIN_NOT_SIGNABLE"

    # 状态提拔路径同样不得造绿（报告层 + 签发层各自独立守卫）。
    from services import reports_svc, releases_svc
    with cg.connect() as conn:
        rpt_id = conn.execute("SELECT id FROM fight_report WHERE rpt_no='RPT-01'").fetchone()["id"]
        rel_id = conn.execute("SELECT id FROM release_sign WHERE rel_no='REL-01'").fetchone()["id"]
    with pytest.raises(cg.GateError) as e1:
        reports_svc.update_status(rpt_id, "正式", "pytest")
    assert e1.value.code == "CHECKSUM_INCOMPLETE"
    with pytest.raises(cg.GateError) as e2:
        releases_svc.update_status(rel_id, "已签发", "pytest")
    assert e2.value.code == "CHAIN_NOT_SIGNABLE"


def test_yi_tampered_false_greens_detected_on_all_three_layers(cg):
    # 事故注入：把缺项链上的报告/签发行直接刷成“正式/已签发”，
    # 并造一条“状态自称通过但摘要客观不齐”的校验行（校验层假绿）。
    with cg.connect() as conn:
        conn.execute("UPDATE fight_report SET status='正式' WHERE rpt_no='RPT-01'")
        conn.execute("UPDATE release_sign SET status='已签发', seal='FAKE' WHERE rel_no='REL-01'")
        conn.execute(
            "INSERT INTO checksum_verify(chk_no,arc_no,algo,expect_hex,got_hex,status,note,actor,created_at,updated_at)"
            " VALUES ('CHK-FG','ARC-FG','sha256',?,?, '已完成','fake-pass','attacker',datetime('now'),datetime('now'))",
            ("aa" * 32, "bb" * 32),
        )
        conn.commit()

    rec = cg.reconcile()
    k01 = next(k for k in rec["keys"] if k["chk_no"] == "CHK-01")
    assert k01["state"] == "missing_summary"  # 客观缺项不因 stored 状态变绿
    layers = {(f["layer"], f["ref"]) for f in rec["false_greens"]}
    assert ("checksum", "CHK-FG") in layers
    assert ("report", "RPT-01") in layers
    assert ("release", "REL-01") in layers

    # 列表注解侧也必须是假绿/不可签发。
    rel_row = next(r for r in releases_svc.list_items() if r["rel_no"] == "REL-01")
    assert rel_row["false_green"] is True and rel_row["signable"] is False
    rpt_row = next(r for r in reports_svc.list_items() if r["rpt_no"] == "RPT-01")
    assert rpt_row["false_green"] is True and rpt_row["shadow"] is True

    # 即使只动报告写口相关代码，签发对账仍由 join 判定独立守红。
    q = cg.release_queue()
    kq = next(k for k in q["keys"] if k["chk_no"] == "CHK-01")
    assert kq["action"] is None and kq["badge"]["tone"] == "block"


# ---------------------------------------------------------------------------
# 徽标唯一取舍 + 补齐翻转（同一键只许一种可推进现行）
# ---------------------------------------------------------------------------

def test_single_badge_flip_lifecycle(cg):
    from services import checksums_svc
    checksums_svc.create_item(
        {"chk_no": "CHK-FLIP", "arc_no": "ARC-F", "algo": "sha256",
         "expect_hex": "cf" * 32, "got_hex": "00" * 32, "status": "待验"}, "pytest")

    def view():
        rec = cg.reconcile()
        return next(k for k in rec["keys"] if k["chk_no"] == "CHK-FLIP")

    k = view()
    assert k["state"] == "missing_summary"
    assert k["badge"]["tone"] == "block" and "缺摘要" in k["badge"]["text"]
    assert k["action"] is None

    item = cg.complete_checksum("CHK-FLIP", "pytest")
    assert item["gate"]["complete"] is True
    k = view()
    assert k["state"] == "ready_to_report"
    assert k["badge"]["tone"] == "go" and "可出报" in k["badge"]["text"]
    assert k["action"] == {"name": "issue_report", "label": k["action"]["label"],
                           "endpoint": "/api/reports", "method": "POST", "chk_no": "CHK-FLIP"} or \
           k["action"]["name"] == "issue_report"
    assert k["action"]["chk_no"] == "CHK-FLIP"

    cg.issue_report({"rpt_no": "RPT-FLIP", "chk_no": "CHK-FLIP", "score": 88,
                     "verdict": "flip", "status": "正式", "holder": "checksums_page"}, "pytest")
    k = view()
    assert k["state"] == "ready_to_sign"
    assert k["badge"]["tone"] == "go"
    assert k["action"]["name"] == "sign_release"
    assert k["action"]["rpt_no"] == "RPT-FLIP"  # 出报动作已消失，缺项意图不得再点出报

    cg.issue_release({"rel_no": "REL-FLIP", "rpt_no": "RPT-FLIP", "signer": "admin",
                      "seal": "SEALF", "status": "已签发", "holder": "releases_page"}, "pytest")
    k = view()
    assert k["state"] == "signed"
    assert k["badge"]["tone"] == "ok"
    assert k["action"] is None

    with pytest.raises(cg.GateError) as ei:
        cg.issue_release({"rel_no": "REL-FLIP2", "rpt_no": "RPT-FLIP", "signer": "a",
                           "seal": "x", "status": "已签发"}, "pytest")
    assert ei.value.http_status == 409 and ei.value.code == "RELEASE_LOCKED"


def test_seed_happy_chains_have_distinct_single_states(cg):
    rec = cg.reconcile()
    by = {k["chk_no"]: k for k in rec["keys"]}
    assert by["CHK-OK-01"]["state"] == "ready_to_sign"
    assert by["CHK-OK-01"]["action"]["name"] == "sign_release"
    assert by["CHK-DONE-01"]["state"] == "signed"
    assert by["CHK-DONE-01"]["action"] is None
    assert rec["ledger"]["consistent"] is True


# ---------------------------------------------------------------------------
# 争用失败测：双台同核验单抢出报
# ---------------------------------------------------------------------------

def test_contention_two_consoles_race_single_issue(cg):
    _insert_complete_chk(cg, "CHK-RACE-T", "9e")
    barrier = threading.Barrier(2)
    results: list[tuple] = []

    def race(rpt_no: str, holder: str) -> None:
        barrier.wait()
        try:
            item = cg.issue_report(
                {"rpt_no": rpt_no, "chk_no": "CHK-RACE-T", "score": 71,
                 "verdict": "race", "status": "正式", "holder": holder}, "pytest")
            results.append(("ok", item["rpt_no"]))
        except cg.GateError as exc:
            results.append(("gate", exc.http_status, exc.code))

    t1 = threading.Thread(target=race, args=("RPT-RACE-T-A", "checksums_page"))
    t2 = threading.Thread(target=race, args=("RPT-RACE-T-B", "reports_page"))
    t1.start(); t2.start()
    t1.join(15); t2.join(15)
    assert not t1.is_alive() and not t2.is_alive()
    assert sorted(r[0] for r in results) == ["gate", "ok"]
    assert sum(1 for r in results if r[0] == "gate" and r[2] == "REPORT_LOCKED") == 1

    with cg.connect() as conn:
        n_rep = conn.execute("SELECT COUNT(*) AS c FROM fight_report WHERE chk_no='CHK-RACE-T'").fetchone()["c"]
        n_lk = conn.execute("SELECT COUNT(*) AS c FROM report_issue_lock WHERE chk_no='CHK-RACE-T'").fetchone()["c"]
        dup = conn.execute(
            "SELECT chk_no, COUNT(*) c FROM report_issue_lock GROUP BY chk_no HAVING c>1"
        ).fetchall()
    assert n_rep == 1 and n_lk == 1 and not dup
    assert cg.ledger_check()["consistent"] is True


# ---------------------------------------------------------------------------
# 账实对账
# ---------------------------------------------------------------------------

def test_ledger_detects_orphan_edge_and_broken_lock(cg):
    with cg.connect() as conn:
        conn.execute(
            "INSERT INTO fight_report(rpt_no,chk_no,score,verdict,status,note,actor,created_at,updated_at)"
            " VALUES ('RPT-ORPHAN','CHK-GHOST',1.0,'x','正式','orphan','t',datetime('now'),datetime('now'))")
        conn.commit()
    led = cg.ledger_check()
    assert led["consistent"] is False
    assert any(o["rpt_no"] == "RPT-ORPHAN" for o in led["orphan_report_edges"])


# ---------------------------------------------------------------------------
# 写入压测（有界回归版；线上长压见 /tmp/mf-scripts/stress_keepalive.py）
# ---------------------------------------------------------------------------

def test_sustained_distinct_keys_zero_collision(cg):
    n_keys, workers = 48, 12
    for i in range(n_keys):
        _insert_complete_chk(cg, f"CHK-PRESS-{i:03d}", f"{i % 256:02x}")

    def one(i: int) -> str:
        try:
            cg.issue_report(
                {"rpt_no": f"RPT-PRESS-{i:03d}", "chk_no": f"CHK-PRESS-{i:03d}",
                 "score": 50 + i % 40, "verdict": "press", "status": "正式"}, "press")
            return "ok"
        except cg.GateError as exc:
            return f"gate-{exc.http_status}-{exc.code}"

    with ThreadPoolExecutor(max_workers=workers) as ex:
        codes = list(ex.map(one, range(n_keys)))
    assert all(c == "ok" for c in codes), {c for c in codes if c != "ok"}

    with cg.connect() as conn:
        n_rep = conn.execute(
            "SELECT COUNT(*) AS c FROM fight_report WHERE chk_no LIKE 'CHK-PRESS-%'").fetchone()["c"]
        n_lk = conn.execute(
            "SELECT COUNT(*) AS c FROM report_issue_lock WHERE chk_no LIKE 'CHK-PRESS-%'").fetchone()["c"]
        dup = conn.execute(
            "SELECT chk_no, COUNT(*) c FROM report_issue_lock GROUP BY chk_no HAVING c>1").fetchall()
    assert n_rep == n_keys and n_lk == n_keys and not dup
    assert cg.ledger_check()["consistent"] is True


def test_same_key_storm_exactly_one_winner(cg):
    _insert_complete_chk(cg, "CHK-STORM-T", "ab")
    m = 16
    barrier = threading.Barrier(m)
    outcomes: list[str] = []
    guard = threading.Lock()

    def one(i: int) -> None:
        barrier.wait()
        try:
            cg.issue_report(
                {"rpt_no": f"RPT-STORM-T-{i:03d}", "chk_no": "CHK-STORM-T",
                 "score": 1, "verdict": "storm", "status": "正式"}, "storm")
            res = "ok"
        except cg.GateError as exc:
            res = f"{exc.http_status}:{exc.code}"
        with guard:
            outcomes.append(res)

    with ThreadPoolExecutor(max_workers=m) as ex:
        list(ex.map(one, range(m)))
    assert outcomes.count("ok") == 1
    assert outcomes.count("409:REPORT_LOCKED") == m - 1
    with cg.connect() as conn:
        n_rep = conn.execute(
            "SELECT COUNT(*) AS c FROM fight_report WHERE chk_no='CHK-STORM-T'").fetchone()["c"]
        n_lk = conn.execute(
            "SELECT COUNT(*) AS c FROM report_issue_lock WHERE chk_no='CHK-STORM-T'").fetchone()["c"]
    assert n_rep == 1 and n_lk == 1


def test_throughput_metrics_record_success_and_conflict(cg):
    _insert_complete_chk(cg, "CHK-METRIC-T", "cd")
    cg.issue_report({"rpt_no": "RPT-METRIC-T", "chk_no": "CHK-METRIC-T", "score": 1,
                      "verdict": "m", "status": "正式"}, "t")
    try:
        cg.issue_report({"rpt_no": "RPT-METRIC-T2", "chk_no": "CHK-METRIC-T", "score": 1,
                         "verdict": "m", "status": "正式"}, "t")
    except cg.GateError:
        pass
    tp = cg.throughput()
    assert tp["totals"]["report"]["success"] >= 1
    assert tp["totals"]["report"]["conflict"] >= 1
    assert "rate_per_sec_10s" in tp and "write_rate_10s_by_kind" in tp


# ---------------------------------------------------------------------------
# 校验行写入回归：expect_hex 必须落库（历史漏列导致 500）
# ---------------------------------------------------------------------------

def test_checksum_create_persists_expect_hex(cg):
    from services import checksums_svc
    item = checksums_svc.create_item(
        {"chk_no": "CHK-CREATE", "arc_no": "ARC-C", "algo": "sha256",
         "expect_hex": "ab" * 32, "got_hex": "ab" * 32, "status": "已完成"}, "pytest")
    assert item["expect_hex"] == "ab" * 32
    assert cg.chk_state("CHK-CREATE")["complete"] is True
    with pytest.raises(ValueError):
        checksums_svc.create_item(
            {"chk_no": "CHK-NOEXP", "arc_no": "ARC-C", "algo": "x", "got_hex": "aa"}, "pytest")


# ---------------------------------------------------------------------------
# HTTP 路由层（进程内 handle，不占端口）：三队列同拒 + 翻转全链路 + 只读角色
# ---------------------------------------------------------------------------

def test_http_router_three_surfaces_and_flip(cg):
    token = _login()
    st, rec = _http("GET", "/api/gate/reconcile", token)
    assert st == 200
    k01 = next(k for k in rec["keys"] if k["chk_no"] == "CHK-01")
    assert k01["state"] == "missing_summary" and k01["action"] is None

    for q in ("/api/checksums/queue", "/api/reports/queue", "/api/releases/queue"):
        st, qd = _http("GET", q, token)
        assert st == 200
        k = next(k for k in qd["keys"] if k["chk_no"] == "CHK-01")
        assert k["state"] == "missing_summary" and k["action"] is None

    st, body = _http("POST", "/api/reports", token,
                     {"rpt_no": "RPT-HTTP-BLOCK", "chk_no": "CHK-01", "score": 1,
                      "verdict": "x", "status": "正式"})
    assert st == 400 and body["code"] == "CHECKSUM_INCOMPLETE"
    st, body = _http("POST", "/api/releases", token,
                     {"rel_no": "REL-HTTP-BLOCK", "rpt_no": "RPT-01", "signer": "a",
                      "seal": "b", "status": "已签发"})
    assert st == 400 and body["code"] == "CHAIN_NOT_SIGNABLE"

    st, body = _http("POST", "/api/checksums/complete", token, {"chk_no": "CHK-01"})
    assert st == 200 and body["item"]["gate"]["complete"] is True

    st, rec2 = _http("GET", "/api/gate/reconcile", token)
    k01b = next(k for k in rec2["keys"] if k["chk_no"] == "CHK-01")
    assert k01b["state"] == "ready_to_report" and k01b["action"]["name"] == "issue_report"

    st, body = _http("POST", "/api/reports", token,
                     {"rpt_no": "RPT-HTTP-NEW", "chk_no": "CHK-01", "score": 90,
                      "verdict": "ok", "status": "正式", "holder": "reports_page"})
    assert st == 200, body
    st, rec3 = _http("GET", "/api/gate/reconcile", token)
    k01c = next(k for k in rec3["keys"] if k["chk_no"] == "CHK-01")
    assert k01c["state"] == "ready_to_sign" and k01c["action"]["name"] == "sign_release"

    st, body = _http("POST", "/api/releases", token,
                     {"rel_no": "REL-HTTP-NEW", "rpt_no": "RPT-HTTP-NEW", "signer": "admin",
                      "seal": "S1", "status": "已签发"})
    assert st == 200, body
    st, rec4 = _http("GET", "/api/gate/reconcile", token)
    k01d = next(k for k in rec4["keys"] if k["chk_no"] == "CHK-01")
    assert k01d["state"] == "signed" and k01d["action"] is None

    # 未登录一律 401
    st, _ = _http("GET", "/api/gate/reconcile", None)
    assert st == 401


def test_http_observer_role_is_readonly(cg):
    token = _login("observer")
    st, body = _http("POST", "/api/reports", token,
                     {"rpt_no": "RPT-OBS", "chk_no": "CHK-OK-01", "score": 1,
                      "verdict": "x", "status": "正式"})
    assert st == 403
    st, _ = _http("POST", "/api/checksums/complete", token, {"chk_no": "CHK-OK-01"})
    assert st == 403
    st, _ = _http("GET", "/api/gate/reconcile", token)
    assert st == 200


# ---------------------------------------------------------------------------
# 界面标记：缺摘要拒因 / 出报锁 / 吞吐指示 / 对账看板
# ---------------------------------------------------------------------------

def test_frontend_pages_carry_gate_markers():
    frontend = REPO_ROOT / "frontend"
    for page in ("checksums.html", "reports.html", "releases.html"):
        txt = (frontend / page).read_text(encoding="utf-8")
        for marker in ("缺摘要", "出报锁", "吞吐", "对账",
                       "gate-board", "throughput-indicator", "ledger-banner"):
            assert marker in txt, f"{page} 缺少标记 {marker}"
    common = (frontend / "js" / "common.js").read_text(encoding="utf-8")
    for fn in ("renderGateBoard", "renderThroughput", "renderLedger", "startThroughput"):
        assert fn in common, f"common.js 缺少 {fn}"
    css = (frontend / "css" / "malframe.css").read_text(encoding="utf-8")
    for marker in ("mf-badge", "throughput-tile", "gate-row", "lock-tag", "ledger-banner"):
        assert marker in css
