window.MF = {
  tokenKey: "malframe_token",
  getToken() { try { return sessionStorage.getItem(this.tokenKey) || ""; } catch (_) { return ""; } },
  setToken(token) {
    try {
      if (token) sessionStorage.setItem(this.tokenKey, token);
      else sessionStorage.removeItem(this.tokenKey);
    } catch (_) {}
  },
  headers(extra) {
    const h = Object.assign({}, extra || {});
    const token = this.getToken();
    if (token) h["X-Malframe-Token"] = token;
    return h;
  },
  wireChrome() {
    const btn = document.getElementById("btn-logout");
    if (btn && !btn.dataset.bound) {
      btn.dataset.bound = "1";
      btn.onclick = async () => {
        try { await this.post("/api/logout", {}); } catch (_) {}
        this.setToken("");
        location.href = "/login";
      };
    }
    document.querySelectorAll("nav.mf-bottom a").forEach((a) => {
      if (location.pathname.endsWith(a.getAttribute("href"))) a.classList.add("active");
    });
  },
  chipForStatus(st) {
    const s = String(st || "");
    if (["失败", "截断", "坏魔数", "越界"].some((x) => s.includes(x))) return '<span class="chip warn">' + s + "</span>";
    if (["正式", "已签发", "已完成"].some((x) => s.includes(x))) return '<span class="chip ok">' + s + "</span>";
    return '<span class="chip">' + s + "</span>";
  },
  async boot(title) {
    this.wireChrome();
    let me = null;
    try { me = await this.get("/api/me"); } catch (_) { me = null; }
    if (!me || !me.user) { location.href = "/login"; return; }
    this.user = me.user;
    const banner = document.getElementById("session-banner");
    if (banner) banner.textContent = me.user.username + " · " + me.user.role + (title ? " · " + title : "");
    if (me.user.role !== "dispatcher") {
      document.querySelectorAll("[data-write-only]").forEach((el) => {
        el.style.opacity = .5;
        el.querySelectorAll("input,button,select,textarea").forEach(i => i.disabled = true);
      });
    }
    this.renderChainHint();
  },
  renderChainHint() {
    const box = document.getElementById("triage-hint");
    if (!box) return;
    this.get("/api/gate/triage").then((data) => {
      if (!data.items || !data.items.length) {
        box.innerHTML = '<span class="chip ok">当前无阻断提示</span>';
        return;
      }
      box.innerHTML = "<p class=\"muted\">共 " + data.count + " 条</p><ul>" +
        data.items.slice(0, 12).map(i => "<li>" + this.chipForStatus(i.kind) + " " + i.ref + " · " + i.text + "</li>").join("") +
        "</ul>";
    }).catch((e) => { box.textContent = e.message || String(e); });
  },
  renderReadiness(el, readiness) {
    if (!el || !readiness) return;
    el.innerHTML = "<p>" + (readiness.summary_zh || "") + "</p>" + (readiness.checks || []).map(c =>
      '<div class="chip ' + (c.ok ? "ok" : "warn") + '">' + c.title + ": " + (c.ok ? "可继续" : "阻断") + '</div> <span class="muted">' + c.detail + "</span><br/>"
    ).join("");
  },
  async get(url) {
    const r = await fetch(url, { credentials: "same-origin", headers: this.headers() });
    if (r.status === 401) { this.setToken(""); location.href = "/login"; throw new Error("未登录"); }
    return r.json();
  },
  async post(url, body) {
    const r = await fetch(url, {
      method: "POST", credentials: "same-origin",
      headers: this.headers({ "Content-Type": "application/json" }),
      body: JSON.stringify(body || {})
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || data.reason || ("HTTP " + r.status));
    return data;
  },
  async api(method, url, body) {
    if (method === "GET") return this.get(url);
    const data = await this.post(url, body);
    if (data.token) this.setToken(data.token);
    return data;
  },
  renderTable(el, rows, prefer) {
    if (!el) return;
    if (!rows || !rows.length) { el.innerHTML = "<p class=\"muted\">暂无数据</p>"; return; }
    const keys = prefer && prefer.length ? [...new Set([...prefer, ...Object.keys(rows[0])])] : Object.keys(rows[0]);
    el.innerHTML = "<table><thead><tr>" + keys.map(k => "<th>" + k + "</th>").join("") + "</tr></thead><tbody>" +
      rows.map(r => "<tr>" + keys.map(k => {
        if (k === "status") return "<td>" + MF.chipForStatus(r[k]) + "</td>";
        return "<td>" + (r[k] ?? "") + "</td>";
      }).join("") + "</tr>").join("") + "</tbody></table>";
  },
  flash(msg, err) {
    const bar = document.getElementById("flash-bar");
    if (!bar) { alert(msg); return; }
    bar.classList.remove("hidden");
    bar.classList.toggle("err", !!err);
    bar.textContent = String(msg && msg.message ? msg.message : msg);
  },
  esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[c]));
  },
  currentUser() { return this.user || null; },
  canWrite() { const u = this.currentUser(); return !u || u.role === "dispatcher"; },
  randCode(prefix) {
    return prefix + "-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 7);
  },
  badgeHtml(b) {
    if (!b) return "";
    return '<span class="mf-badge ' + this.esc(b.tone) + '">' + this.esc(b.text) + "</span>";
  },
  statusChip(st) { return this.chipForStatus(st); },
  /* 对账总账横幅：校验主册 / 报告边 / 签发预挂边 是否账实一致 */
  renderLedger(el, ledger) {
    if (!el || !ledger) return;
    const L = ledger;
    const problems = [].concat(L.orphan_report_edges || [], L.orphan_release_edges || [],
      L.broken_report_locks || [], L.broken_release_locks || []);
    if (L.consistent && !problems.length) {
      el.className = "ledger-banner ok";
      el.innerHTML = "<strong>账实一致</strong> · 校验主册 " + L.checksum_master_rows +
        " 行 · 报告挂靠边 " + L.report_edge_rows + " 条 · 签发预挂边 " + L.release_edge_rows +
        " 条 · 出报锁 " + L.report_issue_locks + " · 签发锁 " + L.release_sign_locks +
        " · 缺项影子报告已隔离 " + (L.shadow_reports || []).length + " 条（不计正式）";
    } else {
      el.className = "ledger-banner bad";
      el.innerHTML = "<strong>账实不符 · 页面对账失败</strong><ul>" +
        problems.map((p) => "<li>" + this.esc(JSON.stringify(p)) + "</li>").join("") + "</ul>";
    }
  },
  /* 吞吐指示：近 10 秒滑动窗口 + 累计拒因/锁冲突 */
  renderThroughput(el, t) {
    if (!el || !t) return;
    el.className = "throughput-tile";
    el.innerHTML =
      '<span class="tp-label">写入吞吐指示</span>' +
      '<span class="tp-rate">' + this.esc(t.rate_per_sec_10s) + " 单/秒</span>" +
      '<span class="tp-sub">近10s ' + t.events_10s + " 笔 · 近60s " + t.events_60s + " 笔</span>" +
      '<span class="tp-sub ok">成功 ' + t.total_success + "</span>" +
      '<span class="tp-sub warn">缺摘要拒写 ' + t.total_blocked + "</span>" +
      '<span class="tp-sub lock">出报/签发锁冲突 ' + t.total_conflict + "</span>";
  },
  startThroughput(el) {
    if (!el || el.dataset.tpBound) return;
    el.dataset.tpBound = "1";
    const tick = async () => {
      try { this.renderThroughput(el, await this.get("/api/gate/throughput")); }
      catch (_) { /* 轮询静默，下一拍重试 */ }
    };
    tick();
    setInterval(tick, 2000);
  },
  /* 统一对账板：每个核验单只渲染一个徽标、一种可推进动作（或缺项阻断无动作） */
  renderGateBoard(el, data, opts) {
    if (!el) return;
    opts = opts || {};
    if (!data || !data.keys || !data.keys.length) {
      el.innerHTML = '<p class="muted">暂无核验键。</p>';
      return;
    }
    const sum = data.summary || {};
    let html = '<div class="gate-summary">' +
      '<span class="gs-item block">缺摘要阻断 ' + (sum.missing_summary || 0) + "</span>" +
      '<span class="gs-item go">可出报 ' + (sum.ready_to_report || 0) + "</span>" +
      '<span class="gs-item go">可签发 ' + (sum.ready_to_sign || 0) + "</span>" +
      '<span class="gs-item ok">已签发 ' + (sum.signed || 0) + "</span>" +
      '<span class="gs-item ' + (sum.false_greens ? "block" : "ok") + '">假绿拦截 ' + (sum.false_greens || 0) + "</span>" +
      "</div>";
    html += '<div class="gate-rows">';
    data.keys.forEach((k) => {
      const lock = k.issue_lock;
      const lockHtml = lock
        ? '<span class="lock-tag bound">出报锁：已绑定 ' + this.esc(lock.rpt_no) +
          "（" + this.esc(lock.holder || "api") + "）</span>"
        : '<span class="lock-tag free">出报锁：空闲</span>';
      const signLockHtml = k.sign_lock
        ? '<span class="lock-tag bound">签发锁：已绑定 ' + this.esc(k.sign_lock.rel_no || k.sign_lock.rpt_no) + "</span>"
        : '<span class="lock-tag free">签发锁：空闲</span>';
      const edges = (k.reports || []).map((r) =>
        '<li><span class="edge-rpt">' + this.esc(r.rpt_no) + "</span> " + this.statusChip(r.status) +
        (r.official ? '<span class="mf-badge go">正式主边</span>' : '<span class="mf-badge neutral">候补/影子</span>') +
        (r.shadow ? '<span class="mf-badge block">缺项影子</span>' : "") +
        (r.false_green ? '<span class="mf-badge block">假绿</span>' : "") +
        " <span class=\"muted\">挂靠 chk=" + this.esc(r.chk_no) + " · 分=" + this.esc(r.score) + "</span></li>"
      ).join("");
      const rels = (k.releases || []).map((r) =>
        '<li><span class="edge-rel">' + this.esc(r.rel_no) + "</span> " + this.statusChip(r.status) +
        (r.false_green ? '<span class="mf-badge block">对账判假绿·不可签发</span>' :
          (r.lock_bound ? '<span class="mf-badge ok">签发边已锁</span>' : '<span class="mf-badge neutral">预挂</span>')) +
        ' <span class="muted">→ rpt=' + this.esc(r.rpt_no) + "</span></li>"
      ).join("");
      let actionHtml = '<span class="action-none">本键当前无可推进动作（唯一现行态：' + this.esc(k.badge ? k.badge.text : k.state) + "）</span>";
      if (k.action && this.canWrite()) {
        const cls = k.action.name === "sign_release" ? "btn-sign" : "btn-issue";
        actionHtml = '<button type="button" class="gate-action ' + cls + '" data-act="' + k.action.name +
          '" data-key="' + this.esc(k.chk_no) + '" data-rpt="' + this.esc(k.action.rpt_no || k.canonical_rpt_no || "") +
          '">' + this.esc(k.action.label) + "</button>";
      } else if (k.action && !this.canWrite()) {
        actionHtml = '<button type="button" class="gate-action" disabled title="只读账号不可写">只读不可推进</button>';
      }
      html += '<div class="gate-row state-' + this.esc(k.state) + '" data-chk="' + this.esc(k.chk_no) + '">' +
        '<div class="gate-row-head"><span class="gate-key">' + this.esc(k.chk_no) + "</span>" + this.badgeHtml(k.badge) + "</div>" +
        '<div class="gate-reason"><strong>拒因/口径：</strong>' + this.esc(k.reason) + "</div>" +
        (k.missing_cells && k.missing_cells.length ? '<div class="missing-cells">缺格：' + k.missing_cells.map(this.esc).join("、") + "</div>" : "") +
        '<div class="gate-locks">' + lockHtml + signLockHtml + "</div>" +
        (edges ? '<ul class="edge-list">' + edges + "</ul>" : "") +
        (rels ? '<ul class="edge-list rel">' + rels + "</ul>" : "") +
        '<div class="gate-action-slot">' + actionHtml + "</div>" +
        "</div>";
    });
    html += "</div>";
    el.innerHTML = html;

    el.querySelectorAll("button.gate-action[data-act]").forEach((btn) => {
      btn.onclick = async () => {
        if (btn.dataset.busy) return;
        btn.dataset.busy = "1";
        const oldText = btn.textContent;
        btn.disabled = true;
        btn.textContent = "抢锁提交中…";
        try {
          const act = btn.dataset.act;
          const chk = btn.dataset.key;
          if (act === "issue_report") {
            const body = {
              rpt_no: MF.randCode("RPT-" + chk), chk_no: chk, score: 90,
              verdict: "校验齐套·对账出报", status: "正式", holder: opts.holder || "gate-board",
            };
            const out = await this.post("/api/reports", body);
            this.flash("出报成功：" + (out.item && out.item.rpt_no) + " 已绑定出报锁", false);
          } else {
            const rpt = btn.dataset.rpt;
            const body = {
              rel_no: MF.randCode("REL-" + rpt), rpt_no: rpt,
              signer: (this.currentUser() && this.currentUser().username) || "dispatcher",
              seal: MF.randCode("SEAL"), status: "已签发", holder: opts.holder || "gate-board",
            };
            const out = await this.post("/api/releases", body);
            this.flash("签发成功：" + (out.item && out.item.rel_no) + " 已落签发锁", false);
          }
          if (typeof opts.onChanged === "function") await opts.onChanged();
        } catch (ex) {
          this.flash(ex, true);
          if (typeof opts.onError === "function") opts.onError(ex);
        } finally {
          btn.dataset.busy = "";
          btn.disabled = false;
          btn.textContent = oldText;
        }
      };
    });
  },
  /* 只渲染指定列的精简台账表 */
  renderColumns(el, rows, columns) {
    if (!el) return;
    if (!rows || !rows.length) { el.innerHTML = '<p class="muted">暂无数据</p>'; return; }
    const cols = columns && columns.length ? columns : Object.keys(rows[0]);
    el.innerHTML = "<table><thead><tr>" + cols.map((c) => "<th>" + this.esc(c) + "</th>").join("") +
      "</tr></thead><tbody>" + rows.map((r) => "<tr>" + cols.map((c) => {
        const v = r[c];
        if (c === "status") return "<td>" + this.chipForStatus(v) + "</td>";
        if (c === "gate_state" || c === "gate_reason") return "<td>" + (v ? this.esc(v) : "") + "</td>";
        return "<td>" + (v == null ? "" : this.esc(v)) + "</td>";
      }).join("") + "</tr>").join("") + "</tbody></table>";
  }
};
MF.wireChrome();
