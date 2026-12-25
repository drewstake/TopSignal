import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { streamProjectXMarketTrades } from "../../lib/api";
import { FootprintBook, type FootprintCandle, type FootprintVolume } from "./footprint";
import "./FootprintPanel.css";

const time = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
const day = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", month: "short", day: "numeric" });
const price = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const size = new Intl.NumberFormat("en-US");
const signed = new Intl.NumberFormat("en-US", { signDisplay: "exceptZero" });
const stamp = (start: number) => `${day.format(start)} · ${time.format(start)} ET`;
const deltaClass = (v: FootprintVolume) => v.buy > v.sell ? "fp-positive" : v.buy < v.sell ? "fp-negative" : "";
const statusText = {
  reconnecting: "Connecting to ProjectX", connected: "Feed connected", disconnected: "Feed interrupted",
  market_closed: "Market closed", unavailable: "Trade feed unavailable",
};

// Rows have a fixed pixel height independent of horizontal chart zoom.
const ROW_HEIGHT = 25;
function usePriceRows(ticks: number[]) {
  const [scroll, setScroll] = useState(0);
  const first = Math.min(Math.max(0, ticks.length - 20), Math.max(0, Math.floor(scroll / ROW_HEIGHT) - 4));
  const end = Math.min(ticks.length, first + 24);
  return { visible: ticks.slice(first, end), top: first * ROW_HEIGHT, bottom: (ticks.length - end) * ROW_HEIGHT, setScroll };
}

function Spacer({ height, columns }: { height: number; columns: number }) {
  return height ? <tr aria-hidden="true"><td colSpan={columns} style={{ height, padding: 0, border: 0 }} /></tr> : null;
}

function Grid({ book, candles, selected, onSelect, zoom }: {
  book: FootprintBook; candles: FootprintCandle[]; selected: number; onSelect: (start: number) => void; zoom: number;
}) {
  const area = useRef<HTMLDivElement>(null);
  const levelRevision = book.levelRevision;
  const ticks = useMemo(() => {
    const values = new Set<number>();
    for (const c of book.candles.values()) for (const tick of c.levels.keys()) values.add(tick);
    return Array.from(values).sort((a, b) => b - a);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [book, levelRevision]);
  const rows = usePriceRows(ticks);
  const latest = candles.at(-1)?.start;
  useLayoutEffect(() => {
    if (area.current && selected === latest) area.current.scrollLeft = area.current.scrollWidth;
  }, [selected, latest, zoom]);

  return <div className="fp-scroll fp-grid" ref={area} onScroll={e => rows.setScroll(e.currentTarget.scrollTop)}
    tabIndex={0} aria-label="Footprint chart scroll area">
    <table aria-label="Footprint candles by price" data-zoom={zoom}>
      <thead><tr><th scope="col">Price</th>{candles.map(c =>
        <th key={c.start} scope="col" className={c.start === selected ? "fp-selected" : ""}>
          <button type="button" aria-pressed={c.start === selected} aria-label={`Inspect ${stamp(c.start)} candle`}
            title={stamp(c.start)} onClick={() => onSelect(c.start)}>
            {book.intervalMs >= 86400000 ? day.format(c.start) : time.format(c.start)}{book.partial(c) && <span title="Partial coverage"> *</span>}
          </button>
          <div className="fp-three fp-labels"><span>Sell</span><span>Buy</span><span>Δ</span></div>
        </th>)}</tr></thead>
      <tbody><Spacer columns={candles.length + 1} height={rows.top} />
        {rows.visible.map(tick => <tr key={tick}><th scope="row">{price.format(tick / 4)}</th>
          {candles.map(c => {
            const v = c.levels.get(tick);
            return <td key={c.start} className={c.start === selected ? "fp-selected" : ""}>
              {v && <div className={`fp-three fp-cell ${deltaClass(v)}`}><span>{size.format(v.sell)}</span>
                <span>{size.format(v.buy)}</span><strong>{signed.format(v.buy - v.sell)}</strong></div>}
            </td>;
          })}</tr>)}
        <Spacer columns={candles.length + 1} height={rows.bottom} />
      </tbody>
    </table>
  </div>;
}

function CandleDetail({ candle }: { candle: FootprintCandle }) {
  const count = candle.levels.size;
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const ticks = useMemo(() => Array.from(candle.levels.keys()).sort((a, b) => b - a), [candle, count]);
  const rows = usePriceRows(ticks);
  return <div className="fp-scroll fp-detail" onScroll={e => rows.setScroll(e.currentTarget.scrollTop)}
    tabIndex={0} aria-label="Selected candle scroll area">
    <table aria-label="Selected candle footprint"><thead><tr>
      {["Price", "Sell", "Buy", "Delta", "Unknown"].map(label => <th scope="col" key={label}>{label}</th>)}
    </tr></thead><tbody>
      <Spacer columns={5} height={rows.top} />
      {rows.visible.map(tick => {
        const v = candle.levels.get(tick)!;
        return <tr key={tick}><th scope="row">{price.format(tick / 4)}</th><td>{size.format(v.sell)}</td>
          <td>{size.format(v.buy)}</td><td className={deltaClass(v)}>{signed.format(v.buy - v.sell)}</td>
          <td>{size.format(v.unknown)}</td></tr>;
      })}
      <Spacer columns={5} height={rows.bottom} />
    </tbody><tfoot><tr><th scope="row">Total</th><td>{size.format(candle.sell)}</td><td>{size.format(candle.buy)}</td>
      <td className={deltaClass(candle)}>{signed.format(candle.buy - candle.sell)}</td><td>{size.format(candle.unknown)}</td>
    </tr></tfoot></table>
  </div>;
}

interface Props {
  tradeStream?: typeof streamProjectXMarketTrades;
  contract: string;
  intervalMs: number;
  label: string;
  active: boolean;
  streamsEnabled: boolean;
  marketOpen: boolean;
}

export function FootprintPanel({ contract, intervalMs, label, active, streamsEnabled, marketOpen, tradeStream = streamProjectXMarketTrades }: Props) {
  const book = useMemo(() => new FootprintBook(contract, intervalMs), [contract, intervalMs]);
  const [revision, setRevision] = useState(0);
  const [clockBucket, setClockBucket] = useState(() => book.bucket(Date.now()));
  const [pinned, setPinned] = useState<number | null>(null);
  const [zoom, setZoom] = useState(1);

  useEffect(() => {
    if (!active || !streamsEnabled) return;
    let closed = false;
    const stop = tradeStream(contract, {
      onTrades: batch => { if (!closed) book.add(batch, Date.now()); },
      onState: state => {
        if (!closed && state.contract_id === contract) {
          book.setState(state.state, state.observed_at_ms ?? Date.now(),
            state.state === "disconnected" && state.observed_at_ms === undefined);
        }
      },
    });
    const refresh = window.setInterval(() => {
      setRevision(book.revision);
      setClockBucket(book.bucket(Date.now()));
    }, 250);
    return () => {
      closed = true;
      stop();
      window.clearInterval(refresh);
      book.setState("disconnected", Date.now());
    };
  }, [book, contract, active, streamsEnabled, tradeStream]);

  // Mutations stay in the book until the next batched paint.
  const candles = useMemo(() => Array.from(book.candles.values()).sort((a, b) => a.start - b.start),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [book, revision]);
  if (!active) return null;
  const candle = (pinned !== null && book.candles.get(pinned)) || candles.at(-1);
  const status = !marketOpen ? "Market closed" : !streamsEnabled ? "Collection paused" : statusText[book.state];
  const symbol = contract.includes(".MNQ.") ? "MNQ" : "NQ";
  return <section className="fp-panel" aria-label={symbol+" footprint chart"}>
    <div className="fp-heading"><div><h3>Footprint <span>{contract} · {label}</span></h3>
      <p>ProjectX-reported buy/sell volume</p></div><span className="fp-status">{status}</span></div>
    {candle ? <div className="fp-layout">
      <div className="fp-overview"><div className="fp-tools"><span>Recent candles · ET</span>
        <div><button type="button" aria-label="Zoom footprint out" disabled={zoom === 0} onClick={() => setZoom(zoom - 1)}>−</button>
          <button type="button" aria-label="Zoom footprint in" disabled={zoom === 2} onClick={() => setZoom(zoom + 1)}>+</button></div></div>
        <Grid book={book} candles={candles} selected={candle.start} onSelect={setPinned} zoom={zoom} />
      </div>
      <div className="fp-inspector"><div className="fp-tools">
        <select aria-label="Inspect footprint candle" value={pinned !== null && book.candles.has(pinned) ? pinned : "latest"}
          onChange={e => setPinned(e.target.value === "latest" ? null : Number(e.target.value))}>
          <option value="latest">Follow latest candle</option>
          {[...candles].reverse().map(c => <option key={c.start} value={c.start}>{stamp(c.start)}</option>)}
        </select><span>Contracts</span></div>
        <div className="fp-caption"><strong>{stamp(candle.start)}</strong>
          <span>{marketOpen && candle.start === clockBucket ? "Forming" : "Closed"}</span>
          {book.partial(candle) && <span className="fp-partial" title={candle.limited ? "Price level limit reached."
            : "Collection began after the candle opened, was interrupted, or missed prints."}>Partial</span>}
        </div>
        <div className="fp-caption">Observed Δ {candle.buy-candle.sell-candle.unknown} to {candle.buy-candle.sell+candle.unknown}
          {book.partial(candle) && <span className="fp-partial">Missing prints · unbounded</span>}</div>
        <CandleDetail key={candle.start} candle={candle} />
      </div>
    </div> : <div className="fp-empty">{marketOpen ? `Waiting for the first ${symbol} trade.` : `Footprint collection resumes when ${symbol} reopens.`}</div>}
  </section>;
}
