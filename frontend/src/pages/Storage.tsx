import { Fragment, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router";
import { api, ApiError, artifactLink } from "../api";
import { atLeast, useAuth } from "../auth";
import { formatSize } from "../components/Files";
import { Empty, ErrorText, Icon, StatusBadge, timeAgo, useLoad, useToast } from "../components/ui";

// ------------------------------------------------------------------------------ types
interface StoredFile {
  key: string;
  ref: any;
  name: string;
  kind: "upload" | "output" | "value";
  node: string | null;
  size: number;
  content_type: string | null;
  modified: string;
  owner_email?: string | null;
  sources?: { name: string; kind: "upload" | "output"; ref: any }[];
  removal?: string | null;
  kept?: string | null;
}
interface RunFiles {
  run_id: string;
  workflow_id: string | null;
  workflow_title: string | null;
  version: number | null;
  status: string | null;
  created_at: string | null;
  owner_email: string | null;
  files: number;
  values: number;
  bytes: number;
  modified: string;
  removal: string | null;
  kept: string | null;
}
interface FilesOut {
  areas: Record<"uploads" | "outputs" | "values", { files: number; bytes: number }>;
  truncated: boolean;
  uploads: StoredFile[];
  runs: RunFiles[];
  scope: "mine" | "all";
  retention: { runs_days: number | null; uploads_days: number | null; tests_days: number | null; keep_collections: boolean };
}
interface Collection {
  name: string;
  embedding_model: string;
  model: string;
  dims: number;
  documents: number;
  chunks: number;
  created_at: string | null;
  updated_at: string | null;
}
interface Doc { doc_id: string; name: string; chunks: number; metadata: Record<string, unknown>; created_at: string | null }
interface DocsOut { collection: string; total: number; documents: Doc[]; passages: string[] | null }
interface Hit { text: string; score: number; document: string; doc_id: string; chunk: number }

const plural = (n: number, one: string, many = `${one}s`) => `${n.toLocaleString()} ${n === 1 ? one : many}`;
const days = (d: number | null) => d === null ? "for good" : d < 1 ? plural(Math.round(d * 24), "hour") : plural(Math.round(d), "day");

/** When the clean-up removes it: "in 12 days", or why it is kept. */
function Removal({ removal, kept }: { removal?: string | null; kept?: string | null }) {
  if (kept && (!removal || kept.startsWith("while"))) return <span className="faint small-text">{kept[0].toUpperCase() + kept.slice(1)}</span>;
  if (!removal) return <span className="faint">—</span>;
  const left = new Date(removal).getTime() - Date.now();
  const text = left <= 0 ? "at the next clean-up" : left < 36e5 * 36 ? `in ${plural(Math.max(1, Math.round(left / 36e5)), "hour")}` : `in ${plural(Math.round(left / 864e5), "day")}`;
  return <span className="muted small-text" title={new Date(removal).toLocaleString()}>{text}</span>;
}

/** Delete, after asking; reports in a toast. */
function DeleteButton({ what, path, done }: { what: string; path: string; done: () => void }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  return (
    <button className="ghost small danger" disabled={busy} title={`Delete ${what}`} onClick={async (e) => {
      e.stopPropagation();
      if (!confirm(`Delete ${what}? This cannot be undone.`)) return;
      setBusy(true);
      try {
        const out = await api.del(path) as unknown as { bytes?: number; uploads?: string[] } | undefined;
        const extra = out?.uploads?.length ? ` and ${plural(out.uploads.length, "upload")} only it used` : "";
        toast(`Deleted ${what}${extra}${out?.bytes ? ` (${formatSize(out.bytes)})` : ""}`);
        done();
      } catch (err) {
        toast((err as Error).message, "error");
      } finally {
        setBusy(false);
      }
    }}><Icon name="trash" size={14} /></button>
  );
}

// ------------------------------------------------------------------------------- page
export function Storage() {
  const [search, setSearch] = useSearchParams();
  const tab = search.get("tab") === "collections" ? "collections" : "files";
  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Storage</h1>
          <p>What Flowforge keeps: the files you uploaded, the files and large values of the runs you see, and the vector collections documents were ingested into (shared).</p>
        </div>
      </div>
      <div className="tabs" role="tablist" style={{ marginBottom: 16 }}>
        {(["files", "collections"] as const).map((t) => (
          <button key={t} role="tab" aria-selected={tab === t} className={`tab ${tab === t ? "active" : ""}`}
            onClick={() => setSearch(t === "files" ? {} : { tab: t }, { replace: true })}>
            {t === "files" ? "Files" : "Collections"}
          </button>
        ))}
      </div>
      {tab === "files" ? <FilesTab /> : <CollectionsTab />}
    </div>
  );
}

function OpenButton({ value }: { value: any }) {
  const [error, setError] = useState<string | null>(null);
  return (
    <span className="row tight">
      <button className="ghost small" title="Open in a new tab" onClick={async (e) => {
        e.stopPropagation();
        setError(null);
        try {
          window.open(await artifactLink(value), "_blank", "noopener");
        } catch (err) {
          setError((err as Error).message);
        }
      }}><Icon name="download" size={14} /> Open</button>
      {error && <span className="error-text small-text">{error}</span>}
    </span>
  );
}

// ------------------------------------------------------------------------------ files
function FilesTab() {
  const { user } = useAuth();
  const admin = atLeast(user, "admin");
  const [search, setSearch] = useSearchParams();
  const everyone = admin && search.get("who") === "everyone";
  const { data, error, loading, reload } = useLoad(() => api.get<FilesOut>(`/storage/files${everyone ? "?everyone=true" : ""}`), [everyone]);
  const all = data?.scope === "all";
  const [filter, setFilter] = useState("");
  const [open, setOpen] = useState<string | null>(null);
  const f = filter.trim().toLowerCase();
  const runs = useMemo(() => (data?.runs ?? []).filter((r) => !f || [r.workflow_title ?? r.run_id, r.owner_email ?? ""].some((x) => x.toLowerCase().includes(f))), [data, f]);
  const uploads = useMemo(() => (data?.uploads ?? []).filter((u) => !f || [u.name, u.owner_email ?? ""].some((x) => x.toLowerCase().includes(f))), [data, f]);
  if (error instanceof ApiError && error.status === 503) {
    return <Empty title="No file storage"><span>File storage is not configured (<code>FLOWFORGE_S3_ENDPOINT</code>).</span></Empty>;
  }
  return (
    <div className="stack">
      <ErrorText error={error} />
      {data && (
        <div className="storage-stats">
          <Area title={all ? "Uploads" : "My uploads"} hint="Files people gave as inputs" a={data.areas.uploads} />
          <Area title="Run files" hint="Files services produced" a={data.areas.outputs} />
          <Area title="Large values" hint="Node values too large for the engine" a={data.areas.values} />
        </div>
      )}
      {data && (
        <p className="muted small-text">
          Runs are kept {data.retention.runs_days === null ? "for good" : `${days(data.retention.runs_days)} after they end`}, with their files
          {data.retention.keep_collections && " (longer while a collection they built exists)"}; uploads nothing uses, {days(data.retention.uploads_days)};
          service test files, {days(data.retention.tests_days)}. Deleting a run deletes its files and the uploads only it used.
        </p>
      )}
      {data?.truncated && <p className="muted small-text">The store holds more objects than one listing reads: totals are partial.</p>}
      <div className="toolbar" style={{ marginBottom: 0 }}>
        {admin && (
          <select value={everyone ? "everyone" : ""} aria-label="Whose files"
            onChange={(e) => { const n = new URLSearchParams(search); if (e.target.value) n.set("who", e.target.value); else n.delete("who"); setSearch(n, { replace: true }); }}>
            <option value="">My files</option>
            <option value="everyone">Everyone's files</option>
          </select>
        )}
        <input type="search" placeholder="Filter by workflow or file name" value={filter} onChange={(e) => setFilter(e.target.value)} />
        <button className="ghost" onClick={reload}><Icon name="refresh" /> Refresh</button>
      </div>

      <div className="panel" style={{ overflowX: "auto" }}>
        <div className="panel-head"><strong>Runs</strong><span className="faint small-text">{data && plural(runs.length, "run")} with files</span></div>
        {!loading && runs.length === 0 ? (
          <p className="panel-body muted">No run left files{f && " matching the filter"}.</p>
        ) : (
          <table>
            <thead><tr><th>Workflow</th>{all && <th>Owner</th>}<th>Status</th><th>Started</th><th>Files</th><th>Large values</th><th>Size</th><th>Removed</th><th /></tr></thead>
            <tbody>
              {runs.map((r) => (
                <Fragment key={r.run_id}>
                  <tr className="clickable" aria-expanded={open === r.run_id} onClick={() => setOpen(open === r.run_id ? null : r.run_id)}>
                    <td>
                      <span className="chev" data-open={open === r.run_id}><Icon name="chevron" size={12} /></span>{" "}
                      {r.workflow_title ? (
                        <><Link to={`/runs/${r.run_id}`} onClick={(e) => e.stopPropagation()}><strong>{r.workflow_title}</strong></Link> <span className="badge">v{r.version}</span></>
                      ) : r.run_id.startsWith("test-") ? <span className="muted">Service test</span> : <span className="muted" title={r.run_id}>Deleted run</span>}
                    </td>
                    {all && <td className="muted">{r.owner_email ?? "—"}</td>}
                    <td>{r.status ? <StatusBadge status={r.status} /> : <span className="faint">—</span>}</td>
                    <td className="muted" title={r.created_at ?? r.modified}>{timeAgo(r.created_at ?? r.modified)}</td>
                    <td>{r.files || <span className="faint">—</span>}</td>
                    <td>{r.values || <span className="faint">—</span>}</td>
                    <td className="muted">{formatSize(r.bytes)}</td>
                    <td><Removal removal={r.removal} kept={r.kept} /></td>
                    <td style={{ textAlign: "right" }}>
                      {r.workflow_title ? (
                        r.status && ["succeeded", "failed", "cancelled"].includes(r.status) &&
                          <DeleteButton what={`this run of ${r.workflow_title}`} path={`/runs/${r.run_id}`} done={reload} />
                      ) : (r.run_id.startsWith("test-") || admin) &&
                        <DeleteButton what={r.run_id.startsWith("test-") ? "these service test files" : "the files of this deleted run"}
                          path={`/storage/files?key=${encodeURIComponent(`runs/${r.run_id}/`)}`} done={reload} />}
                    </td>
                  </tr>
                  {open === r.run_id && <tr className="sub-row"><td colSpan={all ? 9 : 8}><RunFileList runId={r.run_id} /></td></tr>}
                </Fragment>
              ))}
            </tbody>
          </table>
        )}
      </div>

      <div className="panel" style={{ overflowX: "auto" }}>
        <div className="panel-head"><strong>Uploads</strong><span className="faint small-text">newest first{data && data.areas.uploads.files > 500 && ", the last 500"}</span></div>
        {!loading && uploads.length === 0 ? (
          <p className="panel-body muted">No uploads{f && " matching the filter"}.</p>
        ) : (
          <table>
            <thead><tr><th>File</th>{all && <th>Owner</th>}<th>Type</th><th>Size</th><th>Uploaded</th><th>Removed</th><th /></tr></thead>
            <tbody>
              {uploads.map((u) => (
                <tr key={u.key}>
                  <td><Icon name="file" size={14} /> {u.name}</td>
                  {all && <td className="muted">{u.owner_email ?? <span title="Uploaded before uploads were recorded">unknown</span>}</td>}
                  <td className="muted small-text"><span className="ellipsis" style={{ display: "inline-block", maxWidth: 180 }} title={u.content_type ?? ""}>{u.content_type ?? "—"}</span></td>
                  <td className="muted">{formatSize(u.size)}</td>
                  <td className="muted" title={u.modified}>{timeAgo(u.modified)}</td>
                  <td><Removal removal={u.removal} kept={u.kept} /></td>
                  <td style={{ textAlign: "right" }}>
                    <span className="row tight" style={{ justifyContent: "flex-end" }}>
                      <OpenButton value={u.ref} />
                      {!u.kept?.startsWith("used by") && <DeleteButton what={u.name} path={`/storage/files?key=${encodeURIComponent(u.key)}`} done={reload} />}
                    </span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}

function Area({ title, hint, a }: { title: string; hint: string; a: { files: number; bytes: number } }) {
  return (
    <div className="panel panel-body stat">
      <span className="muted small-text" title={hint}>{title}</span>
      <div className="stat-value">{formatSize(a.bytes) || "0 B"}</div>
      <span className="faint small-text">{plural(a.files, "object")}</span>
    </div>
  );
}

function RunFileList({ runId }: { runId: string }) {
  const { data, error, loading } = useLoad(() => api.get<StoredFile[]>(`/storage/files/runs/${encodeURIComponent(runId)}`), [runId]);
  if (loading) return <span className="faint small-text">Loading…</span>;
  return (
    <div className="stack tight">
      <ErrorText error={error} />
      {data?.map((x) => (
        <div key={x.key} className="row" style={{ justifyContent: "space-between" }}>
          <span className="row tight" style={{ minWidth: 0 }}>
            <Icon name="file" size={14} />
            {x.kind === "value" ? <span className="badge" title="A value too large for the engine, kept as JSON">large value</span> : <code className="faint small-text">{x.node}</code>}
            <span className="ellipsis" title={x.key}>{x.kind === "value" ? x.name.slice(0, 12) + "….json" : x.name}</span>
            {!!x.sources?.length && (
              <span className="row tight muted small-text" style={{ minWidth: 0 }}>
                <span className="faint" title="The files its node was given">from</span>
                {x.sources.map((src, i) => (
                  <SourceLink key={i} source={src} />
                ))}
              </span>
            )}
          </span>
          <span className="row">
            <span className="muted small-text">{formatSize(x.size)}</span>
            <OpenButton value={x.ref} />
          </span>
        </div>
      ))}
    </div>
  );
}

function SourceLink({ source }: { source: { name: string; kind: string; ref: any } }) {
  const [error, setError] = useState<string | null>(null);
  return (
    <button className="link-button small-text ellipsis" title={error ?? (source.kind === "upload" ? "An upload: open it" : "A file of this run: open it")}
      onClick={async () => {
        try {
          window.open(await artifactLink(source.ref), "_blank", "noopener");
        } catch (e) {
          setError((e as Error).message);
        }
      }}>
      {source.kind === "upload" ? <Icon name="upload" size={12} /> : <Icon name="file" size={12} />} {source.name}
    </button>
  );
}

// ------------------------------------------------------------------------ collections
function CollectionsTab() {
  const { data, error, loading, reload } = useLoad(() => api.get<{ collections: Collection[]; search: boolean }>("/storage/collections"), []);
  const [search, setSearch] = useSearchParams();
  const name = search.get("collection");
  const select = (c: string | null) => {
    const next = new URLSearchParams(search);
    if (c) next.set("collection", c);
    else next.delete("collection");
    setSearch(next, { replace: true });
  };
  const missing = error instanceof ApiError && error.status === 404 ? (error.detail as any)?.service : null;
  if (missing) {
    return (
      <Empty title="Collections can't be browsed yet">
        <span>Register the RAG browsing services on the <Link to="/services">Services</Link> page: <code>http://rag-browse:8000/collections</code> and <code>http://rag-browse:8000/documents</code> (the <code>rag-browse</code> container).</span>
      </Empty>
    );
  }
  const current = data?.collections.find((c) => c.name === name);
  if (current) return <CollectionView c={current} canSearch={!!data?.search} back={() => select(null)} />;
  return (
    <div className="stack">
      <ErrorText error={error} />
      {!loading && data?.collections.length === 0 ? (
        <Empty title="No collections"><span>A <strong>RAG: ingest</strong> node creates a collection the first time it adds documents to it.</span></Empty>
      ) : (
        <div className="panel" style={{ overflowX: "auto" }}>
          <div className="panel-head"><strong>Collections</strong><span style={{ flex: 1 }} /><button className="ghost small" onClick={reload}><Icon name="refresh" size={14} /> Refresh</button></div>
          <table>
            <thead><tr><th>Collection</th><th>Embedding model</th><th>Documents</th><th>Passages</th><th>Last added</th></tr></thead>
            <tbody>
              {data?.collections.map((c) => (
                <tr key={c.name} className="clickable" onClick={() => select(c.name)}>
                  <td><strong>{c.name}</strong></td>
                  <td><span title={`${c.model}, ${c.dims} dimensions`}>{c.embedding_model}</span></td>
                  <td>{c.documents.toLocaleString()}</td>
                  <td>{c.chunks.toLocaleString()}</td>
                  <td className="muted" title={c.updated_at ?? ""}>{c.updated_at ? timeAgo(c.updated_at) : "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

const PAGE = 50;

function CollectionView({ c, canSearch, back }: { c: Collection; canSearch: boolean; back: () => void }) {
  const [q, setQ] = useState("");
  const [query, setQuery] = useState("");
  const [offset, setOffset] = useState(0);
  const [doc, setDoc] = useState<Doc | null>(null);
  const docs = useLoad(() => api.get<DocsOut>(`/storage/collections/${encodeURIComponent(c.name)}?${new URLSearchParams({ offset: String(offset), limit: String(PAGE), ...(query && { q: query }) })}`), [c.name, query, offset]);
  const total = docs.data?.total ?? 0;
  return (
    <div className="stack">
      <div className="row wrap">
        <button className="ghost small" onClick={back}>← All collections</button>
        <h2 style={{ margin: 0 }}>{c.name}</h2>
        <span className="muted small-text">{c.embedding_model} ({c.model}, {c.dims} dimensions) · {plural(c.documents, "document")} · {plural(c.chunks, "passage")}</span>
      </div>
      {canSearch && <SearchBox collection={c.name} />}
      <div className="panel" style={{ overflowX: "auto" }}>
        <div className="panel-head">
          <strong>Documents</strong>
          <form className="row" style={{ flex: 1 }} onSubmit={(e) => { e.preventDefault(); setOffset(0); setQuery(q.trim()); }}>
            <input type="search" placeholder="Filter by name" value={q} onChange={(e) => setQ(e.target.value)} style={{ maxWidth: 280 }} />
          </form>
          {total > PAGE && (
            <span className="row tight small-text">
              <button className="ghost small" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE))}>Previous</button>
              <span className="muted">{offset + 1}–{Math.min(offset + PAGE, total)} of {total.toLocaleString()}</span>
              <button className="ghost small" disabled={offset + PAGE >= total} onClick={() => setOffset(offset + PAGE)}>Next</button>
            </span>
          )}
        </div>
        <ErrorText error={docs.error} />
        {!docs.loading && total === 0 ? (
          <p className="panel-body muted">No document{query && " matching the filter"}.</p>
        ) : (
          <table>
            <thead><tr><th>Document</th><th>Passages</th><th>Metadata</th><th>Added</th></tr></thead>
            <tbody>
              {docs.data?.documents.map((d) => (
                <Fragment key={d.doc_id}>
                  <tr className="clickable" aria-expanded={doc?.doc_id === d.doc_id} onClick={() => setDoc(doc?.doc_id === d.doc_id ? null : d)}>
                    <td><span className="chev" data-open={doc?.doc_id === d.doc_id}><Icon name="chevron" size={12} /></span> <strong>{d.name}</strong></td>
                    <td>{d.chunks}</td>
                    <td className="muted small-text"><Metadata m={d.metadata} /></td>
                    <td className="muted" title={d.created_at ?? ""}>{d.created_at ? timeAgo(d.created_at) : "—"}</td>
                  </tr>
                  {doc?.doc_id === d.doc_id && <tr className="sub-row"><td colSpan={4}><Passages collection={c.name} doc={d} /></td></tr>}
                </Fragment>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}

function Metadata({ m }: { m: Record<string, unknown> }) {
  const entries = Object.entries(m ?? {});
  if (!entries.length) return <span className="faint">—</span>;
  const text = entries.map(([k, v]) => `${k}: ${typeof v === "object" ? JSON.stringify(v) : String(v)}`).join(" · ");
  return <span className="ellipsis" style={{ maxWidth: 360, display: "inline-block" }} title={text}>{text}</span>;
}

function Passages({ collection, doc }: { collection: string; doc: Doc }) {
  const { data, error, loading } = useLoad(() => api.get<DocsOut>(`/storage/collections/${encodeURIComponent(collection)}?doc_id=${encodeURIComponent(doc.doc_id)}`), [collection, doc.doc_id]);
  if (loading) return <span className="faint small-text">Loading…</span>;
  return (
    <div className="stack tight">
      <ErrorText error={error} />
      <span className="faint small-text">Id <code>{doc.doc_id}</code></span>
      {data?.passages?.map((p, i) => (
        <div key={i} className="passage"><span className="faint small-text">#{i}</span><div dir="auto">{p}</div></div>
      ))}
    </div>
  );
}

function SearchBox({ collection }: { collection: string }) {
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState<Hit[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const run = async () => {
    if (!query.trim()) return;
    setBusy(true);
    setError(null);
    try {
      setHits((await api.post<{ hits: Hit[] }>(`/storage/collections/${encodeURIComponent(collection)}/search`, { query, top_k: 5 })).hits);
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="panel">
      <div className="panel-head"><strong>Try a search</strong><span className="faint small-text">the passages a <em>RAG: search</em> node would return</span></div>
      <div className="panel-body stack tight">
        <form className="row" onSubmit={(e) => { e.preventDefault(); run(); }}>
          <input placeholder="A question, in words" value={query} onChange={(e) => setQuery(e.target.value)} />
          <button className="primary" disabled={busy || !query.trim()}>{busy ? "Searching…" : "Search"}</button>
        </form>
        <ErrorText error={error} />
        {hits && hits.length === 0 && <span className="muted">Nothing found.</span>}
        {hits?.map((h, i) => (
          <div key={i} className="passage">
            <span className="small-text"><strong>{h.document}</strong> <span className="faint">#{h.chunk} · score {h.score.toFixed(3)}</span></span>
            <div dir="auto">{h.text}</div>
          </div>
        ))}
      </div>
    </div>
  );
}
