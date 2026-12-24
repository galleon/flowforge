# Flowforge Service Contract — v1

Every node in a Flowforge workflow is a **service**. A service can be a remote API, a
container, an MCP tool, a gRPC endpoint or a piece of Python code written in the UI.
Whatever its nature, the platform sees it through **one contract**:

1. a **manifest** that describes what the service does and what data it accepts/returns;
2. a small **HTTP protocol** (`describe`, `invoke`, `jobs`, `stream`, `cancel`).

Services written with the Python SDK (`flowforge_sdk`) implement the protocol natively.
Other kinds of services are wrapped by **adapters** inside the platform, which translate the
same contract into REST calls, `docker run`, MCP `tools/call`, gRPC, etc.

---

## 1. Manifest

```json
{
  "contract_version": "1",
  "name": "text-stats",
  "version": "1.0.0",
  "title": "Text statistics",
  "description": "Counts characters, words and lines; returns the most frequent words.",
  "mode": "sync",
  "input_schema":  { "type": "object", "properties": { "text": { "type": "string" } }, "required": ["text"] },
  "output_schema": { "type": "object", "properties": { "words": { "type": "integer" } } },
  "config_schema": { "type": "object", "properties": { "top_n": { "type": "integer", "default": 5 } } },
  "tags": ["text", "demo"]
}
```

| Field | Required | Meaning |
|---|---|---|
| `contract_version` | yes | Always `"1"` for this spec. |
| `name` | yes | Lower-case slug `[a-z0-9][a-z0-9-_.]*`. Unique together with `version`. |
| `version` | yes | Semantic version. Workflows pin a precise version. |
| `title`, `description`, `tags` | no | Shown in the UI palette. |
| `mode` | yes | `sync`, `async` or `stream` (see §3). |
| `input_schema` | yes | JSON Schema (draft 2020-12) of the node **inputs** — the data flowing in from upstream nodes. Must be `type: object`. |
| `output_schema` | yes | JSON Schema of the node **outputs** — what downstream nodes can map from. Must be `type: object`. A property marked `"x-schema-from-config": "<config field>"` is typed per node by the JSON Schema given in that config field (an LLM node's structured answer, say): the editor and the validator use it. |
| `config_schema` | no | JSON Schema of the **configuration** set once per node / per workflow instance (endpoints, thresholds, model names…). |
| `stream_schema` | no | `stream` mode: JSON Schema of each `data` event's payload. A downstream node looping over this node's stream gets it as the type of `item` (SDK: `Service(..., emits=Model)`). |

### Secrets

A config property marked `"x-secret": true` (or `"format": "password"`, which is what a pydantic
`SecretStr` field produces) is a secret. It is set on a workflow instance, never in a workflow.
The platform stores it encrypted, never shows it back, keeps it out of the workflow engine, and
only decrypts it at the moment of calling the service, where it arrives in `config` like any
other field. Run logs, progress messages and errors are scanned for secret values, which are
replaced by `••••••`; still, do not log secrets. See `services/keyed_greeter/app.py`.

### Files (artifacts)

Large or binary data never travels inline. A property that holds a file is an **artifact
reference**:

```json
{ "$artifact": "s3://flowforge-artifacts/runs/8f2…/stats_1/frame-001.png",
  "content_type": "image/png", "size": 182733, "filename": "frame-001.png" }
```

In a schema, declare it with `"format": "artifact"`, optionally narrowed with
`"x-content-type": "image/*"` (the editor checks it when mapping one file to another).
With the SDK, use the `Artifact` type. Local `$ref`s (Pydantic's `$defs`) are inlined by the
platform when a service is registered.

Files live in an S3-compatible store (SeaweedFS in the default deployment; AWS S3, Garage…
work too: the platform only uses the S3 API). Services never get storage credentials:

- **Input files** reach the service with a pre-signed download `url` added to each reference
  (valid `FLOWFORGE_ARTIFACT_URL_TTL_S`, one hour by default).
- **Output files** are uploaded with the pre-signed POST policy in `context.artifacts.upload`,
  which only accepts keys under the call's own prefix `runs/<run_id>/<node_id>/`. The service
  returns references to them in its outputs. The platform checks that they exist and strips
  every `url` before storing or showing outputs.

```python
@svc.handler
def run(inputs: In, config: Config, ctx: Context) -> Out:
    data = ctx.read_artifact(inputs.document)                    # bytes
    out = ctx.write_artifact(process(data), "result.pdf", "application/pdf")
    return Out(result=out)
```

Users upload files through the API (`POST /api/artifacts`, multipart) and get short-lived signed
download links (`POST /api/artifacts/link`), so the store does not need to be reachable from browsers.

---

## 2. HTTP protocol

All bodies are JSON (`application/json`) except the event stream (`text/event-stream`).
If the service was registered with a token, the platform sends
`Authorization: Bearer <token>` on every call.

### 2.1 `GET /describe`
Returns the manifest. Used by the platform to import and refresh a service.

### 2.2 `POST /invoke`

```json
{
  "inputs":  { "text": "hello world" },
  "config":  { "top_n": 3 },
  "context": {
    "run_id": "c1b0…", "node_id": "stats_1", "attempt": 1,
    "artifacts": {
      "bucket": "flowforge-artifacts",
      "prefix": "runs/c1b0…/stats_1/",
      "upload": { "url": "http://seaweedfs:8333/flowforge-artifacts", "fields": { "policy": "…", "x-amz-signature": "…" },
                  "prefix": "runs/c1b0…/stats_1/", "max_bytes": 1073741824 }
    }
  }
}
```

- **`sync` service** → `200` with the final result:
  ```json
  { "status": "succeeded", "outputs": { "words": 2 } }
  ```
- **`async` / `stream` service** → `202` with a job handle:
  ```json
  { "status": "queued", "job_id": "4e1f…" }
  ```
- Errors → `4xx/5xx` with
  ```json
  { "status": "failed", "error": { "code": "invalid_input", "message": "…", "retryable": false } }
  ```
  `retryable: true` tells the engine it may retry (timeouts, overload, transient failures).
- Both may carry a `usage` list, the model calls made (§2.7); an error lists the calls made before
  it failed.

### 2.3 `GET /jobs/{job_id}`

```json
{ "job_id": "4e1f…", "status": "running", "progress": 0.42, "message": "frame 42/100",
  "outputs": null, "error": null, "usage": [] }
```
`status` ∈ `queued | running | succeeded | failed | cancelled`. `outputs` is set when
`succeeded`; `error` when `failed`. `usage` (optional): every model call of the job so far (§2.7).

### 2.4 `GET /jobs/{job_id}/stream` (Server-Sent Events)

Mandatory for `stream` services, optional for `async` ones. Each event has an
incremental `id` so a client can resume with `Last-Event-ID` (or `?from=<id>`).

| `event:` | `data:` | Meaning |
|---|---|---|
| `progress` | `{"progress":0.5,"message":"…"}` | Progress update. |
| `data` | `{"data": <any>}` | A chunk of streamed output (token, frame ref, record…). A node with `for_each: nodes.<this node>.stream` runs once per chunk, as chunks arrive. |
| `log` | `{"level":"info","message":"…"}` | Log line shown in the run view. |
| `usage` | `{"usage": {…}}` | One model call (§2.7), as it ends: the run view counts it at once. |
| `result` | `{"outputs": {…}, "usage": […]}` | Terminal: success. `usage` (optional): every call of the job. |
| `error` | `{"error": {…}, "usage": […]}` | Terminal: failure. |
| `cancelled` | `{}` | Terminal: cancelled. |

The stream closes after a terminal event.

### 2.5 `POST /jobs/{job_id}/cancel`
Best-effort cancellation. Returns the job status. Idempotent.

### 2.6 `GET /health`
`200 {"status":"ok"}` when the service can accept work.

### 2.7 Usage: tokens and cost

A service that calls models reports each call, so the platform can show the tokens and cost of
every node and run. One entry per call:

```json
{ "model": "claude-opus-5-5", "declared": null, "input_tokens": 1200, "output_tokens": 350,
  "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": null }
```

- `model`: the model id that answered; `declared`: the declared model's name (§Models) when the
  call used one, so the platform prices it with that model's prices.
- `input_tokens` counts **uncached** input only; prompt-cache reads and writes go in their own
  fields. (An OpenAI-compatible server's `prompt_tokens` includes its `cached_tokens`: subtract them.)
- `cost_usd`: only when the service knows the actual cost; the platform prices the other calls.

Where it goes: in the `usage` list of a sync answer or an error body; in the job status (all calls
so far); as a `usage` event per call on the stream, and again as the full list in `result` /
`error`. The full lists win over the events, and a job followed again after a worker restart is
counted once. All optional: a service that reports nothing simply shows no usage.

The worker prices each call when it records it, so a run keeps the prices of its day, in this
order: the declared model's prices (Models page), `FLOWFORGE_MODEL_PRICES`, then the built-in
Claude list prices. A call priced by none of them counts its tokens and is marked *unpriced*.
Every attempt counts, failed ones included; a node served from the cache makes no call.
In the API, nodes and runs have a `usage` summary: totals and a `by_model` breakdown.

SDK: `ctx.usage(model, input_tokens, output_tokens, cache_read_tokens=…, cache_write_tokens=…,
declared=…, cost_usd=…)`, in any mode.

---

## 3. Modes

| Mode | `invoke` returns | Platform behaviour |
|---|---|---|
| `sync` | the outputs | One HTTP call. Suitable for < ~30 s. |
| `async` | a job id | Polls `GET /jobs/{id}` (or listens to the stream if available) until terminal. Survives platform restarts (Temporal). |
| `stream` | a job id | Consumes the SSE stream, forwards `data` events to the nodes that loop over this node's stream (each chunk becomes one item, shown live on the run page), takes `result` as final outputs. |

---

## 4. Adapters (non-native services)

When registering a service, the user picks an **adapter** and gives its settings. The
adapter produces the manifest (fully or partly from the user) and implements §2 on the
platform side.

| Adapter | Settings | How it maps the contract |
|---|---|---|
| `native` | `base_url`, optional token | Direct pass-through. |
| `rest` ✅ | `base_url`, `method`, `path`, `params` (path/query/header ← input), `body` (json, form, multipart; whole input or fields), `output` (json, text, file), `auth` | `invoke` → one HTTP call. Usually imported from an OpenAPI document (below). Always `sync`. |
| `docker` | `image`, command, resources (CPU/GPU/memory), network on/off | `invoke` → container started with inputs on stdin / `/io/inputs.json`; outputs read from `/io/outputs.json`; stdout lines → `log` events. `async`. |
| `mcp` ✅ | `url` (streamable HTTP), `tool`, `prefix`, `structured`, fixed `headers`, bearer token | `describe` built from the tool's `inputSchema` (and `outputSchema`); `invoke` → `tools/call`. Always `sync`. Usually imported from the server (below). |
| `grpc` | target, proto / reflection, method | Unary → `sync`, server-streaming → `stream`. |
| `python` | code written in the UI, requirements | Runs as a `docker` service in an ephemeral sandbox, **network disabled by default**. |
| `builtin` ✅ | none (platform-owned) | Nodes the engine runs itself, registered at start-up: `approval` (a person approves or rejects; the run waits for the decision). Cannot be registered, edited or removed. |

### `rest`: importing an OpenAPI document

**Services → Register service → From OpenAPI** (or `POST /api/services/openapi/preview`, then
`…/import` with the chosen operation keys such as `"GET /books/{book_id}"`) reads an OpenAPI 3.0 or
3.1 document and registers one service per operation, named `<prefix>-<operationId>`, versioned
with `info.version`:

- **Inputs**: path, query and header parameters, plus the request body. A JSON (or form,
  multipart) object body is flattened into the inputs; any other body, or one whose fields clash
  with a parameter, is a single `body` input. `format: binary` fields become files (artifacts),
  sent as multipart parts.
- **Outputs**: the first 2xx response. A JSON object is the outputs as is; any other JSON value is
  wrapped as `result`; `text/*` as `text`; anything else (images, PDF…) is stored as an artifact,
  `file`. 204 gives no outputs.
- **Schemas**: `$ref`s are inlined (recursion is cut), and OpenAPI 3.0 forms (`nullable`, boolean
  `exclusiveMinimum`…) are converted to JSON Schema.
- **Auth**: if the operation requires an API key (header or query) or a bearer token, the
  service gets a secret config field `api_key`, set per instance. Without it, the token given at
  import is used.
- **Errors**: 4xx are final (except 408 and 429), 5xx are retried. The message is taken from the
  response (`detail`, `message`, `error`…).

Not supported yet: Swagger 2.0 (convert it first), cookie parameters, raw binary request bodies,
OAuth flows (paste a token instead).

### `mcp`: importing an MCP server's tools

**Services → Register service → From MCP server** (or `POST /api/services/mcp/preview`, then
`…/import` with the chosen tool names) connects to an MCP server over the **streamable HTTP**
transport and registers one service per tool, named `<prefix>.<tool>` (the prefix defaults to the
server's name) and versioned with the server's version (`1.0.0` when it is not semantic):

- **Inputs**: the tool's `inputSchema`, as is (`$ref`s inlined).
- **Outputs**: when the tool declares an `outputSchema`, the outputs are its `structuredContent`,
  typed by that schema, so the editor maps fields such as `nodes.find.outputs.records[0].id`
  (servers built with the official SDKs declare one for every typed tool). Otherwise the outputs
  are `text` (the text blocks), `data` (that text parsed as JSON, or null) and `content` (the blocks).
- **Errors**: a tool result with `isError` fails the node with the tool's message (not retried);
  connection errors and 5xx are retried.
- **Auth**: a bearer token given at import (stored encrypted) is sent on every call, plus any fixed
  `headers`. Each call opens a short session (`initialize`, `tools/call`, close).

Not supported yet: the stdio transport (run the server behind an HTTP bridge), server-initiated
requests (sampling, elicitation), resources and prompts, files as tool arguments.

---

### Flowforge as an MCP server

The other direction: `POST /api/mcp` (streamable HTTP, JSON answers, stateless; protocol revisions
2024-11-05 to 2025-11-25) offers **instances** as tools. On an instance, *Offer as a tool* adds it,
named `<workflow>__<instance>`:

- arguments: the workflow's parameters, the instance's saved values as defaults (not required);
  file parameters take `{filename, content_type, content_base64}` (25 MB at most) or a file reference;
- the call starts a run (trigger `mcp`) and waits for it, up to `FLOWFORGE_MCP_WAIT_S` (240 s); the
  result's `structuredContent` is `{run_id, status, outputs, error, run_url}`, `isError` when the run
  did not succeed or the arguments were refused;
- `get_run {run_id}` returns a run's state later, for runs that outlast the wait.

Tools run as the signed-in user, who must be an editor or an admin. Clients sign in in one of
three ways:

- **By URL alone** (the standard MCP sign-in flow, OAuth 2.1 with PKCE): add
  `https://<flowforge>/api/mcp` in the client, sign in to Flowforge in the browser when it asks,
  and allow the app. Needs `FLOWFORGE_PUBLIC_URL` (admin guide 6.7). Without a token, `/api/mcp`
  answers `401` with `WWW-Authenticate: Bearer resource_metadata="…/.well-known/oauth-protected-resource/api/mcp"`;
  the authorization server metadata is at `/.well-known/oauth-authorization-server` (dynamic
  client registration at `/oauth/register`, client ID metadata documents, `S256` only, resource
  indicators, rotating refresh tokens, revocation at `/oauth/revoke`).
- **With a header**: `Authorization: Bearer <token>`, a personal API token (`ffk_…`, Account
  page), which also works for the whole REST API:

  ```bash
  claude mcp add --transport http flowforge https://<flowforge>/api/mcp \
    --header "Authorization: Bearer ffk_…"
  ```

- **Through a local bridge**, for a client that only starts local servers and cannot sign in:

  ```json
  "flowforge": { "command": "npx", "args": ["mcp-remote", "https://<flowforge>/api/mcp",
                 "--header", "Authorization: Bearer ${FLOWFORGE_TOKEN}"],
                 "env": { "FLOWFORGE_TOKEN": "ffk_…" } }
  ```

### Agent tools

A config field marked `"x-services": true` (an array of service names, `name` or `name@version`)
lists services an agent may call while it runs. The worker resolves them and sends
`context.tools`:

```json
"tools": { "url": "http://api:8000/api/tools/call", "token": "eyJ…",
           "list": [ { "name": "odoo_search_records", "service": "odoo.search_records@0.9.0",
                       "description": "…", "input_schema": { … } } ] }
```

The service calls a tool with `POST {url}`, `Authorization: Bearer {token}`,
`{"tool": "<name>", "inputs": {…}}`. The platform checks the inputs against the tool's schema,
signs file URLs, invokes the service through its adapter (REST and MCP services included), waits
for its job, and answers `{"outputs": {…}, "usage": […]}` or `{"error": {code, message}}`, which
the agent should hand back to its model rather than fail. The token is valid for this run and
node, for these services only, for `FLOWFORGE_AGENT_TOOLS_TTL_S` (1 h); the platform redacts it
from logs. In the SDK: `ctx.tools`. The `agent` service is the reference implementation.

**Calls that need approval.** A config field marked `"x-tool-approval": true` (an object:
`tools`, a list of service names like an `x-services` field; `approvers`, e-mails; `expires_after_h`)
makes every call to those tools wait for a person. The platform enforces it (it is in the token):
such tools are flagged `"approval": true` in `context.tools.list`, and a call must carry a
`call_id`. The first call opens an approval request (`note`, what the model said with the call,
is shown to the approver) and answers `{"status": "waiting", "retry_after_s": 3, …}`; call again
with the same `call_id` until the answer is the tool's. Approved: the call runs once, with the
arguments as the approver left them (`note` in the answer says when they were changed, with any
comment); a repeated call gets the same answer. Rejected or expired: `{"error": {"code":
"not_approved", …}}`, to hand to the model like any tool error.

## 5. Data mapping between nodes

In a workflow, each input field of a node is filled with a **JMESPath** expression evaluated
on a context object:

```json
{ "params": { …workflow run parameters… },
  "nodes":  { "stats_1": { "outputs": { … } }, … },
  "item":   …current element, for a node with "for each"…,
  "index":  …its position in the list (0, 1, …)… }
```

Examples: `params.text`, `nodes.stats_1.outputs.words`, `nodes.ocr.outputs.pages[*].text`.
A node with *for each* has a list as outputs (one entry per item): `nodes.x.outputs[*].words`.
A skipped node has no outputs (they read as null). Note that `!` binds tighter than `.` in
JMESPath: write `!(params.enabled)`, not `!params.enabled` (which is always null).
The editor checks at design time that the JSON Schema of the source is compatible with
the target input.

**Templates.** A text input can be filled with a **template** instead of an expression (the
node's `templates` map, *Text* in the editor): Jinja syntax over the same context.

```jinja
Answer for {{ params.audience or "everyone" }}, using only these sources:
{% for hit in nodes.search.outputs.hits %}[{{ loop.index }}] {{ hit.title }}: {{ hit.text }}
{% endfor %}Question: {{ params.question }}
```

Templates render in a sandbox; a missing value renders as an empty string. Besides Jinja's
filters, `json` (and `tojson`) give compact JSON without HTML escaping. The validator checks the
syntax and every path read (`{{ nodes.x.outputs.y }}`) like an expression: unknown fields,
nodes that are not upstream, `item` outside a loop. An input has an expression or a template,
not both.

**Caching.** A node with `cache: true` (optional `cache_ttl_s`) reuses the outputs of an earlier
successful call when the service (name and version), the inputs, the config and the secrets
are the same; file inputs compare by content (their S3 ETag and size), not by reference, so
the same bytes uploaded twice hit the cache. Secrets enter the key only as a digest. A node
whose stream another node consumes cannot be cached (a cached result emits nothing). Release a
new service version when its behaviour changes: the cache is keyed by version.

## Models

A config field marked `"x-model": "chat"` or `"x-model": "embedding"` (SDK:
`model_field("embedding")`) holds the **name** of a model declared on the platform (Models
page). Before each call the platform resolves the names used by the config and sends them in
the invocation context:

```json
"context": { "models": { "embedgemma2": {
  "name": "embedgemma2", "kind": "embedding", "protocol": "openai",
  "base_url": "http://embedgemma2:8000/v1", "model": "embedgemma2", "api_key": null,
  "dims": 768, "query_prefix": "task: search result | query: ", "document_prefix": "title: none | text: " } } }
```

`protocol: openai` means the OpenAI HTTP API (`POST {base_url}/embeddings`,
`/chat/completions`); `voyage` means Voyage AI. In the SDK, `ctx.model(config.embedding_model,
"embedding")` returns it (or fails clearly when none is chosen or it is not declared). The key
is redacted from logs like secrets and stays out of cache keys, which use what the model
points to (endpoint, model id, prefixes): a name moved to another model is a new call.

