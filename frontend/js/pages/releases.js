/* 畸形字节流台 · 放行签发（malframe-06 闸口版） */
(function () {
  const api = "/api/releases";
  const title = "放行签发";
  const holder = "releases_page";

  async function refresh() {
    const rows = await MF.get(api);
    const view = (rows.items || []).map((r) => ({
      id: r.id, rel_no: r.rel_no, rpt_no: r.rpt_no, signer: r.signer,
      seal: r.seal, status: r.status,
      对账判定: r.false_green ? "假绿·不可签发" : (r.signable ? "链齐·可签发" : "阻断·" + String(r.gate_reason || "").slice(0, 40)),
    }));
    MF.renderColumns(document.getElementById("data-table"), view,
      ["id", "rel_no", "rpt_no", "signer", "seal", "status", "对账判定"]);
    const sum = await MF.get(api + "/summary");
    document.getElementById("summary-box").textContent = JSON.stringify(sum, null, 2);
  }

  async function loadGate() {
    const data = await MF.get("/api/gate/reconcile");
    MF.renderLedger(document.getElementById("ledger-banner"), data.ledger);
    MF.renderGateBoard(document.getElementById("gate-board"), data, { holder, onChanged: loadAll });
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
      const btn = e.target.querySelector('button[type="submit"]');
      if (btn) { btn.disabled = true; }
      try {
        const fd = new FormData(e.target);
        const body = {};
        fd.forEach((v, k) => { body[k] = v; });
        body.holder = holder;
        const out = await MF.post(api, body);
        MF.flash(title + "完成：" + (out.item && out.item.rel_no) + "（签发锁已绑定报告 " + (out.item && out.item.rpt_no) + "）", false);
        e.target.reset();
        await loadAll();
      } catch (ex) { MF.flash(ex, true); }
      finally { if (btn) btn.disabled = false; }
    };
    document.getElementById("btn-cross").onclick = async () => {
      try {
        const ref = document.getElementById("cross-ref").value.trim();
        const out = await MF.get("/api/gate/snapshot?ref=" + encodeURIComponent(ref));
        document.getElementById("cross-out").textContent = JSON.stringify(out, null, 2);
        MF.renderReadiness(document.getElementById("readiness-box"), out.readiness);
      } catch (ex) { MF.flash(ex, true); }
    };
    document.querySelectorAll("[data-throughput]").forEach((el) => MF.startThroughput(el));
  }

  function start() {
    bind();
    setTimeout(async () => {
      try { await MF.boot(title); await loadAll(); }
      catch (e) { MF.flash(e, true); }
    }, 50);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
