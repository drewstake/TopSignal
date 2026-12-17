const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { execFileSync } = require("node:child_process");
const { classify, jsxShape, cssShape, themeShape } = require("./dashboard-eligibility.cjs");

test("theme swatches leave preferences, storage keys and executable code intact", () => {
  const base = 'const APP_THEMES = [{id:"day", swatches:["#111111"]}]';
  assert.equal(themeShape(base), themeShape(base.replace("#111111", "#ffffff")));
  assert.notEqual(themeShape(base), themeShape(base.replace("day", "night")));
  assert.notEqual(themeShape(base), themeShape(base.replace('"#111111"', "fetch(url)")));
});

test("responsive display rules may move, protected controls and CSS capabilities may not", () => {
  const css = ':root[data-app-theme="market"] { --theme-bg: 1 2 3; }';
  const layout = '@media (min-width: 1240px) { .bot-live-workspace { grid-template-columns: minmax(0, 1fr) 30%; } }';
  assert.equal(cssShape(css), cssShape(css.replace("1 2 3", "12 21 36") + layout));
  assert.equal(cssShape(""), cssShape(".workspace-navigation a { gap: 12px } .tm-book { font-size: 1rem }"));
  for (const change of [".trade { color:red }", ".tm-book, .confirm { color:red }",
    ".tm-book + .arm { color:red }", ".tm-book { pointer-events:none }", ".tm-book { display:none }",
    ".tm-book { background-color: url(x) }", ".tm-book { width:expression(x) }",
    ".tm-book { height:0!important }", ".tm-book { position:fixed }", ".tm-book { & button { color:red } }",
    ".tm-book { --arbitrary:1 }", '@import "abc";', ".workspace-navigation button { padding:0 }"]) {
    assert.notEqual(cssShape(css), cssShape(css + change), change);
  }
});

test("deployed read-only leaves admit calculations and interactions without new capabilities", () => {
  const file = "pages/terminal/Chart.tsx";
  const shape = text => jsxShape(text, file);
  const source = 'function Measure({price}) { const n = Math.round(price*4)/4; return <div><span>{n}</span><Tool onClick={() => set(!active)}/></div> }';
  assert.equal(shape(source), shape(source.replace("4)/4", "2)/2").replace("{n}", "{n} pts")));
  const handler = 'function Measure(active) { return <Tool onClick={() => set(!active)}/> }';
  assert.equal(shape(handler), shape(handler.replace("!active", "false")));
  for (const effect of ["fetch('/api/orders')", "window.fetch('/orders')", "self['fetch']('/orders')",
    "navigator.sendBeacon('/orders')", "localStorage.setItem('key','value')", "new WebSocket('ws://x')",
    "import('./orders')", "eval('code')", "price.constructor('return this')()", "globalThis", "price++",
    "price.account", "price['token']", "price.x = 2", "((x) => x)(price)", "price.map(x => fetch(x))"]) {
    assert.notEqual(shape(source), shape(source.replace("Math.round(price*4)/4", effect)), effect);
    assert.notEqual(shape(source), shape(source.replace("{n}", "{" + effect + "}")), effect);
  }
  for (const attr of ['onClick={placeOrder}', 'dangerouslySetInnerHTML={{__html: price}}', '{...props}']) {
    assert.notEqual(shape(source), shape(source.replace("<span>", "<span " + attr + ">")));
  }
  const divider = 'function Divider(at) { const delta = at + 2; return <div/> }';
  const terminal = text => jsxShape(text, "pages/terminal/TerminalPage.tsx");
  assert.equal(terminal(divider), terminal(divider.replace("+ 2", "+ 3")));
  const auth = divider.replace("Divider", "Preferences");
  assert.notEqual(terminal(auth), terminal(auth.replace("+ 2", "+ 3")));
  const storage = 'function loadLayouts(key) { return localStorage.getItem(key) }';
  const layout = text => jsxShape(text, "pages/terminal/layout.ts");
  assert.notEqual(layout(storage), layout(storage.replace("getItem(key)", "getItem('auth')")));
  const analytics = text => jsxShape(text, "pages/dashboard/metrics/calculations.ts");
  assert.equal(analytics("function f(p:number){return p*2}"), analytics("function f(p:number){return p*3}"));
});

test("chart paint slots accept literal colors and preserve executable expressions", () => {
  assert.equal(jsxShape('<path stroke="#fff"/>'), jsxShape('<path stroke="#abc123"/>'));
  assert.notEqual(jsxShape('<path stroke="#fff"/>'), jsxShape('<path stroke={getPrice()}/>'));
});

test("classify accumulated display changes against BOTH serving revisions", () => {
  const original = process.cwd();
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "ts-classify-"));
  const metric = "frontend/src/components/metrics/GaugeBar.tsx";
  const css = "frontend/src/styles/workspace.css";
  function write(name, content) {
    fs.mkdirSync(path.dirname(name), { recursive: true });
    fs.writeFileSync(name, content);
  }
  function git(...args) { return execFileSync("git", args, { encoding: "utf8" }).trim(); }
  function commit() {
    git("add", ".");
    git("-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit","-qm","candidate");
    return git("rev-parse","HEAD");
  }
  try {
    process.chdir(root);
    git("init","-q");
    write(metric, 'export const gauge = <span className="p-1">Balance</span>');
    write(css, ".chart { gap: 5px; }");
    const base = commit();
    write(metric, 'export const gauge = <span className="p-2">Net balance</span>');
    const text = commit();
    write(css, ".chart { gap: 8px; }");
    const layout = commit();
    assert.equal(classify(base, text, layout).lane, "dashboard");
    write(metric, 'export const gauge = <span onClick={routeOrder}>Net balance</span>');
    const mixed = commit();
    assert.equal(classify(base, layout, mixed).lane, "full");
    assert.equal(classify(base, mixed, layout).lane, "full");
    const recorder = "frontend/src/pages/recorders/CaptureHealth.tsx";
    write(recorder, 'poll("/api/health"); const view = <dt>Last saved recording</dt>;');
    const recorderBase = commit();
    write(recorder, 'poll("/api/health"); const view = <dt>Last saved capture</dt>;');
    const label = commit();
    assert.equal(classify(recorderBase, recorderBase, label).lane, "dashboard");
    write(recorder, 'poll("/api/orders"); const view = <dt>Last saved capture</dt>;');
    assert.equal(classify(recorderBase, label, commit()).lane, "full");
    write("frontend/src/lib/api.ts", "export const base='/orders';");
    assert.equal(classify(base, layout, commit()).lane, "full");
    const panel = "frontend/src/pages/terminal/MarketPanels.tsx";
    write(panel, 'function Status(view) {return <div>{view.price}</div>}');
    const current = commit();
    write(panel, 'function Status(view) {return <div>{view.price} pts</div>}');
    const spec = panel.replace(".tsx", ".test.tsx");
    write(spec, 'it("shows points", () => expect(true).toBe(true))');
    const reviewed = commit();
    assert.equal(classify(current, current, reviewed).lane, "dashboard");
    fs.appendFileSync(spec, '\nit("updates", () => expect(1).toBe(1))');
    assert.equal(classify(reviewed, reviewed, commit()).lane, "dashboard");
    write(spec, 'it.skip("shows points", () => expect(true).toBe(true))');
    assert.equal(classify(current, reviewed, commit()).lane, "full");
    const step = (name, content) => {
      write(name, content);
      const changed = commit();
      assert.equal(classify(current, reviewed, changed).lane, "full", name);
    };
    write(spec, 'it("shows points", () => expect(true).toBe(true))');
    step(panel, "import {api} from '../../lib/api'; export function Status(){return api.trade()}");
    write(panel, 'function Status(view) {return <div>{view.price} pts</div>}');
    for (const path of ["pages/bot/ManualOrderPanel.tsx", "app/routes.tsx", "lib/localAuth.ts",
      "lib/api.ts", "pages/terminal/market.ts", "pages/terminal/options.ts", "lib/accountSelection.ts"]) {
      step("frontend/src/" + path, "export const changed = true;");
      git("rm", "-q", "--", "frontend/src/" + path);
      if (path === "lib/api.ts") write("frontend/src/" + path, "export const base='/orders';");
    }
    for (const path of ["backend/app/main.py", "db/migrations/test.sql", ".github/workflows/ci.yml",
      "frontend/package.json", "frontend/vite.config.ts", "scripts/dashboard-eligibility.cjs"]) {
      step(path, "changed");
      git("rm", "-q", "--", path);
    }
    fs.rmSync(spec);
    write(panel, 'function Status(view) {return <div>{view.price}</div>}');
    write("backend/app/main.py", "backend only");
    assert.equal(classify(current, current, commit()).lane, "full");
  } finally {
    process.chdir(original);
    fs.rmSync(root, { recursive: true, force: true });
  }
});
