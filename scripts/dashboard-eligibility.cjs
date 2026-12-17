// This file is executed from the verified *running backend commit*, via node -.
// Compare Git blobs, including file modes, never paths from the working tree.
const { execFileSync } = require("node:child_process");
const { createRequire } = require("node:module");
const requireFrontend = createRequire(__filename === "[stdin]" ?
  require("node:path").resolve("frontend/package.json") : require.resolve("../frontend/package.json"));
const ts = requireFrontend("typescript");
const postcss = requireFrontend("postcss");
const selectors = requireFrontend("postcss-selector-parser");
const git = (...args) => execFileSync("git", args, { encoding: "utf8", maxBuffer: 16 * 1024 * 1024 });
const words = s => new Set(s.split(/\s+/));
const src = "frontend/src/";
const slots = words([
  ...["Chip", "DonutRing", "GaugeBar", "MetricCard", "MiniStatList", "SplitBar"].map(n => "components/metrics/" + n + ".tsx"),
  ...["CompactDashboardPerformance", "DashboardOverview", "RiskForecastChart", "DailyAccountBalanceCard",
      "AccountProgressPanel", "XfaConsistencyPanel", "CompactDashboardPrimitives", "CompactRecentTrades",
      "PnlCalendarCard", "RecentTradesCard"].map(n => "pages/dashboard/components/" + n + ".tsx"),
  "pages/dashboard/DashboardPage.tsx", "pages/bot/BotChartPresentation.tsx", "pages/bot/TopBotEvaluation.tsx",
  "pages/bot/TopBotTradeRecorder.tsx", "pages/recorders/CaptureHealth.tsx", "pages/bot/BotSignalChart.tsx",
].join(" "));
// Only these leaf computations and display components have expression slots.
// Data hookup, session scope, storage, event registration, imports, exports,
// arbitrary calls and assignments are outside those slots.
const leaves = words("pages/terminal/Chart.tsx pages/terminal/MarketPanels.tsx pages/terminal/Flow.tsx " +
  "pages/terminal/OptionsPanel.tsx pages/terminal/controls.tsx pages/terminal/layout.ts pages/terminal/TerminalPage.tsx " +
  "pages/dashboard/components/dailyBalanceChartPaths.ts pages/dashboard/metrics/calculations.ts pages/dashboard/xfaConsistency.ts " +
  "components/metrics/DonutRing.tsx components/metrics/GaugeBar.tsx components/metrics/SplitBar.tsx");
const displayTags = words("div span strong small em b i p h1 h2 h3 h4 section article header footer aside li ul ol dl dt dd table tbody thead tr td th caption title desc svg circle path g line rect output");
const properties = words("color background-color border-color border-width border-radius font-size font-weight font-family font-style font-variant-numeric text-align text-transform line-height letter-spacing padding padding-block padding-inline padding-top padding-bottom padding-left padding-right margin margin-inline margin-block margin-top margin-bottom margin-left margin-right gap row-gap column-gap width height min-width max-width min-height max-height grid-template-columns grid-template-rows align-items align-content justify-content justify-items flex-direction flex-wrap flex-basis flex-grow flex-shrink fill stroke stroke-width box-shadow text-shadow");
const visualFunctions = words("var calc min max clamp minmax repeat rgb rgba hsl hsla color-mix oklch fit-content");

// Parse selector lists, including nested :is() lists. A comma must never let a
// safe prefix authorize a second selector targeting an unrelated control.
function displaySelector(raw) {
  const root = selectors().astSync(raw);
  return root.nodes.length > 0 && root.nodes.every(selector => {
    const first = selector.nodes[0];
    if (first?.type !== "class") return false;
    const prefix = first.value === "app-workspace" ? selector.nodes[2] : first;
    if (first.value === "app-workspace" && selector.nodes[1]?.value !== " ") return false;
    if (prefix?.type !== "class" ||
        !/^(?:tm(?:-|$)|dashboard-(?:insights|analytics|metrics)|metric-|analytics-metric|workspace-(?:nav|brand|sidebar|primary-link|text-link)|chart(?:-|$)|bot-chart-|bot-live-workspace$)/.test(prefix.value)) {
      return raw === ".app-workspace .workspace-main:has(.dashboard-analytics-grid)";
    }
    if (prefix.value === "bot-live-workspace") return raw === ".bot-live-workspace";
    let ok = true;
    selector.walk(node => {
      if (node.type === "class" && !/(?:order|trade|submit|confirm|emergency|flatten|cancel|account|auth|danger|arm|stop|login|password|config|risk|execution)/i.test(node.value)) return;
      if (node.type === "combinator" && [" ", ">"].includes(node.value)) return;
      if (node.type === "attribute" && node.attribute === "aria-current" && node.operator === "=" && node.value === "page") return;
      if (node.type === "tag" && (displayTags.has(node.value) || node.value === "a" || /^\d+$/.test(node.value))) return;
      if (node.type === "pseudo" && /^:(?:hover|focus-visible|first-child|last-child|first-of-type|nth-of-type|is|where)$/.test(node.value)) return;
      if (node.type !== "selector") ok = false;
    });
    return ok;
  });
}

function visualDeclaration(d) {
  return !d.important && properties.has(d.prop) && /^[\w #.,()%+*/-]+$/.test(d.value) &&
    !d.value.includes("/*") && !d.raws.value && !d.raws.before.trim() &&
    /^\s*:\s*$/.test(d.raws.between) &&
    [...d.value.matchAll(/([\w-]+)\s*\(/g)].every(m => visualFunctions.has(m[1]));
}

function cssShape(source) {
  const css = postcss.parse(source);
  function shape(node, allowed) {
    if (node.type === "atrule" && allowed && node.name === "media" &&
        /^\((?:min|max)-(?:width|height):\s*\d+(?:\.\d+)?(?:px|em|rem)\)$/.test(node.params)) {
      const rest = node.nodes.map(n => shape(n, true)).filter(Boolean);
      return rest.length ? [node.name, node.params, rest] : null;
    }
    if (allowed && node.type === "rule" && !node.raws.selector) {
      if (/^:root(?:\[data-app-theme="[a-z-]+"\])?$/.test(node.selector)) {
        const fixed = node.nodes.map(d => d.type === "decl" && /^--theme-[a-z-]+$/.test(d.prop) &&
          !d.important && /^\d{1,3} \d{1,3} \d{1,3}$/.test(d.value) && d.value.split(" ").every(v => +v <= 255)
          ? ["rgb", d.prop] : d.toString());
        return [node.selector, fixed];
      }
      if (displaySelector(node.selector)) {
        const fixed = node.nodes.filter(d => d.type !== "decl" || !visualDeclaration(d) ||
          node.selector === ".bot-live-workspace" && !["grid-template-columns", "align-items", "gap"].includes(d.prop)
        ).map(d => d.toString());
        return fixed.length ? [node.selector, fixed] : null;
      }
    }
    return node.toString();
  }
  return JSON.stringify(css.nodes.map(n => shape(n, true)).filter(Boolean));
}

const safeClasses = value => /^[\w :./%-]+$/.test(value) &&
  !/(?:hidden|invisible|opacity-|pointer-events|absolute|fixed|overlay|z-|disabled|sr-only|(?:^|:| )(?:order|trade|auth|account|bot)-)/i.test(value);
const visualAttribute = (name, value) => {
  if (name === "className") return safeClasses(value);
  if (["fill", "stroke", "strokeWidth"].includes(name))
    return /^(?:#[0-9a-f]{3,8}|currentColor|none|\d+(?:\.\d+)?|rgb\(var\(--theme-[a-z-]+\)\))$/i.test(value);
  return name === "title" && !/[<>]/.test(value);
};

const operators = words("+ - * / % ** < > <= >= === !== == != && || ??");
const pureCalls = words("Math.abs Math.min Math.max Math.ceil Math.floor Math.round Math.trunc Math.sqrt Math.pow Math.sin Math.cos Object.keys Object.entries Object.values Number Number.isFinite String Boolean Date.now");
const displayCalls = words("px signed count direction money pct formatCurrency formatPnl formatPercent age clamp useCenter setScroll write setActive setText set change apply");
const protectedName = /^(?:constructor|prototype|__proto__|caller|callee|arguments|window|globalThis|document|self|parent|frames|location|history|navigator|localStorage|sessionStorage|cookie|fetch|open|send|postMessage|eval|Function|require|api|auth|token|owner|account|credentials|sessionScope|dangerouslySetInnerHTML|innerHTML|outerHTML|href|src|action|formAction|submit|click|dispatchEvent)$/i;

// A small positive grammar for values, not a search for suspicious strings.
// Resolve locals with the TS binder (no filesystem imports). No computed
// member calls, dynamic property keys, callbacks with statements or mutations.
function valueGrammar(file, checker) {
  const local = n => !protectedName.test(n.text) && checker.getSymbolAtLocation(n)?.declarations?.some(d =>
    ts.isParameter(d) || ts.isVariableDeclaration(d) || ts.isBindingElement(d));
  function value(n) {
    if (!n) return false;
    if (ts.isIdentifier(n)) return n.text === "undefined" || local(n);
    if (ts.isNumericLiteral(n) || ts.isStringLiteral(n) || ts.isNoSubstitutionTemplateLiteral(n) ||
        [ts.SyntaxKind.TrueKeyword, ts.SyntaxKind.FalseKeyword, ts.SyntaxKind.NullKeyword].includes(n.kind)) return true;
    if (ts.isParenthesizedExpression(n)) return value(n.expression);
    if (ts.isPrefixUnaryExpression(n)) return [ts.SyntaxKind.ExclamationToken, ts.SyntaxKind.MinusToken, ts.SyntaxKind.PlusToken].includes(n.operator) && value(n.operand);
    if (ts.isPropertyAccessExpression(n)) return !protectedName.test(n.name.text) && value(n.expression);
    if (ts.isBinaryExpression(n)) return operators.has(n.operatorToken.getText(file)) && value(n.left) && value(n.right);
    if (ts.isConditionalExpression(n)) return value(n.condition) && value(n.whenTrue) && value(n.whenFalse);
    if (ts.isArrayLiteralExpression(n)) return n.elements.every(value);
    if (ts.isObjectLiteralExpression(n)) return n.properties.every(p =>
      ts.isPropertyAssignment(p) && ts.isIdentifier(p.name) && !protectedName.test(p.name.text) && value(p.initializer));
    if (ts.isCallExpression(n)) {
      if (pureCalls.has(n.expression.getText(file)) ||
          ["age", "count", "etDate.format", "etClock.format"].includes(n.expression.getText(file)) &&
          file.fileName.startsWith("pages/terminal/")) return n.arguments.every(value);
      if (!ts.isPropertyAccessExpression(n.expression) || !value(n.expression.expression)) return false;
      if (n.expression.name.text === "map" && n.arguments.length === 1 && ts.isArrowFunction(n.arguments[0])) {
        const arrow = n.arguments[0];
        return arrow.parameters.every(p => !p.initializer && (ts.isIdentifier(p.name) ||
          ts.isArrayBindingPattern(p.name) && p.name.elements.every(e => ts.isBindingElement(e) && !e.initializer && ts.isIdentifier(e.name)))) &&
          value(arrow.body);
      }
      return ["join", "toFixed", "slice", "includes", "toUpperCase", "toLowerCase"].includes(n.expression.name.text) &&
        n.arguments.every(value);
    }
    if (ts.isJsxElement(n)) {
      const tag = n.openingElement;
      return displayTags.has(tag.tagName.getText(file)) && tag.attributes.properties.every(a =>
        ts.isJsxAttribute(a) && a.initializer && (ts.isStringLiteral(a.initializer) &&
        visualAttribute(a.name.getText(file), a.initializer.text) ||
        a.name.getText(file) === "title" && ts.isJsxExpression(a.initializer) && value(a.initializer))) &&
        n.children.every(value);
    }
    if (ts.isJsxExpression(n)) return !n.dotDotDotToken && value(n.expression);
    return ts.isJsxText(n);
  }
  return value;
}

function jsxShape(source, name = "display.tsx") {
  const file = ts.createSourceFile(name, source, ts.ScriptTarget.Latest, true);
  if (file.parseDiagnostics.length || /@(?:jsx|ts-|vite-|refresh)|[#@]\s*__PURE__|<reference\s/i.test(source)) throw Error("unreviewed syntax or directive");
  const program = ts.createProgram([name], { noLib: true, noResolve: true, jsx: ts.JsxEmit.ReactJSX }, {
    getSourceFile: p => p === name ? file : undefined, fileExists: p => p === name,
    getCanonicalFileName: p => p, getCurrentDirectory: () => "", getDefaultLibFileName: () => "",
    useCaseSensitiveFileNames: () => true, getNewLine: () => "\n", readFile: () => undefined, writeFile: () => {},
  });
  const value = valueGrammar(file, program.getTypeChecker());
  function shape(n, expressions, passive = false) {
    if (ts.isJsxExpression(n) && passive && expressions && value(n)) return null;
    if (ts.isJsxText(n) && passive) return null;
    if (ts.isJsxElement(n)) {
      if (passive && expressions && value(n)) return null;
      const tag = n.openingElement.tagName.getText(file);
      if (["button", "a", "form", "label", "input", "select"].includes(tag) && !expressions) return n.getText(file);
      return ["jsx", shape(n.openingElement, expressions), n.children.map(child =>
        shape(child, expressions, displayTags.has(tag))).filter(x => x !== null), shape(n.closingElement, expressions)];
    }
    if (ts.isJsxAttribute(n)) {
      const tag = n.parent.parent.tagName.getText(file);
      const attr = n.name.getText(file);
      if (displayTags.has(tag) && n.initializer && ts.isStringLiteral(n.initializer) &&
          visualAttribute(attr, n.initializer.text)) return ["attr", attr];
      if (!expressions || !/^on(?:Click|PointerMove|KeyDown|DoubleClick)$/.test(attr)) return n.getText(file);
    }
    if (expressions) {
      // Only complete, side-effect-free values in already present slots can
      // vary. Calls retain their callee, arity, nesting and statement order.
      if (ts.isCallExpression(n) && displayCalls.has(n.expression.getText(file))) {
        return ["display", n.expression.getText(file), n.questionDotToken?.kind,
          n.typeArguments?.map(t => t.getText(file)), n.arguments.map(a => value(a) ? "#value" : shape(a, true))];
      }
      if (ts.isExpression(n) && (ts.isVariableDeclaration(n.parent) && n.parent.initializer === n ||
          ts.isReturnStatement(n.parent) || ts.isArrowFunction(n.parent) && n.parent.body === n ||
          ts.isPropertyAssignment(n.parent) && n.parent.initializer === n && ts.isIdentifier(n.parent.name) &&
          /^(?:width|height|split|fast|slow|grid|hollow|volume|ema|lineWidth|color|title|price|center|minutes|count|vwap)$/.test(n.parent.name.text)) &&
          value(n)) return ["value"];
    }
    const children = n.getChildren(file);
    return children.length ? [n.kind, ...children.map(child => shape(child, expressions))] : [n.kind, n.getText(file)];
  }
  return JSON.stringify(file.statements.map(statement => {
    let expressions = leaves.has(name);
    if (name === "pages/terminal/TerminalPage.tsx")
      expressions = ts.isFunctionDeclaration(statement) && ["Divider", "Pane", "WorkspaceControls"].includes(statement.name?.text);
    if (name === "pages/terminal/layout.ts")
      expressions = ts.isFunctionDeclaration(statement) && statement.name?.text === "grid" ||
        ts.isVariableStatement(statement) && statement.declarationList.declarations.every(d => ["overview", "presets"].includes(d.name.getText(file)));
    return shape(statement, expressions);
  }));
}

function testFile(name) {
  const sibling = name.replace(/\.test\.(tsx?)$/, ".$1");
  return sibling !== name && (slots.has(sibling) || leaves.has(sibling) || name === "pages/terminal/terminal.test.ts" ||
    name === "lib/theme.test.ts");
}

function themeShape(source) {
  const file = ts.createSourceFile("theme.ts", source, ts.ScriptTarget.Latest, true);
  if (file.parseDiagnostics.length) throw Error("invalid theme");
  const swatches = [];
  for (const statement of file.statements) {
    if (!ts.isVariableStatement(statement)) continue;
    for (const d of statement.declarationList.declarations) {
      if (d.name.getText(file) !== "APP_THEMES" || !d.initializer || !ts.isArrayLiteralExpression(d.initializer)) continue;
      for (const theme of d.initializer.elements) {
        if (!ts.isObjectLiteralExpression(theme)) continue;
        for (const p of theme.properties) {
          if (!ts.isPropertyAssignment(p) || p.name.getText(file) !== "swatches" || !ts.isArrayLiteralExpression(p.initializer)) continue;
          for (const color of p.initializer.elements) {
            if (ts.isStringLiteral(color) && /^#[0-9a-f]{6}$/i.test(color.text)) swatches.push(color);
          }
        }
      }
    }
  }
  for (const color of swatches.reverse()) source = source.slice(0, color.getStart(file)) + '"#swatch"' + source.slice(color.end);
  return source;
}

function classify(backend, dashboard, commit) {
  let count = 0, tests = 0;
  const cache = new Map();
  function shape(ref, path, fn) {
    const key = ref + ":" + path;
    if (!cache.has(key)) cache.set(key, fn(git("show", key), path.slice(src.length)));
    return cache.get(key);
  }
  for (const base of new Set([backend, dashboard])) {
    const fields = git("diff", "--no-renames", "--raw", "-z", base, commit, "--").split("\0");
    for (let i = 0; i + 1 < fields.length; i += 2) {
      const [record, path] = fields.slice(i, i + 2);
      const name = path.startsWith(src) ? path.slice(src.length) : "";
      const edit = /^:100644 100644 [0-9a-f]+ [0-9a-f]+ M$/.test(record);
      if (testFile(name) && (edit || /^:000000 100644 0+ [0-9a-f]+ A$/.test(record))) {
        const source = git("show", commit + ":" + path);
        if (/\b(?:skip|todo|only|xit|xtest|xdescribe|fit|fdescribe)\s*(?:\.|\()/.test(source) ||
            !/\b(?:it|test)\s*(?:\.|\()/.test(source) ||
            edit && !source.startsWith(git("show", base + ":" + path).trimEnd() + "\n")) {
          return { lane: "full", reason: path + " is not an additive regression test" };
        }
        tests++;
        continue;
      }
      let compare;
      if (/^(?:styles|pages|components)\/[\w/-]+\.css$/.test(name)) compare = cssShape;
      if (name === "lib/theme.ts") compare = themeShape;
      if (slots.has(name) || leaves.has(name)) compare = jsxShape;
      if (!compare || !edit) return { lane: "full", reason: path + " is outside reviewed display slots" };
      if (shape(base, path, compare) !== shape(commit, path, compare))
        return { lane: "full", reason: path + " changes protected structure, behavior or styling" };
      count++;
    }
  }
  return count || tests ? { lane: "dashboard", reason: count
    ? "only reviewed display values, layouts and read-only expressions differ from both serving revisions"
    : "only additive frontend regressions differ from both serving revisions", tests }
    : { lane: "full", reason: "no presentation delta" };
}

if (require.main === module || __filename === "[stdin]") {
  try { console.log(JSON.stringify(classify(...process.argv.slice(2)))); }
  catch (error) { console.log(JSON.stringify({ lane: "full", reason: "comparison failed: " + error.message })); }
}
module.exports = { classify, cssShape, jsxShape, themeShape };
