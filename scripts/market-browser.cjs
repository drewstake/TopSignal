// Load the production parser and ladder into isolated Chromium. No dev server or user profile.
const {chromium} = require("playwright");
const esbuild = require(require.resolve("esbuild",{ paths:[require("path").resolve("frontend")] }));
const path = require("path");

async function measure(url, desks, revisions) {
  if (!/^ws:\/\/127\.0\.0\.1:\d+\/[a-f0-9]+$/.test(url)) throw Error("Expected private loopback fixture");
  const result = await esbuild.build({
    stdin: { contents: `
      import {OrderBookStore} from "./src/pages/bot/orderBook";
      import {parseProjectXMarketDepthSseFrame as parse} from "./src/lib/api";
      import * as market from "./src/pages/terminal/market";
      window.fixture = {OrderBookStore,parse,market};`,
      resolveDir:path.resolve("frontend") },
    bundle:true,write:false,define:{"import.meta.env":"{}", "process.env.NODE_ENV":'"production"'},
  });
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext();
    await context.route("**/*", route=>route.abort());
    // One visible page, simultaneous workspaces. Background tabs would throttle rAF.
    const page = await context.newPage();
    const origin = new URL(url.replace("ws:", "http:")).origin;
    await page.route(origin+"/", route=>route.continue());
    await page.goto(origin+"/");
    page.on("pageerror", error=>console.error(error.message));
    await page.addScriptTag({content:result.outputFiles[0].text});
    await page.evaluate(async ({url,desks,revisions})=>{
      const {OrderBookStore,parse,market}=window.fixture;
      await Promise.all(Array.from({length:desks},(_,index)=>new Promise((resolve,reject)=>{
        const id="CON.F.US.MNQ.H27", socket=new WebSocket(url+"/"+index);
        const clock=()=>performance.now();
        const store=new OrderBookStore(id,10,250);
        store.setConnectionState({contract_id:id,state:"connected"});
        store.applySnapshot({contract_id:id, sequence:0, timestamp:null, bids:[], asks:[], reset:true});
        const out=document.body.appendChild(document.createElement("pre"));
        const paints=[], checkpoints=[], costs=[];
        let samples=0;
        let start=0, offset=0, bound=Infinity, pings=0, seq=0, pending=[], last, invalid=0, renders=0;
        function ping(){ start=clock(); socket.send("clock"); }
        socket.onopen=ping;
        socket.onerror=()=>reject(Error("fixture socket"));
        socket.onmessage=event=>{
          try {
            const msg=JSON.parse(event.data);
            if(msg.time !== undefined){
              const end=clock(), half=(end-start)/2;
              if(half<bound){ offset=msg.time-start-half; bound=half; }
              if(++pings<12) return ping();
              socket.send("ready");
              return;
            }
            if(msg.stop){
              clearInterval(timer);
              render();
              requestAnimationFrame(()=>requestAnimationFrame(()=>{
                const book=store.getLiquiditySnapshot(last);
                socket.send(JSON.stringify({seq,paints,invalid,bound,checkpoints,book,costs,renders,samples,
                  heap:performance.memory?.usedJSHeapSize, browser:navigator.userAgent}));
                resolve();
              }));
              return;
            }
            for(const wire of msg.wire.trim().split("\n\n")){
              const entry=parse(wire);
              if (!entry) throw Error("malformed fixture frame");
              const {data,event:kind}=entry;
              if (data.sequence!==seq+1) invalid++;
              seq=data.sequence;
              if(kind==="snapshot"){
                if(!store.applySnapshot(data)) invalid++;
              } else if(kind!=="update"||!store.applyUpdate(data)) invalid++;
              last=Date.parse(data.timestamp);
              if(seq%128===0) {
                const book=store.getLiquiditySnapshot(last);
                checkpoints.push([seq,book?.bids,book?.asks]);
              }
            }
            pending.push(...msg.receipts);
            if(index===desks-1 && msg.slow){
              // One deliberate 35 ms main-thread stall in the news burst.
              const until=clock()+35;
              while(clock()<until) { /* synthetic slow viewer */ }
            }
          }catch(error){reject(error);}
        };
        let previous={book:null,status:"Connecting",changes:new Map(),removed:0};
        function render(){
          const before=clock();
          const depth=revisions ? market.depthFrame(store,previous) : market.observeDepth(store,previous.book);
          samples++;
          costs.push(clock()-before);
          if (depth.book && depth!==previous){
            out.textContent=JSON.stringify([seq,depth.book.bids.slice(0,10),depth.book.asks.slice(0,10)]);
            renders++;
          }
          previous=depth;
          if (!pending.length) return;
          const received=pending; pending=[];
          // The second animation frame bounds the preceding DOM paint opportunity.
          requestAnimationFrame(()=>requestAnimationFrame(()=>{
            const painted=clock()+offset;
            for (const at of received) paints.push(painted-at);
          }));
        }
        const timer=setInterval(render,200);
      })));
    },{url,desks,revisions});
  } finally {await browser.close();}
}
measure(process.argv[2],Number(process.argv[3]),process.argv[4]==="revision").catch(e=>{console.error(e);process.exitCode=1});
