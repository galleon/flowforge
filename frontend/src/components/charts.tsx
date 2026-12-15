/* Small SVG charts for the Overview page: daily columns (stacked) or lines, and sparklines.
   Specs: thin marks (columns <= 24px, 4px rounded tops, 2px gaps between stacked parts; 2px lines,
   end dots r=4 with a surface ring), hairline grid, legend for 2+ series, crosshair tooltip listing
   every series, keyboard navigation, and a table view (the light palette needs it: some hues are
   under 3:1 on white). Colors come from CSS variables (--series-*, validated in both themes). */
import { useEffect, useMemo, useRef, useState } from "react";
import type { MetricUnit } from "../api";
import { cost, tokens } from "./ui";

export interface Series {
  key: string;
  label: string;
  color: string;
  values: (number | null)[];
}

// ----------------------------------------------------------------------------- values
export function formatValue(unit: MetricUnit, v: number | null | undefined, compact = false): string {
  if (v == null || Number.isNaN(v)) return "—";
  switch (unit) {
    case "ratio":
      return `${(v * 100).toFixed(v === 1 || v === 0 ? 0 : 1)}%`;
    case "seconds":
      if (v < 1) return `${Math.round(v * 1000)} ms`;
      if (v < 60) return `${v.toFixed(v < 10 ? 1 : 0)} s`;
      if (v < 3600) return `${(v / 60).toFixed(1)} min`;
      return `${(v / 3600).toFixed(1)} h`;
    case "tokens":
      return tokens(Math.round(v));
    case "usd":
      return compact && v >= 1000 ? `$${compactNumber(v)}` : cost(v);
    default:
      return compact || v >= 10_000 ? compactNumber(v) : Math.round(v).toLocaleString();
  }
}

function compactNumber(v: number): string {
  const a = Math.abs(v);
  if (a < 1000) return String(Math.round(v * 100) / 100);
  if (a < 1_000_000) return `${+(v / 1000).toFixed(a < 10_000 ? 1 : 0)}K`;
  if (a < 1_000_000_000) return `${+(v / 1_000_000).toFixed(1)}M`;
  return `${+(v / 1_000_000_000).toFixed(1)}B`;
}

/** An axis label: zero is "0", dollars get as many decimals as the step needs. */
function tickLabel(unit: MetricUnit, t: number, step: number): string {
  if (t === 0) return "0";
  if (unit === "usd" && t < 1000) return `$${t.toFixed(Math.max(0, Math.min(6, -Math.floor(Math.log10(step)))))}`;
  if (unit === "ratio") return `${+(t * 100).toFixed(1)}%`;
  return formatValue(unit, t, true);
}

function niceTicks(max: number, count = 4): number[] {
  if (!(max > 0)) return [0, 1];
  const raw = max / count;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw) ?? 10 * mag;
  const ticks = [];
  for (let t = 0; t <= max + step * 1e-9; t += step) ticks.push(+t.toPrecision(12));
  if (ticks[ticks.length - 1] < max) ticks.push(+(ticks[ticks.length - 1] + step).toPrecision(12));
  return ticks;
}

export function dayLabel(iso: string, long = false): string {
  const d = new Date(`${iso}T12:00:00`);
  return d.toLocaleDateString(undefined, long ? { weekday: "short", day: "numeric", month: "short", year: "numeric" }
    : { day: "numeric", month: "short" });
}

function useWidth<T extends HTMLElement>(): [React.RefObject<T | null>, number] {
  const ref = useRef<T>(null);
  const [w, setW] = useState(0);
  useEffect(() => {
    if (!ref.current) return;
    const ro = new ResizeObserver(([e]) => setW(Math.floor(e.contentRect.width)));
    ro.observe(ref.current);
    return () => ro.disconnect();
  }, []);
  return [ref, w];
}

// ------------------------------------------------------------------------------ chart
export function TimeChart({ days, series, unit, form, stacked, legend, height = 220 }: {
  days: string[]; series: Series[]; unit: MetricUnit; form: "columns" | "line"; stacked: boolean;
  /** Show the legend even for one series (a split that found one group). */
  legend?: boolean; height?: number;
}) {
  const [wrap, width] = useWidth<HTMLDivElement>();
  const [hover, setHover] = useState<number | null>(null);
  const n = days.length;
  const columns = form === "columns";
  const stack = columns && stacked;

  const maxY = useMemo(() => {
    let m = 0;
    for (let i = 0; i < n; i++) {
      if (stack) m = Math.max(m, series.reduce((s, se) => s + (se.values[i] ?? 0), 0));
      else for (const se of series) m = Math.max(m, se.values[i] ?? 0);
    }
    return m;
  }, [series, n, stack]);
  const ticks = niceTicks(maxY);
  const top = ticks[ticks.length - 1] || 1;
  const step = ticks[1] - ticks[0] || 1;
  const left = Math.max(...ticks.map((t) => tickLabel(unit, t, step).length)) * 6.5 + 10;
  const M = { top: 10, right: 8, bottom: 24, left };
  const plotW = Math.max(10, width - M.left - M.right);
  const plotH = height - M.top - M.bottom;
  const band = plotW / Math.max(1, n);
  const x = (i: number) => M.left + band * (i + 0.5);
  const y = (v: number) => M.top + plotH - (v / top) * plotH;
  const barW = Math.max(1, Math.min(24, band * 0.62, band - 2));
  const xTicks = useMemo(() => {
    const k = Math.max(1, Math.ceil(n / Math.max(2, Math.floor(plotW / 70))));
    const out = [];
    for (let i = 0; i < n; i += k) out.push(i);
    return out;
  }, [n, plotW]);

  const onMove = (e: React.PointerEvent<SVGRectElement>) => {
    const r = e.currentTarget.getBoundingClientRect();
    const i = Math.floor((e.clientX - r.left) / band);
    setHover(i >= 0 && i < n ? i : null);
  };
  const onKey = (e: React.KeyboardEvent) => {
    if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
      e.preventDefault();
      const d = e.key === "ArrowRight" ? 1 : -1;
      setHover((h) => Math.min(n - 1, Math.max(0, (h ?? (d > 0 ? -1 : n)) + d)));
    } else if (e.key === "Escape") setHover(null);
  };

  const total = (i: number) => series.reduce((s, se) => s + (se.values[i] ?? 0), 0);
  const lastWithData = (se: Series) => {
    for (let i = n - 1; i >= 0; i--) if (se.values[i] != null) return i;
    return -1;
  };

  return (
    <div className="chart" ref={wrap}>
      {(series.length > 1 || legend) && (
        <ul className="chart-legend">
          {series.map((s) => (
            <li key={s.key}><span className={columns ? "key-rect" : "key-line"} style={{ background: s.color }} />{s.label}</li>
          ))}
        </ul>
      )}
      {width > 0 && (
        <div className="chart-plot" style={{ height }}>
          <svg width={width} height={height} role="img" tabIndex={0} onKeyDown={onKey} onBlur={() => setHover(null)}
            aria-label={`${series.map((s) => s.label).join(", ")}: ${n} days, from ${dayLabel(days[0])} to ${dayLabel(days[n - 1])}. Arrow keys read each day.`}>
            {ticks.map((t) => (
              <g key={t}>
                <line className={t === 0 ? "axis" : "grid"} x1={M.left} x2={width - M.right} y1={y(t)} y2={y(t)} />
                <text className="tick" x={M.left - 8} y={y(t)} dy="0.32em" textAnchor="end">{tickLabel(unit, t, step)}</text>
              </g>
            ))}
            {xTicks.map((i) => (
              <text key={i} className="tick" x={x(i)} y={height - 6} textAnchor="middle">{dayLabel(days[i])}</text>
            ))}
            {columns && days.map((_, i) => {
              let base = 0;
              const parts = stack ? series : series.slice(0, 1);
              const drawn = parts.filter((s) => (s.values[i] ?? 0) > 0);
              return (
                <g key={i} opacity={hover == null || hover === i ? 1 : 0.55}>
                  {drawn.map((s, j) => {
                    const v = s.values[i] ?? 0;
                    const y0 = y(base), y1 = y(base + v);
                    base += v;
                    const isTop = j === drawn.length - 1;
                    const h = Math.max(0, y0 - y1 - (j > 0 ? 2 : 0));  // 2px surface gap between stacked parts
                    if (h < 0.5) return null;
                    const bx = x(i) - barW / 2, by = y0 - (j > 0 ? 2 : 0) - h;
                    const r = isTop ? Math.min(4, barW / 2, h) : 0;
                    return <path key={s.key} fill={s.color} d={roundedTop(bx, by, barW, h, r)} />;
                  })}
                </g>
              );
            })}
            {!columns && series.map((s) => {
              const d = linePath(s.values, x, y);
              const end = lastWithData(s);
              return (
                <g key={s.key}>
                  <path d={d} fill="none" stroke={s.color} strokeWidth={2} strokeLinejoin="round" strokeLinecap="round" />
                  {end >= 0 && <circle cx={x(end)} cy={y(s.values[end]!)} r={4} fill={s.color} className="ring" />}
                </g>
              );
            })}
            {hover != null && (
              <g pointerEvents="none">
                <line className="crosshair" x1={x(hover)} x2={x(hover)} y1={M.top} y2={M.top + plotH} />
                {!columns && series.map((s) => s.values[hover] != null && (
                  <circle key={s.key} cx={x(hover)} cy={y(s.values[hover]!)} r={4} fill={s.color} className="ring" />
                ))}
              </g>
            )}
            <rect x={M.left} y={M.top} width={plotW} height={plotH} fill="transparent"
              onPointerMove={onMove} onPointerLeave={() => setHover(null)} />
          </svg>
          {hover != null && (
            <div className="chart-tip" style={tipPosition(x(hover), width)}>
              <div className="tip-day">{dayLabel(days[hover], true)}</div>
              {series.map((s) => (
                <div key={s.key} className="tip-row">
                  <span className="key-line" style={{ background: s.color }} />
                  <strong>{formatValue(unit, s.values[hover])}</strong>
                  <span>{s.label}</span>
                </div>
              ))}
              {stack && series.length > 1 && (
                <div className="tip-row tip-total"><span /><strong>{formatValue(unit, total(hover))}</strong><span>Total</span></div>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function tipPosition(px: number, width: number): React.CSSProperties {
  return px > width * 0.6 ? { right: width - px + 12, top: 8 } : { left: px + 12, top: 8 };
}

function roundedTop(x: number, y: number, w: number, h: number, r: number): string {
  if (r <= 0) return `M${x},${y}h${w}v${h}h${-w}z`;
  return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}z`;
}

function linePath(values: (number | null)[], x: (i: number) => number, y: (v: number) => number): string {
  let d = "", pen = false;
  values.forEach((v, i) => {
    if (v == null) { pen = false; return; }
    d += `${pen ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`;
    pen = true;
  });
  return d;
}

/** The chart's data as a table: days down, series across. */
export function ChartTable({ days, series, unit, stacked }: { days: string[]; series: Series[]; unit: MetricUnit; stacked: boolean }) {
  return (
    <div className="chart-table">
      <table>
        <thead><tr><th>Day</th>{series.map((s) => <th key={s.key} className="num">{s.label}</th>)}{stacked && series.length > 1 && <th className="num">Total</th>}</tr></thead>
        <tbody>
          {days.map((d, i) => (
            <tr key={d}>
              <td>{dayLabel(d)}</td>
              {series.map((s) => <td key={s.key} className="num">{formatValue(unit, s.values[i])}</td>)}
              {stacked && series.length > 1 && <td className="num">{formatValue(unit, series.reduce((a, s) => a + (s.values[i] ?? 0), 0))}</td>}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** A 2px trend line in the de-emphasis ink, the last point marked in the accent. */
export function Sparkline({ values, height = 32 }: { values: (number | null)[]; height?: number }) {
  const [wrap, width] = useWidth<HTMLDivElement>();
  const n = values.length;
  const max = Math.max(0, ...values.map((v) => v ?? 0)) || 1;
  const x = (i: number) => 4 + (i / Math.max(1, n - 1)) * (width - 8);
  const y = (v: number) => 4 + (height - 8) * (1 - v / max);
  let last = -1;
  for (let i = n - 1; i >= 0; i--) if (values[i] != null) { last = i; break; }
  const points = values.filter((v) => v != null).length;
  return (
    <div className="sparkline" ref={wrap} aria-hidden="true">
      {width > 0 && points > 1 && (
        <svg width={width} height={height}>
          <path d={linePath(values, x, y)} fill="none" stroke="var(--viz-muted)" strokeWidth={2} strokeLinejoin="round" strokeLinecap="round" />
          {last >= 0 && <circle cx={x(last)} cy={y(values[last]!)} r={4} fill="var(--series-1)" className="ring" />}
        </svg>
      )}
    </div>
  );
}
