/* 畸形字节流台 · 对抗报告（malframe-06 闸口版） */
(function () {
  const api = "/api/reports";
  const title = "对抗报告";
  const holder = "reports_page";

  async function refresh() {
    const rows = await MF.get(api);
    const view = (rows.items || []).map((r) => ({
      id: r.id, rpt_no: r.rpt_no, chk_no: r.chk_no, score: r.score,
      verdict: r.verdict, status: r.status,
      边判定: r.false_green ? "假绿拦截" : (r.shadow ? "缺项影子·不得正式" :
        (r.official_edge ? "正式主边·出报锁" : "候补草稿")),
    }));
    MF.renderColumns(document.getElementById("data-table"), view,
      ["id", "rpt_no", "chk_no", "score", "verdict", "status", "边判定"]);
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
      if (btn) { btn.disabled = true; btn.dataset.busy = "1"; }
      try {
        const fd = new FormData(e.target);
        const body = {};
        fd.forEach((v, k) => { body[k] = v; });
        body.holder = holder;
        const out = await MF.post(api, body);
        MF.flash(title + "出报成功：" + (out.item && out.item.rpt_no) + "（出报锁已绑定该核验单）", false);
        e.target.reset();
        await loadAll();
      } catch (ex) { MF.flash(ex, true); }
      finally {
        if (btn) { btn.disabled = false; delete btn.dataset.busy; }
      }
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
