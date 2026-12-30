// Statistiek laden en verversen in de kaart.  node --test tests/*.test.mjs
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const SOURCE = readFileSync(
  new URL("../custom_components/road_ev/frontend/road-ev-card.js", import.meta.url), "utf8");
const MANIFEST = JSON.parse(readFileSync(
  new URL("../custom_components/road_ev/manifest.json", import.meta.url), "utf8"));
const ID = "road_ev:kans_vrij_x";
const MINUTE = 60 * 1000;
const flush = () => new Promise((resolve) => setImmediate(resolve));

/** Een kaart met één paal, een eigen klok en een telbare callWS. */
function setup(config = {}) {
  const env = { now: Date.UTC(2026, 11, 1, 12), calls: [], armed: [], fail: false, mean: 1 };
  class FakeDate extends Date {
    constructor(...args) { super(...(args.length ? args : [env.now])); }
    static now() { return env.now; }
  }
  const classes = {};
  const context = vm.createContext({
    Date: FakeDate, console: { info() {}, warn() {} }, queueMicrotask, window: {},
    HTMLElement: class {
      attachShadow() { this.shadowRoot = { addEventListener() {}, innerHTML: "" }; }
    },
    customElements: { get: (n) => classes[n], define: (n, c) => { classes[n] = c; } },
  });
  vm.runInContext(SOURCE, context);
  env.version = vm.runInContext("CARD_VERSION", context);

  const entity = (entity_id, translation_key) =>
    ({ entity_id, translation_key, platform: "road_ev", device_id: "d" });
  const hass = {
    config: {},
    devices: { d: { name: "Eksterweg" } },
    entities: { a: entity("sensor.a", "availability"), f: entity("sensor.f", "free_sockets") },
    states: {
      "sensor.a": { state: "1 van de 2 vrij", attributes: { vrije_plekken: 1 } },
      "sensor.f": { state: "1", attributes: { statistiek_kans_vrij: ID } },
    },
    callService: async (_domain, _service, data) => { env.armed.push(data.entity_id); },
    callWS: async ({ statistic_ids: [id], start_time }) => {
      env.calls.push(id);
      env.from = Date.parse(start_time);
      if (env.fail) throw new Error("plat");
      return { [id]: [{ start: env.now, mean: env.mean }] };
    },
  };
  env.card = new classes["road-ev-card"]();
  env.card.setConfig(config);
  env.render = async () => { env.card.hass = hass; await flush(); };
  return env;
}

test("versie van kaart en manifest zijn gelijk", () => {
  assert.equal(setup().version, MANIFEST.version);
});

test("laadt één keer en ververst pas als het verouderd is", async () => {
  const env = setup();
  await env.render();
  await env.render();
  assert.deepEqual(env.calls, [ID]);
  env.now += 29 * MINUTE;
  await env.render();
  assert.equal(env.calls.length, 1);
  env.now += 2 * MINUTE;
  await env.render();
  assert.equal(env.calls.length, 2);
});

test("oude statistiek blijft staan tijdens en na mislukt verversen", async () => {
  const env = setup();
  await env.render();
  env.now += 31 * MINUTE;
  env.fail = true;
  const pending = env.render();
  await null;
  assert.equal(env.card._stats[ID].status, "ok");
  await pending;
  assert.equal(env.card._stats[ID].status, "ok");
  assert.equal(env.card._stats[ID].heatmap.days, 1);
  await env.render();
  assert.equal(env.calls.length, 2); // niet bij elke render opnieuw proberen
});

test("na een fout: vanzelf opnieuw na een half uur, of meteen met retry", async () => {
  const env = setup();
  env.fail = true;
  await env.render();
  await env.render();
  assert.equal(env.calls.length, 1);
  assert.equal(env.card._stats[ID].status, "error");
  env.now += 31 * MINUTE;
  await env.render();
  assert.equal(env.calls.length, 2);
  env.fail = false;
  await env.card._loadStats(ID, true);
  assert.equal(env.card._stats[ID].status, "ok");
});

test("zonder advies wordt alleen een opengeklapte paal geladen", async () => {
  const env = setup({ show_advice: false, show_advice_summary: false });
  await env.render();
  assert.equal(env.calls.length, 0);
  env.card._expanded.add("d");
  await env.render();
  assert.deepEqual([...env.calls].sort(), [ID, "sensor.f"]);
});

test("verversen haalt alleen de laatste dagen op en bewaart de rest", async () => {
  const env = setup();
  const day = 24 * 60 * MINUTE;
  await env.render();
  const first = env.now;
  env.now += 20 * day;
  await env.render();
  assert.equal(env.now - env.from, 8 * day);
  assert.deepEqual([...env.card._stats[ID].points].map((p) => p.start), [first, env.now]);
  env.now += 31 * MINUTE; // overlappende uren worden vervangen, niet dubbel geteld
  await env.render();
  assert.deepEqual([...env.card._stats[ID].points].map((p) => p.start), [first, env.now]);
});

test("Eerste vrije: dichtstbijzijnde eerst, ook bij een andere sortering", async () => {
  const env = setup({ sort: "name" });
  await env.render();
  env.card._rows = [
    { charge_wish: "switch.ver", distance: 900 },
    { charge_wish: "switch.onbekend", distance: null },
    { charge_wish: "switch.dichtbij", distance: 100 },
  ];
  const button = { dataset: { action: "group" } };
  env.card._onClick({ target: { closest: () => button }, stopPropagation() {} });
  await flush();
  assert.deepEqual(env.armed, ["switch.dichtbij", "switch.ver", "switch.onbekend"]);
});
