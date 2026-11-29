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
 */

const CARD_VERSION = "0.4.0";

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
  .runs td.sub { max-width: 0; width: 100%; overflow: hidden; text-overflow: ellipsis; }
  .more { margin-top: 8px; display: inline-flex; align-items: center; gap: 4px; font-size: 12px; cursor: pointer;
          color: var(--primary-color); background: none; border: none; padding: 0; font-family: inherit; }
  .axis { grid-column: 2; position: relative; height: 16px; margin-top: 2px; font-size: 10px;
          color: var(--secondary-text-color); font-variant-numeric: tabular-nums; }
  .axis span { position: absolute; transform: translateX(-50%); }
  .axis span:first-child { transform: none; }
  .axis span:last-child { transform: translateX(-100%); }
  .empty { color: var(--secondary-text-color); font-size: 14px; padding: 8px 0 4px; }
  @media (max-width: 420px) { .runs td.dur { display: none; } .runs td { padding-right: 6px; } }
  @keyframes pulse { 50% { opacity: .55; } }
`;

class HassIntelTimelineCard extends HTMLElement {
  constructor() {
    super();
    this._open = new Set();
    this.attachShadow({ mode: "open" });
    this.shadowRoot.addEventListener("click", (ev) => this._onClick(ev));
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
      ...config,
    };
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    const st = hass.states[this._config?.entity];
    if (st === this._stateObj) return;   // HA replaces the object when the state changes
    this._stateObj = st;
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
      const runs = (a.runs || []).filter(keep).map((r) => ({ ...r, e: r.on && nowMin != null ? Math.max(r.e, nowMin) : r.e, sub: a.name }));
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
          <td>${hhmm(x.s)}–${x.on ? "nu" : hhmm(x.e)}</td>
          ${multi ? `<td class="m sub" title="${esc(x.sub)}">${esc(x.sub)}</td>` : ""}
          <td class="m dur">${duration(x.e - x.s)}</td>
          <td class="r">${this._num(x.w, 0)} W</td>
          <td class="r">${this._kwh(x.kwh)}</td>
          <td class="r m">${Math.round((x.p ?? 1) * 100)} %</td>
        </tr>`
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
        <button class="more" data-entity="${esc(r.energyEntity)}"><ha-icon icon="mdi:chart-line" style="--mdc-icon-size:14px"></ha-icon>Historik</button>
      </div>`;
  }

  _onClick(ev) {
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
