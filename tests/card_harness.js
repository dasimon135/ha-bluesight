// Runs the shipped card under Node with just enough DOM to render it.
//
// Usage: node card_harness.js '<scenario json>'
// Scenario: { config, states, entities?, devices?, language?, tap?, key?, close? }
//   states  — the `hass.states` map to render against
//   nextStates: then a second `hass` with these states, as an update brings
//   tap     — also fire the tile's tap handler, and serialise what it opened
//   key     — press that key on the tile's row instead, through its listeners
//   close   — then close whatever the tap or the key opened
//   more    — click the rings layout's "show the others" button
//   tapDevice — click the nth device tile on screen (deviceKey: press that key)
//   tapRing — the same for the nth proxy ring (ringKey)
//   keysToggle: click the pairing-keys heading that many times, in the popup if
//             one is open, else in the card itself
//   lateWs : replaces `wsByType` just before `lateStates` is applied
//   lateAfter: milliseconds the clock moves forward before `lateStates`
//   lateStates: then a `hass` with these states, once the popup is open
//   back    — then click the detail's "back"
//   ws / wsError / noWS — what the timeline command answers, fails with, or
//             absent altogether
//   wsByType: answers keyed by command type, checked before `ws`, for a
//             scenario where the card makes more than one command
//   user   : `hass.user`, e.g. { is_admin: true }; absent unless given
//   serviceError: make `hass.callService` fail with that message
//   actionClick: click the nth `.detail-action` button, card first, then popups;
//             with `actionConfirm`, click it a second time (the confirmation)
// Prints: { html, size, dialog, attrs, focused, grid, form } — the card's rendered shadow
// tree, what it answers for `getCardSize()`, the tree of anything mounted on
// document.body, the attributes of every element that has any (keyed by class
// name), and the class name of whatever holds the focus.
//
// The card builds its DOM with createElement/appendChild and reads back only a
// handful of properties, so a fake element tree is enough to exercise its real
// render path without a browser. Serialisation is deliberately crude — a tag,
// its classes and its text — because that is what an assertion needs to see.
//
// By default no catalogue is served: `fetch` never resolves, so every string
// comes from the card's embedded English, which `test_card_locale.py` already
// pins to the shipped catalogue. That is the cold-load path, and it is what
// most scenarios want. A scenario asking for a `language` other than English
// gets the SHIPPED catalogues served from disk instead and one turn of the
// loop to apply them -- otherwise its assertions would be about English.

"use strict";

const fs = require("fs");
const path = require("path");

class FakeElement {
  constructor(tag = "div") {
    this.tagName = tag;
    this.children = [];
    this.className = "";
    this.dataset = {};
    this.listeners = {};
    this.attributes = {};
    // CSSOM-style assignments (`el.style.left = ...`), as the card makes them.
    this.style = {};
    this._text = "";
    this.classList = {
      add: (...names) => {
        const have = new Set(this.className.split(" ").filter(Boolean));
        names.forEach((n) => have.add(n));
        this.className = [...have].join(" ");
      },
      remove: (...names) => {
        const have = new Set(this.className.split(" ").filter(Boolean));
        names.forEach((n) => have.delete(n));
        this.className = [...have].join(" ");
      },
      toggle: (name, on) => (on ? this.classList.add(name) : this.classList.remove(name)),
    };
  }

  get textContent() {
    return this._text;
  }

  set textContent(value) {
    this._text = value == null ? "" : String(value);
    this.children = [];
  }

  // The card only ever assigns "" — a reset before redrawing a container.
  set innerHTML(value) {
    this._text = value ? String(value) : "";
    this.children = [];
  }

  get innerHTML() {
    return serialise(this);
  }

  appendChild(child) {
    this.children.push(child);
    child.parent = this;
    return child;
  }

  removeChild(child) {
    this.children = this.children.filter((c) => c !== child);
    return child;
  }

  // Leaves its parent, as in a browser: a closed popup is gone from the body.
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this);
  }
  setAttribute(name, value) {
    this.attributes[name] = String(value);
    // An SVG node takes its class through the attribute (`className` is
    // read-only on it), so mirror it where the serialiser looks.
    if (name === "class") this.className = String(value);
  }
  getAttribute(name) {
    return name in this.attributes ? this.attributes[name] : null;
  }
  focus() {
    global.__focused = this;
  }
  addEventListener(type, fn) {
    (this.listeners[type] = this.listeners[type] || []).push(fn);
  }
  removeEventListener() {}
  dispatchEvent() {
    return true;
  }
  attachShadow() {
    this.shadowRoot = new FakeElement("#shadow");
    return this.shadowRoot;
  }
  querySelector() {
    return null;
  }
  querySelectorAll() {
    return [];
  }
}

/** `<tag class="…">text<child…></tag>`, one flat string per tree. */
function serialise(el) {
  if (!el || typeof el !== "object") return "";
  // The stylesheet is one long string of CSS that every assertion would have to
  // step around -- and a class name in a selector is not a class name on a node.
  if (el.tagName === "style") return "<style/>";
  const cls = el.className ? ` class="${el.className}"` : "";
  const css = Object.keys(el.style || {})
    .map((key) => `${key}:${el.style[key]}`)
    .join(";");
  const inlineStyle = css ? ` style="${css}"` : "";
  // A shadow root is where the popup keeps everything it draws, so it has to be
  // part of what an assertion can see.
  const shadow = el.shadowRoot ? serialise(el.shadowRoot) : "";
  const inner = shadow + el._text + el.children.map(serialise).join("");
  return `<${el.tagName}${cls}${inlineStyle}>${inner}</${el.tagName}>`;
}

/** Every element under `el`, shadow roots included. */
function walk(el, visit) {
  if (!el || typeof el !== "object") return;
  visit(el);
  if (el.shadowRoot) walk(el.shadowRoot, visit);
  el.children.forEach((child) => walk(child, visit));
}

global.__wsCalls = [];
global.__serviceCalls = [];
// The card arms a timer to disarm a confirmation; a real one would hold the
// process open for its whole delay after the output is written.
const realSetTimeout = setTimeout;
global.setTimeout = (fn, ms, ...args) => {
  const timer = realSetTimeout(fn, ms, ...args);
  if (timer && timer.unref) timer.unref();
  return timer;
};
const registry = {};
global.HTMLElement = FakeElement;
global.customElements = {
  get: (name) => registry[name],
  define: (name, cls) => {
    registry[name] = cls;
  },
};
global.document = {
  // A registered custom element is upgraded on creation, as a browser does:
  // the popup creates a `bluesight-card` and then calls setConfig on it.
  createElement: (tag) => {
    if (!registry[tag]) return new FakeElement(tag);
    // A custom element's constructor calls super() with no tag, so name it here
    // the way a browser does -- the popup is found by its tag.
    const el = new registry[tag]();
    el.tagName = tag;
    return el;
  },
  createElementNS: (_ns, tag) => new FakeElement(tag),
  querySelectorAll: () => [],
  body: new FakeElement("body"),
  // What Home Assistant sets to the displayed language; the static editor
  // schema reads it, having no `hass` of its own.
  documentElement: { lang: JSON.parse(process.argv[2]).language || "en" },
};
global.window = global;
// The popup binds Escape on the window.
global.addEventListener = () => {};
global.removeEventListener = () => {};
global.console = { ...console, info: () => {} };
// The card fetches its string catalogue and repaints when it lands. Here it
// never lands, which is the cold-load path: embedded English.
const localeDir = path.join(
  __dirname, "..", "custom_components", "bluesight", "frontend", "www", "locale"
);
const servesCatalogues = (scenarioLanguage) =>
  Boolean(scenarioLanguage) && scenarioLanguage !== "en";

global.fetch = (url) => {
  if (!servesCatalogues(JSON.parse(process.argv[2]).language)) {
    return new Promise(() => {});
  }
  // `/bluesight/locale/incidents.<lang>.json?v=...`
  const name = String(url).split("/").pop().split("?")[0];
  const file = path.join(localeDir, name);
  if (!fs.existsSync(file)) {
    return Promise.resolve({ ok: false, json: () => Promise.resolve({}) });
  }
  const body = JSON.parse(fs.readFileSync(file, "utf8"));
  return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
};

const cardFile = path.join(
  __dirname,
  "..",
  "custom_components",
  "bluesight",
  "frontend",
  "www",
  "bluesight-card.js"
);
// eslint-disable-next-line no-eval
(0, eval)(fs.readFileSync(cardFile, "utf8"));

const scenario = JSON.parse(process.argv[2]);
const Card = registry["bluesight-card"];
const card = new Card();
main();

async function main() {
card.setConfig(scenario.config || {});
card.hass = {
  language: scenario.language || "en",
  states: scenario.states || {},
  // The frontend's view of the entity and device registries. Left undefined
  // unless the scenario gives them, which is what an older Home Assistant
  // looks like to the card.
  entities: scenario.entities,
  devices: scenario.devices,
  // The one WebSocket command the card makes. `ws` is the answer, `wsError`
  // makes it fail; `__wsCalls` records what was asked.
  callWS: scenario.noWS
    ? undefined
    : (message) => {
        global.__wsCalls.push(message);
        if (scenario.wsError) return Promise.reject(new Error("boom"));
        const byType = scenario.wsByType || {};
        return Promise.resolve(
          message.type in byType ? byType[message.type] : scenario.ws || {}
        );
      },
  // Home Assistant rejects with an object carrying the translated message.
  callService: (domain, service, data) => {
    global.__serviceCalls.push({ domain, service, data });
    return scenario.serviceError
      ? Promise.reject({ message: scenario.serviceError })
      : Promise.resolve();
  },
  user: scenario.user,
};

// A language other than English is served from disk and applied one turn of
// the loop later; anything a tap builds should already speak it.
if (servesCatalogues(scenario.language)) {
  await new Promise((resolve) => setImmediate(resolve));
}

if (scenario.tap) {
  card._onTileTap();
}

if (scenario.key) {
  walk(card.shadowRoot, (el) => {
    if (!el.className.split(" ").includes("tile")) return;
    (el.listeners.keydown || []).forEach((fn) =>
      fn({ key: scenario.key, preventDefault: () => {} })
    );
  });
}

if (scenario.nextStates) {
  card.hass = { ...card._hass, states: scenario.nextStates };
}

if (scenario.more) {
  walk(card.shadowRoot, (el) => {
    if (!el.className.split(" ").includes("more")) return;
    (el.listeners.click || []).forEach((fn) => fn({}));
  });
}

// Click a device tile (by position among every tile on screen, popups
// included), or press a key on it. One macrotask afterwards lets the timeline
// answer land.
function deviceTiles() {
  const tiles = [];
  [card.shadowRoot, global.document.body].forEach((root) =>
    walk(root, (el) => {
      if (el.className.split(" ").includes("device-tile")) tiles.push(el);
    })
  );
  return tiles;
}
function press(el, type, event) {
  (el.listeners[type] || []).forEach((fn) =>
    fn({ preventDefault: () => {}, composedPath: () => [], ...event })
  );
}
if (scenario.tapDevice !== undefined) {
  const tile = deviceTiles()[scenario.tapDevice];
  if (scenario.deviceKey) press(tile, "keydown", { key: scenario.deviceKey });
  else press(tile, "click", {});
  await new Promise((resolve) => setImmediate(resolve));
}
// Click a proxy's ring (by position among every ring on screen, popups
// included), or press a key on it.
function rings() {
  const found = [];
  [card.shadowRoot, global.document.body].forEach((root) =>
    walk(root, (el) => {
      if (el.className.split(" ").includes("ring")) found.push(el);
    })
  );
  return found;
}
if (scenario.tapRing !== undefined) {
  const ring = rings()[scenario.tapRing];
  if (scenario.ringKey) press(ring, "keydown", { key: scenario.ringKey });
  else press(ring, "click", {});
  await new Promise((resolve) => setImmediate(resolve));
}
// Click an action button, once or twice: in the card itself first (the
// paused block), then in whatever popup is open (a detail's actions row). One
// macrotask afterwards lets the service call settle.
if (scenario.actionClick !== undefined) {
  const buttons = [];
  [card.shadowRoot, global.document.body].forEach((root) =>
    walk(root, (el) => {
      if (el.className.split(" ").includes("detail-action")) buttons.push(el);
    })
  );
  const button = buttons[scenario.actionClick];
  press(button, "click", {});
  if (scenario.actionConfirm) press(button, "click", {});
  await new Promise((resolve) => setImmediate(resolve));
}
if (scenario.keysToggle) {
  for (let i = 0; i < scenario.keysToggle; i += 1) {
    // The heading appears with the first answer, and is redrawn at each click.
    await new Promise((resolve) => setImmediate(resolve));
    let toggle = null;
    [card.shadowRoot, global.document.body].forEach((root) =>
      walk(root, (el) => {
        if (el.className === "keys-toggle") toggle = el;
      })
    );
    press(toggle, "click", {});
  }
}
if (scenario.lateStates) {
  await new Promise((resolve) => setImmediate(resolve));
  if (scenario.lateWs) scenario.wsByType = scenario.lateWs;
  if (scenario.lateAfter) {
    const now = Date.now;
    Date.now = () => now() + scenario.lateAfter;
  }
  card.hass = { ...card._hass, states: scenario.lateStates };
}
// What a card or a popup asks for as it opens lands one turn later.
await new Promise((resolve) => setImmediate(resolve));
if (scenario.back) {
  // The click bubbles: the button's own listener first, then the popup's
  // backdrop, which sees the button as the target -- by then already removed
  // from the tree, which is what once made "back" close the whole popup.
  walk(global.document.body, (el) => {
    if (!el.className.split(" ").includes("detail-back")) return;
    press(el, "click", {});
    walk(global.document.body, (other) => {
      if (other.className.split(" ").includes("scrim")) {
        press(other, "click", { target: el });
      }
    });
  });
  await new Promise((resolve) => setImmediate(resolve));
}
// A click on the empty backdrop of whatever popup is open.
if (scenario.backdropClick) {
  walk(global.document.body, (el) => {
    if (el.className.split(" ").includes("scrim")) {
      press(el, "click", { target: el });
    }
  });
}

if (scenario.close) {
  card._closeCardDialog();
}

const attrs = {};
[card.shadowRoot, global.document.body].forEach((root) =>
  walk(root, (el) => {
    if (Object.keys(el.attributes).length) attrs[el.className] = el.attributes;
  })
);

// One macrotask is enough to drain every catalogue promise: they all resolve
// synchronously, and microtasks run to exhaustion before the next macrotask.
if (servesCatalogues(scenario.language)) {
  await new Promise((resolve) => setImmediate(resolve));
}

// The visual editor's schema, flattened to what an assertion reads: each
// field's name, the label and helper the card computes for it, and the
// option labels of a select.
function editorForm() {
  const form = registry["bluesight-card"].getConfigForm();
  return form.schema.map((field) => ({
    name: field.name,
    label: form.computeLabel(field),
    helper: form.computeHelper(field) || null,
    default: field.default === undefined ? null : field.default,
    options: field.selector.select
      ? field.selector.select.options.map((o) => o.label)
      : null,
    selector: Object.keys(field.selector)[0],
  }));
}

process.stdout.write(
  JSON.stringify({
    html: serialise(card.shadowRoot),
    size: card.getCardSize(),
    dialog: serialise(global.document.body),
    attrs,
    focused: global.__focused ? global.__focused.className : null,
    ws: global.__wsCalls,
    services: global.__serviceCalls,
    grid: card.getGridOptions(),
    form: editorForm(),
  })
);
}
