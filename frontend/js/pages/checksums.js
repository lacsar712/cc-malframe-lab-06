/* 畸形字节流台 · 校验和核验（malframe-06 闸口版） */
(function () {
  const api = "/api/checksums";
  const title = "校验和核验";
  const holder = "checksums_page";

  async function refresh() {
    const rows = await MF.get(api);
    const view = (rows.items || []).map((r) => ({
      id: r.id, chk_no: r.chk_no, status: r.status,
      expect_hex: r.expect_hex, got_hex: r.got_hex,
      齐套判定: r.gate_complete ? "齐套" : "缺项·" + String(r.gate_reason || "").slice(0, 46),
    }));
    MF.renderColumns(document.getElementById("data-table"), view,
      ["id", "chk_no", "status", "expect_hex", "got_hex", "齐套判定"]);
    const sum = await MF.get(api + "/summary");
    document.getElementById("summary-box").textContent = JSON.stringify(sum, null, 2);
  }

  async function loadGate() {
    const data = await MF.get("/api/gate/reconcile");
    MF.renderLedger(document.getElementById("ledger-banner"), data.ledger);
    MF.renderGateBoard(document.getElementById("gate-board"), data, {
      holder,
      onChanged: loadAll,
    });
  }

  async function loadAll() {
    await Promise.all([refresh(), loadGate()]);
  }

  function bind() {
    MF.wireChrome();
    document.getElementById("btn-refresh").onclick = () => refresh().catch((e) => MF.flash(e, true));
    const gateBtn = document.getElementById("btn-gate-refresh");
    if (gateBtn) gateBtn.onclick = () => loadGate().catch((e) => MF.flash(e, true));

    document.getElementById("action-form").onsubmit = async (e) => {
      e.preventDefault();
      try {
        const fd = new FormData(e.target);
        const body = {};
        fd.forEach((v, k) => { body[k] = v; });
        await MF.post(api, body);
        MF.flash(title + "校验行已写入", false);
        e.target.reset();
        await loadAll();
      } catch (ex) { MF.flash(ex, true); }
    };

    const completeBtn = document.getElementById("btn-complete-chk");
    if (completeBtn) completeBtn.onclick = async () => {
      const input = document.getElementById("complete-chk");
      const chk = (input.value || "").trim();
      if (!chk) { MF.flash("请输入要补齐的核验单号 chk_no", true); return; }
      try {
        const out = await MF.post("/api/checksums/complete", { chk_no: chk });
        MF.flash("已补齐 " + chk + "：实测摘要对齐期望并闭环（" + (out.item && out.item.status) + "），可出报态已翻绿", false);
        input.value = "";
        await loadAll();
      } catch (ex) { MF.flash(ex, true); }
    };

    document.getElementById("btn-cross").onclick = async () => {
      try {
        const ref = document.getElementById("cross-ref").value.trim();
        const out = await MF.get("/api/gate/snapshot?ref=" + encodeURIComponent(ref));
        document.getElementById("cross-out").textContent = JSON.stringify(out, null, 2);
        MF.renderReadiness(document.getElementById("readiness-box"), out.readiness);
      } catch (ex) { MF.flash(ex, true); }
    };

    const bp = document.getElementById("btn-probe");
    if (bp) bp.onclick = async () => {
      try {
        const hex = document.getElementById("probe-hex").value.trim();
        const out = await MF.post("/api/codec/checksum", { hex });
        document.getElementById("probe-out").textContent = JSON.stringify(out, null, 2);
      } catch (ex) { MF.flash(ex, true); }
    };

    document.querySelectorAll("[data-throughput]").forEach((el) => MF.startThroughput(el));
  }

  function start() {
    bind();
    setTimeout(async () => {
      try {
        await MF.boot(title);
        await loadAll();
      } catch (e) { MF.flash(e, true); }
    }, 50);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
