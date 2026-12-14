// Upcoming departures of one or more Föli stops, merged by time, from rest sensors whose
// `result` attribute holds the SIRI stop-monitoring list (configuration.yaml).

// departures shown when the card config gives no count
const DEFAULT_COUNT = 5;
// re-render interval for the "in N min" countdown, ms
const TICK_MS = 30000;
// entity prefix offered by the card picker's stub config
const ENTITY_PREFIX = "sensor.foli_";
// rows per card-size unit, for the dashboard's masonry layout
const ROWS_PER_SIZE_UNIT = 2;
// sensor-name prefix dropped for the card title
const NAME_PREFIX = /^Föli\s+/;
// stop code dropped from the stop name shown on merged rows
const STOP_CODE_PREFIX = /^\d+\s+/;
// joins stop names in the default title of a merged card
const TITLE_SEPARATOR = " · ";

class FoliDeparturesCard extends HTMLElement {
  static getConfigForm() {
    return {
      schema: [
        {
          name: "entities",
          required: true,
          selector: { entity: { domain: "sensor", multiple: true } },
        },
        { name: "title", selector: { text: {} } },
        { name: "count", selector: { number: { min: 1, max: 30, mode: "box" } } },
        { name: "lines", selector: { text: {} } },
      ],
      computeHelper: (schema) => {
        if (schema.name === "entities") {
          return "Several stops merge into one list, sorted by departure time";
        }
        if (schema.name === "lines") {
          return "Comma-separated line numbers; empty shows all";
        }
        return undefined;
      },
    };
  }

  static getStubConfig(hass) {
    const entity = Object.keys(hass.states).find((id) => id.startsWith(ENTITY_PREFIX));
    return { entities: entity ? [entity] : [] };
  }

  setConfig(config) {
    const entities = config.entities ?? (config.entity ? [config.entity] : []);
    if (entities.length === 0) {
      throw new Error("entities is required");
    }
    this._config = config;
    this._entities = entities;
    this._states = this._hass ? entities.map((id) => this._hass.states[id]) : undefined;
    const lines = String(config.lines ?? "")
      .split(",")
      .map((line) => line.trim())
      .filter(Boolean);
    this._lines = new Set(lines);
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    const states = this._entities.map((id) => hass.states[id]);
    if (this._states && states.every((state, i) => state === this._states[i])) {
      return;
    }
    this._states = states;
    this._render();
  }

  connectedCallback() {
    this._timer = setInterval(() => this._render(), TICK_MS);
  }

  disconnectedCallback() {
    clearInterval(this._timer);
  }

  getCardSize() {
    return 1 + Math.ceil((this._config?.count ?? DEFAULT_COUNT) / ROWS_PER_SIZE_UNIT);
  }

  _stopName(state, entity) {
    const name = state?.attributes.friendly_name ?? entity;
    return name.replace(NAME_PREFIX, "");
  }

  _departures() {
    const nowSeconds = Date.now() / 1000;
    const count = this._config.count ?? DEFAULT_COUNT;
    return (this._states ?? [])
      .flatMap((state, i) => {
        const stop = this._stopName(state, this._entities[i]).replace(STOP_CODE_PREFIX, "");
        return (state?.attributes.result ?? []).map((d) => ({ ...d, stop }));
      })
      .filter((d) => d.expecteddeparturetime > nowSeconds)
      .filter((d) => this._lines.size === 0 || this._lines.has(d.lineref))
      .sort((a, b) => a.expecteddeparturetime - b.expecteddeparturetime)
      .slice(0, count)
      .map((d) => ({
        line: d.lineref,
        destination: d.destinationdisplay,
        stop: d.stop,
        departure: new Date(d.expecteddeparturetime * 1000),
        minutes: Math.floor((d.expecteddeparturetime - nowSeconds) / 60),
        realtime: d.monitored,
      }));
  }

  // follows the user's HA profile: 12/24 h setting and local or server time zone
  _timeFormat() {
    const locale = this._hass?.locale;
    const hour12 = { 12: true, 24: false }[locale?.time_format];
    const timeZone = locale?.time_zone === "server" ? this._hass.config.time_zone : undefined;
    return new Intl.DateTimeFormat(locale?.language, {
      hour: "2-digit",
      minute: "2-digit",
      hour12,
      timeZone,
    });
  }

  _render() {
    if (!this._config) {
      return;
    }
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" });
    }
    const merged = this._entities.length > 1;
    const states = this._states ?? [];
    const title =
      this._config.title ??
      this._entities
        .map((entity, i) => this._stopName(states[i], entity))
        .join(TITLE_SEPARATOR);
    const timeFormat = this._timeFormat();
    const departures = this._departures();
    const rows = departures
      .map(
        (d) => `<tr>
          <td class="line">${escapeHtml(d.line)}</td>
          <td class="destination">${escapeHtml(d.destination)}${
            merged ? `<div class="stop">${escapeHtml(d.stop)}</div>` : ""
          }</td>
          <td class="time">${timeFormat.format(d.departure)}</td>
          <td class="minutes">${d.minutes < 1 ? "now" : `${d.minutes} min`}${
            d.realtime ? '<span class="live" title="Tracked bus"></span>' : ""
          }</td>
        </tr>`,
      )
      .join("");
    const missing = states.length > 0 && states.every((state) => !state);
    const body = departures.length
      ? `<table>${rows}</table>`
      : `<div class="empty">${missing ? "Entity not found" : "No upcoming departures"}</div>`;
    this.shadowRoot.innerHTML = `
      <style>
        .content { padding: 0 16px 16px; }
        table { width: 100%; border-collapse: collapse; }
        td { padding: 4px 0; border-top: 1px solid var(--divider-color); }
        tr:first-child td { border-top: none; }
        .line { width: 3.5em; font-weight: 600; }
        .destination { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 0; }
        .stop { overflow: hidden; text-overflow: ellipsis; font-size: 0.85em;
                color: var(--secondary-text-color); }
        .time { padding-left: 8px; text-align: right; white-space: nowrap;
                color: var(--secondary-text-color); font-variant-numeric: tabular-nums; }
        .minutes { width: 5.5em; text-align: right; white-space: nowrap; }
        .live { display: inline-block; width: 8px; height: 8px; margin-left: 6px;
                border-radius: 50%; background: var(--success-color); }
        .empty { color: var(--secondary-text-color); }
      </style>
      <ha-card header="${escapeHtml(title)}"><div class="content">${body}</div></ha-card>`;
  }
}

function escapeHtml(value) {
  return String(value ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
  );
}

customElements.define("foli-departures-card", FoliDeparturesCard);
window.customCards = window.customCards || [];
window.customCards.push({
  type: "foli-departures-card",
  name: "Föli departures",
  description: "Upcoming departures of one or more Föli stops, merged by time",
});
