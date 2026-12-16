// Awaytap app: first steps, sessions (read only), project descriptions, Autopilot (pro.js) and the weekly recap.
const view = document.getElementById("view");
const STATE = {
  starting: "starting", idle: "waiting for your prompt", working: "working",
  permission: "waiting for your approval", ended: "ended", outdated: "old version: restart it",
  limited: "at its usage limit",
};
let live = [];
let overviewCache = null;

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const hours = (sec) => {
  const m = Math.round((sec || 0) / 60), h = Math.floor(m / 60);
  return h ? `${h} h ${String(m % 60).padStart(2, "0")}` : `${m} min`;
};
const fmtHours = (sec) => (Math.round((sec || 0) / 360) / 10).toLocaleString(undefined) + " h";
const date = (ts) => new Date(ts * 1000).toLocaleString(undefined,
  { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
const api = async (path, opts) => {
  const r = await fetch(path, opts);
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.statusText);
  return r.json();
};

function liveCard(items, emptyText) {
  if (!items.length) {
    return `<div class="card live"><div><p class="label">Live session</p>
      <h2>No session</h2><p class="muted">Run <code>awaytap claude</code> in a terminal, or <code>awaytap try</code> to practice.</p></div>
      <span class="badge">offline</span></div>`;
  }
  const s = items[0];
  const pending = s.state === "permission" && s.pending
    ? `<div class="pending">The agent asks: <b>${esc(s.pending)}</b> — approve from your Apple Watch (or ⌃⌥↩)</div>` : "";
  const others = items.length > 1 ? `<p class="muted">+ ${items.length - 1} other live session(s)</p>` : "";
  return `<div class="card"><div class="live"><div><p class="label">Live session · ${esc(s.tool)}</p>
    <h2>${esc(s.project)}</h2></div><span class="badge ${esc(s.state)}">${esc(STATE[s.state] || s.state || "?")}</span></div>
    ${pending}${others}</div>`;
}

function modelsBlock(models) {
  const total = models.reduce((a, m) => a + m.messages, 0) || 1;
  if (!models.length) return `<p class="empty">No data yet.</p>`;
  return models.slice(0, 5).map((m) => {
    const pct = Math.round((100 * m.messages) / total);
    return `<div class="model"><div class="row" style="padding:0;border:0"><span>${esc(m.model)}</span>
      <span class="right">${pct} %</span></div><div class="bar"><i style="width:${Math.max(pct, 1)}%"></i></div></div>`;
  }).join("");
}

// First steps: shown until the practice run, an agent started through Awaytap and the Watch are done.
function setupCard(steps) {
  if (!steps.length || steps.filter((s) => !s.optional).every((s) => s.done)) return "";
  const done = steps.filter((s) => s.done).length;
  const action = (s) => {
    if (s.done) return "";
    if (s.id === "practice") {
      return `<div class="step-do"><button class="primary" id="practice" type="button">Start practice</button>
        <span class="muted" id="practice-msg" role="status">Opens Terminal. Or run <code>awaytap try</code>.</span></div>`;
    }
    return `<div class="step-do"><code>${esc(s.command)}</code>${s.link
      ? ` <a href="${esc(s.link)}" target="_blank" rel="noopener">Guide</a>` : ""}</div>`;
  };
  return `<section class="card setup" aria-labelledby="setup-h">
    <div class="live"><h2 id="setup-h">Get set up</h2><span class="muted">${done} of ${steps.length} done</span></div>
    <ol class="steps">${steps.map((s) => `<li class="${s.done ? "done" : ""}">
      <span class="tick" aria-hidden="true"></span>
      <div><b>${esc(s.title)}</b><span class="sr">${s.done ? " (done)" : ""}</span>${s.optional ? ` <span class="opt">optional</span>` : ""}
        <span class="desc">${esc(s.detail)}</span>${action(s)}</div></li>`).join("")}</ol>
  </section>`;
}

function bindPractice() {
  const btn = document.getElementById("practice");
  if (!btn) return;
  btn.onclick = async () => {
    const msg = document.getElementById("practice-msg");
    btn.disabled = true;
    try {
      await api("/api/practice", { method: "POST", headers: { "Content-Type": "application/json", "X-Awaytap": "1" }, body: "{}" });
      msg.textContent = "Terminal is opening. Follow the three steps there.";
    } catch (e) {
      msg.textContent = "Couldn't open Terminal. Run awaytap try in a terminal.";
      btn.disabled = false;
    }
  };
}

async function renderHome() {
  const [data, setup] = await Promise.all([api("/api/overview"), api("/api/setup").catch(() => ({ steps: [] }))]);
  overviewCache = data;
  live = data.live;
  const s = data.summary;
  const projects = s.projects.filter((p) => p.sessions > 0);
  const unmanaged = (data.unmanaged || []).map((u) => `<div class="pending" style="background:var(--soft);color:var(--muted)">
      Claude session running outside Awaytap in <b>${esc(u.project)}</b>: your Watch can't control it.
      Restart it with <code>awaytap claude --continue</code>.</div>`).join("");
  view.innerHTML = `
    ${setupCard(setup.steps || [])}
    <section id="live">${liveCard(live)}</section>
    ${unmanaged ? `<section>${unmanaged}</section>` : ""}
    <section class="card">
      <div class="live" style="margin-bottom:14px"><p class="label" style="margin:0">Overview</p>
        <span class="muted">Current project: ${esc(s.current_project || "—")}</span></div>
      <div class="grid g3">
        <div class="metric"><span>Sessions</span><b>${s.sessions}</b></div>
        <div class="metric"><span>Active time</span><b>${fmtHours(s.active_s)}</b></div>
        <div class="metric"><span>Prompts</span><b>${s.prompts.toLocaleString(undefined)}</b></div>
      </div>
      <div class="grid g2" style="margin-top:18px">
        <div><p class="label">Favourite models</p>${modelsBlock(s.favorite_models)}</div>
        <div><p class="label">Projects</p>
          ${projects.map((p) => `<a class="row" href="#/projet/${encodeURIComponent(p.project)}">
            <span><span class="name">${esc(p.project)}</span>
            ${p.description ? `<span class="desc">${esc(p.description)}</span>` : ""}</span>
            <span class="right">${hours(p.active_s)}</span></a>`).join("") || `<p class="empty">No projects.</p>`}
        </div>
      </div>
    </section>`;
  bindPractice();
}

async function renderProject(name) {
  const p = await api(`/api/projects/${encodeURIComponent(name)}`);
  const days = p.active_by_day.slice(-30);
  const max = Math.max(...days.map((d) => d.active_s), 1);
  view.innerHTML = `
    <a class="back" href="#/">← All projects</a>
    <h1>${esc(p.project)}</h1>
    <section id="live">${p.live.length ? liveCard(p.live) : ""}</section>
    <section class="card">
      <p class="label">Project description</p>
      <textarea id="desc" placeholder="What is this project: goal, stack, context, decisions…">${esc(p.description)}</textarea>
      <div class="actions"><button class="primary" id="save">Save</button><span class="muted" id="saved"></span></div>
    </section>
    <section class="card">
      <div class="grid g3">
        <div class="metric"><span>Sessions</span><b>${p.summary.sessions}</b></div>
        <div class="metric"><span>Active time</span><b>${fmtHours(p.summary.active_s)}</b></div>
        <div class="metric"><span>Prompts</span><b>${p.summary.prompts.toLocaleString(undefined)}</b></div>
      </div>
      ${days.length ? `<p class="label" style="margin-top:18px">Active time per day</p>
        <div class="chart">${days.map((d) => `<div title="${esc(d.day)} · ${hours(d.active_s)}"
          style="height:${Math.max(4, Math.round((100 * d.active_s) / max))}%"></div>`).join("")}</div>
        <div class="chart-axis"><span>${esc(days[0].day)}</span><span>${esc(days[days.length - 1].day)}</span></div>` : ""}
    </section>
    <section class="grid g2">
      <div class="card"><p class="label">Models</p>${modelsBlock(p.summary.favorite_models)}</div>
      <div class="card"><p class="label">Sessions</p>
        ${p.sessions.slice(0, 12).map((s) => `<div class="row"><span>${date(s.started_at)}
          <span class="badge">${s.source === "codex" ? "Codex" : "Claude"}</span>
          ${s.title ? `<span class="desc">${esc(s.title)}</span>` : ""}</span>
          <span class="right">${hours(s.active_s)} · ${s.prompts} prompts</span></div>`).join("") || `<p class="empty">No finished sessions.</p>`}
      </div>
    </section>`;
  const desc = document.getElementById("desc"), saved = document.getElementById("saved");
  document.getElementById("save").onclick = async () => {
    try {
      await api(`/api/projects/${encodeURIComponent(name)}/description`, {
        method: "PUT", headers: { "Content-Type": "application/json", "X-Awaytap": "1" },
        body: JSON.stringify({ description: desc.value }),
      });
      saved.textContent = "Saved";
    } catch (e) { saved.textContent = "Failed: " + e.message; }
  };
  desc.oninput = () => { saved.textContent = ""; };
}

async function route() {
  const m = location.hash.match(/^#\/projet\/(.+)$/);
  const tab = location.hash.startsWith("#/autopilot") ? "autopilot" : location.hash.startsWith("#/recap") ? "recap" : "home";
  document.querySelectorAll(".tabs a").forEach((a) => {
    if (a.dataset.tab === tab) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  try {
    if (m) await renderProject(decodeURIComponent(m[1]));
    else if (tab === "autopilot") await renderAutopilot();
    else if (tab === "recap") await renderRecap();
    else await renderHome();
    document.getElementById("updated").textContent = "updated · " + new Date().toLocaleTimeString();
  } catch (e) {
    view.innerHTML = `<p class="empty">Couldn't load: ${esc(e.message)}</p>`;
  }
}

// Temps réel : l'état des sessions arrive par Server-Sent Events.
let practicing = false;
function connectLive() {
  const es = new EventSource("/api/events");
  es.addEventListener("live", (ev) => {
    live = JSON.parse(ev.data);
    const nowPracticing = live.some((s) => s.tool === "practice");
    if (practicing && !nowPracticing && (!location.hash || location.hash === "#/")) route();  // practice done: refresh the steps
    practicing = nowPracticing;
    const box = document.getElementById("live");
    if (!box) return;
    const m = location.hash.match(/^#\/projet\/(.+)$/);
    const items = m ? live.filter((s) => s.project === decodeURIComponent(m[1])) : live;
    box.innerHTML = m && !items.length ? "" : liveCard(items);
    document.getElementById("updated").textContent = "live · " + new Date().toLocaleTimeString(undefined);
  });
}

window.addEventListener("hashchange", route);
route();
connectLive();
setInterval(() => { if (!location.hash || location.hash === "#/") route(); }, 60000);
