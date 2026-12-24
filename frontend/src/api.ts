// Typed client for the Flowforge API.

export type Role = "admin" | "editor" | "viewer";
export type Mode = "sync" | "async" | "stream";
export type JSONSchema = Record<string, any>;

export interface User {
  id: string;
  email: string;
  full_name: string | null;
  role: Role;
  is_active: boolean;
  created_at: string;
}

export interface ServiceSummary {
  id: string;
  name: string;
  version: string;
  title: string;
  description: string;
  mode: Mode;
  tags: string[];
  adapter: string;
  last_health: string | null;
}

export interface Manifest {
  name: string;
  version: string;
  title?: string;
  description?: string;
  mode: Mode;
  input_schema: JSONSchema;
  output_schema: JSONSchema;
  config_schema?: JSONSchema | null;
  /** stream mode: the schema of each emitted chunk (ctx.emit). */
  stream_schema?: JSONSchema | null;
  tags?: string[];
}

export interface Service extends ServiceSummary {
  adapter_config: Record<string, unknown>;
  has_auth_token: boolean;
  manifest: Manifest;
  owner_id: string | null;
  owner_email: string | null;
  last_checked_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface AdapterKind {
  kind: string;
  config_schema: JSONSchema;
}

export interface TestResult {
  status: string;
  outputs: Record<string, unknown> | null;
  job_id: string | null;
  output_warnings: string[];
  duration_ms: number;
}

export interface JobStatus {
  job_id: string;
  status: string;
  progress: number | null;
  message: string | null;
  outputs: Record<string, unknown> | null;
  error: Record<string, unknown> | null;
}

export interface GraphNode {
  id: string;
  service_id: string;
  service?: string | null;
  label: string;
  position: { x: number; y: number };
  inputs: Record<string, string>;
  /** input -> text template (Jinja) over the same context as the expressions. */
  templates?: Record<string, string>;
  config: Record<string, unknown>;
  retries?: number;
  timeout_s?: number | null;
  /** JMESPath condition: the node is skipped when it is falsy. */
  when?: string;
  /** JMESPath giving a list: the node runs once per element (`item`, `index`). */
  for_each?: string;
  max_parallel?: number;
  trigger?: "all_succeeded" | "none_failed";
  /** Reuse outputs of an earlier call with the same service version, inputs and config. */
  cache?: boolean;
  cache_ttl_s?: number | null;
}

export interface Graph {
  chat_experience?: ChatExperience;
  params_schema: JSONSchema;
  nodes: GraphNode[];
  edges: { source: string; target: string }[];
  outputs: Record<string, string>;
}

export interface Issue {
  level: "error" | "warning";
  message: string;
  node_id: string | null;
  field: string | null;
}

export interface WorkflowSummary {
  id: string;
  name: string;
  title: string;
  description: string;
  latest_version: number | null;
  node_count: number;
  owner_email: string | null;
  updated_at: string;
}

export interface Workflow {
  id: string;
  name: string;
  title: string;
  description: string;
  draft: Graph;
  latest_version: number | null;
  draft_changed: boolean;
  issues: Issue[];
  owner_id: string | null;
  owner_email: string | null;
  created_at: string;
  updated_at: string;
}

export interface DraftResult {
  draft: Graph;
  issues: Issue[];
  draft_changed: boolean;
  updated_at: string;
}

export interface VersionSummary {
  version: number;
  comment: string;
  created_by_email: string | null;
  created_at: string;
}

export interface Version extends VersionSummary {
  graph: Graph;
}

export type RunStatus = "queued" | "running" | "succeeded" | "failed" | "cancelled";
export type NodeStatus = "pending" | "running" | "retrying" | "waiting" | "succeeded" | "failed" | "skipped" | "cancelled";

/** A request an approval node waits for. */
export interface Approval {
  id: string;
  run_id: string;
  workflow_id: string;
  workflow_name: string;
  workflow_title: string;
  instance_name: string | null;
  node_id: string;
  /** node: an approval node; tool: an agent's tool call (data: its arguments). */
  kind: "node" | "tool";
  /** kind tool: the service called (name@version). */
  tool: string | null;
  item: number | null;
  status: "pending" | "approved" | "rejected" | "expired" | "cancelled";
  title: string;
  details: string | null;
  data: unknown;
  editable: boolean;
  /** Who may decide; empty: any editor or admin. */
  approvers: string[];
  can_decide: boolean;
  requested_by: string | null;
  created_at: string;
  expires_at: string | null;
  decided_at: string | null;
  decided_by: string | null;
  comment: string | null;
  result_data: unknown;
}

/** Tokens and cost of model calls (a node or a run). */
export interface UsageTotals {
  calls: number;
  /** Uncached input tokens. */
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
  /** USD, of the priced calls. */
  cost_usd: number;
  /** Some calls have no known price: the cost is a lower bound. */
  unpriced: boolean;
}

export interface Usage extends UsageTotals {
  by_model: (UsageTotals & { model: string })[];
}

/** USD per million tokens. */
export interface ModelPrices {
  input: number | null;
  output: number | null;
  cache_read: number | null;
  cache_write: number | null;
}

export interface RunSummary {
  id: string;
  workflow_id: string;
  workflow_name: string;
  workflow_title: string;
  version: number;
  instance_id: string | null;
  instance_name: string | null;
  schedule_id: string | null;
  trigger?: "manual" | "schedule" | "webhook" | "mcp";
  /** Model calls of the run: tokens and cost. */
  usage?: Usage | null;
  status: RunStatus;
  created_by_email: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}

/** A model endpoint declared by an admin (Models page). */
export interface AIModel {
  id: string;
  name: string;
  kind: "chat" | "embedding";
  protocol: "openai" | "voyage";
  base_url: string;
  model: string;
  description: string;
  has_api_key: boolean;
  dims: number | null;
  query_prefix: string;
  document_prefix: string;
  prices: ModelPrices | null;
  last_health: string | null;
  last_error: string | null;
  last_checked_at: string | null;
}

export interface NodeRun {
  node_id: string;
  /** -1 for a node, the index for one item of a loop. */
  item: number;
  item_count: number | null;
  items: NodeRun[];
  status: NodeStatus;
  attempt: number;
  job_id: string | null;
  inputs: Record<string, unknown> | null;
  outputs: Record<string, unknown> | unknown[] | null;
  error: Record<string, any> | null;
  warnings: string[];
  progress: number | null;
  message: string | null;
  logs: { level: string; message: string }[];
  /** Lines ever logged (logs keeps the last ones). */
  log_count: number;
  /** Outputs reused from the cache: the service was not called. */
  cached?: boolean;
  /** Model calls of this node, all attempts (a loop: all items). */
  usage?: Usage | null;
  started_at: string | null;
  finished_at: string | null;
}

export interface Run extends RunSummary {
  params: Record<string, unknown>;
  config: Record<string, Record<string, unknown>>;
  secrets: Record<string, string[]>;
  outputs: Record<string, unknown> | null;
  error: { nodes?: Record<string, string>; outputs?: Record<string, string>; message?: string } | null;
  graph: Graph;
  nodes: NodeRun[];
}

export interface Instance {
  id: string;
  workflow_id: string;
  workflow_name: string;
  workflow_title: string;
  name: string;
  description: string;
  /** null: always the latest published version */
  version: number | null;
  resolved_version: number | null;
  params: Record<string, unknown>;
  config: Record<string, Record<string, unknown>>;
  /** Secret fields that have a value, per node. Values are never sent back. */
  secrets: Record<string, string[]>;
  owner_email: string | null;
  can_edit: boolean;
  issues: Issue[];
  /** A webhook URL starts runs of this instance (the URL itself is shown only when made). */
  webhook: boolean;
  webhook_created_at: string | null;
  /** Offered as a tool by Flowforge's MCP server. */
  mcp_enabled: boolean;
  mcp_tool: string | null;
  /** A chat assistant: signed-in users talk to it in Chat. */
  chat_enabled: boolean;
  chat_settings: ChatSettings;
  chat_experience?: ChatExperience | null;
  /** Public key: anyone with the link /c/<key> or the widget can chat (null: closed to visitors). */
  chat_key: string | null;
  /** What keeps it from answering in chat. */
  chat_issues: string[];
  created_at: string;
  updated_at: string;
}

export type SpeechMode = "Text" | "Audio" | "Avatar" | "Voice";

export interface ChatExperience {
  modes: SpeechMode[];
  default_mode: SpeechMode;
  allow_switch: boolean;
  captions: "synchronized" | "immediate";
  microphone: boolean;
  vad: boolean;
  input_language?: "auto" | "en" | "fr";
  speed: number;
  voice: SpeechSettings["voice"];
  avatar_preset: "portrait" | "relaxed";
}

export interface SpeechSettings {
  experience?: ChatExperience | null;
  microphone?: boolean;
  vad?: boolean;
  enabled: boolean;
  avatar: boolean;
  speed: number;
  voice: "af_heart" | "af_bella" | "am_adam";
}

export interface ChatSettings {
  default_mode?: SpeechMode;
  tts_binding?: string;
  stt_binding?: string;
  multimodal?: SpeechSettings | null;
  title?: string;
  welcome?: string;
  placeholder?: string;
}

export interface Assistant {
  multimodal?: SpeechSettings | null;
  instance_id: string;
  title: string;
  description: string;
  welcome: string;
  placeholder: string;
  /** Files can be attached (the workflow declares `attachments`). */
  accepts_files?: boolean;
  /** MIME types, image/*, or .ext */
  file_types?: string[];
  max_file_mb?: number;
}

export interface ChatProgress {
  state: "working" | "waiting";
  detail: string | null;
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  status: "pending" | "done" | "failed";
  created_at: string;
  finished_at: string | null;
  progress: ChatProgress | null;
  /** User messages: the files sent with it. */
  attachments?: ArtifactRef[];
  /** Signed-in users only: */
  run_id?: string | null;
  data?: Record<string, unknown> | null;
  error?: string | null;
}

export interface Conversation {
  id: string;
  assistant: Assistant;
  channel: string;
  title: string;
  created_at: string;
  updated_at: string;
  messages: ChatMessage[];
  /** Visitors: returned once, when the conversation starts. */
  token?: string;
}

export interface ConversationSummary {
  id: string;
  instance_id: string;
  assistant: string;
  title: string;
  updated_at: string;
}

export type Overlap = "skip" | "buffer_one" | "allow_all";

export interface Schedule {
  id: string;
  instance_id: string;
  instance_name: string;
  workflow_id: string;
  workflow_title: string;
  cron: string;
  timezone: string;
  overlap: Overlap;
  paused: boolean;
  note: string;
  owner_email: string | null;
  can_edit: boolean;
  next_runs: string[];
  engine_error: string | null;
  last_run: RunSummary | null;
  created_at: string;
  updated_at: string;
}

export const TERMINAL: string[] = ["succeeded", "failed", "cancelled"];

// ------------------------------------------------------------------------ transport
export const TOKEN_KEY = "flowforge.token";

export function getToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setToken(token: string | null): void {
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
  } catch {
    /* storage unavailable: the session lasts until reload */
  }
}

/** Fired when the API answers 401 so the app can return to the login page. The event's detail is
 * the token the request was sent with (null for none). */
export const unauthorized = new EventTarget();
const signalUnauthorized = (token: string | null) =>
  unauthorized.dispatchEvent(new CustomEvent("unauthorized", { detail: token }));

export class ApiError extends Error {
  constructor(public status: number, public detail: unknown) {
    super(formatDetail(detail) || `HTTP ${status}`);
  }
}

function formatDetail(detail: unknown): string {
  if (!detail) return "";
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    // FastAPI/pydantic validation errors
    return detail
      .map((e: any) => (e?.loc ? `${e.loc.filter((x: unknown) => x !== "body").join(".")}: ${e.msg}` : JSON.stringify(e)))
      .join("\n");
  }
  if (typeof detail === "object") {
    const d = detail as Record<string, any>;
    const parts: string[] = [];
    if (d.message) parts.push(d.message);
    if (Array.isArray(d.errors)) parts.push(...d.errors.map((e: any) => (typeof e === "string" ? e : e.msg ?? JSON.stringify(e))));
    if (Array.isArray(d.issues)) parts.push(...d.issues.map((i: Issue) => (i.node_id ? `${i.node_id}: ${i.message}` : i.message)));
    if (!parts.length && d.code) parts.push(d.code);
    return parts.join("\n") || JSON.stringify(d);
  }
  return String(detail);
}

export function headers(json: boolean): HeadersInit {
  const h: Record<string, string> = {};
  const t = getToken();
  if (t) h.Authorization = `Bearer ${t}`;
  if (json) h["Content-Type"] = "application/json";
  return h;
}

export async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const sent = getToken();
  const res = await fetch(`/api${path}`, {
    method,
    headers: headers(body !== undefined),
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (res.status === 401 && path !== "/auth/login") signalUnauthorized(sent);
  if (res.status === 204) return undefined as T;
  const text = await res.text();
  const data = text ? safeJson(text) : undefined;
  if (!res.ok) throw new ApiError(res.status, (data as any)?.detail ?? text);
  return data as T;
}

function safeJson(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

export const api = {
  get: <T>(path: string) => request<T>("GET", path),
  post: <T>(path: string, body: unknown = {}) => request<T>("POST", path, body),
  put: <T>(path: string, body: unknown) => request<T>("PUT", path, body),
  patch: <T>(path: string, body: unknown) => request<T>("PATCH", path, body),
  del: (path: string) => request<void>("DELETE", path),
};

// ----------------------------------------------------------------------------- SSE
export interface StreamEvent {
  id: number | null;
  event: string;
  data: any;
}

/**
 * Read a Server-Sent Events stream with the bearer token (EventSource cannot send headers).
 * Resolves when the stream ends or the signal aborts.
 */
export async function readEvents(path: string, onEvent: (e: StreamEvent) => void, signal: AbortSignal,
                                 hdrs: HeadersInit = headers(false)): Promise<void> {
  const res = await fetch(`/api${path}`, { headers: hdrs, signal });
  if (!res.ok || !res.body) {
    const text = await res.text();
    throw new ApiError(res.status, (safeJson(text) as any)?.detail ?? text);
  }
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += value.replace(/\r\n/g, "\n");
      let cut: number;
      while ((cut = buffer.indexOf("\n\n")) >= 0) {
        const block = buffer.slice(0, cut);
        buffer = buffer.slice(cut + 2);
        const ev = parseBlock(block);
        if (ev) onEvent(ev);
      }
    }
  } catch (e) {
    if ((e as Error).name !== "AbortError") throw e;
  }
}

export function parseBlock(block: string): StreamEvent | null {
  let id: number | null = null;
  let event = "message";
  const data: string[] = [];
  for (const line of block.split("\n")) {
    if (!line || line.startsWith(":")) continue;
    const i = line.indexOf(":");
    const field = i < 0 ? line : line.slice(0, i);
    const value = i < 0 ? "" : line.slice(i + 1).replace(/^ /, "");
    if (field === "id") id = Number(value);
    else if (field === "event") event = value;
    else if (field === "data") data.push(value);
  }
  if (!data.length && event === "message") return null;
  const raw = data.join("\n");
  return { id, event, data: safeJson(raw) };
}

// --------------------------------------------------------------------------- files
export interface ArtifactRef {
  $artifact: string;
  filename?: string;
  content_type?: string;
  size?: number;
}

/** Upload a file through the API (XHR for progress). Resolves to its artifact reference. `path`: another
 * upload endpoint (a conversation's files), with its own headers (a visitor's chat token). */
export function uploadFile(file: File, onProgress?: (fraction: number) => void, signal?: AbortSignal,
                           path = "/artifacts", extra?: Record<string, string>): Promise<ArtifactRef> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api${path}`);
    const t = getToken();
    if (t && !extra) xhr.setRequestHeader("Authorization", `Bearer ${t}`);
    for (const [k, v] of Object.entries(extra ?? {})) xhr.setRequestHeader(k, v);
    xhr.upload.onprogress = (e) => e.lengthComputable && onProgress?.(e.loaded / e.total);
    xhr.onload = () => {
      const data = safeJson(xhr.responseText) as any;
      if (xhr.status === 401 && !extra) signalUnauthorized(t);
      if (xhr.status >= 200 && xhr.status < 300) resolve(data);
      else reject(new ApiError(xhr.status, data?.detail ?? xhr.responseText));
    };
    xhr.onerror = () => reject(new ApiError(0, "network error during upload"));
    xhr.onabort = () => reject(new ApiError(0, "upload cancelled"));
    signal?.addEventListener("abort", () => xhr.abort());
    const form = new FormData();
    form.append("file", file);
    xhr.send(form);
  });
}

/** A short-lived URL to show or download an artifact (or a run's large value, as JSON). */
export async function artifactLink(ref: ArtifactRef | { $value: string }): Promise<string> {
  return (await api.post<{ url: string }>("/artifacts/link", { ref })).url;
}

// ------------------------------------------------------------------------ overview
export type MetricUnit = "count" | "ratio" | "seconds" | "tokens" | "usd";
export type GroupKey = "workflow" | "instance" | "status" | "trigger" | "model";

export interface MetricInfo {
  key: string;
  label: string;
  unit: MetricUnit;
  description: string;
  /** Sums across days and groups: can be stacked. */
  additive: boolean;
  per_model: boolean;
  /** null: neither direction is good or bad. */
  higher_is_better: boolean | null;
  /** The groups it can be split by. */
  groups: GroupKey[];
}

export interface MetricsCatalog {
  metrics: MetricInfo[];
  groups: { key: GroupKey; label: string }[];
  reference_models: { key: string; prices: Record<string, number> }[];
  default_reference: string;
  prices_as_of: string;
  max_days: number;
}

export interface MetricsQuery {
  metrics: string[];
  group_by?: GroupKey | null;
  by_day?: boolean;
  start: string;
  end: string;
  tz: string;
  workflow_id?: string | null;
  reference_model: string;
  limit?: number;
  compare?: boolean;
}

export type MetricValues = Record<string, number | null>;

export interface MetricsResult {
  start: string;
  end: string;
  days: string[] | null;
  groups: { key: string; label: string; totals: MetricValues }[] | null;
  rows: { group: string | null; day: string | null; values: MetricValues }[];
  totals: MetricValues;
  previous?: MetricValues;
  previous_window?: { start: string; end: string };
  unpriced_calls: number;
  reference_model: string;
}

export interface Widget {
  id: string;
  type: "stat" | "chart" | "table";
  title?: string | null;
  metric?: string | null;
  metrics?: string[] | null;
  group_by?: GroupKey | null;
  form?: "columns" | "line" | null;
  /** Columns of a 4-column grid. */
  width: number;
}

export interface Dashboard {
  settings: { days: number; reference_model: string };
  widgets: Widget[];
  is_default: boolean;
}
