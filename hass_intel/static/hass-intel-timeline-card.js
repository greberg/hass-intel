/*
 * hass-intel-timeline-card: which appliances ran today, on a 00:00–24:00 axis.
 *
 * Reads sensor.hass_intel_energy_timeline (published by hass-intel). No dependencies.
 *
 *   type: custom:hass-intel-timeline-card
 *   entity: sensor.hass_intel_energy_timeline   # optional
 *   title: Maskiner idag                         # optional, "" hides it
 *   min_probability: 0.4                         # hide runs the model is less sure of
 *   group: true                                  # one row per group (e.g. induction hob)
 *   show_unknown: false                          # row for loads the model couldn't identify
 *   show_idle: false                             # also list appliances that didn't run
 *   feedback: true                               # ✓ / ✎ / ✗ per run, to teach the model
 *
 * Feedback fires the HA event hass_intel_feedback {event_id, label}; hass-intel stores it and
 * learns from it (needs an admin user, like any fired event).
 */

const CARD_VERSION = "0.5.0";
const NONE_LABEL = "none";

const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

const hhmm = (min) => {
  const m = Math.round(Math.min(Math.max(min, 0), 1440));
  return `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;
};

const duration = (min) => {
  const m = Math.max(Math.round(min), 0);
  if (m < 1) return "< 1 min";
  if (m < 60) return `${m} min`;
  return `${Math.floor(m / 60)} h ${String(m % 60).padStart(2, "0")} min`;
};

const STYLE = `
  :host { display: block; }
  ha-card { padding: 16px 16px 12px; }
  .title { font-size: 16px; font-weight: 500; color: var(--primary-text-color); margin-bottom: 12px;
           display: flex; justify-content: space-between; align-items: baseline; }
  .title .total { font-size: 13px; font-weight: 400; color: var(--secondary-text-color); }
  .grid { display: grid; grid-template-columns: 28px 1fr auto; column-gap: 12px; }
  .row { display: contents; }
  .head { display: contents; cursor: pointer; }
  .icon { grid-column: 1; display: flex; align-items: center; justify-content: center; height: 36px;
          color: var(--secondary-text-color); --mdc-icon-size: 22px; }
  .row.ran .icon { color: var(--state-icon-color, var(--primary-color)); }
  .row.live .icon { color: var(--state-icon-active-color, var(--amber-color, #ffc107)); }
  .track { grid-column: 2; position: relative; height: 36px; }
  .track .name { position: absolute; top: 2px; left: 0; font-size: 11px; line-height: 12px;
                 color: var(--secondary-text-color); white-space: nowrap; overflow: hidden;
                 text-overflow: ellipsis; max-width: 100%; }
  .lane { position: absolute; left: 0; right: 0; top: 18px; height: 12px; border-radius: 6px;
          background: var(--secondary-background-color, rgba(127,127,127,.12));
          background-image: linear-gradient(90deg, transparent calc(25% - .5px), var(--divider-color) calc(25% - .5px),
            var(--divider-color) calc(25% + .5px), transparent calc(25% + .5px), transparent calc(50% - .5px),
            var(--divider-color) calc(50% - .5px), var(--divider-color) calc(50% + .5px), transparent calc(50% + .5px),
            transparent calc(75% - .5px), var(--divider-color) calc(75% - .5px), var(--divider-color) calc(75% + .5px),
            transparent calc(75% + .5px)); }
  .seg { position: absolute; top: 0; bottom: 0; min-width: 3px; border-radius: 6px;
         background: var(--primary-color); }
  .seg.live { background: var(--amber-color, #ffc107); animation: pulse 2s ease-in-out infinite; }
  .now { position: absolute; top: 14px; bottom: 2px; width: 2px; margin-left: -1px; border-radius: 1px;
         background: var(--error-color, #db4437); opacity: .6; pointer-events: none; }
  .kwh { grid-column: 3; display: flex; align-items: center; justify-content: flex-end; height: 36px;
         font-size: 13px; color: var(--primary-text-color); font-variant-numeric: tabular-nums; min-width: 64px; }
  .row:not(.ran) .kwh { color: var(--disabled-text-color, var(--secondary-text-color)); }
  .chev { --mdc-icon-size: 16px; color: var(--secondary-text-color); margin-left: 2px; transition: transform .2s; }
  .row.open .chev { transform: rotate(180deg); }
  .head:hover .track .name { color: var(--primary-text-color); }
  .detail { grid-column: 2 / 4; padding: 4px 0 14px; min-width: 0; }
  .runs-wrap { overflow-x: auto; }
  .stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(90px, 1fr)); gap: 8px; margin-bottom: 10px; }
  .stat { background: var(--secondary-background-color, rgba(127,127,127,.08)); border-radius: 10px; padding: 8px 10px; }
  .stat .v { font-size: 15px; font-weight: 500; color: var(--primary-text-color); font-variant-numeric: tabular-nums; }
  .stat .l { font-size: 11px; color: var(--secondary-text-color); margin-top: 2px; }
  .runs { width: 100%; border-collapse: collapse; font-size: 12px; font-variant-numeric: tabular-nums; }
  .runs td { padding: 4px 8px 4px 0; white-space: nowrap; color: var(--primary-text-color); border-top: 1px solid var(--divider-color); }
  .runs td.m { color: var(--secondary-text-color); }
  .runs td.r { text-align: right; }
  .runs td.sub { max-width: 0; width: 100%; min-width: 2em; overflow: hidden; text-overflow: ellipsis; }
  .more { margin-top: 8px; display: inline-flex; align-items: center; gap: 4px; font-size: 12px; cursor: pointer;
          color: var(--primary-color); background: none; border: none; padding: 0; font-family: inherit; }
  .axis { grid-column: 2; position: relative; height: 16px; margin-top: 2px; font-size: 10px;
          color: var(--secondary-text-color); font-variant-numeric: tabular-nums; }
  .axis span { position: absolute; transform: translateX(-50%); }
  .axis span:first-child { transform: none; }
  .axis span:last-child { transform: translateX(-100%); }
  .empty { color: var(--secondary-text-color); font-size: 14px; padding: 8px 0 4px; }
  .runs td.fb { text-align: right; padding-right: 0; }
  .ib { background: none; border: none; padding: 2px; margin: 0; cursor: pointer; border-radius: 50%;
        color: var(--secondary-text-color); --mdc-icon-size: 16px; line-height: 0; }
  .ib:hover { color: var(--primary-color); background: var(--secondary-background-color, rgba(127,127,127,.12)); }
  .lbl { max-width: 96px; overflow: hidden; text-overflow: ellipsis; display: inline-flex; align-items: center; gap: 3px; font-size: 11px; color: var(--success-color, #43a047);
         --mdc-icon-size: 14px; vertical-align: middle; }
  .lbl.pending { opacity: .6; }
  .lbl .lt { overflow: hidden; text-overflow: ellipsis; }
  .runs td.edit { border-top: none; padding: 2px 0 8px; }
  .editrow { display: flex; gap: 6px; align-items: center; }
  .runs select { flex: 1; font: inherit; font-size: 13px; padding: 6px 8px; border-radius: 8px;
                 border: 1px solid var(--divider-color); background: var(--card-background-color, transparent);
                 color: var(--primary-text-color); }
  .err { margin-top: 8px; font-size: 12px; color: var(--error-color, #db4437); }
  @media (max-width: 420px) { .runs td.r.m { display: none; } .runs td { padding-right: 6px; } }
  @keyframes pulse { 50% { opacity: .55; } }
`;

class HassIntelTimelineCard extends HTMLElement {
  constructor() {
    super();
    this._open = new Set();
    this.attachShadow({ mode: "open" });
    this._pending = new Map();   // event id -> label sent, until the sensor shows it
    this._editing = null;
    this.shadowRoot.addEventListener("click", (ev) => this._onClick(ev));
    this.shadowRoot.addEventListener("change", (ev) => this._onChange(ev));
  }

  static getStubConfig() {
    return { entity: "sensor.hass_intel_energy_timeline" };
  }

  setConfig(config) {
    this._config = {
      entity: "sensor.hass_intel_energy_timeline",
      title: "Maskiner idag",
      min_probability: 0.4,
      group: true,
      show_unknown: false,
      show_idle: false,
      feedback: true,
      ...config,
    };
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    const st = hass.states[this._config?.entity];
    if (st === this._stateObj) return;   // HA replaces the object when the state changes
    this._stateObj = st;
    this._settlePending();
    this._render();
  }

  connectedCallback() {
    this._timer = setInterval(() => this._render(), 60000);   // moves the "now" marker
  }

  disconnectedCallback() {
    clearInterval(this._timer);
  }

  getCardSize() {
    return 2 + (this._rowCount || 1);
  }

  _lang() {
    return this._hass?.locale?.language || this._hass?.language || "sv";
  }

  _num(v, digits) {
    return Number(v).toLocaleString(this._lang(), { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }

  _kwh(v) {
    if (!v) return "–";
    return v < 0.1 ? `${this._num(v * 1000, 0)} Wh` : `${this._num(v, 2)} kWh`;
  }

  _rows(data) {
    const c = this._config;
    const nowMin = this._nowMin(data);
    const keep = (r) => (r.p ?? 1) >= c.min_probability || r.on;
    const rows = [];
    const groups = {};
    for (const a of data.appliances || []) {
      if (a.id === "unknown" && !c.show_unknown) continue;
      const runs = (a.runs || []).filter(keep).map((r) => ({ ...r, e: r.on && nowMin != null ? Math.max(r.e, nowMin) : r.e, sub: a.name, aid: a.id }));
      if (c.group && a.group) {
        const g = data.groups?.[a.group] || { name: a.group, icon: a.icon };
        if (!groups[a.group]) {
          groups[a.group] = { id: a.group, name: g.name, icon: g.icon, kwh: 0, runs: [], members: [], energyEntity: `sensor.${a.group}_energy` };
          rows.push(groups[a.group]);
        }
        groups[a.group].kwh += a.kwh || 0;
        groups[a.group].runs.push(...runs);
        groups[a.group].members.push(a.name);
      } else {
        rows.push({ id: a.id, name: a.name, icon: a.icon, kwh: a.kwh || 0, runs, energyEntity: `sensor.${a.id}_energy` });
      }
    }
    for (const r of rows) r.runs.sort((x, y) => x.s - y.s);
    // "Induktion sektion 1 (platta 1-2)" → "1 (platta 1-2)" inside the Induktionshäll row
    for (const g of Object.values(groups)) {
      const words = g.members.map((m) => m.split(" "));
      let n = 0;
      while (words.every((w) => w.length > n + 1 && w[n] === words[0][n])) n++;
      for (const x of g.runs) x.short = n ? x.sub.split(" ").slice(n).join(" ") : x.sub;
    }
    const shown = rows.filter((r) => r.runs.length || (c.show_idle && r.id !== "unknown"));
    shown.sort((x, y) => (x.runs[0]?.s ?? 1e9) - (y.runs[0]?.s ?? 1e9));
    return shown;
  }

  _nowMin(data) {
    const now = new Date();
    const today = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
    return data?.date === today ? now.getHours() * 60 + now.getMinutes() + now.getSeconds() / 60 : null;
  }

  _render() {
    if (!this._config || !this.shadowRoot) return;
    const c = this._config;
    const st = this._stateObj;
    const title = c.title ? `<div class="title"><span>${esc(c.title)}</span><span class="total"></span></div>` : "";
    if (!this._hass) return;
    if (!st) {
      this.shadowRoot.innerHTML = `<style>${STYLE}</style><ha-card>${title}
        <div class="empty">Hittar inte ${esc(c.entity)}. Kör hass-intel 0.4 eller senare med energimodellen påslagen.</div></ha-card>`;
      return;
    }
    const data = st.attributes || {};
    const nowMin = this._nowMin(data);
    const rows = nowMin == null && data.date ? [] : this._rows(data);
    this._rowCount = rows.length;
    const total = rows.reduce((s, r) => s + r.kwh, 0);

    const body = rows.length
      ? rows.map((r) => this._row(r, nowMin)).join("")
      : `<div class="empty" style="grid-column: 1 / 4">Inga maskiner har körts ännu idag.</div>`;
    const axis = ["00", "06", "12", "18", "24"].map((h, i) => `<span style="left:${i * 25}%">${h}</span>`).join("");

    this.shadowRoot.innerHTML = `<style>${STYLE}</style>
      <ha-card>
        ${title.replace('<span class="total"></span>', `<span class="total">${total ? this._kwh(total) : ""}</span>`)}
        <div class="grid">
          ${body}
          <div class="axis">${axis}</div>
        </div>
      </ha-card>`;
  }

  _row(r, nowMin) {
    const live = r.runs.some((x) => x.on);
    const open = this._open.has(r.id);
    const segs = r.runs
      .map((x) => {
        const left = (x.s / 1440) * 100;
        const width = Math.max(((x.e - x.s) / 1440) * 100, 0);
        const tip = `${x.sub !== r.name ? x.sub + "\n" : ""}${hhmm(x.s)}–${x.on ? "pågår" : hhmm(x.e)} · ${this._num(x.w, 0)} W · ${Math.round((x.p ?? 1) * 100)} %`;
        const opacity = x.on ? 1 : 0.45 + 0.55 * Math.min(Math.max(x.p ?? 1, 0), 1);
        return `<div class="seg${x.on ? " live" : ""}" style="left:${left}%;width:${width}%;opacity:${opacity}" title="${esc(tip)}"></div>`;
      })
      .join("");
    const now = nowMin != null ? `<div class="now" style="left:${(nowMin / 1440) * 100}%"></div>` : "";
    return `
      <div class="row${r.runs.length ? " ran" : ""}${live ? " live" : ""}${open ? " open" : ""}">
        <div class="head" data-id="${esc(r.id)}" role="button" tabindex="0" aria-expanded="${open}">
          <div class="icon"><ha-icon icon="${esc(r.icon || "mdi:power-plug")}"></ha-icon></div>
          <div class="track"><span class="name">${esc(r.name)}</span><div class="lane">${segs}</div>${now}</div>
          <div class="kwh">${this._kwh(r.kwh)}<ha-icon class="chev" icon="mdi:chevron-down"></ha-icon></div>
        </div>
        ${open ? this._detail(r) : ""}
      </div>`;
  }

  _detail(r) {
    const runtime = r.runs.reduce((s, x) => s + (x.e - x.s), 0);
    const runKwh = r.runs.reduce((s, x) => s + (x.kwh || 0), 0);
    const avgW = runtime > 0 ? (runKwh * 1000 * 60) / runtime : 0;
    const multi = r.members && r.members.length > 1;
    const stat = (v, l) => `<div class="stat"><div class="v">${v}</div><div class="l">${l}</div></div>`;
    const rows = r.runs
      .map(
        (x) => `<tr>
          <td title="${duration(x.e - x.s)}">${hhmm(x.s)}–${x.on ? "nu" : hhmm(x.e)}</td>
          ${multi ? `<td class="m sub" title="${esc(x.sub)}">${esc(x.short || x.sub)}</td>` : ""}
          <td class="r">${this._num(x.w, 0)} W</td>
          <td class="r">${this._kwh(x.kwh)}</td>
          <td class="r m">${x.lbl != null || this._pending.has(x.id) ? "" : `${Math.round((x.p ?? 1) * 100)} %`}</td>
          ${this._config.feedback ? `<td class="fb">${this._feedback(x)}</td>` : ""}
        </tr>
        ${this._editing === x.id ? `<tr><td colspan="9" class="edit"><div class="editrow">${this._picker(x)}</div></td></tr>` : ""}`
      )
      .join("");
    return `
      <div class="detail">
        <div class="stats">
          ${stat(this._kwh(r.kwh), "energi idag")}
          ${stat(duration(runtime), "körtid")}
          ${stat(r.runs.length, r.runs.length === 1 ? "körning" : "körningar")}
          ${stat(avgW ? `${this._num(avgW, 0)} W` : "–", "snitteffekt")}
        </div>
        ${rows ? `<div class="runs-wrap"><table class="runs">${rows}</table></div>` : ""}
        ${this._error ? `<div class="err">${esc(this._error)}</div>` : ""}
        <button class="more" data-entity="${esc(r.energyEntity)}"><ha-icon icon="mdi:chart-line" style="--mdc-icon-size:14px"></ha-icon>Historik</button>
      </div>`;
  }

  _names() {
    const names = { [NONE_LABEL]: "ingen maskin", unknown: "okänd" };
    for (const a of this._stateObj?.attributes?.appliances || []) names[a.id] = a.name;
    return names;
  }

  // ✓ = the model is right, ✎ = it was another appliance, ✗ = not one of the appliances
  _feedback(x) {
    if (x.id == null || x.on) return "";
    const pending = this._pending.get(x.id);
    const label = pending !== undefined ? pending : x.lbl;
    const btn = (act, icon, title, extra = "") =>
      `<button class="ib" data-act="${act}" data-id="${x.id}" ${extra} title="${esc(title)}"><ha-icon icon="${icon}"></ha-icon></button>`;
    if (label != null) {
      const names = this._names();
      const right = label === (x.aid === "unknown" ? NONE_LABEL : x.aid) && !x.was;
      const text = right ? "rätt" : x.was ? `var ${names[x.was] || x.was}` : names[label] || label;
      return `<span class="lbl${pending !== undefined ? " pending" : ""}" title="Märkt av dig">
          <ha-icon icon="${right ? "mdi:check-decagram" : "mdi:pencil-circle"}"></ha-icon><span class="lt">${esc(text)}</span></span>
        ${btn("clear", "mdi:undo-variant", "Ta bort märkningen")}`;
    }
    const confirm = x.aid === "unknown" ? NONE_LABEL : x.aid;
    return btn("set", "mdi:check", "Rätt", `data-label="${esc(confirm)}"`) +
      btn("edit", "mdi:pencil-outline", "Det var en annan maskin") +
      (x.aid === "unknown" ? "" : btn("set", "mdi:close", "Ingen av maskinerna", `data-label="${NONE_LABEL}"`));
  }

  _picker(x) {
    const options = (this._stateObj?.attributes?.appliances || [])
      .filter((a) => a.id !== "unknown" && a.id !== x.aid)
      .map((a) => `<option value="${esc(a.id)}">${esc(a.name)}</option>`)
      .join("");
    return `<select data-id="${x.id}" aria-label="Vilken maskin var det?">
        <option value="" selected disabled>Vilken maskin var det?</option>${options}
        <option value="${NONE_LABEL}">Ingen av maskinerna</option>
      </select>
      <button class="ib" data-act="cancel" title="Avbryt"><ha-icon icon="mdi:close"></ha-icon></button>`;
  }

  async _send(eventId, label) {
    this._pending.set(eventId, label);
    this._editing = null;
    this._error = null;
    this._render();
    try {
      await this._hass.callWS({
        type: "fire_event", event_type: "hass_intel_feedback",
        event_data: { event_id: eventId, label },
      });
    } catch (err) {
      this._pending.delete(eventId);
      this._error = `Kunde inte skicka märkningen: ${err?.message || err?.code || err}. Kräver en administratör.`;
      this._render();
    }
  }

  // Drop optimistic labels once the sensor carries them (or after two minutes)
  _settlePending() {
    if (!this._pending.size) return;
    const shown = new Map();
    for (const a of this._stateObj?.attributes?.appliances || [])
      for (const r of a.runs || []) if (r.id != null) shown.set(r.id, r.lbl ?? null);
    for (const [id, label] of this._pending) {
      if (shown.has(id) && shown.get(id) === label) this._pending.delete(id);
    }
    clearTimeout(this._pendingTimer);
    if (this._pending.size) this._pendingTimer = setTimeout(() => { this._pending.clear(); this._render(); }, 120000);
  }

  _onChange(ev) {
    const sel = ev.target.closest("select[data-id]");
    if (sel && sel.value) this._send(Number(sel.dataset.id), sel.value);
  }

  _onClick(ev) {
    const ib = ev.target.closest("button.ib");
    if (ib) {
      const id = Number(ib.dataset.id);
      const act = ib.dataset.act;
      if (act === "set") this._send(id, ib.dataset.label);
      else if (act === "clear") this._send(id, null);
      else if (act === "edit") { this._editing = id; this._render(); }
      else if (act === "cancel") { this._editing = null; this._render(); }
      return;
    }
    const more = ev.target.closest(".more");
    if (more) {
      const e = new Event("hass-more-info", { bubbles: true, composed: true });
      e.detail = { entityId: more.dataset.entity };
      this.dispatchEvent(e);
      return;
    }
    const head = ev.target.closest(".head");
    if (!head) return;
    const id = head.dataset.id;
    this._open.has(id) ? this._open.delete(id) : this._open.add(id);
    this._render();
  }
}

if (!customElements.get("hass-intel-timeline-card")) {
  customElements.define("hass-intel-timeline-card", HassIntelTimelineCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "hass-intel-timeline-card",
    name: "Hass-intel: maskiner idag",
    description: "Vilka maskiner som har körts under dagen, på en 24-timmarsaxel.",
    preview: true,
  });
  console.info(`%c HASS-INTEL-TIMELINE-CARD %c ${CARD_VERSION} `, "background:#03a9f4;color:#fff", "");
}
