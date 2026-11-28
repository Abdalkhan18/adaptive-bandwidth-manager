/*
 * sim.js - in-browser simulation of the whole system, for when the real lab
 * can't run (any laptop, a projector PC, GitHub Pages). Always labelled
 * "SIMULATION MODE" on the page.
 *
 * It implements the same API as presenter/app.py and follows the same rules
 * as the real code:
 *   - M3: bulk ceiling = normal_max (NORMAL) or max (LENT); each client capped
 *     at its limit inside the class; realtime guaranteed its min.
 *   - M4: class usage averaged over the last two readings; first reading 0.
 *   - M5: realtime above active_threshold = active; lend after
 *     idle_cycles_before_lend idle cycles; restore on the first active cycle.
 *   - M2: policy validated (same main rules); invalid -> old policy kept + banner.
 * Call-quality numbers are calibrated on the runs recorded with the real code
 * (see the Results tab).
 */
(function () {
  "use strict";

  const DEFAULT_POLICY = `interface: v-lan-gw        # gateway interface facing the clients (we shape its egress = downloads)
total_mbps: 20
poll_seconds: 2

classes:                   # lower priority number = more important
  realtime: {priority: 1, min_mbps: 6, max_mbps: 20}
  bulk:     {priority: 3, min_mbps: 2, max_mbps: 20, normal_max_mbps: 12}
  # 'default' is built in: all unmatched traffic

clients:                   # order in the file = client number 1, 2, 3
  - {ip: 10.0.0.2, limit_mbps: 10}
  - {ip: 10.0.0.3, limit_mbps: 10}
  - {ip: 10.0.0.4, limit_mbps: 10}

rules:                     # a rule matches traffic to OR from that port
  - {class: realtime, proto: udp, port: 5202}   # fake video call
  - {class: bulk,     proto: tcp, port: 5201}   # big download

adaptive:
  active_threshold_mbps: 0.2     # realtime above this = in use
  idle_cycles_before_lend: 3
`;

  // Calibration (overwritten from recorded results when available).
  const CAL = {
    baseline: { jitter: 4.0, loss: 3.0, rttLoaded: 180, rttIdle: 0.08 },
    managed: { jitter: 0.03, loss: 0.0, rttLoaded: 0.07, rttIdle: 0.07 },
  };

  const CLIENTS = ["c1", "c2", "c3"];
  const CALL_MBPS = 2.0;

  function rnd(a, b) { return a + Math.random() * (b - a); }
  function jitterAround(v, pct) { return v * (1 + rnd(-pct, pct)); }
  function stamp(t) {
    const d = new Date(t);
    const p = (n, w = 2) => String(n).padStart(w, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}.${p(d.getMilliseconds(), 3)}`;
  }

  // ---- M2-style validation (the main rules of policy/validator.py) ----
  function validatePolicy(text) {
    let raw;
    try { raw = jsyaml.load(text); } catch (e) {
      throw new Error(`YAML syntax error in 'policy.yaml': ${e.message.split("\n")[0]}`);
    }
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) throw new Error("Policy file must contain a YAML mapping at the top level");
    const num = (v) => typeof v === "number" && isFinite(v);
    if (!("total_mbps" in raw)) throw new Error("Missing required field: 'total_mbps'");
    const total = raw.total_mbps;
    if (!num(total) || total <= 0) throw new Error(`'total_mbps' must be a number > 0 (got ${JSON.stringify(total)})`);
    const poll = raw.poll_seconds ?? 2;
    if (!num(poll) || poll <= 0) throw new Error(`'poll_seconds' must be a number > 0 (got ${JSON.stringify(poll)})`);
    if (!raw.classes || typeof raw.classes !== "object" || !Object.keys(raw.classes).length) throw new Error("'classes' must be a non-empty mapping of traffic classes");
    const classes = {}; let minSum = 0, idx = 0;
    for (const [name, cfg] of Object.entries(raw.classes)) {
      idx++;
      if (name.toLowerCase() === "default") throw new Error("'default' is a built-in class (1:f0) and cannot be defined in 'classes'");
      if (!cfg || typeof cfg !== "object") throw new Error(`Class '${name}' configuration must be a mapping`);
      if (!Number.isInteger(cfg.priority) || cfg.priority < 1) throw new Error(`Class '${name}': 'priority' must be an integer >= 1`);
      if (!("min_mbps" in cfg) || !("max_mbps" in cfg)) throw new Error(`Class '${name}' must define both 'min_mbps' and 'max_mbps'`);
      const mn = cfg.min_mbps, mx = cfg.max_mbps, nm = cfg.normal_max_mbps ?? cfg.max_mbps;
      for (const [k, v] of [["min_mbps", mn], ["normal_max_mbps", nm], ["max_mbps", mx]])
        if (!num(v) || v <= 0) throw new Error(`Class '${name}': '${k}' must be a number > 0 (got ${JSON.stringify(v)})`);
      if (!(mn <= nm && nm <= mx && mx <= total))
        throw new Error(`Class '${name}': requires 0 < min_mbps (${mn}) <= normal_max_mbps (${nm}) <= max_mbps (${mx}) <= total_mbps (${total})`);
      minSum += mn;
      classes[name] = { priority: cfg.priority, min_mbps: mn, normal_max_mbps: nm, max_mbps: mx, class_num: idx };
    }
    if (minSum > total) throw new Error(`Sum of class minimums (${minSum} Mbps) exceeds total_mbps (${total} Mbps)`);
    if (!Array.isArray(raw.clients) || !raw.clients.length) throw new Error("'clients' must be a non-empty list of client entries");
    const seen = new Set();
    const clients = raw.clients.map((c, i) => {
      if (!c || typeof c !== "object" || !("ip" in c) || !("limit_mbps" in c)) throw new Error(`Client #${i + 1} must define both 'ip' and 'limit_mbps'`);
      if (!/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.test(String(c.ip)) || String(c.ip).split(".").some((o) => +o > 255)) throw new Error(`Client #${i + 1}: invalid IPv4 address '${c.ip}'`);
      if (seen.has(c.ip)) throw new Error(`Duplicate client IP address: '${c.ip}'`);
      seen.add(c.ip);
      if (!num(c.limit_mbps) || c.limit_mbps <= 0) throw new Error(`Client '${c.ip}': 'limit_mbps' must be a number > 0 (got ${JSON.stringify(c.limit_mbps)})`);
      if (c.limit_mbps > total) throw new Error(`Client '${c.ip}': 'limit_mbps' (${c.limit_mbps}) cannot exceed total_mbps (${total})`);
      return { ip: String(c.ip), limit_mbps: c.limit_mbps, client_num: i + 1 };
    });
    const rules = raw.rules || [];
    rules.forEach((r, i) => {
      if (!r || !(r.class in classes)) throw new Error(`Rule #${i + 1}: unknown or missing class '${r && r.class}' (valid classes: ${Object.keys(classes).join(", ")})`);
      const proto = String(r.proto ?? "any").toLowerCase();
      if (!["tcp", "udp", "any"].includes(proto)) throw new Error(`Rule #${i + 1}: invalid proto '${r.proto}' (must be one of: tcp, udp, any)`);
      if (r.port == null && r.ip == null) throw new Error(`Rule #${i + 1}: at least one of 'ip' or 'port' is required`);
      if (r.port != null && !(Number.isInteger(r.port) && r.port >= 1 && r.port <= 65535)) throw new Error(`Rule #${i + 1}: 'port' must be an integer between 1 and 65535 (got ${JSON.stringify(r.port)})`);
    });
    const ad = raw.adaptive || {};
    const thr = ad.active_threshold_mbps ?? 0.2, idle = ad.idle_cycles_before_lend ?? 3;
    if (!num(thr) || thr < 0) throw new Error(`'adaptive.active_threshold_mbps' must be a number >= 0 (got ${JSON.stringify(thr)})`);
    if (!Number.isInteger(idle) || idle < 1) throw new Error(`'adaptive.idle_cycles_before_lend' must be an integer >= 1 (got ${JSON.stringify(idle)})`);
    return { interface: raw.interface || "v-lan-gw", total_mbps: total, poll_seconds: poll, classes, clients, rules,
             adaptive: { active_threshold_mbps: thr, idle_cycles_before_lend: idle } };
  }

  class SimBackend {
    constructor() {
      this.sim = true;
      this.policyText = DEFAULT_POLICY;
      this.policy = validatePolicy(DEFAULT_POLICY);
      this.lab = false; this.baseline = false; this.manager = false;
      this.mode = null; this.idle = 0; this.cycleTick = 0;
      this.rtHist = []; this.firstSample = true;
      this.flows = {};                       // "kind:client" -> {kind, client, end}
      this.tput = { c1: 0, c2: 0, c3: 0 };
      this.leafBytes = {}; this.classBytes = {}; this.nftBytes = {};
      this.events = []; this.policyError = null; this.pending = null;
      this.sample = { t: Date.now() };
      this.loadCalibration();
      setInterval(() => this.tick(), 1000);
    }

    loadCalibration() {
      const R = window.RECORDED_RESULTS;
      if (!R || !R.runs) return;
      const get = (n) => (R.runs.find((r) => r.name === n) || {}).summary || {};
      const b = get("baseline"), m = get("managed");
      if (b.call_jitter_avg_ms != null) CAL.baseline.jitter = b.call_jitter_avg_ms;
      if (b.call_loss_avg_pct != null) CAL.baseline.loss = b.call_loss_avg_pct;
      if (b.rtt_loaded_avg_ms != null) CAL.baseline.rttLoaded = b.rtt_loaded_avg_ms;
      if (b.rtt_idle_avg_ms != null) CAL.baseline.rttIdle = b.rtt_idle_avg_ms;
      if (m.call_jitter_avg_ms != null) CAL.managed.jitter = m.call_jitter_avg_ms;
      if (m.call_loss_avg_pct != null) CAL.managed.loss = m.call_loss_avg_pct;
      if (m.rtt_loaded_avg_ms != null) CAL.managed.rttLoaded = m.rtt_loaded_avg_ms;
      if (m.rtt_idle_avg_ms != null) CAL.managed.rttIdle = m.rtt_idle_avg_ms;
    }

    log(msg, oldMode, newMode, level = "INFO") {
      let tag = oldMode && newMode && oldMode !== newMode ? `${oldMode} -> ${newMode}` : (newMode || "");
      if (level !== "INFO") tag = `${level} ${tag}`.trim();
      this.events.push(`${stamp(Date.now())}  ${tag.padEnd(16)}  ${msg}`);
      if (this.events.length > 300) this.events.shift();
    }

    get bulk() { return this.policy.classes.bulk; }
    bulkCeil() {
      const b = this.bulk; if (!b) return null;
      return this.mode === "LENT" ? b.max_mbps : b.normal_max_mbps;
    }
    link() {
      if (!this.lab) return "none";
      if (this.manager) return "managed";
      if (this.baseline) return "baseline";
      return "unshaped";
    }
    clientIp(c) { const i = CLIENTS.indexOf(c); return (this.policy.clients[i] || {}).ip; }
    limitOf(c) { const i = CLIENTS.indexOf(c); return (this.policy.clients[i] || { limit_mbps: this.policy.total_mbps }).limit_mbps; }
    active(kind, client) {
      return Object.values(this.flows).filter((f) => f.kind === kind && (!client || f.client === client));
    }

    resetController(reason) {
      this.mode = "NORMAL"; this.idle = 0; this.rtHist = []; this.firstSample = true;
      const b = this.bulk;
      this.log(`${reason}: mode reset to NORMAL, bulk ceil ${b.normal_max_mbps.toFixed(1)} Mbps (lend to ${b.max_mbps.toFixed(1)} after ${this.policy.adaptive.idle_cycles_before_lend} idle cycles, realtime active above ${this.policy.adaptive.active_threshold_mbps} Mbps)`, null, "NORMAL");
    }

    // ------------------------------------------------------------ model
    tick() {
      const now = Date.now();
      for (const [k, f] of Object.entries(this.flows)) if (f.end <= now) delete this.flows[k];

      if (this.pending && now >= this.pending.at) {
        const text = this.pending.text; this.pending = null;
        try {
          const p = validatePolicy(text);
          this.policy = p; this.policyError = null;
          if (this.manager) this.resetController("policy reloaded");
        } catch (e) { this.policyError = e.message; }
      }

      const link = this.link();
      const total = this.policy.total_mbps;
      const callFlows = this.active("call");
      const callOn = callFlows.length > 0;
      const bulkClients = [...new Set(this.active("bulk").map((f) => f.client))];
      const target = { c1: 0, c2: 0, c3: 0 };
      let call = null, rtt = null;
      const loaded = bulkClients.length > 0;

      if (link === "baseline") {
        // One FIFO, 20 Mbit, no priorities, no per-client limits.
        const callIn = callOn ? CALL_MBPS * (1 - (loaded ? CAL.baseline.loss / 100 : 0)) : 0;
        const share = bulkClients.length ? (total - callIn) * 0.95 / bulkClients.length : 0;
        bulkClients.forEach((c) => { target[c] += share; });
        callFlows.forEach((f) => { target[f.client] += callIn; });
        if (callOn) call = loaded
          ? { jitter: jitterAround(CAL.baseline.jitter, 0.5), loss: Math.max(0, jitterAround(CAL.baseline.loss, 0.7)) }
          : { jitter: jitterAround(0.03, 0.3), loss: 0 };
        rtt = loaded ? jitterAround(CAL.baseline.rttLoaded, 0.25) : jitterAround(CAL.baseline.rttIdle, 0.3);
      } else if (link === "managed") {
        const rtUse = callOn ? CALL_MBPS : 0;
        const ceil = Math.min(this.bulkCeil() ?? total, total - rtUse);
        // water-filling inside the bulk class, each client capped at its limit
        let left = ceil * 0.97, open = bulkClients.slice();
        while (open.length && left > 1e-6) {
          const share = left / open.length;
          const capped = open.filter((c) => this.limitOf(c) * 0.997 - target[c] <= share);
          if (!capped.length) { open.forEach((c) => { target[c] += share; }); left = 0; break; }
          capped.forEach((c) => { const add = this.limitOf(c) * 0.997 - target[c]; target[c] += add; left -= add; });
          open = open.filter((c) => !capped.includes(c));
        }
        callFlows.forEach((f) => { target[f.client] += CALL_MBPS; });
        if (callOn) call = { jitter: jitterAround(CAL.managed.jitter, 0.4), loss: CAL.managed.loss };
        rtt = loaded ? jitterAround(CAL.managed.rttLoaded, 0.3) : jitterAround(CAL.managed.rttIdle, 0.3);
      } else if (link === "unshaped") {
        rtt = jitterAround(0.05, 0.3);
      }

      for (const c of CLIENTS) {
        const t = target[c];
        this.tput[c] += (t - this.tput[c]) * (t > this.tput[c] ? 0.55 : 0.75);
        if (this.tput[c] < 0.01) this.tput[c] = 0;
      }

      // byte counters for the tc / nft panels
      if (link === "managed") {
        bulkClients.forEach((c) => { this.addBytes("bulk", c, target[c]); });
        callFlows.forEach((f) => { this.addBytes("realtime", f.client, CALL_MBPS); });
        if (this.active("ping").length) this.addBytes("default", null, 0.0005);
      }

      const s = { t: now };
      if (this.lab) for (const c of CLIENTS) s[c] = Math.max(0, this.tput[c] * (this.tput[c] > 0 ? rnd(0.985, 1.01) : 1));
      if (call) Object.assign(s, { call_mbps: CALL_MBPS * (1 - call.loss / 100), jitter_ms: call.jitter, loss_pct: call.loss });
      if (this.active("ping").length && rtt != null) s.rtt_ms = rtt;
      if (this.manager) { s.bulk_ceil = this.bulkCeil(); s.realtime_mbps = callOn ? CALL_MBPS : 0; }
      this.sample = s;

      // M5 control cycle every poll_seconds
      if (this.manager) {
        this.cycleTick++;
        if (this.cycleTick >= this.policy.poll_seconds) { this.cycleTick = 0; this.controlCycle(callOn ? CALL_MBPS : 0); }
      }
    }

    addBytes(cls, client, mbps) {
      const bytes = Math.round(mbps * 1e6 / 8);
      this.classBytes[cls] = (this.classBytes[cls] || 0) + bytes;
      if (client) { const k = `${cls}:${client}`; this.leafBytes[k] = (this.leafBytes[k] || 0) + bytes; }
      this.classBytes.total = (this.classBytes.total || 0) + bytes;
    }

    controlCycle(rtNow) {
      // M4: first sample after apply_rules is 0, then average of the last two readings
      let usage;
      if (this.firstSample) { this.firstSample = false; usage = 0; this.rtHist = [rtNow]; return; }
      this.rtHist.push(rtNow); if (this.rtHist.length > 2) this.rtHist.shift();
      usage = this.rtHist.reduce((a, b) => a + b, 0) / this.rtHist.length;
      const ad = this.policy.adaptive, b = this.bulk;
      if (!b || !this.policy.classes.realtime || !(b.max_mbps > b.normal_max_mbps)) return;
      const active = usage > ad.active_threshold_mbps;
      this.idle = active ? 0 : this.idle + 1;
      if (this.mode === "NORMAL" && this.idle >= ad.idle_cycles_before_lend) {
        this.mode = "LENT";
        this.log(`realtime idle ${this.idle} cycles: bulk ceil ${b.normal_max_mbps.toFixed(1)} -> ${b.max_mbps.toFixed(1)} Mbps`, "NORMAL", "LENT");
      } else if (this.mode === "LENT" && active) {
        this.mode = "NORMAL";
        this.log(`realtime active (${usage.toFixed(2)} Mbps): bulk ceil ${b.max_mbps.toFixed(1)} -> ${b.normal_max_mbps.toFixed(1)} Mbps`, "LENT", "NORMAL");
      }
    }

    // ------------------------------------------------------------ API
    async live() {
      const now = Date.now();
      return {
        sim: true, root: true, lab: this.lab, manager: this.manager, link: this.link(),
        mode: this.manager ? this.mode : null, idle_count: this.idle, policy_error: this.policyError,
        sample: this.sample,
        flows: Object.values(this.flows).map((f) => ({ kind: f.kind, client: f.client, left: Math.max(0, Math.round((f.end - now) / 1000)) })),
        events: this.events.slice(-40),
        scenario: { running: false, name: null, rc: null, tail: [] },
        dashboard_url: null,
      };
    }

    async action(body) {
      const ok = (msg) => ({ ok: true, msg });
      const err = (msg) => { throw new Error(msg); };
      switch (body.action) {
        case "lab_setup":
          if (this.lab) return ok("lab already built");
          this.lab = true; return ok("lab built: gw, sw, srv, c1, c2, c3 (simulated)");
        case "lab_teardown":
          this.flows = {}; this.manager = false; this.baseline = false; this.mode = null; this.lab = false;
          return ok("lab removed");
        case "baseline_on":
          if (!this.lab) err("build the lab first");
          if (this.manager) err("stop the manager first (the baseline replaces its tc tree)");
          this.baseline = true; return ok("baseline on: dumb 20 Mbit link, no priorities");
        case "baseline_off":
          this.baseline = false; return ok("baseline off: link unshaped");
        case "manager_start":
          if (!this.lab) err("build the lab first");
          if (this.manager) return ok("manager already running");
          this.baseline = false; this.manager = true; this.cycleTick = 0;
          this.leafBytes = {}; this.classBytes = {};
          this.resetController("controller started");
          this.log("manager running, press Ctrl+C to stop");
          return ok("manager started: tc tree + nft rules in place, controller running");
        case "manager_stop":
          if (!this.manager) return ok("manager not running");
          this.manager = false; this.mode = null;
          this.log("M4 nft cleanup done"); this.log("M3 tc cleanup done");
          return ok("manager stopped: tc tree and nft rules removed");
        case "traffic_start": {
          if (!this.lab) err("build the lab first");
          if (this.link() === "unshaped") err("Nothing is shaping the link: a veth pair is ~10 Gbit/s, so nothing would congest (M1's pitfall). Turn on the baseline or start the manager first.");
          const k = `${body.kind}:${body.client}`;
          if (this.flows[k]) err(`${body.kind} on ${body.client} is already running`);
          this.flows[k] = { kind: body.kind, client: body.client, end: Date.now() + (body.secs || 60) * 1000 };
          return ok(`${body.kind} on ${body.client} started for ${body.secs || 60} s`);
        }
        case "traffic_stop":
          delete this.flows[`${body.kind}:${body.client}`];
          return ok(`${body.kind} on ${body.client} stopped`);
        case "traffic_stop_all":
          this.flows = {}; return ok("all traffic stopped");
        case "scenario":
          err("Scenarios need the real lab. The Results tab shows runs recorded with the real code.");
      }
      err(`unknown action ${body.action}`);
    }

    async panel(name) {
      const P = this.policy, iface = P.interface;
      if (name === "policy") return { text: this.policyText };
      if (name === "log") return { text: this.events.join("\n") || "(decisions.log is empty)" };
      if (!this.lab) return { text: "Lab not built." };
      if (name === "tc") {
        if (!this.manager) return { text: `$ tc qdisc show dev ${iface}\n` + (this.baseline ? "qdisc tbf 8001: root refcnt 2 rate 20Mbit burst 32Kb lat 400ms" : "qdisc noqueue 0: root refcnt 2") + "\n\n(no M3 tree: manager not running)" };
        return { text: this.tcText() };
      }
      if (name === "nft") {
        if (!this.manager) return { text: "$ nft list table ip shaper\n(no 'shaper' table: manager not running)" };
        return { text: this.nftText() };
      }
      return { text: "" };
    }

    tcText() {
      const P = this.policy, n = P.clients.length, out = [];
      const pad = (s, w) => String(s).padEnd(w), lp = (s, w) => String(s).padStart(w);
      out.push("$ python3 -m enforcer.tc stats     (M3)");
      out.push(`${pad("class", 22)}${pad("classid", 9)}${lp("rate", 8)}${lp("ceil", 8)}${lp("MB sent", 10)}${lp("drops", 8)}`);
      const raw = [];
      for (const [name, c] of Object.entries(P.classes)) {
        const cid = `1:${c.class_num.toString(16)}0`;
        const ceil = name === "bulk" ? this.bulkCeil() : c.normal_max_mbps;
        out.push(`${pad(name, 22)}${pad(cid, 9)}${lp(c.min_mbps.toFixed(1), 8)}${lp(ceil.toFixed(1), 8)}${lp(((this.classBytes[name] || 0) / 1e6).toFixed(2), 10)}${lp(0, 8)}`);
        raw.push(`class htb ${cid} parent 1:1 rate ${c.min_mbps}Mbit ceil ${ceil}Mbit burst 1600b cburst 1600b\n Sent ${this.classBytes[name] || 0} bytes`);
        const lr = Math.max(c.min_mbps / n, 0.1);
        P.clients.forEach((cl, i) => {
          const lid = `1:${c.class_num.toString(16)}${String(i + 1).padStart(2, "0")}`;
          const b = this.leafBytes[`${name}:${CLIENTS[i]}`] || 0;
          out.push(`${pad("  " + cl.ip, 22)}${pad(lid, 9)}${lp(lr.toFixed(1), 8)}${lp(cl.limit_mbps.toFixed(1), 8)}${lp((b / 1e6).toFixed(2), 10)}${lp(0, 8)}`);
          raw.push(`class htb ${lid} parent ${cid} leaf ${lid.slice(2)}: prio ${Math.min(c.priority, 7)} rate ${lr >= 1 ? lr.toFixed(0) + "Mbit" : Math.round(lr * 1000) + "Kbit"} ceil ${cl.limit_mbps}Mbit\n Sent ${b} bytes`);
        });
      }
      out.push(`${pad("default", 22)}${pad("1:f0", 9)}${lp("1.0", 8)}${lp(P.total_mbps.toFixed(1), 8)}${lp(((this.classBytes.default || 0) / 1e6).toFixed(2), 10)}${lp(0, 8)}`);
      out.push(`${pad("total", 22)}${pad("1:1", 9)}${lp(P.total_mbps.toFixed(1), 8)}${lp(P.total_mbps.toFixed(1), 8)}${lp(((this.classBytes.total || 0) / 1e6).toFixed(2), 10)}${lp(0, 8)}`);
      out.push("(leaf qdisc: fq_codel, filter: fw)");
      return out.join("\n") + `\n\n$ tc -s class show dev ${P.interface}   (abridged)\n` + raw.join("\n");
    }

    nftText() {
      const P = this.policy, lines = ["$ nft list table ip shaper     (M4: marks + counters)", "table ip shaper {", "\tchain mark_pkts {", "\t\ttype filter hook forward priority mangle; policy accept;"];
      const mark = (c, n) => `0x${("00000" + c.toString(16) + String(n).padStart(2, "0")).slice(-8)}`;
      for (const r of P.rules) {
        const c = P.classes[r.class].class_num;
        P.clients.forEach((cl, i) => {
          const pm = r.port != null ? `${r.proto} sport ${r.port}` : "";
          const pm2 = r.port != null ? `${r.proto} dport ${r.port}` : "";
          lines.push(`\t\tip daddr ${cl.ip} ${pm} meta mark 0x00000000 meta mark set ${mark(c, i + 1)}`);
          lines.push(`\t\tip saddr ${cl.ip} ${pm2} meta mark 0x00000000 meta mark set ${mark(c, i + 1)}`);
        });
      }
      lines.push("\t}", "", "\tchain acct {", "\t\ttype filter hook forward priority filter; policy accept;");
      P.clients.forEach((cl, i) => {
        const b = Object.keys(P.classes).reduce((a, n) => a + (this.leafBytes[`${n}:${CLIENTS[i]}`] || 0), 0);
        lines.push(`\t\tip daddr ${cl.ip} counter packets ${Math.round(b / 1450)} bytes ${b}`);
      });
      for (const [name, c] of Object.entries(P.classes)) P.clients.forEach((cl, i) => {
        const b = this.leafBytes[`${name}:${CLIENTS[i]}`] || 0;
        lines.push(`\t\toifname "${P.interface}" meta mark ${mark(c.class_num, i + 1)} counter packets ${Math.round(b / 1450)} bytes ${b}`);
      });
      lines.push(`\t\toifname "${P.interface}" meta mark 0x00000000 counter packets 0 bytes 0`, "\t}", "}");
      return lines.join("\n");
    }

    async savePolicy(text) {
      this.policyText = text;
      let error = null;
      try { validatePolicy(text); } catch (e) { error = e.message; }
      this.pending = { text, at: Date.now() + 1000 };      // M2's watcher polls every 1 s
      return { ok: !error, error, msg: error ? "saved an INVALID policy: the old one keeps running (S7)" : "saved: valid, the manager reloads it in about 1 s" };
    }

    async results() {
      const R = window.RECORDED_RESULTS || { runs: [], images: [] };
      return { runs: R.runs, images: R.images, base: "recorded/", note: R.note };
    }
  }

  window.SimBackend = SimBackend;
  window.DEFAULT_POLICY = DEFAULT_POLICY;
  window.validatePolicy = validatePolicy;
})();
