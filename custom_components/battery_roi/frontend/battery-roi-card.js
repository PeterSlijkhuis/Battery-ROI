// Battery ROI Scoreboard card for Home Assistant.
// Served and registered by the battery_roi integration; Lit ships alongside
// so the card also works without internet.
import { LitElement, html, css, nothing } from "./lit.js";

// Must match VERSION in const.py (a test checks this).
const CARD_VERSION = "1.0.1";

// The integration's sensors, found by their key so renamed entities still work.
const KEYS = {
  daily: "profit_today",
  monthly: "profit_this_month",
  total: "profit_total",
  rate: "rate",
  payback: "payback",
  efficiency: "efficiency",
};

const DEFAULTS = {
  title: "Battery ROI",
  // Price and state of charge come from the rate sensor's attributes
  // unless you point these at other entities.
  soc: null,
  price: null,
  currency: null,
};

const TEXT = {
  en: {
    today: "Today", yesterday: "Yesterday", month: "This month", lastMonth: "Last month", total: "Lifetime", since: "Since",
    earning: "Earning", spending: "Spending", idle: "Idle", noData: "No data",
    pace: "Pace", perMonth: "/month", payback: "Paid back by", years: "y", efficiency: "Efficiency",
    missing: "Battery ROI isn't set up yet. Add it under Settings → Devices & services.",
    updated: "Battery ROI was updated. Tap here to load the new card.",
  },
  nl: {
    today: "Vandaag", yesterday: "Gisteren", month: "Deze maand", lastMonth: "Vorige maand", total: "Totaal", since: "Sinds",
    earning: "Verdient", spending: "Kost", idle: "Rust", noData: "Geen gegevens",
    pace: "Tempo", perMonth: "/maand", payback: "Terugverdiend in", years: "jaar", efficiency: "Rendement",
    missing: "Battery ROI is nog niet ingesteld. Voeg het toe via Instellingen → Apparaten & diensten.",
    updated: "Battery ROI is bijgewerkt. Tik hier om de nieuwe kaart te laden.",
  },
};

const LABELS = {
  en: {
    advanced: "Advanced",
    title: "Title",
    daily: "Profit today sensor",
    monthly: "Profit this month sensor",
    total: "Profit total sensor",
    rate: "Rate sensor",
    payback: "Payback sensor",
    efficiency: "Efficiency sensor",
    price: "Price sensor (default: from rate sensor)",
    soc: "State of charge sensor (default: from rate sensor)",
    currency: "Currency (default: Home Assistant's)",
  },
  nl: {
    advanced: "Geavanceerd",
    title: "Titel",
    daily: "Sensor winst vandaag",
    monthly: "Sensor winst deze maand",
    total: "Sensor winst totaal",
    rate: "Sensor opbrengst per uur",
    payback: "Sensor terugverdientijd",
    efficiency: "Sensor rendement",
    price: "Prijssensor (standaard: uit de opbrengstsensor)",
    soc: "Laadniveausensor (standaard: uit de opbrengstsensor)",
    currency: "Valuta (standaard: die van Home Assistant)",
  },
};

const ENTITY = { entity: { domain: "sensor" } };

class BatteryRoiCard extends LitElement {
  static properties = {
    hass: { attribute: false },
    _config: { state: true },
  };

  static getStubConfig() {
    return {};
  }

  // Visual editor in the dashboard UI; every field is optional.
  static getConfigForm() {
    // The editor gets no hass object here, so ask the app for its language.
    const lang = (document.querySelector("home-assistant")?.hass?.language ?? navigator.language ?? "en").split("-")[0];
    const labels = LABELS[lang] ?? LABELS.en;
    return {
      schema: [
        { name: "title", selector: { text: {} } },
        { name: "daily", selector: ENTITY },
        { name: "monthly", selector: ENTITY },
        { name: "total", selector: ENTITY },
        { name: "rate", selector: ENTITY },
        {
          type: "expandable",
          name: "",
          title: labels.advanced,
          schema: [
            { name: "payback", selector: ENTITY },
            { name: "efficiency", selector: ENTITY },
            { name: "price", selector: ENTITY },
            { name: "soc", selector: ENTITY },
            { name: "currency", selector: { text: {} } },
          ],
        },
      ],
      computeLabel: (field) => labels[field.name],
    };
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6, rows: "auto" };
  }

  get _lang() {
    return this.hass.locale?.language ?? this.hass.language ?? "en";
  }

  get _t() {
    return TEXT[this._lang.split("-")[0]] ?? TEXT.en;
  }

  setConfig(config) {
    this._config = { ...DEFAULTS, ...config };
  }

  getCardSize() {
    return 3;
  }

  // The configured entity, else the integration's own sensor for this field.
  _id(field) {
    if (this._config[field]) return this._config[field];
    const key = KEYS[field];
    const found = Object.values(this.hass.entities ?? {}).find(
      (e) => e.platform === "battery_roi" && e.translation_key === key
    );
    return found?.entity_id ?? `sensor.battery_roi_${key}`;
  }

  _num(entityId) {
    const value = parseFloat(this.hass?.states[entityId]?.state);
    return Number.isFinite(value) ? value : null;
  }

  _attrNum(value) {
    const n = parseFloat(value);
    return Number.isFinite(n) ? n : null;
  }

  _money(value, { digits = 2, signed = false } = {}) {
    if (value === null || value === undefined) return "–";
    return new Intl.NumberFormat(this.hass.locale?.language ?? this.hass.language, {
      style: "currency",
      currency: this._config.currency ?? this.hass.config?.currency ?? "EUR",
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
      signDisplay: signed ? "exceptZero" : "auto",
    }).format(value);
  }

  _trend(value) {
    if (value === null || Math.abs(value) < 0.005) return "flat";
    return value > 0 ? "up" : "down";
  }

  // Month-to-date profit projected over the whole month, from the moment that
  // was really counted from (month start, install or reset). That is in Home
  // Assistant's time zone, not the browser's. Hidden in the first day, when a
  // few hours would be blown up 30x.
  _pace(entityId) {
    const monthly = this._num(entityId);
    const start = this.hass.states[entityId]?.attributes?.counting_from;
    if (monthly === null || !start) return null;
    const [year, month] = start.split("-").map(Number);
    const days = new Date(Date.UTC(year, month, 0)).getUTCDate();
    const elapsed = Date.now() - Date.parse(start);
    if (elapsed < 86400000) return null;
    return (monthly * days * 86400000) / elapsed;
  }

  _moreInfo(entityId) {
    this.dispatchEvent(
      new CustomEvent("hass-more-info", {
        detail: { entityId },
        bubbles: true,
        composed: true,
      })
    );
  }

  _tile(label, entityId, previousLabel, extraClass = "") {
    const value = this._num(entityId);
    const attrs = this.hass.states[entityId]?.attributes ?? {};
    const last = parseFloat(attrs.last_period);
    const since = attrs.tracking_since ? new Date(attrs.tracking_since) : null;
    const trend = this._trend(value);
    const icon = { up: "mdi:trending-up", down: "mdi:trending-down", flat: "mdi:trending-neutral" }[trend];
    return html`
      <button class="tile ${trend} ${extraClass}" @click=${() => this._moreInfo(entityId)}>
        <span class="label">${label}</span>
        <span class="value">
          <ha-icon .icon=${icon}></ha-icon>${this._money(value, { signed: true })}
        </span>
        ${Number.isFinite(last)
          ? html`<span class="sub">${previousLabel} ${this._money(last)}</span>`
          : since && !isNaN(since)
            ? html`<span class="sub">${this._t.since} ${since.toLocaleDateString(this._lang, { day: "numeric", month: "short", year: "numeric" })}</span>`
            : nothing}
      </button>
    `;
  }

  render() {
    if (!this.hass || !this._config) return nothing;
    const c = Object.fromEntries(Object.keys(KEYS).map((field) => [field, this._id(field)]));
    c.title = this._config.title;
    const t = this._t;
    if (!this.hass.states[c.daily]) {
      return html`<ha-card .header=${c.title}><div class="missing">${t.missing}</div></ha-card>`;
    }
    const rate = this._num(c.rate);
    const rateAttrs = this.hass.states[c.rate]?.attributes ?? {};
    const { soc: socId, price: priceId } = this._config;
    const soc = socId ? this._num(socId) : this._attrNum(rateAttrs.soc);
    const price = priceId ? this._num(priceId) : this._attrNum(rateAttrs.price);
    const solar = this._attrNum(rateAttrs.solar_kw);
    const pace = this._pace(c.monthly);
    const payback = this._num(c.payback);
    const efficiency = this._num(c.efficiency);
    const rateTrend = this._trend(rate);
    const rateText =
      rate === null ? t.noData : rateTrend === "flat" ? t.idle : rateTrend === "up" ? t.earning : t.spending;

    const stale = rateAttrs.version && rateAttrs.version !== CARD_VERSION;

    return html`
      <ha-card .header=${c.title}>
        ${stale
          ? html`<button class="updated" @click=${() => location.reload()}>${t.updated}</button>`
          : nothing}
        <div class="tiles">
          ${this._tile(t.today, c.daily, t.yesterday)}
          ${this._tile(t.month, c.monthly, t.lastMonth)}
          ${this.hass.states[c.total] ? this._tile(t.total, c.total, undefined, "wide") : nothing}
        </div>
        <button class="ticker" @click=${() => this._moreInfo(c.rate)}>
          <span class="live ${rate === null ? "none" : rateTrend}">
            ${rateText} ${rate === null ? "" : `${this._money(Math.abs(rate))}/h`}
          </span>
          <span class="meta">
            ${price === null ? nothing : html`<span>${this._money(price, { digits: 3 })}/kWh</span>`}
            ${solar === null ? nothing : html`<span><ha-icon .icon=${"mdi:solar-power"}></ha-icon>${solar.toLocaleString(this._lang, { maximumFractionDigits: 1 })} kW</span>`}
            ${soc === null ? nothing : html`<span><ha-icon .icon=${"mdi:battery"}></ha-icon>${Math.round(soc)}%</span>`}
          </span>
        </button>
        ${pace === null && payback === null && efficiency === null
          ? nothing
          : html`<div class="outlook">
              ${pace === null ? nothing : html`<span>${t.pace} ${this._money(pace, { signed: true })}${t.perMonth}</span>`}
              ${payback === null ? nothing : html`<span>${t.payback} ${this._paidBackOn(c.payback)}(${payback.toLocaleString(this._lang, { maximumFractionDigits: 1 })} ${t.years})</span>`}
              ${efficiency === null ? nothing : html`<span>${t.efficiency} ${Math.round(efficiency)}%</span>`}
            </div>`}
      </ha-card>
    `;
  }

  _paidBackOn(entity) {
    const on = this.hass.states[entity]?.attributes?.paid_back_on;
    if (!on) return "";
    // A plain date: read it as local midnight, not UTC, or it can show the month before.
    return `${new Date(`${on}T00:00`).toLocaleDateString(this._lang, { month: "short", year: "numeric" })} `;
  }

  static styles = css`
    .updated {
      display: block;
      width: calc(100% - 32px);
      margin: 0 16px 12px;
      padding: 8px 12px;
      border: none;
      border-radius: 8px;
      background: var(--warning-color, #ffa600);
      color: var(--text-primary-color, #fff);
      font: inherit;
      text-align: left;
      cursor: pointer;
    }
    .missing {
      padding: 0 16px 16px;
      color: var(--secondary-text-color);
    }
:host {
      container-type: inline-size;
    }
    .tiles {
      display: grid;
      /* Today and month side by side (stacked when narrow), lifetime full width below. */
      grid-template-columns: 1fr 1fr;
      gap: 12px;
      padding: 0 16px 12px;
    }
    .tile.wide {
      grid-column: 1 / -1;
    }
    @container (max-width: 340px) {
      .tiles {
        grid-template-columns: 1fr;
      }
    }
    .tile {
      display: flex;
      flex-direction: column;
      align-items: flex-start;
      gap: 4px;
      padding: 12px;
      border: 1px solid var(--divider-color);
      border-radius: var(--ha-card-border-radius, 12px);
      background: var(--secondary-background-color);
      color: var(--primary-text-color);
      font: inherit;
      text-align: left;
      cursor: pointer;
    }
    .label,
    .sub,
    .meta {
      color: var(--secondary-text-color);
      font-size: 0.85em;
    }
    .value {
      display: flex;
      align-items: center;
      gap: 4px;
      font-size: 1.6em;
      font-weight: 600;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
    }
    .up .value,
    .live.up {
      color: var(--success-color);
    }
    .down .value,
    .live.down {
      color: var(--error-color);
    }
    .flat .value,
    .live.flat {
      color: var(--primary-text-color);
    }
    .live.none {
      color: var(--warning-color, #ffa600);
    }
    .ticker {
      display: flex;
      justify-content: space-between;
      align-items: center;
      width: 100%;
      padding: 12px 16px;
      border: none;
      border-top: 1px solid var(--divider-color);
      background: none;
      color: inherit;
      font: inherit;
      text-align: left;
      cursor: pointer;
    }
    .live {
      font-weight: 500;
      font-variant-numeric: tabular-nums;
    }
    .meta,
    .outlook {
      display: flex;
      gap: 12px;
    }
    .meta span {
      display: flex;
      white-space: nowrap;
      align-items: center;
      gap: 2px;
    }
    .meta ha-icon {
      --mdc-icon-size: 16px;
    }
    .outlook {
      flex-wrap: wrap;
      padding: 0 16px 12px;
      color: var(--secondary-text-color);
      font-size: 0.85em;
    }
  `;
}

// The card can arrive twice (integration URL and dashboard resource).
if (!customElements.get("battery-roi-card")) {
  customElements.define("battery-roi-card", BatteryRoiCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "battery-roi-card",
    name: "Battery ROI Scoreboard",
    description: "Daily and monthly profit from charging cheap and discharging expensive.",
    preview: true,
    documentationURL: "https://github.com/PeterSlijkhuis/Battery-ROI",
  });
}
