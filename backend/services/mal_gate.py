# -*- coding: utf-8 -*-
"""联读门闩 · 畸形字节流对抗编解码台。

在原有的七册快照/分诊/看板之上，挂载 services.chain_gate 的
“校验主册 ↔ 报告边 ↔ 签发预挂边”权威对账，使既有 /api/gate/* 口
也能给出每个核验单的唯一徽标、拒因与假绿清单。
"""
from __future__ import annotations
from typing import Any
from db import connect
from services.codec_core import probe_chain
from services import chain_gate


def snapshot(ref: str = "") -> dict[str, Any]:
    with connect() as conn:
        packs = {
        "samples": conn.execute("SELECT * FROM sample_inbound ORDER BY id DESC LIMIT 8").fetchall(),
        "frames": conn.execute("SELECT * FROM frame_parse ORDER BY id DESC LIMIT 8").fetchall(),
        "inflate": conn.execute("SELECT * FROM inflate_job ORDER BY id DESC LIMIT 8").fetchall(),
        "archives": conn.execute("SELECT * FROM archive_expand ORDER BY id DESC LIMIT 8").fetchall(),
        "checksums": conn.execute("SELECT * FROM checksum_verify ORDER BY id DESC LIMIT 8").fetchall(),
        "reports": conn.execute("SELECT * FROM fight_report ORDER BY id DESC LIMIT 8").fetchall(),
        "releases": conn.execute("SELECT * FROM release_sign ORDER BY id DESC LIMIT 8").fetchall(),
        }
    out = {k: [dict(r) for r in rows] for k, rows in packs.items()}
    checks = []
    for k, rows in out.items():
        ok = bool(rows)
        checks.append({
            "title": k,
            "ok": ok,
            "detail": ("已有记录" if ok else "尚无记录") + (f" · 引用={ref}" if ref else ""),
        })
    from services.rules import rules_bundle
    recon = chain_gate.reconcile()
    return {
        "ref": ref,
        "pages": out,
        "rules": rules_bundle(),
        "reconcile": recon,
        "readiness": {
            "summary_zh": "编解码链齐套概览（含校验-报告-签发对账）",
            "checks": checks,
        },
    }


def triage() -> dict[str, Any]:
    items = []
    snap = snapshot()
    for c in snap["readiness"]["checks"]:
        if not c["ok"]:
            items.append({"kind": "缺册", "ref": c["title"], "text": c["detail"]})

    # 跨工序闸口：逐键给出缺摘要拒因 / 假绿拦截（校验、报告、签发三层）。
    recon = snap["reconcile"]
    for kv in recon["keys"]:
        if kv["state"] == "missing_summary":
            items.append({
                "kind": "缺摘要拒出报",
                "ref": kv["chk_no"],
                "text": kv["reason"],
                "code": "CHECKSUM_INCOMPLETE",
                "state": kv["state"],
            })
        elif kv["state"] == "score_empty":
            items.append({
                "kind": "对抗分空",
                "ref": kv["chk_no"],
                "text": kv["reason"],
                "code": "SCORE_EMPTY",
                "state": kv["state"],
            })
        if kv.get("false_green"):
            items.append({
                "kind": "假绿拦截",
                "ref": kv["chk_no"],
                "text": "存在自称正式/已签发但校验未齐的行，已按影子/不可签发标红，不得刷绿",
                "code": "FALSE_GREEN_DETECTED",
                "state": kv["state"],
            })
    for fg in recon.get("false_greens", []):
        items.append({
            "kind": "假绿·" + str(fg["layer"]),
            "ref": str(fg.get("ref")),
            "text": f"{fg['layer']} 层 {fg.get('ref')} 状态={fg.get('stored_status')} 未通过客观对账",
            "code": "FALSE_GREEN",
        })
    if not recon["ledger"]["consistent"]:
        items.append({"kind": "账实不符", "ref": "ledger",
                      "text": "存在悬空边/断裂锁：" + chain_gate.ledger_check()["note"],
                      "code": "LEDGER_MISMATCH"})

    for slug, _, table, title, *_ in [('samples', 'samples_svc', 'sample_inbound', '样本入库', 'sample_tag', 'blob_kind', 'size_bytes', ['sample_tag', 'blob_kind', 'size_bytes', 'fixture_path']), ('frames', 'frames_svc', 'frame_parse', '魔数与帧解析', 'frame_no', 'sample_tag', 'magic_hex', ['frame_no', 'sample_tag', 'magic_hex', 'payload_len']), ('inflate', 'inflate_svc', 'inflate_job', '压缩层解压', 'job_no', 'frame_no', 'algo', ['job_no', 'frame_no', 'algo', 'ratio']), ('archives', 'archives_svc', 'archive_expand', '归档展开', 'arc_no', 'job_no', 'inner_count', ['arc_no', 'job_no', 'inner_count', 'depth']), ('checksums', 'checksums_svc', 'checksum_verify', '校验和核验', 'chk_no', 'arc_no', 'algo', ['chk_no', 'arc_no', 'expect_hex', 'got_hex']), ('reports', 'reports_svc', 'fight_report', '对抗报告', 'rpt_no', 'chk_no', 'score', ['rpt_no', 'chk_no', 'score', 'verdict']), ('releases', 'releases_svc', 'release_sign', '放行签发', 'rel_no', 'rpt_no', 'signer', ['rel_no', 'rpt_no', 'signer', 'seal'])]:
        with connect() as conn:
            bad = conn.execute(
                f"SELECT count(*) AS c FROM {table} WHERE status IN ('失败','坏魔数','截断','越界')"
            ).fetchone()["c"]
        if bad:
            items.append({"kind": "对抗未闭", "ref": title, "text": f"有{bad}条失败或畸形态"})
    from services.rules import all_rule_entries
    for e in all_rule_entries():
        if e.get("status") in {"草稿", "试解", "失败"}:
            items.append({"kind": "规则提示", "ref": e["slug"], "text": e["hint"]})
    return {"count": len(items), "items": items, "reconcile": recon}


def board() -> dict[str, Any]:
    t = triage()
    from services.rules import rules_bundle
    return {
        "title": "畸形字节流对抗编解码台",
        "triage": {k: v for k, v in t.items() if k != "reconcile"},
        "reconcile": t.get("reconcile"),
        "chain": "样本入库 → 魔数帧解析 → 压缩解压 → 归档展开 → 校验核验 → 对抗报告 → 放行签发",
        "rules": rules_bundle(),
    }


def run_probe(hex_payload: str, expect: str = "") -> dict[str, Any]:
    data = bytes.fromhex(hex_payload.replace(" ", "")) if hex_payload else b""
    return probe_chain(data, expect or None)
