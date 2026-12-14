// Upcoming departures of one Föli stop, from a rest sensor whose `result` attribute holds the
// SIRI stop-monitoring list (configuration.yaml).

// departures shown when the card config gives no count
const DEFAULT_COUNT = 5;
// re-render interval for the "in N min" countdown, ms
const TICK_MS = 30000;
// entity prefix offered by the card picker's stub config
const ENTITY_PREFIX = "sensor.foli_";
// rows per card-size unit, for the dashboard's masonry layout
const ROWS_PER_SIZE_UNIT = 2;

class FoliDeparturesCard extends HTMLElement {
  static getConfigForm() {
    return {
      schema: [
        { name: "entity", required: true, selector: { entity: { domain: "sensor" } } },
        { name: "title", selector: { text: {} } },
        { name: "count", selector: { number: { min: 1, max: 30, mode: "box" } } },
        { name: "lines", selector: { text: {} } },
      ],
      computeHelper: (schema) =>
        schema.name === "lines" ? "Comma-separated line numbers; empty shows all" : undefined,
    };
  }

  static getStubConfig(hass) {
    const entity = Object.keys(hass.states).find((id) => id.startsWith(ENTITY_PREFIX));
    return { entity: entity ?? "" };
  }

  setConfig(config) {
    if (!config.entity) {
      throw new Error("entity is required");
    }
    this._config = config;
    const lines = String(config.lines ?? "")
      .split(",")
      .map((line) => line.trim())
      .filter(Boolean);
    this._lines = new Set(lines);
    this._render();
  }

  set hass(hass) {
    const state = hass.states[this._config.entity];
    if (state === this._state) {
      return;
    }
    this._state = state;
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

  _departures() {
    const nowSeconds = Date.now() / 1000;
    const count = this._config.count ?? DEFAULT_COUNT;
    return (this._state?.attributes.result ?? [])
      .filter((d) => d.expecteddeparturetime > nowSeconds)
      .filter((d) => this._lines.size === 0 || this._lines.has(d.lineref))
      .slice(0, count)
      .map((d) => ({
        line: d.lineref,
        destination: d.destinationdisplay,
        minutes: Math.floor((d.expecteddeparturetime - nowSeconds) / 60),
        realtime: d.monitored,
      }));
  }

  _render() {
    if (!this._config) {
      return;
    }
    if (!this.shadowRoot) {
      this.attachShadow({ mode: "open" });
    }
    const name = this._state?.attributes.friendly_name ?? this._config.entity;
    const title = this._config.title ?? name.replace(/^Föli\s+/, "");
    const departures = this._departures();
    const rows = departures
      .map(
        (d) => `<tr>
          <td class="line">${escapeHtml(d.line)}</td>
          <td class="destination">${escapeHtml(d.destination)}</td>
          <td class="minutes">${d.minutes < 1 ? "now" : `${d.minutes} min`}${
            d.realtime ? '<span class="live" title="Tracked bus"></span>' : ""
          }</td>
        </tr>`,
      )
      .join("");
    const body = departures.length
      ? `<table>${rows}</table>`
      : `<div class="empty">${this._state ? "No upcoming departures" : "Entity not found"}</div>`;
    this.shadowRoot.innerHTML = `
      <style>
        .content { padding: 0 16px 16px; }
        table { width: 100%; border-collapse: collapse; }
        td { padding: 4px 0; border-top: 1px solid var(--divider-color); }
        tr:first-child td { border-top: none; }
        .line { width: 3.5em; font-weight: 600; }
        .destination { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 0; }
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
  description: "Upcoming departures of one Föli stop",
});
