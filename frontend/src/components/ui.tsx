import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react";
import type { Mode, Usage } from "../api";

// ------------------------------------------------------------------------- badges
export function ModeBadge({ mode }: { mode: Mode }) {
  return <span className={`badge ${mode}`}>{mode}</span>;
}

const STATUS_CLASS: Record<string, string> = {
  succeeded: "ok", failed: "err", cancelled: "warn", retrying: "warn", running: "accent", waiting: "warn", queued: "",
  approved: "ok", rejected: "err", expired: "warn", pending: "", skipped: "",
};

export function StatusBadge({ status, attempt }: { status: string; attempt?: number }) {
  return (
    <span className={`badge ${STATUS_CLASS[status] ?? ""} ${status === "running" ? "pulse" : ""}`}>
      {status}{attempt && attempt > 1 ? ` · try ${attempt}` : ""}
    </span>
  );
}

export function duration(start: string | null | undefined, end: string | null | undefined): string {
  if (!start) return "—";
  const ms = (end ? new Date(end).getTime() : Date.now()) - new Date(start).getTime();
  if (ms < 1000) return `${ms} ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)} s`;
  const m = Math.floor(ms / 60_000);
  return m < 60 ? `${m} min ${Math.round((ms % 60_000) / 1000)} s` : `${Math.floor(m / 60)} h ${m % 60} min`;
}

/** 1234 -> "1.2k", 2_500_000 -> "2.5M". */
export function tokens(n: number): string {
  if (n < 1000) return String(n);
  if (n < 1_000_000) return `${(n / 1000).toFixed(n < 10_000 ? 1 : 0)}k`;
  return `${(n / 1_000_000).toFixed(1)}M`;
}

/** USD, with enough digits for small amounts: "$0.0031", "$1.24". */
export function cost(usd: number): string {
  if (usd === 0) return "$0";
  if (usd < 0.01) return `$${usd.toPrecision(2)}`;
  return `$${usd.toFixed(usd < 100 ? 2 : 0)}`;
}

function usageTitle(u: Usage): string {
  const parts = [`${u.calls} model call${u.calls === 1 ? "" : "s"}`, `${u.input_tokens.toLocaleString()} input tokens`,
    `${u.output_tokens.toLocaleString()} output tokens`];
  if (u.cache_read_tokens) parts.push(`${u.cache_read_tokens.toLocaleString()} read from cache`);
  if (u.cache_write_tokens) parts.push(`${u.cache_write_tokens.toLocaleString()} written to cache`);
  if (u.unpriced) parts.push("some calls have no known price: set them on the Models page");
  return parts.join(" · ");
}

/** Tokens and cost in one short line, e.g. "3.4k tok · $0.012". */
export function UsageText({ usage, empty = "—" }: { usage?: Usage | null; empty?: string }) {
  if (!usage) return <span className="faint">{empty}</span>;
  const all = usage.input_tokens + usage.output_tokens + usage.cache_read_tokens + usage.cache_write_tokens;
  const priced = usage.cost_usd > 0 || !usage.unpriced;
  return (
    <span className="usage-text" title={usageTitle(usage)}>
      {tokens(all)} tok{priced && <> · {cost(usage.cost_usd)}{usage.unpriced && "+"}</>}
    </span>
  );
}

export function HealthDot({ health }: { health: string | null }) {
  const label = health === "ok" ? "healthy" : health === "down" ? "unreachable" : "not checked";
  return <span className={`dot ${health ?? ""}`} title={label} aria-label={label} />;
}

export function JsonView({ value }: { value: unknown }) {
  return <pre className="json">{JSON.stringify(value, null, 2)}</pre>;
}

export function ErrorText({ error }: { error: unknown }) {
  if (!error) return null;
  return <p className="error-text small-text">{error instanceof Error ? error.message : String(error)}</p>;
}

export function Empty({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className="panel empty">
      <strong>{title}</strong>
      {children}
    </div>
  );
}

export function timeAgo(iso: string | null | undefined): string {
  if (!iso) return "never";
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return new Date(iso).toLocaleDateString();
}

// ------------------------------------------------------------------------- dialog
export function Dialog(props: {
  title: string;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  wide?: boolean;
}) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && props.onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [props.onClose]);
  return (
    <div className="backdrop" onMouseDown={(e) => e.target === e.currentTarget && props.onClose()}>
      <div className="panel dialog" role="dialog" aria-label={props.title} style={props.wide ? { width: "min(760px, 100%)" } : undefined}>
        <div className="panel-head">
          <h2>{props.title}</h2>
          <span className="spacer" />
          <button className="ghost icon" onClick={props.onClose} aria-label="Close">
            <Icon name="x" />
          </button>
        </div>
        <div className="panel-body">{props.children}</div>
        {props.footer && <div className="dialog-foot">{props.footer}</div>}
      </div>
    </div>
  );
}

// ------------------------------------------------------------------------- toasts
export interface ToastOptions {
  /** A button in the toast (it closes the toast too). */
  action?: { label: string; onClick: () => void };
  /** How long it stays, in ms (default: 3 s, errors 7 s). */
  ms?: number;
  /** A heading above the text. */
  title?: string;
}
interface Toast extends ToastOptions {
  id: number;
  text: string;
  kind: "info" | "error";
}
type Push = (text: string, kind?: Toast["kind"], options?: ToastOptions) => void;
const ToastCtx = createContext<Push>(() => {});
export const useToast = () => useContext(ToastCtx);

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([]);
  const close = useCallback((id: number) => setToasts((t) => t.filter((x) => x.id !== id)), []);
  const push = useCallback<Push>((text, kind = "info", options = {}) => {
    const id = Math.random();
    setToasts((t) => [...t, { id, text, kind, ...options }]);
    setTimeout(() => close(id), options.ms ?? (kind === "error" ? 7000 : 3000));
  }, [close]);
  return (
    <ToastCtx.Provider value={push}>
      {children}
      <div className="toast-wrap" role="status">
        {toasts.map((t) => (
          <div key={t.id} className={`toast ${t.kind} ${t.action || t.title ? "rich" : ""}`}>
            {t.title && <strong className="toast-title">{t.title}</strong>}
            <span>{t.text}</span>
            {t.action && (
              <div className="toast-actions">
                <button className="small" onClick={() => { close(t.id); t.action!.onClick(); }}>{t.action.label}</button>
                <button className="small ghost" onClick={() => close(t.id)}>Dismiss</button>
              </div>
            )}
          </div>
        ))}
      </div>
    </ToastCtx.Provider>
  );
}

// -------------------------------------------------------------------------- icons
const PATHS: Record<string, string> = {
  services: "M4 5h16v5H4zM4 14h16v5H4zM7.5 7.5h.01M7.5 16.5h.01",
  workflows: "M6 4a2 2 0 1 0 0 4 2 2 0 0 0 0-4zM18 16a2 2 0 1 0 0 4 2 2 0 0 0 0-4zM6 8v3a3 3 0 0 0 3 3h6a3 3 0 0 1 3 3",
  users: "M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM2 21a7 7 0 0 1 14 0M16 3.5a4 4 0 0 1 0 7.5M22 21a7 7 0 0 0-4-6.3",
  account: "M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8zM4 21a8 8 0 0 1 16 0",
  logout: "M15 4h4v16h-4M10 8l-4 4 4 4M6 12h11",
  plus: "M12 5v14M5 12h14",
  x: "M6 6l12 12M18 6L6 18",
  play: "M7 5l12 7-12 7z",
  stop: "M6 6h12v12H6z",
  refresh: "M20 11a8 8 0 1 0-2.3 5.7M20 4v7h-7",
  heart: "M12 20s-7-4.4-7-10a4 4 0 0 1 7-2.6A4 4 0 0 1 19 10c0 5.6-7 10-7 10z",
  trash: "M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3",
  save: "M5 4h11l3 3v13H5zM8 4v5h7V4M8 14h8v6H8z",
  upload: "M12 16V4M7 9l5-5 5 5M5 20h14",
  history: "M3 12a9 9 0 1 0 3-6.7L3 8M3 3v5h5M12 7v5l3 2",
  check: "M5 12l5 5 9-10",
  inbox: "M4 13h4l2 3h4l2-3h4M4 13l2.5-8h11l2.5 8v6H4z",
  bell: "M6 16v-5a6 6 0 0 1 12 0v5l2 2H4zM10 20.5a2 2 0 0 0 4 0",
  alert: "M12 8v5M12 16.5h.01M10.3 3.9L2 18a2 2 0 0 0 1.7 3h16.6A2 2 0 0 0 22 18L13.7 3.9a2 2 0 0 0-3.4 0z",
  link: "M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1",
  eye: "M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12zM12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z",
  file: "M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8zM14 3v5h5",
  download: "M12 4v12M7 11l5 5 5-5M5 20h14",
  runs: "M5 4l14 8-14 8zM5 4v16",
  clock: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM12 7v5l3 2",
  chevron: "M9 6l6 6-6 6",
  instances: "M4 6h16M4 12h16M4 18h10M18 16l2 2-2 2",
  key: "M15 7a4 4 0 1 1-3.9 4.9L4 19v2h3v-2h2v-2h2l1.1-1.1A4 4 0 0 1 15 7zm1 2h.01",
  sliders: "M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0M14 4v4M8 10v4M16 16v4",
  grid: "M4 4h7v7H4zM13 4h7v7h-7zM4 13h7v7H4zM13 13h7v7h-7z",
  database: "M4 6c0-1.7 3.6-3 8-3s8 1.3 8 3-3.6 3-8 3-8-1.3-8-3zM4 6v12c0 1.7 3.6 3 8 3s8-1.3 8-3V6M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3",
  chat: "M4 5h16v11H10l-6 4z",
  mic: "M9 5a3 3 0 0 1 6 0v6a3 3 0 0 1-6 0zM5 10v1a7 7 0 0 0 14 0v-1M12 18v4M9 22h6",
  send: "M4 12l16-8-6 16-2.5-5.5zM11.5 14.5L20 4",
  pencil: "M4 20h4L19 9l-4-4L4 16zM13.5 6.5l4 4",
  paperclip: "M20 11.5l-8.2 8.2a5 5 0 0 1-7.1-7.1l8.5-8.5a3.3 3.3 0 0 1 4.7 4.7l-8.5 8.5a1.7 1.7 0 0 1-2.4-2.4l7.8-7.8",
};

export function Icon({ name, size = 16 }: { name: keyof typeof PATHS | string; size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={1.8}
      strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d={PATHS[name] ?? ""} />
    </svg>
  );
}

// ------------------------------------------------------------------- data loading
export function useLoad<T>(load: () => Promise<T>, deps: unknown[]) {
  const [data, setData] = useState<T | undefined>();
  const [error, setError] = useState<unknown>();
  const [loading, setLoading] = useState(true);
  const [tick, setTick] = useState(0);
  useEffect(() => {
    let live = true;
    setLoading(true);
    load()
      .then((d) => live && (setData(d), setError(undefined)))
      .catch((e) => live && setError(e))
      .finally(() => live && setLoading(false));
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, tick]);
  return { data, error, loading, reload: () => setTick((t) => t + 1), setData };
}
