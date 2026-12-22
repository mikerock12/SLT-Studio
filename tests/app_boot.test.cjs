// Executa o app.js do painel com um DOM falso: pega erros que `node --check` não vê,
// como usar uma const antes da declaração (TDZ) no carregamento da página.
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function stub() {
  const fn = function () { return proxy; };
  const proxy = new Proxy(fn, {
    get(target, key) {
      if (key === Symbol.toPrimitive) return () => "";
      if (key === Symbol.iterator) return function* () {};
      if (key === "then") return undefined;
      if (key === "length") return 0;
      if (key === "value" || key === "textContent" || key === "innerHTML") return "";
      if (key in target) return target[key];
      return proxy;
    },
    set() { return true; },
    apply() { return proxy; },
    construct() { return proxy; },
  });
  return proxy;
}

test("app.js do painel carrega sem erro síncrono", () => {
  const code = fs.readFileSync(path.join(__dirname, "..", "src", "aihub", "web", "app.js"), "utf8");
  const dom = stub();
  const sandbox = {
    document: dom, window: dom, navigator: dom, localStorage: dom, location: dom, history: dom,
    fetch: () => new Promise(() => {}), setInterval: () => 0, clearInterval() {}, setTimeout: () => 0,
    clearTimeout() {}, requestAnimationFrame: () => 0, console, crypto: globalThis.crypto, Option: function () { return dom; },
    MutationObserver: function () { return dom; }, ResizeObserver: function () { return dom; },
    EventSource: function () { return dom; }, FileReader: function () { return dom; }, URL, Date, Math, JSON,
    Intl, Number, String, Array, Object, Promise, Map, Set, Error, RegExp, encodeURIComponent, decodeURIComponent,
  };
  sandbox.globalThis = sandbox;
  sandbox.self = sandbox;
  const catalog = path.join(__dirname, "..", "src", "aihub", "web", "catalog.js");
  vm.runInNewContext(fs.readFileSync(catalog, "utf8"), sandbox, {filename: "catalog.js"});
  vm.runInNewContext(fs.readFileSync(catalog.replace("catalog.js", "shared.js"), "utf8"), sandbox, {filename: "shared.js"});
  assert.doesNotThrow(() => vm.runInNewContext(code, sandbox, {filename: "app.js"}));
});
