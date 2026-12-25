// Production assets in a fresh, network-isolated browser. No dev server,
// local API, real sign-in, provider connection, account or persisted session.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { execFileSync } = require("node:child_process");
const { pathToFileURL } = require("node:url");
const { parseArgs } = require("node:util");

const root = path.resolve(__dirname, "..");
const frontend = path.join(root, "frontend");
const origin = "http://127.0.0.1:45819";
const api = "http://127.0.0.1:8000";
const id = "CON.F.US.MNQ.H27";
const contract = { name: "MNQH27", id, tick_size: 0.25, symbol_id: "F.US.MNQ", active_contract: true };
const mes = { ...contract, name:"MESH27", id:"CON.F.US.MES.H27", symbol_id:"F.US.MES" };

function readBars(file) {
  if (!file) return [];
  if (fs.statSync(file).size > 1024 * 1024) throw Error("Use a small de-identified OHLCV sample");
  const bars = JSON.parse(fs.readFileSync(file, "utf8"));
  if (!Array.isArray(bars) || !bars.length || bars.length > 2000 ||
      !bars.every(row => Array.isArray(row) && row.length === 5 && row.every(Number.isFinite) &&
        Math.min(...row) >= 0 && row[1] >= Math.max(row[0],row[2],row[3]) && row[2] <= Math.min(row[0],row[3]))) {
    throw Error("Expected chronological numeric [open, high, low, close, volume] rows only");
  }
  return bars;
}

function candles(params, sample) {
  const now = Date.now(), unit_number = Number(params.unit_number);
  const step = unit_number * (params.unit === "hour" ? 3600000 : 60000);
  const end = Math.floor(Date.parse(params.end)/step)*step;
  const rows = [];
  for (let i = Math.min(700, Number(params.limit)+1); i >= 0; i--) {
    const t = end-i*step;
    if (t < Date.parse(params.start) || (t+step > now && params.include_partial_bar !== "true")) continue;
    const isMes = params.contract_id === mes.id;
    const open = isMes ? 7303+Math.round((Math.sin(i/8.6)*6+Math.sin(i/2.7)*1.7-i*.07)*4)/4
      : 26143+Math.round((Math.sin(i/8)*13+Math.sin(i/3)*3-i*.18)*4)/4;
    const close = open+Math.round(Math.sin(i*6.85)*(isMes ? 7 : 16))/4;
    const bar = (params.contract_id === mes.id ? undefined : sample.at(-1-i)) ?? [open, Math.max(open,close)+2, Math.min(open,close)-2,
      close, Math.round(1500+1100*Math.sin(i*1.4))];
    rows.push({ id: null, contract_id: params.contract_id, symbol: params.symbol, unit: params.unit, unit_number,
      live: false, timestamp: new Date(t).toISOString(), open: bar[0], high: bar[1], low: bar[2], close: bar[3],
      volume: bar[4], is_partial: t+step > now, fetched_at: new Date(now).toISOString() });
  }
  return rows.slice(-Number(params.limit));
}

function options(status, scope) {
  const now = Date.now()/1000;
  const expiry = new Date().toISOString().slice(0,10);
  const series = [], walls = [], totals = { C: 0, P: 0 };
  for (const side of ["C","P"]) {
    for (let i = -15; i <= 15; i++) {
      const exposure = Math.round(120000000/(1+Math.abs(i-(side === "C" ? 1 : -2))));
      series.push({ side, strike: 630+i/4, price: 26145+Math.round(i*41.5)/4, volume: 700,
        oi: 12000, exposure, expiry, iv: .24, delta: .34, gamma: .002 });
      totals[side] += exposure;
    }
    series.filter(r => r.side === side).sort((a,b) => b.exposure-a.exposure).slice(0,5)
      .forEach((r,i) => walls.push({ ...r, rank: i+1, expirations: [expiry], strength: r.exposure/totals[side], quoted: now-4 }));
  }
  // After the close, same-day contracts are expired. A later expiration is not.
  const expired = status === "closed" && scope !== "next" ? { expired: true,
    reason: "Contracts expired at the close · chart levels hidden · try Next expiration" } : {};
  return { ...expired, series, dates: [expiry], scope: "today", status, server_time: now, expires: now+60,
    near_spot: { C: {expected:31,used:31}, P: {expected:31,used:31} },
    close: now+500, snapshot: { contract: id, qqq: 630, future: 26145, ratio: 41.5, qqq_at: now-2, future_at:now-2,
      available: now-1, oldest: now-5, net: totals.C-totals.P, totals, coverage: { webull: 45, C:31,P:31,used_C:31,used_P:31 }, walls,
      flip: { price: 26136, strike: 629.8 }, zero: { net: 100500000, share: .5 }, duration: 4,
      expirations: [expiry], regime: "balanced" } };
}

function contextFeed(status) {
  const now = Date.now()/1000;
  const stock = (symbol,i) => ({symbol, at:now-1, price:203+i, momentum:6-i, relative:9-i,
    divergent:i<6, above_vwap:i<5, high:i===0, low:false, buy:901, sell:613, volume:1802, volume_ratio:1.35});
  const moment = {at:now-18, up:6,down:1,covered:8,qqq:4.6,spx:"confirms",vix:"diverges",flow:380000};
  const day = new Date().toISOString().slice(0,10);
  const model = {status:"live",quoted:now-2,expires:now+28,contracts:90,iv:.213,iv_change:.002,oi_peaks:[],
    expirations:[{day,dte:0,calls:1500,puts:1400,net:29000000}],
    flow:{at:now-1,calls:155000,puts:13000,buy:0,sell:0,unknown:168000,large:1,repeated:0,near_wall:0,contracts:64,
      by_strike:[{strike:26125,premium:155000}],by_expiry:[{day,premium:168000}]}};
  const index = {...model,sources:{public:62,webull:28},paired:78};
  const cash = {spot_source:"cash",spot_at:now-.5};
  return {status:status === "live" ? "active" : "stale", server_time:now,at:now-.2, contract:id,
    vix_cash:{price:17.25,at:now-1},
    participation:{at:now-.2,market:id,mnq_age:3.4,session:"regular",covered:8,total:8,momentum:2.5,mnq_momentum:-3,up:6,down:1,flat:1,
      above_vwap:5,vwap_count:8,divergent:6,qqq:stock("QQQ",2),
      stocks:["NVDA","AAPL","MSFT","AMZN","GOOGL","META","AVGO","TSLA"].map(stock),
      event:{at:now-18,break_at:now-23,kind:"reclaim",side:"low",level:26131,extreme:26129.75,held:7,observed:8,
        alignment:"mnq-provider-v2",mnq_age:2,mnq_at:now-20,range_end:now-30,
        samples:Object.fromEntries(["NVDA","AAPL","MSFT","AMZN","GOOGL","META","AVGO","TSLA"].map(s=>[s,now-20])),
        qqq_held:true,divergent:true,absorption:false,before:{...moment,at:now-38,up:5,down:3},during:moment,after:{...moment,at:now-3,up:7}}},
    options:{NDX:{...index,...cash,spot:26113,basis:30,basis_at:now-.5,basis_expires:now+3.5,net:29000000,
        matched:{version:1,contracts:64,prior_at:now-60,expirations:[day],gamma_oi:3,previous_gamma_oi:3,net:20456663,change:0},
        walls:[{strike:26125,price:26155,side:"C",gamma_oi:52,exposure:350000000,oi:1100,overlap:["QQQ"]},
          {strike:26100,price:26130,side:"P",gamma_oi:32,exposure:212000000,oi:900,overlap:[]}],
        flip:{strike:26110,price:26140,overlap:[]}},
      SPX:{...index,...cash,spot:7298,flow:null,reaction:{side:"C",direction:"reject",strike:7300,at:now-3}},
      SPY:{...model,flow:null},QQQ:{...model,flow:{...model.flow,by_strike:[{strike:630,premium:168000}]}},
      VIX:{...index,flow:null,iv:.61,iv_change:-.008,expirations:[{day,dte:0,calls:8500,puts:9120,net:null,gamma_oi:-1642}]},
      comparison:{spx:"confirms",spy:"confirms",vix:"diverges"}},
    health:{stream:"subscribed",storage:"recording",premium:true,dropped:0,saved:811,gaps:1,
      public_index:{state:"polling",requests:420,errors:0,throttles:0,yielded:4,dropped:0,
        cash:{NDX:now-.5,SPX:now-.5},chains:{
          NDX:{visited:29,listed:29,at:now-1,rows:320},SPX:{visited:43,listed:54,at:now-2,rows:560},
          VIX:{visited:9,listed:9,at:now-3,rows:90}}},
      heartbeat:now-2,failed:0,rejected:0,cuts:0,omitted:2,workers:{listings:"ok",options:"ok",equities:"ok"},
      connections:{
        qqq:{state:"subscribed",since:now-900,heartbeat:now-2,quote:now-.4,tick:now-.6,dropped:0,failures:0,rejected:0,
          latency:{quote:{count:2620,late:0,last_ms:116,max_ms:478},tick:{count:6725,late:0,last_ms:105,max_ms:826}}},
        basket:{state:"polling",since:now-896,quote:now-.7,tick:now-.3,failures:0,rejected:0,
          latency:{quote:{count:14470,late:1,last_ms:206,max_ms:3104},tick:{count:36748,late:3,last_ms:231,max_ms:3682}}}},
      endpoints:{snapshots:{rpm:185,target:270,limit:300,errors:0,throttles:0,retry:0,status:"ok",last_ok:now-1},
        context_snapshots:{rpm:22,target:24,limit:300,errors:0,throttles:0,retry:0,status:"ok",last_ok:now-2}}}};
}

// Installed before the production bundle. Keep real readers, parsing, chart
// updates, unsubscribe behavior and reconnect UI, substituting only the bytes.
function marketStreams(apiOrigin) {
  const fallback = window.fetch;
  const paintText = CanvasRenderingContext2D.prototype.fillText;
  CanvasRenderingContext2D.prototype.fillText = function(text,...rest) {
    if (/^(Cached · Last seen|Live · Updated) /.test(text)) window.depthHint = text;
    return paintText.call(this,text,...rest);
  };
  window.fixtureStreams = new Map();
  window.fetch = async (url, init) => {
    const u = new URL(url instanceof Request ? url.url : url, location.href);
    if (u.origin !== apiOrigin || !/^\/api\/projectx\/market-(price|depth|trades)\/stream$/.test(u.pathname) ||
        (init?.method ?? "GET") !== "GET") return fallback(url, init);
    const contract_id = u.searchParams.get("contract_id");
    const center = contract_id.includes(".MES.") ? 7303 : 26143;
    const start_ms = Date.now()-90*60000;
    let timer, sequence = 0;
    const release = () => { clearInterval(timer); window.fixtureStreams.delete(timer); };
    const body = new ReadableStream({
      start(controller) {
        const send = (event, data) => controller.enqueue(new TextEncoder().encode(
          "event: "+event+"\ndata: "+JSON.stringify({ contract_id, ...data })+"\n\n"));
        const state = () => send("state", { state: window.offline ? "disconnected" : "connected" });
        state();
        timer = setInterval(() => {
          if (window.offline) return state();
          const timestamp = new Date().toISOString(), price = center+Math.round(3*Math.sin(++sequence*.35))*.25;
          if (u.pathname.includes("depth")) {
            const rows = side => Array.from({ length: 100 }, (_, i) => ({
              price: center+side*(i+(side<0 ? 0 : 1))*.25, size: 3+((i*77+234+30*side+sequence)%19)+(i===2 ? 22 : 0) }));
            send("snapshot", { sequence, timestamp, bids: rows(-1), asks: rows(1) });
            if (u.searchParams.get("resting") === "true") {
              const timestamp_ms = Date.parse(timestamp);
              const levels = side => [
                ...rows(side).map(r => [r.price, r.size, timestamp_ms, true]),
                ...(sequence === 1 ? Array.from({length:80}, (_, i) => [
                  center+side*(100+i+(side<0 ? 0 : 1))*.25, i%11 === 0 ? 42 : 6+i%14, start_ms+60000*i, false,
                ]) : []),
              ];
              send("resting", {start_ms, timestamp_ms, reset:sequence === 1, bids:levels(-1), asks:levels(1)});
            }
          } else if (u.pathname.includes("trades")) {
            send("trades", { dropped: 0, trades: [{ id: "trade"+sequence, timestamp, price, volume: sequence%21+1,
              side: sequence%3 ? "buy" : "sell" }] });
          } else send("price", { price, timestamp, symbol: u.searchParams.get("symbol") });
        }, 175);
        window.fixtureStreams.set(timer, contract_id+":"+u.pathname.split("/").at(-2));
        init?.signal?.addEventListener("abort", () => {
          if (window.fixtureStreams.has(timer)) { release(); controller.close(); }
        }, { once: true });
      },
      cancel: release,
    });
    return new Response(body, { headers: { "content-type": "text/event-stream" } });
  };
}

async function preview() {
  const { chromium } = require("playwright");
  const { values } = parseArgs({ options: { candles: { type: "string" }, dist: { type: "string" } } });
  const bars = readBars(values.candles);
  const folder = path.join(root, "tmp", "release-preview", String(Date.now()));
  fs.mkdirSync(folder, { recursive: true });
  const dist = values.dist ? path.resolve(values.dist) : path.join(folder, "dist");
  console.log("Preview evidence", folder);
  if (!values.dist) {
    for (const key of Object.keys(process.env)) if (key.startsWith("VITE_")) delete process.env[key];
    Object.assign(process.env, { VITE_API_BASE_URL: api, VITE_DEMO_MODE: "false", VITE_LOCAL_AUTH_ENABLED: "true" });
    process.chdir(frontend);
    const { build } = await import(pathToFileURL(require.resolve("vite", { paths: [frontend] })));
    execFileSync(process.execPath, ["node_modules/typescript/bin/tsc", "-b"], { stdio: "inherit" });
    await build({ envDir: false, build: { outDir: dist, emptyOutDir: false }, logLevel: "warn" });
  }
  const errors = [], captures = [], projections = [];
  let status = "live";
  let signal = {direction:"reject", side:"C", strike:731};
  const browser = await chromium.launch({ headless: true, args: ["--proxy-server=http://127.0.0.1:0", "--proxy-bypass-list=<-loopback>"] });
  try {
    const context = await browser.newContext({ serviceWorkers: "block", viewport: { width: 1920, height: 1080 } });
    await context.routeWebSocket("**/*", socket => { errors.push("Unexpected WebSocket"); return socket.close(); });
    await context.route("**/*", async route => {
      const request = route.request(), u = new URL(request.url()), p = u.pathname;
      const params = Object.fromEntries(u.searchParams);
      const json = data => route.fulfill({ json: data, headers: { "access-control-allow-origin": origin } });
      // Never continue, proxy, log headers or read a real session.
      if (u.origin === origin && request.method() === "GET") {
        const file = p.replace(/^\/(?:dashboard-builds\/[a-f0-9]{40}\/)?/, "");
        if (/^(?:assets\/[\w.-]+\.(?:js|css|woff2|png|svg)|topsignal\.svg)$/.test(file))
          return route.fulfill({ path: path.join(dist, file) });
        if (request.isNavigationRequest()) return route.fulfill({ path: path.join(dist, "index.html") });
      }
      if (u.origin === api) {
        if (p === "/auth/local/device" && request.method() === "POST")
          return json({ access_token: "fixture", user: { id: "fixture" }, expires_at: Date.now()/1000+3600 });
        if (request.method() === "GET") {
          if (p === "/auth/local/status") return json({ enabled: true, mode: "trusted_device" });
          if (p === "/auth/local/session") return json({ user: { id: "fixture" }, expires_at: Date.now()/1000+3600 });
          if (p.endsWith("/contracts/search")) return json([params.search_text === "MES" ? mes : contract]);
          if (p.endsWith("/candles")) return json(candles(params, bars));
          if (p.endsWith("/nasdaq-gex/terminal")) {
            if (params.contract === mes.id) errors.push("Nasdaq chain requested for MES");
            projections.push(params.detail);
            function chain(data) {
              if (params.detail !== "false") return json(data);
              const {series, ...summary} = data;
              return json({...summary, overlay:series.map(r=>
                [r.side,r.price,r.strike,r.expiry,r.oi,r.exposure,r.delivery])});
            }
            if (params.source === "nq") {
              const now = Date.now()/1000, day = new Date().toISOString().slice(0,10);
              const later = new Date(Date.now()+7*86400000).toISOString().slice(0,10);
              const series = [day,later].flatMap(expiry=>["C","P"].map(side=>({
                side,expiry,delivery:"NQH27",price:26150,strike:26150,oi:200,iv:.23,exposure:side==="C"?18000000:15000000,
              })));
              return chain({series,source:"NQ",trade_date:day,mode:"daily",basis_method:"Same delivery",
                as_of:now,valued_at:now-60,oi_oldest:now-86400,vol_oldest:now-86400,flips:[],major:[],reference:26145});
            }
            return chain(options(status, params.scope));
          }
          if (p.endsWith("/nasdaq-gex/terminal/context")) {
            if (params.contract !== id) errors.push("Context requested for unrelated contract");
            return json(contextFeed(status));
          }
          if (p.endsWith("/nasdaq-gex/terminal/spy")) {
            const now = Date.now()/1000;
            const feed = {status, contract:params.contract, server_time:now, expires:now+2.5};
            return json(params.contract === mes.id ?
              {...feed, available:now-2, spot:730.5, spot_at:now-.1, call:731, put:730} :
              {...feed, signal});
          }
          if (p === "/api/scanner") return json({ events: [], worker: "Running", sources: [
            {name:"Equity prices", status:"Live · Alpaca IEX (single exchange) · 0/8 eligible · Warm-up requires 21 regular minutes (earliest 09:51 ET)", success:Date.now()/1000}] });
          if (p === "/api/scanner/alerts") return json({cursor:0,events:[]});
          if (p.startsWith("/api/")) return json([]);
        }
      }
      errors.push("Blocked unexpected "+request.method()+" "+p);
      return route.abort();
    });
    await context.addInitScript(marketStreams, api);
    const page = await context.newPage();
    page.setDefaultTimeout(10000);
    page.on("pageerror", error => errors.push(error.message));
    page.on("console", message => { if (message.type() === "error") errors.push(message.text()); });
    async function capture(name) {
      await page.evaluate(() => document.fonts.ready);
      await page.screenshot({ path: path.join(folder, name+".png"), animations: "disabled" });
      const layout = await page.evaluate(() => ({
        width: innerWidth, height: innerHeight, scroll: document.documentElement.scrollWidth,
        panels: [...document.querySelectorAll(".tm-pane:not([hidden])")].map(p => [p.clientWidth,p.clientHeight]),
      }));
      captures.push({ name, ...layout });
      assert.ok(layout.scroll <= layout.width + 1, "Horizontal viewport overflow at "+name);
      assert.ok(layout.panels.length && layout.panels.every(([w,h]) => w > 0 && h > 0), "Collapsed panel at "+name);
      if (name.startsWith("paired-")) {
        const charts = await page.locator(".tm-pair-side").evaluateAll(nodes => nodes.map(node => {
          const plot = node.querySelector(".bot-chart-canvas").getBoundingClientRect();
          const readout = node.querySelector('[role=status][aria-atomic=true]').getBoundingClientRect();
          return {left:plot.left, top:plot.top, height:plot.height, readout:readout.bottom};
        }));
        assert.equal(charts.length, 2);
        assert.ok(charts.every(c => c.height > 150 && c.readout <= c.top+1), "Readout covers plot at "+name);
        if (layout.width > 980) {
          assert.ok(charts[0].left < charts[1].left && Math.abs(charts[0].top-charts[1].top) < 2, "Misaligned charts at "+name);
        } else assert.ok(charts[0].top < charts[1].top);
      }
    }
    await page.goto(origin+"/terminal");
    await page.locator(".tm-book .best").first().waitFor();
    await page.locator(".tm-level").filter({ hasText: "QQQ Call wall" }).first().waitFor();
    const spyCall = page.locator(".tm-level").filter({hasText: "SPY Call $731"});
    const spyPut = page.locator(".tm-level").filter({hasText: "SPY Put $730"});
    const qqqCall = page.locator(".tm-level").filter({hasText: "QQQ Call wall"}).first();
    const toggle = name => page.getByRole("button", {name: name+" walls", exact:true}).click();
    const indicator = page.getByRole("button", {name:"SPY observations"});
    const checkReaction = async text => {
      await indicator.and(page.getByTitle("Uncalibrated · "+text)).waitFor();
      assert.doesNotMatch(await indicator.innerText(), /rejected|reclaimed|confirmation/i);
    };
    await checkReaction("Call $731 rejected");
    assert.equal(await spyCall.count()+await spyPut.count(), 0);
    async function liveChart() {
      await page.keyboard.press("l");
      await page.waitForTimeout(1200);
    }
    await liveChart();
    for (const [width,height] of [[1366,768],[2560,1440],[3440,1440],[1920,1080]]) {
      await page.setViewportSize({ width, height });
      await page.waitForTimeout(350);
      await capture("terminal-"+width);
    }
    const legend = page.getByText("Faded depth · Cached", {exact:true});
    await legend.waitFor();
    assert.match(await page.locator(".tm-depth-key").first().innerText(), /Faded depth · Cached\s+up to \d+[ms]$/);
    for (const name of ["Footprint","Order Flow","Heatmap"]) {
      await page.getByRole("tab", {name,exact:true}).click();
      if (name === "Footprint") await page.getByText(/Observed Δ/).first().waitFor();
      if (name === "Order Flow") await page.getByText(/Observed delta range/).first().waitFor();
      await page.waitForTimeout(600);
      await capture(name.toLowerCase().replace(" ","-"));
    }
    await page.getByRole("tab", {name:"Options",exact:true}).click();
    if (!bars.length) {
      // On the deterministic MNQ fixture the lower quarter is beyond bid 100.
      const plot = await page.locator(".bot-chart-canvas canvas").evaluateAll(nodes => {
        const rects = nodes.map(node => node.getBoundingClientRect());
        return rects.sort((a,b) => b.width*b.height-a.width*a.height)[0].toJSON();
      });
      for (const [status, fraction] of [["Live",.35],["Cached",.83]]) {
        await page.mouse.move(plot.right-8,plot.top+plot.height*fraction);
        await page.waitForFunction(name => window.depthHint?.startsWith(name) && window.depthHint.endsWith(" ET"),status);
        await capture("depth-hover-"+status.toLowerCase());
      }
    }
    const layers = page.getByRole("button",{name:"Layers & appearance"});
    await layers.click();
    const settings = page.getByRole("dialog",{name:"Layers & appearance"});
    const opacity = settings.getByRole("slider",{name:"Cached liquidity opacity"});
    const cached = settings.getByRole("checkbox",{name:"Cached liquidity"});
    const vwapLine = settings.getByRole("checkbox",{name:"VWAP line",exact:true});
    const vwapLabel = settings.getByRole("checkbox",{name:"5m VWAP label",exact:true});
    await opacity.press("ArrowLeft");
    assert.equal(await opacity.inputValue(),"24");
    await capture("depth-settings");
    await cached.click();
    assert.ok(await opacity.isDisabled());
    await settings.getByRole("button",{name:"Close"}).click();
    await legend.waitFor({state:"detached"});
    await page.mouse.move(0,0);
    await capture("depth-live-only");
    await layers.click();
    await cached.click();
    await vwapLabel.uncheck();
    assert.ok(await vwapLine.isChecked());
    await settings.getByRole("button",{name:"Close"}).click();
    await legend.waitFor();
    await capture("vwap-line-only");
    await indicator.click();
    await qqqCall.waitFor();
    await page.reload();
    await qqqCall.waitFor();
    await legend.waitFor();
    await layers.click();
    assert.equal(await opacity.inputValue(),"24");
    assert.ok(await vwapLine.isChecked());
    assert.equal(await vwapLabel.isChecked(),false);
    await vwapLabel.check();
    await settings.getByRole("button",{name:"Close"}).click();
    assert.equal(await indicator.getAttribute("aria-pressed"), "false");
    await indicator.click();
    await toggle("QQQ");
    await qqqCall.waitFor({state:"detached"});
    await checkReaction("Call $731 rejected");
    await toggle("QQQ");
    const symbol = page.getByRole("combobox", {name:"Active contract"});
    await symbol.selectOption(mes.id);
    await qqqCall.waitFor({state:"detached"});
    await spyCall.waitFor();
    await spyPut.waitFor();
    assert.equal(await indicator.count(), 0);
    assert.match(await spyCall.innerText(), /7,308\.00/);
    await liveChart();
    await capture("spy-walls");
    await spyCall.click();
    await toggle("SPY");
    await spyCall.waitFor({state:"detached"});
    await spyPut.waitFor({state:"detached"});
    await toggle("SPY");
    await spyPut.waitFor();
    signal = {direction:"reclaim", side:"P", strike:730};
    await symbol.selectOption(id);
    await qqqCall.waitFor();
    await checkReaction("Put $730 reclaimed");
    assert.equal(await spyCall.count()+await spyPut.count(), 0);
    await liveChart();
    await capture("spy-reclaim");
    signal = undefined;
    await checkReaction("No recent reaction");
    await page.getByRole("tab", {name:"Context",exact:true}).click();
    const contextPanel = page.locator(".tm-context");
    await contextPanel.getByText("Breadth divergence",{exact:true}).waitFor();
    await contextPanel.getByText(/Cash VIX 17\.25/).waitFor();
    assert.doesNotMatch(await contextPanel.innerText(), /◆|rejected|reclaimed|confirms/i);
    const ndx = page.locator(".tm-level").filter({hasText:"NDX Call"});
    const event = page.locator(".tm-level").filter({hasText:"Low reclaim"});
    const overlays = async () => {
      await page.getByRole("button",{name:"Context visibility"}).click();
      const modal = page.getByRole("dialog",{name:"Context visibility"});
      await modal.getByRole("checkbox",{name:"NDX gamma"}).click();
      await modal.getByRole("checkbox",{name:"MNQ sweep markers"}).click();
      await modal.getByRole("button",{name:"Close"}).click();
    };
    assert.equal(await ndx.count()+await event.count(),0);
    await overlays();
    await ndx.waitFor();
    await event.waitFor();
    assert.match(await ndx.innerText(), /26,155\.00/);
    assert.doesNotMatch(await ndx.innerText(), /◆/);
    await capture("context");
    await page.setViewportSize({width:1366,height:768});
    await page.waitForTimeout(350);
    await capture("context-1366");
    await page.setViewportSize({width:1920,height:1080});
    for (const section of ["Stocks","Sweeps","Positioning","Flow","Health"]) {
      await contextPanel.getByRole("button",{name:section,exact:true}).click();
      await contextPanel.locator("tbody tr").first().waitFor();
      if (section === "Health") {
        const connections = contextPanel.getByRole("table",{name:"Webull connections"});
        assert.equal(await connections.locator("tbody tr").count(),2);
        await connections.getByText("polling",{exact:true}).waitFor();
        await contextPanel.getByRole("table",{name:"Webull endpoints"}).waitFor();
      }
      await capture("context-"+section.toLowerCase());
      if (section === "Positioning") {
        await contextPanel.getByText(/64 matched/).waitFor();
        await contextPanel.getByText("Public 62 · Webull 28").waitFor();
        await contextPanel.getByText(/Public cash 26,113/).waitFor();
        await contextPanel.getByRole("button",{name:"SPX",exact:true}).click();
        await contextPanel.getByText(/Public cash 7,298/).waitFor();
        await contextPanel.getByRole("button",{name:"VIX",exact:true}).click();
        await contextPanel.getByText("-1,642",{exact:true}).waitFor();
        assert.equal(await contextPanel.getByText("Net GEX").count(),0);
        await capture("context-vix");
      }
      if (section === "Health") {
        const coverage = contextPanel.getByRole("table",{name:"Public index coverage"});
        assert.equal(await coverage.locator("tbody tr").count(),3);
        await coverage.scrollIntoViewIfNeeded();
        await capture("context-public");
      }
    }
    status = "stale";
    await ndx.waitFor({state:"detached"});
    assert.equal(await event.count(),0);
    await contextPanel.getByRole("button",{name:"Overview",exact:true}).click();
    await contextPanel.getByText(/No fresh context/).waitFor();
    await overlays();
    status = "live";
    await page.getByRole("tab", { name: "GEX", exact: true }).click();
    await page.locator(".tm-strike").first().waitFor();
    await capture("gex");
    const source = page.getByRole("combobox",{name:"Options source"});
    await source.selectOption("compare");
    await page.getByText(/Different expiries · 1 shared/).nth(1).waitFor();
    await page.getByText(/Different expiries · 1 shared · net \$3M/).waitFor();
    await capture("matched-expiries");
    await source.selectOption("qqq");
    await qqqCall.waitFor();
    const divider = page.getByRole("separator", { name: "Chart width" });
    const before = await divider.getAttribute("aria-valuenow");
    await divider.press("ArrowLeft");
    const after = await divider.getAttribute("aria-valuenow");
    assert.notEqual(after, before);
    await page.getByRole("button", { name: /Measure price/ }).click();
    await page.getByText("Choose start", { exact: true }).waitFor();
    await page.keyboard.press("Escape");
    status = "stale";
    await page.reload();
    assert.equal(await divider.getAttribute("aria-valuenow"), after);
    await page.locator(".tm-source").getByText("Stale", { exact: true }).first().waitFor();
    await page.getByText("SPY · Unavailable").first().waitFor();
    assert.equal(await spyCall.count(), 0);
    await capture("stale");
    await page.evaluate(() => { window.offline = true; });
    await page.getByText(/disconnected|reconnecting/i).first().waitFor();
    await capture("disconnected");
    status = "live";
    await page.getByRole("link", { name: "Bot", exact: true }).click();
    await page.waitForURL("**/bot**");
    await page.getByRole("link", { name: "Terminal", exact: true }).click();
    await page.evaluate(() => { window.offline = false; });
    await page.locator(".tm-book .best").first().waitFor();
    await capture("recovered");
    status = "closed";
    await qqqCall.waitFor({state:"detached"});
    assert.equal(await page.locator(".tm-wall-prices button").count(), 0);
    await page.getByRole("tab", {name:"Options",exact:true}).click();
    await page.getByText(/Contracts expired at the close/).waitFor();
    await capture("closed-expired");
    const expiration = page.getByRole("combobox", {name:"Options expiration"});
    await expiration.selectOption("next");
    await page.locator(".tm-level > span").filter({hasText:/^QQQ Call wall · CLOSED [A-Z][a-z]{2} \d+$/}).first().waitFor();
    await liveChart();
    await capture("closed-next");
    await page.setViewportSize({width:1366,height:768});
    await page.waitForTimeout(350);
    await capture("closed-next-1366");
    await page.setViewportSize({width:1920,height:1080});
    await expiration.selectOption("auto");
    status = "live";
    await qqqCall.waitFor();
    signal = {direction:"reclaim", side:"P", strike:730};
    assert.ok(projections.includes("true"), "Visible analytics never requested detail");
    const pairedFrom = projections.length;
    await page.getByRole("button", {name:"MNQ + MES", exact:true}).click();
    const left = page.getByRole("region", {name:"MNQ chart"});
    const right = page.getByRole("region", {name:"MES chart"});
    const checkPair = async () => {
      await left.locator(".tm-wall-prices").filter({hasText:"26,155.50"}).waitFor();
      await right.locator(".tm-wall-prices").filter({hasText:"7,308.00"}).waitFor();
      await left.locator(".tm-price").filter({hasText:"26,14"}).waitFor();
      await right.locator(".tm-price").filter({hasText:"7,30"}).waitFor();
      await checkReaction("Put $730 reclaimed");
      await page.waitForFunction(() => window.fixtureStreams.size === 4);
      assert.deepEqual(await page.evaluate(() => [...window.fixtureStreams.values()].sort()),
        [id,mes.id].flatMap(c => [c+":market-price", c+":market-depth"]).sort());
    };
    await checkPair();
    await page.waitForTimeout(700);
    assert.equal(projections[pairedFrom], "false", "Paired chart requested full chain detail");
    await capture("paired-1920");
    await toggle("SPY");
    await right.locator(".tm-wall-prices button").first().waitFor({state:"detached"});
    await checkReaction("Put $730 reclaimed");
    await toggle("SPY");
    await left.getByRole("button", {name:"Show 1m candles"}).click();
    await right.locator('[aria-label="Show 1m candles"][aria-pressed=true]').waitFor();
    await page.reload();
    await checkPair();
    await left.locator('[aria-label="Show 1m candles"][aria-pressed=true]').waitFor();
    await page.setViewportSize({width:1366, height:768});
    await liveChart();
    await capture("paired-1366");
    await page.setViewportSize({width:760, height:1024});
    await page.waitForTimeout(500);
    await capture("paired-narrow");
    await page.setViewportSize({width:1920, height:1080});
    await page.getByRole("button", {name:"Single chart", exact:true}).click();
    await qqqCall.waitFor();
    await page.waitForFunction(() => window.fixtureStreams.size === 3);
    assert.deepEqual(await page.evaluate(() => [...window.fixtureStreams.values()].sort()),
      [id+":market-depth",id+":market-price",id+":market-trades"]);
    assert.equal(await symbol.inputValue(), id);
    await page.locator('[aria-label="Show 5m candles"][aria-pressed=true]').waitFor();
    await page.setViewportSize({ width:1366, height:768 });
    await page.goto(origin+"/scanner");
    await page.getByText(/single exchange.*eligible.*09:51 ET/).waitFor();
    await page.screenshot({path:path.join(folder,"scanner.png"), animations:"disabled"});
    assert.deepEqual(errors, []);
    console.log("Preview passed", captures.length, "captures");
  } finally {
    await browser.close();
    fs.writeFileSync(path.join(folder, "report.json"), JSON.stringify({ captures, errors }, null, 2));
  }
}

if (require.main === module) preview().catch(error => { console.error(error); process.exitCode = 1; });
module.exports = { readBars, candles };
