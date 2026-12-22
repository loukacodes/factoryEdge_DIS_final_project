// FactoryEdge prototype front end (vanilla JS, no build step).
// Each role gets its own start screen, as in design section 2.2 (Figure 1).
// Scenarios that read and modify data:
//   1. Line operator: watch a live line and log / close a stoppage (edge write, queued for sync).
//   2. Plant manager: change an alert threshold (central write with optimistic concurrency).
//   3. Company analyst: cross-factory report over a date range (central read, fan-out by factory).
//   4. Administrator: sync health, simulate a link outage, and force a sync.

const state = { user: null, timer: null };
const $ = (sel) => document.querySelector(sel);

async function api(path, opts = {}) {
  const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
  if (state.user) headers["X-User-Id"] = state.user.user_id;
  const res = await fetch(path, { ...opts, headers });
  const body = res.headers.get("content-type")?.includes("json") ? await res.json() : null;
  if (!res.ok) {
    const detail = body?.detail;
    const err = new Error(typeof detail === "string" ? detail : detail?.message || `HTTP ${res.status}`);
    err.status = res.status;
    err.detail = detail;
    throw err;
  }
  return body;
}

const fmt = (n, d = 0) => (n === null || n === undefined ? "–" : Number(n).toLocaleString("en-GB", { maximumFractionDigits: d }));
const ago = (iso) => {
  if (!iso) return "never";
  const s = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 1000));
  if (s < 90) return `${s} s ago`;
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  return `${(s / 3600).toFixed(1)} h ago`;
};
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

function stopRefresh() { if (state.timer) { clearInterval(state.timer); state.timer = null; } }
function every(ms, fn) { stopRefresh(); fn(); state.timer = setInterval(fn, ms); }

function setNav(items) {
  $("#nav").innerHTML = items.map(([label, route, id]) =>
    `<a data-route="${route}" class="${state.route === route ? "active" : ""}">${label}</a>`).join("");
  document.querySelectorAll("#nav a").forEach((a) => a.onclick = () => go(a.dataset.route));
}

const ROLE_NAV = {
  line_operator: [["Live line", "line"]],
  plant_manager: [["Factory overview", "overview"]],
  company_analyst: [["Cross-factory report", "report"]],
  administrator: [["Sync health", "admin"]],
};
const ROLE_START = { line_operator: "line", plant_manager: "overview", company_analyst: "report", administrator: "admin" };

function go(route) {
  state.route = route;
  stopRefresh();
  setNav(ROLE_NAV[state.user.role]);
  const views = { line: viewLine, overview: viewOverview, report: viewReport, admin: viewAdmin };
  views[route]();
}

// ---------- sign in -----------------------------------------------------------

const ROLE_LABELS = {
  line_operator: "Line operator",
  plant_manager: "Plant manager",
  company_analyst: "Company analyst",
  administrator: "System administrator",
};

// Two-step sign-in: pick a role, then (if the role has several accounts) the factory or line.
async function viewSignIn() {
  stopRefresh();
  $("#nav").innerHTML = ""; $("#who").textContent = ""; $("#signout").classList.add("hidden");
  const users = await api("/api/users");
  const roles = Object.keys(ROLE_LABELS).filter((r) => users.some((u) => u.role === r));
  $("#app").innerHTML = `
    <div class="card" style="max-width:460px;margin:40px auto">
      <h2>Sign in</h2>
      <p class="muted">Prototype sign-in with demo accounts. Password and MFA are not implemented (see README).</p>
      <div class="stack">
        <label class="label">1. Role
          <select id="role">
            <option value="">Choose a role…</option>
            ${roles.map((r) => `<option value="${r}">${ROLE_LABELS[r]}</option>`).join("")}
          </select>
        </label>
        <label class="label hidden" id="scopeWrap"><span id="scopeLabel"></span>
          <select id="scope"></select>
        </label>
        <button id="signin" disabled>Sign in</button>
        <div id="signmsg"></div>
      </div>
      <p class="muted" style="margin-top:14px"><b>Your role sets your start screen:</b><br>
        Line operator → Live line view · Plant manager → Factory overview ·
        Company analyst → Cross-factory reports · Administrator → Sync health</p>
    </div>`;

  const roleSel = $("#role"), scopeSel = $("#scope"), btn = $("#signin");
  const pickable = (role) => users.filter((u) => u.role === role);

  roleSel.onchange = () => {
    const role = roleSel.value;
    const options = role ? pickable(role) : [];
    scopeSel.innerHTML = options.map((u) => `<option value="${u.user_id}">${esc(u.name)}</option>`).join("");
    // A single account for the role (analyst, administrator) needs no second step.
    const needsScope = options.length > 1;
    $("#scopeWrap").classList.toggle("hidden", !needsScope);
    $("#scopeLabel").textContent = role === "line_operator" ? "2. Line" : role === "plant_manager" ? "2. Factory" : "";
    btn.disabled = !role;
    if (!needsScope && options.length === 1) scopeSel.value = options[0].user_id;
  };
  btn.onclick = async () => {
    const id = roleSel.value === "" ? null : (scopeSel.value || pickable(roleSel.value)[0]?.user_id);
    if (!id) { $("#signmsg").innerHTML = `<div class="error">Choose a role first.</div>`; return; }
    state.user = users.find((u) => u.user_id === id);
    localStorage.setItem("fe_user", id);
    await start();
  };
}

async function start() {
  const me = await api("/api/me");
  state.user = me;
  $("#who").textContent = `${me.name} · ${me.role.replace(/_/g, " ")}`;
  $("#signout").classList.remove("hidden");
  go(ROLE_START[me.role]);
}

$("#signout").onclick = () => { localStorage.removeItem("fe_user"); state.user = null; viewSignIn(); };

// ---------- 1. line operator --------------------------------------------------

async function viewLine() {
  const lineId = state.user.line_id;
  $("#app").innerHTML = `<div id="line"></div>`;
  every(3000, async () => renderLine(await api(`/api/lines/${lineId}`)));
}

// Multi-series daily line chart (one line per factory), with a legend and hover tooltips.
function multiLineSvg(daily, keys) {
  if (!daily || daily.length === 0) return "<p class='muted'>No output in this range</p>";
  const W = 900, H = 240, padL = 60, padR = 16, padT = 14, padB = 34;
  const colors = ["#000", "#2b6fa3", "#c98a00", "#8a1111"];
  const all = daily.flatMap((d) => keys.map((k) => Number(d[k] || 0)));
  const lo0 = Math.min(...all), hi0 = Math.max(...all);
  const pad = Math.max(1, (hi0 - lo0) * 0.2);
  const lo = Math.max(0, Math.floor(lo0 - pad)), hi = Math.ceil(hi0 + pad);
  const x = (i) => padL + (daily.length === 1 ? (W - padL - padR) / 2 : (i / (daily.length - 1)) * (W - padL - padR));
  const y = (v) => padT + (1 - (v - lo) / Math.max(1, hi - lo)) * (H - padT - padB);
  const series = keys.map((k, ki) => {
    const pts = daily.map((d, i) => `${x(i).toFixed(1)},${y(Number(d[k] || 0)).toFixed(1)}`).join(" ");
    const dots = daily.map((d, i) => `<g><circle cx="${x(i).toFixed(1)}" cy="${y(Number(d[k] || 0)).toFixed(1)}" r="2.5" fill="${colors[ki % 4]}"/>
      <circle cx="${x(i).toFixed(1)}" cy="${y(Number(d[k] || 0)).toFixed(1)}" r="10" fill="transparent"><title>${k} · ${d.day}: ${fmt(d[k] || 0)} units</title></circle></g>`).join("");
    return `<polyline fill="none" stroke="${colors[ki % 4]}" stroke-width="2" points="${pts}"/>${dots}`;
  }).join("");
  const ticks = [lo, (lo + hi) / 2, hi].map((t) => `<line x1="${padL}" x2="${W - padR}" y1="${y(t)}" y2="${y(t)}" stroke="#e3e5e9"/>
      <text x="${padL - 6}" y="${y(t) + 4}" text-anchor="end" font-size="11" fill="#666">${fmt(t)}</text>`).join("");
  const legend = keys.map((k, ki) => `<span style="margin-right:14px"><span style="display:inline-block;width:12px;height:3px;background:${colors[ki % 4]};vertical-align:middle"></span> ${esc(k)}</span>`).join("");
  return `<div class="muted" style="margin-bottom:4px">${legend}</div>
    <svg class="chart" viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="Units per day by factory">
      ${ticks}${series}
      <text x="${padL}" y="${H - 10}" font-size="11" fill="#666">${daily[0].day}</text>
      <text x="${W - padR}" y="${H - 10}" text-anchor="end" font-size="11" fill="#666">${daily[daily.length - 1].day}</text>
    </svg>`;
}

// Line chart of daily units. Pixel coordinates in a fixed viewBox, so labels keep their size.
function dailyLineSvg(rows) {
  if (!rows || rows.length === 0) return "<p class='muted'>No history yet</p>";
  const W = 760, H = 180, padL = 52, padR = 12, padT = 12, padB = 30;
  const vals = rows.map((r) => Number(r.units));
  // Scale the axis to the data range (with padding) so the line uses the middle of the chart.
  const lo0 = Math.min(...vals), hi0 = Math.max(...vals);
  const pad = Math.max(1, (hi0 - lo0) * 0.25);
  const lo = Math.max(0, Math.floor(lo0 - pad)), hi = Math.ceil(hi0 + pad);
  const x = (i) => padL + (rows.length === 1 ? (W - padL - padR) / 2 : (i / (rows.length - 1)) * (W - padL - padR));
  const y = (v) => padT + (1 - (v - lo) / Math.max(1, hi - lo)) * (H - padT - padB);
  const pts = vals.map((v, i) => `${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(" ");
  // Visible dot plus a larger transparent hit area; the browser shows the <title> as a tooltip on hover.
  const dots = vals.map((v, i) => `<g class="pt">
      <circle cx="${x(i).toFixed(1)}" cy="${y(v).toFixed(1)}" r="3" fill="#000"/>
      <circle cx="${x(i).toFixed(1)}" cy="${y(v).toFixed(1)}" r="12" fill="transparent">
        <title>${rows[i].day}: ${fmt(v)} units</title></circle></g>`).join("");
  const ticks = [lo, (lo + hi) / 2, hi].map((t) => `<line x1="${padL}" x2="${W - padR}" y1="${y(t)}" y2="${y(t)}" stroke="#e3e5e9"/>
      <text x="${padL - 6}" y="${y(t) + 4}" text-anchor="end" font-size="11" fill="#666">${fmt(t)}</text>`).join("");
  const first = String(rows[0].day), last = String(rows[rows.length - 1].day);
  return `<svg class="chart" viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="Units per day">
      ${ticks}
      <polyline fill="none" stroke="#000" stroke-width="2" points="${pts}"/>
      ${dots}
      <text x="${padL}" y="${H - 8}" font-size="11" fill="#666">${first}</text>
      <text x="${W - padR}" y="${H - 8}" text-anchor="end" font-size="11" fill="#666">${last}</text>
    </svg>`;
}

function renderLine(d) {
  const l = d.line;
  const open = d.stoppages.find((s) => !s.ended_at);
  const statusPill = l.status === "RUNNING" ? `<span class="pill run">RUNNING</span>` : `<span class="pill idle">IDLE</span>`;
  const dayLine = dailyLineSvg(d.chart);
  $("#line").innerHTML = `
    <h2>${esc(l.name)} <span class="muted">· ${esc(state.user.factory_id)} · ${esc(l.product_code || "")}</span></h2>
    <p class="muted">${esc(l.description)}</p>

    <div class="two">
      <div class="stack">
        <div class="card">
          <div class="label">Units counted today</div>
          <div class="kpi">${fmt(l.today)}</div>
          <div class="row" style="margin-top:12px">
            <span class="card" style="margin:0;padding:8px 12px">Average rate today: <b>${fmt(l.rate_per_min, 2)}</b> units/min</span>
            <span class="card" style="margin:0;padding:8px 12px">Status ${statusPill} ${ago(l.status_since)}</span>
            <span class="card" style="margin:0;padding:8px 12px">Sync ${d.sync.link_up ? "OK" : "<b>OFFLINE</b>"} · last upload ${ago(d.sync.last_synced_at)} · ${fmt(d.sync.pending_rows)} events waiting</span>
          </div>
        </div>

        <div class="card">
          <div class="label">Units per day, last 30 days</div>
          ${dayLine}
        </div>

        <div class="card">
          <div class="label">Stoppages</div>
          ${open ? `<div class="row"><span>Open: <b>${esc(open.reason_code)}</b> since ${new Date(open.started_at).toLocaleTimeString()}</span>
                    <button id="end" class="secondary">End stoppage</button></div>`
                 : `<div class="row">
                      <select id="reason">${["JAM_CONVEYOR","SENSOR_FAULT","MATERIAL_SHORTAGE","MANUAL_CHECK","TOOL_CHANGE"]
                        .map((r) => `<option>${r}</option>`).join("")}</select>
                      <button id="log">Log stoppage</button>
                    </div>`}
          <div id="msg"></div>
          <table style="margin-top:10px"><thead><tr><th>Started</th><th>Ended</th><th>Reason</th></tr></thead>
            <tbody>${d.stoppages.map((s) => `<tr><td>${new Date(s.started_at).toLocaleString()}</td>
              <td>${s.ended_at ? new Date(s.ended_at).toLocaleTimeString() : "<i>open</i>"}</td>
              <td>${esc(s.reason_code)}</td></tr>`).join("") || `<tr><td colspan="3" class="muted">No stoppages</td></tr>`}</tbody></table>
        </div>
      </div>

      <div class="stack">
        <div class="card">
          <div class="label">Depends on</div>
          <ul class="deps">${d.upstream.map((u) => `<li><b>${esc(u.line_id)}</b> ${esc(u.name)}<br><span class="muted">${esc(u.note)}</span></li>`).join("") || "<li class='muted'>None</li>"}</ul>
          <div class="label" style="margin-top:12px">Feeds into</div>
          <ul class="deps">${d.downstream.map((u) => `<li><b>${esc(u.line_id)}</b> ${esc(u.name)}<br><span class="muted">${esc(u.note)}</span></li>`).join("") || "<li class='muted'>None</li>"}</ul>
        </div>
        <div class="card">
          <div class="label">Alert threshold (read-only for operators)</div>
          <p>Alert if rate falls below <b>${fmt(l.alert_threshold_per_min, 2)}</b> units/min for <b>${l.alert_hold_minutes}</b> min.</p>
        </div>
      </div>
    </div>`;

  const msg = (text, ok = false) => { $("#msg").innerHTML = `<div class="${ok ? "ok-msg" : "error"}">${esc(text)}</div>`; };
  if ($("#log")) $("#log").onclick = async () => {
    try {
      await api(`/api/factories/${state.user.factory_id}/lines/${l.line_id}/stoppages`,
        { method: "POST", body: JSON.stringify({ reason_code: $("#reason").value }) });
      renderLineRefresh(); msg("Stoppage saved at the edge (synced later if offline).", true);
    } catch (e) { msg(e.message); }
  };
  if ($("#end")) $("#end").onclick = async () => {
    try {
      await api(`/api/factories/${state.user.factory_id}/stoppages/${open.stoppage_id}/end`, { method: "POST" });
      renderLineRefresh(); msg("Stoppage closed.", true);
    } catch (e) { msg(e.message); }
  };
}

async function renderLineRefresh() {
  renderLine(await api(`/api/lines/${state.user.line_id}`));
}

// ---------- 2. plant manager --------------------------------------------------

async function viewOverview() {
  const fid = state.user.factory_id;
  const draw = async () => {
    const [lines, settings] = await Promise.all([api(`/api/factories/${fid}/lines`), api(`/api/factories/${fid}/settings`)]);
    const byId = Object.fromEntries(settings.map((s) => [s.line_id, s]));
    $("#app").innerHTML = `
      <div class="row" style="justify-content:space-between">
        <h2>Factory overview · ${esc(fid)}</h2>
        <div class="row"><span class="muted" id="countdown"></span>
          <button class="secondary" id="refreshNow">Refresh now</button></div>
      </div>
      <div class="card">
        <table>
          <thead><tr><th>Line</th><th>Product</th><th>Status</th><th>Today</th><th>Rate (units/min)</th>
              <th>Alert below (units/min)</th><th>Hold (min)</th><th></th></tr></thead>
          <tbody>${lines.map((l) => {
            const s = byId[l.line_id];
            return `<tr>
              <td><b>${esc(l.line_id)}</b> ${esc(l.name)}<br><span class="muted">${esc(l.description.slice(0, 90))}…</span></td>
              <td>${esc(l.product_code)}</td>
              <td id="st-${l.line_id}">${statusPill(l.status)}</td>
              <td id="today-${l.line_id}">${fmt(l.today)}</td>
              <td id="rate-${l.line_id}">${fmt(l.rate_per_min, 2)}</td>
              <td><input class="small" id="thr-${l.line_id}" type="number" step="0.01" min="0.01" value="${s.alert_threshold_per_min}"></td>
              <td><input class="small" id="hold-${l.line_id}" type="number" min="1" max="120" value="${s.alert_hold_minutes}"></td>
              <td><button data-line="${l.line_id}" data-version="${s.version}">Save</button>
                  <div id="res-${l.line_id}"></div></td></tr>`;
          }).join("")}</tbody>
        </table>
        <p class="muted">Thresholds are saved at the centre with a version check. The edge receives them on the next sync. Your version is shown in the save request.</p>
      </div>`;
    $("#refreshNow").onclick = () => { liveRefresh(); tick = LIVE_EVERY; };
    document.querySelectorAll("button[data-line]").forEach((btn) => btn.onclick = async () => {
      const lineId = btn.dataset.line;
      const res = $(`#res-${lineId}`);
      try {
        const out = await api(`/api/lines/${lineId}/threshold`, { method: "PUT", body: JSON.stringify({
          alert_threshold_per_min: Number($(`#thr-${lineId}`).value),
          alert_hold_minutes: Number($(`#hold-${lineId}`).value),
          expected_version: Number(btn.dataset.version),
        }) });
        res.innerHTML = `<div class="ok-msg">Saved (v${out.version})</div>`;
        setTimeout(draw, 800);
      } catch (e) {
        res.innerHTML = `<div class="error">${e.status === 409 ? "Changed by someone else. Reloading." : esc(e.message)}</div>`;
        if (e.status === 409) setTimeout(draw, 1500);
      }
    });
  };
  // Full draw once (sign-in and after each save). Between draws only the live columns are refreshed,
  // so values the manager is typing in the threshold inputs are never overwritten.
  const LIVE_EVERY = 4;
  let tick = LIVE_EVERY;
  const liveRefresh = async () => {
    try {
      const lines = await api(`/api/factories/${fid}/lines`);
      for (const l of lines) {
        $(`#st-${l.line_id}`).innerHTML = statusPill(l.status);
        $(`#today-${l.line_id}`).textContent = fmt(l.today);
        $(`#rate-${l.line_id}`).textContent = fmt(l.rate_per_min, 2);
      }
      $("#countdown").dataset.updated = new Date().toLocaleTimeString();
    } catch (e) { $("#countdown").textContent = e.message; }
  };
  const updateCountdown = () => { const c = $("#countdown"); if (c) c.textContent = `Live figures update in ${tick} s · last ${c.dataset.updated || "–"}`; };
  every(1000, () => {
    tick -= 1;
    if (tick <= 0) { tick = LIVE_EVERY; liveRefresh(); }
    updateCountdown();
  });
  draw();
}

function statusPill(status) {
  return status === "RUNNING" ? '<span class="pill run">RUNNING</span>' : '<span class="pill idle">IDLE</span>';
}

// ---------- 3. company analyst ------------------------------------------------

async function viewReport() {
  const today = new Date();
  const from = new Date(today.getTime() - 29 * 864e5).toISOString().slice(0, 10);
  const to = today.toISOString().slice(0, 10);
  const products = await api("/api/products");
  $("#app").innerHTML = `
    <h2>Cross-factory report</h2>
    <div class="card">
      <div class="row">
        <label>From <input type="date" id="from" value="${from}"></label>
        <label>To <input type="date" id="to" value="${to}"></label>
        <label>Product <select id="prod"><option value="">All</option>${products.map((p) => `<option value="${p.product_code}">${esc(p.product_code)}</option>`).join("")}</select></label>
        <button id="run">Run</button>
      </div>
      <div id="rep" style="margin-top:14px"></div>
    </div>`;
  const run = async () => {
    const q = new URLSearchParams({ date_from: $("#from").value, date_to: $("#to").value });
    if ($("#prod").value) q.set("product_code", $("#prod").value);
    try {
      const d = await api(`/api/reports/factories?${q}`);
      const t = d.totals;
      const kpi = (label, value, sub = "") => `<div class="card kpi-card"><div class="label">${label}</div>
          <div class="kpi-val">${value}</div><div class="muted">${sub}</div></div>`;
      const top = t.top_line;
      $("#rep").innerHTML = `
        <div class="grid" style="margin-bottom:16px">
          ${kpi("Units produced", fmt(t.units), `${d.date_from} → ${d.date_to}`)}
          ${kpi("Attainment vs target", t.attainment_pct === null ? "–" : t.attainment_pct + " %",
                t.target === null ? "pick 'All' products to see targets" : `target ${fmt(t.target)}`)}
          ${kpi("Factories lagging", `${t.factories_lagging} of ${d.rows.length}`, "last sync over 5 min ago")}
          ${kpi("Top line", top ? fmt(top.units) : "–", top ? `${top.line_id} ${top.name}` : "no output in range")}
        </div>

        <div class="label">Units per day by factory</div>
        ${multiLineSvg(d.daily, d.rows.map((r) => r.factory_id))}

        <div class="label" style="margin:18px 0 6px">Factories</div>
        <table><thead><tr><th>Factory</th><th>Units</th><th>Target</th><th>Attainment</th><th>Last sync</th></tr></thead>
        <tbody>${d.rows.map((r) => `<tr>
          <td>${esc(r.name)}</td><td>${fmt(r.units)}</td><td>${fmt(r.target)}</td>
          <td>${r.attainment_pct === null ? "–" : r.attainment_pct + " %"}</td>
          <td>${ago(r.last_synced_at)} ${r.lag_seconds > 300 ? '<span class="pill bad">lagging</span>' : ""}</td></tr>`).join("")}</tbody></table>

        <div class="label" style="margin:18px 0 6px">Where the units come from (by line)</div>
        <table><thead><tr><th>Line</th><th>Factory</th><th>Product</th><th>Units</th><th>Share of total</th></tr></thead>
        <tbody>${d.lines.map((l) => `<tr>
          <td><b>${esc(l.line_id)}</b> ${esc(l.name)}</td><td>${esc(l.factory_id)}</td><td>${esc(l.product_code || "")}</td>
          <td>${fmt(l.units)}</td>
          <td><div class="share"><div class="share-track"><div class="share-fill" style="width:${l.share_pct}%"></div></div><span class="share-label">${l.share_pct} %</span></div></td></tr>`).join("")}</tbody></table>`;
    } catch (e) { $("#rep").innerHTML = `<div class="error">${esc(e.message)}</div>`; }
  };
  $("#run").onclick = run;
  run();
}

// ---------- 4. system administrator -------------------------------------------

async function viewAdmin() {
  const draw = async () => {
    const [rows, audit] = await Promise.all([api("/api/admin/sync"), api("/api/admin/audit")]);
    $("#app").innerHTML = `
      <h2>Sync health</h2>
      <div class="card">
        <table><thead><tr><th>Factory</th><th>Edge</th><th>Link</th><th>Rows waiting to sync</th><th>Last sync</th><th>Lag</th><th></th></tr></thead>
        <tbody>${rows.map((r) => `<tr>
          <td>${esc(r.factory_id)}</td><td>${esc(r.edge_id)}</td>
          <td>${r.link_up ? '<span class="pill ok">UP</span>' : '<span class="pill bad">DOWN</span>'}</td>
          <td>${fmt(r.pending_rows)}</td><td>${ago(r.last_synced_at)}</td>
          <td>${r.lag_seconds === null ? "–" : fmt(r.lag_seconds) + " s"}</td>
          <td><button class="secondary" data-link="${r.factory_id}" data-up="${!r.link_up}">${r.link_up ? "Simulate outage" : "Restore link"}</button></td></tr>`).join("")}</tbody></table>
        <div class="row" style="margin-top:12px"><button id="syncnow">Sync now</button><span class="muted">Outages keep counting at the edge; the outbox drains when the link returns.</span></div>
      </div>
      <div class="card">
        <div class="label">Audit log (latest)</div>
        <table><thead><tr><th>When</th><th>Actor</th><th>Action</th><th>Target</th></tr></thead>
        <tbody>${audit.map((a) => `<tr><td>${new Date(a.at).toLocaleString()}</td><td>${esc(a.actor)}</td><td>${esc(a.action)}</td><td>${esc(a.target)}</td></tr>`).join("") || `<tr><td colspan="4" class="muted">No changes yet</td></tr>`}</tbody></table>
      </div>`;
    document.querySelectorAll("button[data-link]").forEach((b) => b.onclick = async () => {
      await api(`/api/admin/edges/${b.dataset.link}/link`, { method: "POST", body: JSON.stringify({ up: b.dataset.up === "true" }) });
      draw();
    });
    $("#syncnow").onclick = async () => { await api("/api/admin/sync-now", { method: "POST" }); draw(); };
  };
  every(4000, draw);
}

// ---------- boot --------------------------------------------------------------

(async () => {
  const saved = localStorage.getItem("fe_user");
  if (saved) {
    try {
      const users = await api("/api/users");
      state.user = users.find((u) => u.user_id === saved) || null;
      if (state.user) return start();
    } catch (_) { /* fall through to sign in */ }
  }
  viewSignIn();
})();
