/* app.js - presenter console UI. Talks to presenter/app.py (real lab) or to
   SimBackend (sim.js) with the same API. */
(function () {
  "use strict";
  const $ = (s) => document.querySelector(s);
  const $$ = (s) => Array.from(document.querySelectorAll(s));

  // ------------------------------------------------------------ backend
  class RealBackend {
    constructor() { this.sim = false; }
    async j(url, opts) {
      const r = await fetch(url, opts);
      const data = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(data.msg || `${r.status} ${r.statusText}`);
      return data;
    }
    live() { return this.j("api/live"); }
    action(body) { return this.j("api/action", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }); }
    panel(name) { return this.j("api/panel/" + name); }
    savePolicy(text) { return this.j("api/policy", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text }) }); }
    async results() {
      const r = await this.j("api/results");
      if ((!r.runs || !r.runs.length) && window.RECORDED_RESULTS) {
        const R = window.RECORDED_RESULTS;
        return { runs: R.runs, images: R.images, base: "recorded/",
                 note: "No scenarios run on this machine yet, so this is the recorded run. " + R.note };
      }
      return r;
    }
  }

  const params = new URLSearchParams(location.search);
  const forceSim = params.has("sim") || location.protocol === "file:" || /github\.io$/.test(location.hostname);
  let api = forceSim ? new SimBackend() : new RealBackend();

  function useSim(reason) {
    if (api.sim) return;
    api = new SimBackend();
    toast(reason, "err");
    applySimUi();
  }
  function applySimUi() {
    $("#sim-banner").hidden = !api.sim;
    document.title = api.sim ? "Adaptive Bandwidth Manager (simulation)" : "Adaptive Bandwidth Manager";
  }

  // ------------------------------------------------------------ theme
  try {
    const t = localStorage.getItem("abm-theme");
    if (t) document.documentElement.dataset.theme = t;
  } catch (e) { /* storage unavailable */ }
  $("#theme").onclick = () => {
    const dark = getComputedStyle(document.documentElement).colorScheme === "dark";
    const next = dark ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem("abm-theme", next); } catch (e) { /* ignore */ }
    restyleCharts();
  };

  // ------------------------------------------------------------ toasts
  function toast(msg, kind = "") {
    const el = document.createElement("div");
    el.className = "toast " + kind;
    el.textContent = msg;
    $("#toasts").appendChild(el);
    setTimeout(() => el.remove(), kind === "err" ? 9000 : 4500);
  }

  async function act(body, btn) {
    if (btn) btn.classList.add("busy");
    try {
      const r = await api.action(body);
      toast(r.msg, "ok");
      poll();
      return true;
    } catch (e) {
      toast(e.message, "err");
      return false;
    } finally {
      if (btn) btn.classList.remove("busy");
    }
  }

  // ------------------------------------------------------------ demo script
  const STEPS = [
    {
      who: "M1", title: "The lab and the problem",
      say: "This is our lab: six Linux network namespaces on one laptop, a gateway, a switch, a server and three students. The link is a plain 20 Mbit line with no priorities, like a cheap router. Now c1 starts a big download and c2 joins a video call.",
      look: ["c1's download grabs almost all 20 Mbit (~18.8)", "ping RTT jumps from ~0.06 ms to over 10 ms: about 190x worse (bufferbloat, a full queue)", "call jitter rises ~30x (0.03 -> ~1 ms): every packet waits behind the download"],
      actions: [{ label: "1 · Build lab", act: "lab_setup" }, { label: "2 · Baseline on", act: "baseline_on" },
                { label: "3 · Ping c2", flow: "ping:c2:300" }, { label: "4 · Download c1", flow: "bulk:c1:120" }, { label: "5 · Call c2", flow: "call:c2:120" }],
    },
    {
      who: "M2", title: "The policy and the dashboard",
      say: "The admin only writes this YAML file: calls are guaranteed 6 Mbit, downloads normally get at most 12, and each student is capped at 10. My code validates every field, so a mistake can never crash the gateway, and the dashboard shows the live state.",
      look: ["policy.yaml in the editor tab", "M2's dashboard tab (per-client bars, NORMAL/LENT badge, event log)"],
      actions: [{ label: "Stop traffic", act: "traffic_stop_all" }, { label: "Baseline off", act: "baseline_off" },
                { label: "Start manager", act: "manager_start" }, { label: "Show policy", tab: "policy" }, { label: "Show dashboard", tab: "dash" }],
    },
    {
      who: "M3", title: "The tc tree (HTB + fq_codel)",
      say: "My part turns the policy into a real Linux queue tree with tc. HTB gives each class a guaranteed rate and a ceiling it can borrow up to: realtime 6 guaranteed, bulk 2 guaranteed and capped at 12. Each student has a leaf under each class, capped at 10, with fq_codel inside so one flow can't hog the queue.",
      look: ["1:10 realtime and 1:20 bulk, with leaves 1:101 to 1:203", "start the download: bytes grow in 1:201 only (bulk, client 1)", "bulk ceil 12: M5 will change it live"],
      actions: [{ label: "Show tc tree", tab: "tc" }, { label: "Download c1", flow: "bulk:c1:120" }],
    },
    {
      who: "M4", title: "Marks and counters (nftables)",
      say: "Before a packet leaves, my nftables rules stamp it with a number: class and client, so 0x201 means bulk for client 1. The tc filters read that number. A second chain counts bytes per client and per class every two seconds, and that's what the controller sees.",
      look: ["mark_pkts chain: sport 5201 -> 0x2nn, sport 5202 -> 0x1nn", "acct chain: counters growing for 10.0.0.2 and mark 0x201"],
      actions: [{ label: "Show nft rules", tab: "nft" }],
    },
    {
      who: "M5", title: "The adaptive controller",
      say: "Every two seconds I read realtime usage. No call for three cycles: I lend, and the bulk ceiling goes from 12 to 20. As soon as a call starts, I restore 12 in the very next cycle, so the call always has room. Lending is slow and restoring is fast on purpose, so it never flaps.",
      look: ["two downloads, no call: after ~6 s the badge turns LENT, ceiling 12 -> 20, c1 + c3 go from ~6 to ~10 each", "start the call: back to NORMAL within one or two cycles, the call stays clean", "stop the call: lent again ~8 s later"],
      actions: [{ label: "Download c1", flow: "bulk:c1:120" }, { label: "Download c3", flow: "bulk:c3:120" },
                { label: "Call c2 on/off", flow: "call:c2:120" }, { label: "Show decisions", tab: "log" }],
    },
    {
      who: "M2", title: "Hot reload (S6) and a bad file (S7)",
      say: "Now I change the policy while everything runs: normal ceiling 12 down to 10. The watcher notices in about a second and the tree is rebuilt, no restart. And if someone saves a broken file, the old policy keeps running and the dashboard shows a red banner.",
      look: ["after saving: 'policy reloaded' in the decisions, ceiling now 10", "broken YAML: red banner at the top, traffic unaffected", "restore the default afterwards"],
      actions: [{ label: "12 → 10 + save", fn: "polEx1" }, { label: "Break YAML + save", fn: "polEx2" }, { label: "Restore default", fn: "polReset" }],
    },
    {
      who: "M1", title: "Results and summary",
      say: "Here are the measured results. Under a full download, the manager cut ping delay from 11.5 ms to 0.06 ms and call jitter from about 1 ms to 0.03 ms. Each student stops at their 10 Mbit limit, three downloads split the link evenly, and spare bandwidth is taken back about one second after a call starts.",
      look: ["before/after table: RTT 11.5 -> 0.06 ms, jitter 0.97 -> 0.03 ms", "adaptive timeline: LENT -> call -> NORMAL in ~1 s -> LENT again", "honest S5 finding: HTB already protects the call; adaptive gets 16.4 of static-20's 19.1 Mbit/s while keeping 8 Mbit of headroom during calls"],
      actions: [{ label: "Show results", tab: "results" }, { label: "Stop everything", fn: "stopAll" }],
    },
  ];
  let cur = 0;

  function renderSteps() {
    const ol = $("#steps");
    ol.innerHTML = "";
    STEPS.forEach((s, i) => {
      const li = document.createElement("li");
      li.className = "step" + (i === cur ? " active" : "") + (i < cur ? " done" : "");
      li.innerHTML = `<div class="s-top"><span class="who">${s.who}</span><span class="s-title">${i + 1}. ${s.title}</span></div>
        <div class="s-body"><div class="say">“${s.say}”</div>
        <div class="muted">Point at:</div><ul class="look">${s.look.map((x) => `<li>${x}</li>`).join("")}</ul>
        <div class="s-actions"></div></div>`;
      const box = li.querySelector(".s-actions");
      s.actions.forEach((a) => {
        const b = document.createElement("button");
        b.className = "btn sm" + (a.tab ? " ghost" : "") + (a.flow ? " tgl" : "");
        b.textContent = a.label;
        if (a.flow) b.dataset.flow = a.flow;
        b.onclick = (ev) => { ev.stopPropagation(); runStepAction(a, b); };
        box.appendChild(b);
      });
      li.onclick = () => { cur = i; renderSteps(); };
      ol.appendChild(li);
    });
    $("#step-count").textContent = `${cur + 1} / ${STEPS.length}`;
    syncFlowButtons();
  }
  function runStepAction(a, btn) {
    if (a.act) return act({ action: a.act }, btn);
    if (a.flow) return toggleFlow(a.flow, btn);
    if (a.tab) return showTab(a.tab);
    if (a.fn === "polEx1") return policyExample(1, true);
    if (a.fn === "polEx2") return policyExample(2, true);
    if (a.fn === "polReset") return policyReset(true);
    if (a.fn === "stopAll") return (async () => { await act({ action: "traffic_stop_all" }); await act({ action: "manager_stop" }); })();
  }
  $("#prev").onclick = () => { cur = Math.max(0, cur - 1); renderSteps(); };
  $("#next").onclick = () => { cur = Math.min(STEPS.length - 1, cur + 1); renderSteps(); };
  document.addEventListener("keydown", (e) => {
    if (["TEXTAREA", "INPUT", "SELECT"].includes(document.activeElement.tagName)) return;
    if (e.key === "ArrowRight") $("#next").click();
    if (e.key === "ArrowLeft") $("#prev").click();
  });

  // ------------------------------------------------------------ traffic toggles
  let lastLive = null;
  function flowState(spec) {
    const [kind, client] = spec.split(":");
    return (lastLive?.flows || []).find((f) => f.kind === kind && f.client === client);
  }
  async function toggleFlow(spec, btn) {
    const [kind, client, secs] = spec.split(":");
    if (flowState(spec)) return act({ action: "traffic_stop", kind, client }, btn);
    return act({ action: "traffic_start", kind, client, secs: +secs }, btn);
  }
  function syncFlowButtons() {
    $$("[data-flow]").forEach((b) => {
      const f = flowState(b.dataset.flow);
      b.classList.toggle("on", !!f);
      let left = b.querySelector(".left");
      if (f) {
        if (!left) { left = document.createElement("span"); left.className = "left"; b.appendChild(left); }
        left.textContent = `${f.left}s`;
      } else if (left) left.remove();
    });
  }
  $$(".controls [data-flow]").forEach((b) => (b.onclick = () => toggleFlow(b.dataset.flow, b)));
  $$(".controls [data-act]").forEach((b) => (b.onclick = () => act({ action: b.dataset.act }, b)));

  // ------------------------------------------------------------ charts
  const N = 120;
  const hist = [];
  const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
  let tputChart, qChart;

  function makeCharts() {
    Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
    Chart.defaults.animation = false;
    const base = (yTitle) => ({
      responsive: true, maintainAspectRatio: false, interaction: { mode: "index", intersect: false },
      plugins: { legend: { position: "bottom", labels: { boxWidth: 14, usePointStyle: true } }, tooltip: { callbacks: {} } },
      scales: { x: { ticks: { maxTicksLimit: 7 }, grid: { display: false } },
                y: { beginAtZero: true, title: { display: true, text: yTitle } } },
    });
    const line = (label, color, extra = {}) => ({ label, data: [], borderColor: color, backgroundColor: color, borderWidth: 2.25, pointRadius: 0, tension: 0.25, spanGaps: false, ...extra });
    tputChart = new Chart($("#chart-tput"), {
      type: "line",
      data: { labels: [], datasets: [line("c1 (10.0.0.2)", css("--c1")), line("c2 (10.0.0.3)", css("--c2")), line("c3 (10.0.0.4)", css("--c3")),
                                     line("bulk ceiling", css("--ceil"), { borderDash: [6, 5], stepped: true, borderWidth: 2, tension: 0 })] },
      options: base("Mbit/s"),
    });
    tputChart.options.scales.y.suggestedMax = 22;
    const q = base("ms (log)");
    q.scales.y = { type: "logarithmic", min: 0.01, title: { display: true, text: "ms (log scale)" } };
    q.scales.y2 = { position: "right", beginAtZero: true, suggestedMax: 10, title: { display: true, text: "loss %" }, grid: { display: false } };
    qChart = new Chart($("#chart-q"), {
      type: "line",
      data: { labels: [], datasets: [line("call jitter (ms)", css("--c2")), line("ping RTT c2 (ms)", css("--warn")),
                                     { type: "bar", label: "call loss (%)", data: [], yAxisID: "y2", backgroundColor: css("--bad"), barPercentage: 1, categoryPercentage: 1 }] },
      options: q,
    });
    restyleCharts();
  }
  function restyleCharts() {
    if (!tputChart) return;
    const grid = css("--line"), text = css("--muted");
    for (const ch of [tputChart, qChart]) {
      Object.values(ch.options.scales).forEach((s) => { s.grid = { ...(s.grid || {}), color: grid }; s.ticks = { ...(s.ticks || {}), color: text }; if (s.title) s.title.color = text; });
      ch.options.plugins.legend.labels.color = css("--text");
    }
    const cols = ["--c1", "--c2", "--c3", "--ceil"];
    tputChart.data.datasets.forEach((d, i) => { d.borderColor = d.backgroundColor = css(cols[i]); });
    qChart.data.datasets[0].borderColor = qChart.data.datasets[0].backgroundColor = css("--c2");
    qChart.data.datasets[1].borderColor = qChart.data.datasets[1].backgroundColor = css("--warn");
    qChart.data.datasets[2].backgroundColor = css("--bad");
    tputChart.update(); qChart.update();
  }
  function pushSample(s) {
    if (!s || !s.t) return;
    if (s.t < 1e12) s = { ...s, t: s.t * 1000 };       // real backend sends seconds, sim sends ms
    if (hist.length && hist[hist.length - 1].t === s.t) return;
    hist.push(s);
    while (hist.length > N) hist.shift();
    const t0 = hist[hist.length - 1].t;
    const labels = hist.map((h) => `${Math.round((h.t - t0) / 1000)}s`);
    const v = (x) => (x == null ? null : +x);
    const pos = (x) => (x == null ? null : Math.max(0.01, +x));
    tputChart.data.labels = labels;
    tputChart.data.datasets[0].data = hist.map((h) => v(h.c1));
    tputChart.data.datasets[1].data = hist.map((h) => v(h.c2));
    tputChart.data.datasets[2].data = hist.map((h) => v(h.c3));
    tputChart.data.datasets[3].data = hist.map((h) => v(h.bulk_ceil));
    qChart.data.labels = labels;
    qChart.data.datasets[0].data = hist.map((h) => pos(h.jitter_ms));
    qChart.data.datasets[1].data = hist.map((h) => pos(h.rtt_ms));
    qChart.data.datasets[2].data = hist.map((h) => v(h.loss_pct));
    tputChart.update(); qChart.update();
  }

  // ------------------------------------------------------------ live poll
  const fmt = (x, d = 1) => (x == null || isNaN(x) ? "–" : (+x).toFixed(d));
  let lastMode = null;
  async function poll() {
    let L;
    try { L = await api.live(); }
    catch (e) {
      if (!api.sim) useSim("No live backend reachable, switched to SIMULATION mode.");
      return;
    }
    lastLive = L;
    const s = L.sample || {};
    pushSample(s);
    $("#k-c1").textContent = fmt(s.c1); $("#k-c2").textContent = fmt(s.c2); $("#k-c3").textContent = fmt(s.c3);
    $("#k-ceil").textContent = s.bulk_ceil != null ? fmt(s.bulk_ceil, 0) : "–";
    $("#k-jit").textContent = s.jitter_ms != null ? fmt(s.jitter_ms, s.jitter_ms < 1 ? 2 : 1) : "–";
    $("#k-loss").textContent = s.loss_pct != null ? fmt(s.loss_pct, 1) : "–";
    $("#k-rtt").textContent = s.rtt_ms != null ? fmt(s.rtt_ms, s.rtt_ms < 10 ? 2 : 0) : "–";
    const grade = (id, bad) => { const el = $(id).parentElement; el.classList.toggle("bad", bad === true); el.classList.toggle("good", bad === false); };
    grade("#k-jit", s.jitter_ms == null ? null : s.jitter_ms > 2);
    grade("#k-loss", s.loss_pct == null ? null : s.loss_pct > 0.5);
    grade("#k-rtt", s.rtt_ms == null ? null : s.rtt_ms > 30);

    const pill = (id, on, text, warn) => { const el = $(id); el.classList.toggle("on", !!on); el.classList.toggle("warn", !!warn); el.lastChild.textContent = text; };
    pill("#pill-lab", L.lab, "Lab");
    const linkText = { none: "Link: —", unshaped: "Link: unshaped", baseline: "Link: baseline 20 Mbit", managed: "Link: managed (HTB)", other: "Link: other qdisc" }[L.link] || "Link";
    pill("#pill-link", L.link === "managed", linkText, L.link === "baseline");
    pill("#pill-mgr", L.manager, "Manager");
    const m = $("#mode");
    m.textContent = L.mode || "—";
    m.className = "mode " + (L.mode || "");
    if (L.mode && lastMode && L.mode !== lastMode) { m.classList.add("flash"); setTimeout(() => m.classList.remove("flash"), 400); }
    lastMode = L.mode;

    const pb = $("#policy-banner");
    pb.hidden = !L.policy_error;
    if (L.policy_error) pb.textContent = "⚠ policy.yaml is invalid, the previous policy keeps running: " + L.policy_error;
    $("#root-banner").hidden = api.sim || L.root !== false;

    if (L.scenario) renderScenario(L.scenario);
    for (const n of L.notices || []) {
      if (n.t > (poll.seenNotice || 0)) { poll.seenNotice = n.t; toast(n.msg, "err"); }
    }
    syncFlowButtons();
  }

  // ------------------------------------------------------------ tabs
  let tab = "tc";
  function showTab(name) {
    const wasPolicy = tab === "policy" && !$("#tab-policy").hidden;
    tab = name;
    $$(".tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
    ["tc", "nft", "log", "policy", "dash", "results"].forEach((t) => ($("#tab-" + t).hidden = t !== name));
    // Load the file only when the tab is opened, never while the user is editing
    // (a late reload would overwrite the edit before Save).
    if (name === "policy" && !wasPolicy) return loadPolicy().then(() => $(".tabs-card").scrollIntoView({ behavior: "smooth", block: "nearest" }));
    if (name === "results") loadResults();
    if (name === "dash") {
      const url = lastLive?.dashboard_url;
      if (api.sim || !url) {
        $("#dash-link").textContent = "(not available in simulation)"; $("#dash-link").removeAttribute("href");
        $("#dash-frame").srcdoc = `<p style="font:15px system-ui;padding:20px;color:#475569">M2's dashboard runs inside the gateway on the real lab (http://172.16.0.2:5000).<br>In simulation, the badge, bars and decision log on this page show the same data.</p>`;
      } else {
        $("#dash-link").textContent = url; $("#dash-link").href = url;
        if (!$("#dash-frame").src.startsWith(url)) { $("#dash-frame").removeAttribute("srcdoc"); $("#dash-frame").src = url; }
      }
    }
    refreshPanel();
    $(".tabs-card").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
  $$(".tabs button").forEach((b) => (b.onclick = () => showTab(b.dataset.tab)));

  function colorize(text) {
    const esc = text.replace(/&/g, "&amp;").replace(/</g, "&lt;");
    return esc.split("\n").map((ln) => {
      if (/^\$ /.test(ln)) return `<span class="hl">${ln}</span>`;
      if (/NORMAL -> LENT|LENT -> NORMAL/.test(ln)) return `<span class="gd">${ln}</span>`;
      if (/ERROR|failed/.test(ln)) return `<span class="bd">${ln}</span>`;
      if (/^\(/.test(ln)) return `<span class="cm">${ln}</span>`;
      return ln;
    }).join("\n");
  }
  async function refreshPanel() {
    if (!["tc", "nft", "log"].includes(tab)) return;
    try {
      const r = await api.panel(tab);
      const el = $("#tab-" + tab);
      const atBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 10;
      el.innerHTML = colorize(r.text || "");
      if (tab === "log" && atBottom) el.scrollTop = el.scrollHeight;
    } catch (e) { /* next refresh */ }
  }

  // ------------------------------------------------------------ policy editor
  async function loadPolicy() {
    try { $("#pol-text").value = (await api.panel("policy")).text; } catch (e) { toast(e.message, "err"); }
  }
  async function savePolicy() {
    try {
      const r = await api.savePolicy($("#pol-text").value);
      $("#pol-msg").textContent = r.error ? "✗ " + r.error : "✓ " + r.msg;
      $("#pol-msg").style.color = r.error ? "var(--bad)" : "var(--ok)";
      toast(r.msg, r.error ? "err" : "ok");
    } catch (e) { toast(e.message, "err"); }
  }
  async function policyExample(which, save) {
    await showTab("policy");
    if (!$("#pol-text").value.trim()) await loadPolicy();
    let t = $("#pol-text").value;
    // Example 1 is a valid edit: start from the default if the editor holds a broken file.
    if (which === 1) { try { window.validatePolicy(t); } catch (e) { t = window.DEFAULT_POLICY; } }
    if (which === 1) t = t.replace(/normal_max_mbps:\s*12/, "normal_max_mbps: 10");
    if (which === 2) t = t.replace(/total_mbps:\s*20/, "total_mbps: [twenty");
    $("#pol-text").value = t;
    if (save) await savePolicy();
  }
  async function policyReset(save) {
    await showTab("policy");
    $("#pol-text").value = window.DEFAULT_POLICY;
    if (save) await savePolicy();
  }
  $("#pol-save").onclick = savePolicy;
  $("#pol-ex1").onclick = () => policyExample(1, false);
  $("#pol-ex2").onclick = () => policyExample(2, false);
  $("#pol-reset").onclick = () => policyReset(false);

  // ------------------------------------------------------------ results
  function renderScenario(sc) {
    const box = $("#scn-tail");
    if (sc.running || (sc.tail && sc.tail.length)) {
      box.hidden = false;
      box.textContent = sc.tail.join("\n");
      $("#scn-msg").textContent = sc.running ? `running ${sc.name}…` : (sc.rc === 0 ? `${sc.name} finished` : sc.rc != null ? `${sc.name} failed (rc ${sc.rc})` : "");
      if (!sc.running && sc.rc === 0 && renderScenario.lastDone !== sc.name + sc.tail.length) { renderScenario.lastDone = sc.name + sc.tail.length; if (tab === "results") loadResults(); }
    }
  }
  $("#scn-run").onclick = (e) => act({ action: "scenario", name: $("#scn").value }, e.target);

  const COLS = [
    ["c1_bulk_avg_mbps", "c1 Mbit/s", 2], ["c3_bulk_avg_mbps", "c3 Mbit/s", 2],
    ["call_jitter_avg_ms", "call jitter ms", 3], ["call_loss_avg_pct", "call loss %", 2],
    ["rtt_loaded_avg_ms", "RTT loaded ms", 2], ["rtt_loaded_p95_ms", "RTT p95 ms", 2],
    ["restore_s", "restore s", 1], ["lend_after_call_s", "lend after call s", 1],
  ];
  const NAMES = { baseline: "S1 baseline (no manager)", managed: "S2 manager on", three_clients: "S3 three clients",
                  adaptive: "S4/S5 adaptive", adaptive_static12: "S5 static ceil 12", adaptive_static20: "S5 static ceil 20" };
  async function loadResults() {
    let R;
    try { R = await api.results(); } catch (e) { $("#res-table").textContent = e.message; return; }
    const runs = R.runs || [];
    if (!runs.length) { $("#res-table").innerHTML = `<p class="res-note">No results yet. Run a scenario above.</p>`; $("#res-gallery").innerHTML = ""; return; }
    const order = ["baseline", "managed", "three_clients", "adaptive_static12", "adaptive_static20", "adaptive"];
    runs.sort((a, b) => (order.indexOf(a.name) + 99) % 99 - (order.indexOf(b.name) + 99) % 99);
    const base = runs.find((r) => r.name === "baseline")?.summary || {};
    let html = (R.note ? `<p class="res-note">${R.note}</p>` : "") +
      `<table class="res"><thead><tr><th>run</th>${COLS.map((c) => `<th>${c[1]}</th>`).join("")}</tr></thead><tbody>`;
    for (const r of runs) {
      const s = r.summary || {};
      html += `<tr><td>${NAMES[r.name] || r.name}</td>` + COLS.map(([k, , d]) => {
        const v = s[k];
        let cls = "";
        if (v != null && r.name !== "baseline" && base[k] != null && ["call_jitter_avg_ms", "call_loss_avg_pct", "rtt_loaded_avg_ms", "rtt_loaded_p95_ms"].includes(k)) cls = v < base[k] ? "good" : "";
        if (r.name === "baseline" && v != null && ["call_jitter_avg_ms", "call_loss_avg_pct", "rtt_loaded_avg_ms", "rtt_loaded_p95_ms"].includes(k) && v > 1) cls = "bad";
        return `<td class="${cls}">${v == null ? "–" : (+v).toFixed(d)}</td>`;
      }).join("") + `</tr>`;
    }
    html += `</tbody></table>`;
    $("#res-table").innerHTML = html;
    $("#res-gallery").innerHTML = (R.images || []).map((img) =>
      `<figure class="${/comparison|_vs_/.test(img) ? "wide" : ""}"><img src="${R.base}${img}" alt="${img}" loading="lazy"><figcaption>${img}</figcaption></figure>`).join("");
    $$("#res-gallery img").forEach((im) => (im.onclick = () => {
      const lb = document.createElement("div"); lb.className = "lightbox";
      lb.innerHTML = `<img src="${im.src}" alt="">`; lb.onclick = () => lb.remove(); document.body.appendChild(lb);
    }));
  }

  // ------------------------------------------------------------ start
  applySimUi();
  makeCharts();
  renderSteps();
  showTab("tc");
  poll();
  setInterval(poll, 1000);
  setInterval(refreshPanel, 2000);
})();
