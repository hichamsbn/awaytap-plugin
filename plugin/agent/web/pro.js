// Autopilot (Awaytap Pro) and the weekly recap. Uses esc, api and hours from app.js.
const WRITE = { "Content-Type": "application/json", "X-Awaytap": "1" };
const post = (path, body, method = "POST") => api(path, { method, headers: WRITE, body: JSON.stringify(body || {}) });
const ago = (ts) => {
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} d ago`;
};
const secs = (s) => (s < 90 ? `${Math.round(s || 0)} s` : hours(s));
const OUTCOME = { auto: "Autopilot", approve: "approved", deny: "denied", stop: "stopped" };
const VIA = { autopilot: "", terminal: "at the keyboard", awaytap: "from your Watch or hotkey" };

function paywall(offer, plan) {
  const trial = plan.trial_used ? "" :
    `<button class="accent" id="trial">Start ${offer.trial_days}-day free trial</button>`;
  return `<div class="card paywall">
    <span class="plan-pill">Awaytap Pro</span>
    <h2 style="margin-top:10px">Stop babysitting your agent.</h2>
    <p class="lead">Autopilot approves the requests you always approve, so your agent keeps working while you're away.</p>
    <ul>${offer.features.map((f) => `<li>${esc(f)}</li>`).join("")}</ul>
    <div class="price">${esc(offer.monthly)} <small>/ month · or ${esc(offer.yearly_monthly)}/month billed yearly</small></div>
    <div class="actions" style="margin-top:14px">${trial}
      <a class="note" href="${esc(offer.upgrade_url)}" target="_blank" rel="noopener">See plans</a></div>
  </div>`;
}

function planCard(plan, st) {
  const label = plan.plan === "pro" ? "Awaytap Pro" : `Pro trial · ${plan.days_left} day${plan.days_left === 1 ? "" : "s"} left`;
  return `<div class="card">
    <span class="plan-pill">${esc(label)}</span>
    <p class="label" style="margin-top:14px">Autopilot this week</p>
    <div class="big-num">${secs(st.saved_s)}</div>
    <p class="lead">of waiting avoided · ${st.auto_approved} request${st.auto_approved === 1 ? "" : "s"} approved by your rules
      (${st.autopilot_rate} % of all requests)</p>
  </div>`;
}

function suggestionRow(s, i, pro) {
  const ex = s.examples.length > 1 ? `e.g. ${s.examples.slice(0, 2).map((e) => `<code>${esc(e)}</code>`).join(" ")}` : "";
  return `<div class="sugg"><div><b>${esc(s.label).replace(/`([^`]+)`/g, "<code>$1</code>")}</b>
      <span class="why">You approved it ${s.approvals}× · the agent waited ${secs(s.wait_s)} for it ${ex}</span></div>
    <button class="sm ${pro ? "accent" : ""}" data-add="${i}" ${pro ? "" : "disabled title=\"Awaytap Pro\""}>${pro ? "Turn on" : "Pro"}</button></div>`;
}

function ruleRow(r) {
  return `<div class="rule ${r.paused ? "paused" : ""}"><div>${esc(r.label).replace(/`([^`]+)`/g, "<code>$1</code>")}
      <span class="why note"> · used ${r.hits || 0}×${r.last_hit ? `, last ${ago(r.last_hit)}` : ""}</span></div>
    <span class="btns"><button class="sm" data-pause="${esc(r.id)}" data-paused="${r.paused ? 1 : 0}">${r.paused ? "Resume" : "Pause"}</button>
      <button class="sm" data-del="${esc(r.id)}">Remove</button></span></div>`;
}

async function renderAutopilot() {
  const d = await api("/api/autopilot");
  const st = d.stats, pro = d.plan.active;
  const peak = Math.max(...st.by_hour, 1);
  view.innerHTML = `
    <section class="hero-ap">
      <div class="card"><p class="label">Last 7 days</p>
        <div class="big-num">${secs(st.wait_s)}</div>
        <p class="lead">spent by your agent waiting for an answer, over ${st.interruptions} interruption${st.interruptions === 1 ? "" : "s"}
          (median ${secs(st.median_wait_s)} each).</p></div>
      ${pro ? planCard(d.plan, st) : paywall(d.offer, d.plan)}
    </section>
    <section class="card"><div class="grid g4">
      <div class="metric"><span>Requests</span><b>${st.requests}</b></div>
      <div class="metric"><span>Interruptions</span><b>${st.interruptions}</b></div>
      <div class="metric accent"><span>Approved by Autopilot</span><b>${st.auto_approved}</b></div>
      <div class="metric"><span>Answered away from the keyboard</span><b>${st.answered_away}</b></div>
    </div></section>
    <section class="card">
      <div class="live"><p class="label" style="margin:0">Suggested rules</p>
        <span class="note">From your own approvals: 3 or more, never refused</span></div>
      ${d.suggestions.length ? d.suggestions.map((s, i) => suggestionRow(s, i, pro)).join("")
        : `<p class="empty">No suggestion yet. Keep working with <code>awaytap claude</code>: requests you approve again and again show up here.</p>`}
      <p class="note" style="margin:12px 0 0">Never automated, even with a rule: deleting, pushing or rewriting git history, sudo,
        downloads, redirections and chained commands, secrets and dotfiles. Every request is checked again when a rule matches.</p>
    </section>
    <section class="card"><p class="label">Your rules</p>
      ${d.rules.length ? d.rules.map(ruleRow).join("") : `<p class="empty">No rules yet.</p>`}
      ${d.rules.length && !pro ? `<p class="note">Rules are paused: they run with Awaytap Pro.</p>` : ""}
    </section>
    <section class="grid g2">
      <div class="card"><p class="label">When your agent waits for you</p>
        <div class="hours">${st.by_hour.map((n, h) => `<i title="${h}:00 · ${n}" style="height:${Math.round((100 * n) / peak)}%"></i>`).join("")}</div>
        <div class="hours-axis"><span>0 h</span><span>6 h</span><span>12 h</span><span>18 h</span><span>23 h</span></div></div>
      <div class="card"><p class="label">Projects that wait the most</p>
        ${st.by_project.length ? st.by_project.slice(0, 6).map((p) => `<div class="row"><span class="name">${esc(p.project)}</span>
          <span class="right">${p.interruptions} stops · ${secs(p.wait_s)}${p.auto ? ` · ${p.auto} auto` : ""}</span></div>`).join("")
          : `<p class="empty">No data yet.</p>`}</div>
    </section>
    <section class="card"><p class="label">Recent requests</p>
      ${d.recent.length ? d.recent.slice(0, 12).map((e) => `<div class="row"><span><code>${esc(e.tool)}</code> ${esc(e.detail || "")}
          <span class="desc">${esc(e.project || "")} · ${ago(e.ts)} ${VIA[e.via] ? "· " + VIA[e.via] : ""}</span></span>
          <span class="right"><span class="outcome ${esc(e.outcome)}">${esc(OUTCOME[e.outcome] || e.outcome)}</span>
          ${e.outcome === "auto" ? "" : " " + secs(e.wait_s)}</span></div>`).join("")
        : `<p class="empty">Nothing yet this week.</p>`}
    </section>`;

  const trial = document.getElementById("trial");
  if (trial) trial.onclick = async () => { trial.disabled = true; await post("/api/pro/trial"); renderAutopilot(); };
  view.querySelectorAll("[data-add]").forEach((b) => b.onclick = async () => {
    const s = d.suggestions[Number(b.dataset.add)];
    b.disabled = true;
    try { await post("/api/rules", { tool: s.tool, kind: s.kind, value: s.value, project: s.project }); }
    catch (e) { alert(e.message); }
    renderAutopilot();
  });
  view.querySelectorAll("[data-pause]").forEach((b) => b.onclick = async () => {
    await post(`/api/rules/${b.dataset.pause}/pause`, { paused: b.dataset.paused !== "1" });
    renderAutopilot();
  });
  view.querySelectorAll("[data-del]").forEach((b) => b.onclick = async () => {
    await api(`/api/rules/${b.dataset.del}`, { method: "DELETE", headers: WRITE, body: "{}" });
    renderAutopilot();
  });
}

async function renderRecap() {
  const r = await api("/api/recap");
  view.innerHTML = `
    <section class="card">
      <div class="live"><div><p class="label" style="margin:0">Your week · ${esc(r.period)}</p>
        <h1 style="margin:4px 0 0">${hours(r.active_s)} with your agent</h1></div>
        <a class="note" href="/recap.svg" download="awaytap-recap.svg"><button class="accent">Download the card</button></a></div>
      <p class="note">Totals only: no project names, no commands, no code. Share it anywhere.</p>
      <img class="recap-card" src="/recap.svg?t=${Date.now()}" alt="Weekly recap card" style="margin-top:14px">
    </section>
    <section class="card"><div class="grid g4">
      <div class="metric"><span>Sessions</span><b>${r.sessions}</b></div>
      <div class="metric"><span>Prompts</span><b>${r.prompts.toLocaleString(undefined)}</b></div>
      <div class="metric"><span>Streak</span><b>${r.streak} d</b></div>
      <div class="metric accent"><span>Approvals off the keyboard</span><b>${r.answered_away + r.auto_approved}</b></div>
    </div></section>`;
}
