# Flowforge developer guide

A web platform to register services (local or remote), assemble them into workflows, and
instantiate and run those workflows. Think n8n, but built around a **typed service contract**
so that any kind of service (REST API, container, MCP tool, gRPC, Python code) plugs in the same way.

## Documentation

- [Administrator guide](admin-guide.md): installing Flowforge on a new platform, every
  configuration variable, first users, models, production checklist, backups.
- [Service contract](service-contract.md): writing services.

## Architecture

```mermaid
flowchart TB
  ui["<b>React UI</b><br/>service catalogue · workflow editor · runs"]
  api["<b>Flowforge API</b> (FastAPI)<br/>auth (JWT, roles) · service registry · workflows · instances · runs<br/>adapters: native, rest, mcp (done) · docker, grpc, python sandbox (planned)"]
  db[("PostgreSQL")]
  workers["<b>Temporal workers</b><br/>call services through the adapters"]
  remote["remote services"]
  s3[("SeaweedFS<br/>S3 API: files")]
  ui -- "REST + SSE" --> api
  api -- SQLAlchemy --> db
  api -- Temporal --> workers
  workers --> remote
  api & workers -- files --> s3
```

- **Service contract**: [`docs/service-contract.md`](service-contract.md). It covers the manifest
  (JSON Schema inputs/outputs/config), the `sync|async|stream` modes, and the HTTP protocol
  (`/describe`, `/invoke`, `/jobs/{id}`, `/jobs/{id}/stream`, `/jobs/{id}/cancel`, `/health`).
- **SDK** (`sdk/flowforge_sdk`): write a compliant service in ~20 lines with Pydantic models.
- **Adapters** (`backend/app/adapters`): each adapter makes one kind of service look like the contract.
- **Workflows** (`backend/app/workflow.py`): a DAG of nodes, each pinned to a service `name@version`.
  Node inputs are JMESPath expressions over `{params, nodes.<id>.outputs, item}`. The validator checks
  the graph at design time: cycles, required inputs, references to nodes that are not upstream,
  JMESPath syntax, and source/target JSON Schema type compatibility.
- **Files** (`backend/app/storage.py`): services exchange artifact references
  (`{"$artifact": "s3://…"}`); the bytes live in any S3-compatible store. Services get pre-signed
  URLs, browsers go through the API. See the contract, *Files (artifacts)*.
- **Engine** (`backend/app/engine`, `python -m app.worker`): each run is a Temporal workflow.
  Nodes start as soon as their parents succeed (independent branches run in parallel); a failed
  node skips its descendants. Each node is one activity that resolves its JMESPath inputs, calls
  the service, follows its job and records state. Retryable failures are retried (per-node
  `retries`, `timeout_s`); a crashed worker's job is picked up by the next attempt instead of
  being started again; cancelling a run cancels the service jobs.
- **Large values** (`backend/app/values.py`): Temporal keeps every activity's arguments and result
  in the run's history, at most ~2 MB each, and each node gets the outputs of the nodes before it.
  So when a node's outputs, or a run's parameters, are over `FLOWFORGE_INLINE_VALUE_KB` (64 KB),
  their largest parts (strings first, then lists and objects) go to the file store as JSON, and the
  engine keeps a reference, `{"$value": "s3://…/runs/<run>/values/<sha256>.json", "size", "type",
  "preview"}`. The structure around it stays, so `when` and `for_each` still read the small fields;
  activities load the references back before mapping inputs and rendering templates, so services
  and templates always get the real values. A loop's items share 512 KB; a `for_each` over a list
  that was moved loads it back. The node rows in the run view keep the references (with **Open**);
  the run's own outputs and parameters are stored whole. Not covered yet: data a `stream` node
  emits (each chunk goes through a signal, so it must stay under the limit).
- **Live views**: the worker records run state in Postgres and announces each change with
  `NOTIFY`; the API's event stream for a run (`/api/runs/{id}/events`) wakes up and sends only
  what changed. Progress and logs are written at most every 0.5 s per node.
- **Schedules**: each schedule is a Temporal schedule (`schedule-<id>`) that starts the run
  workflow with the schedule id; the workflow's first activity records the run from the
  instance's settings *at that moment* (a run that cannot start, say a secret is missing, is
  recorded as failed with the reason). Timing survives restarts of the API and the worker.
- **Streaming between nodes**: while a `stream` node runs, its activity forwards each `data`
  event to its run's workflow as a Temporal signal (batched, de-duplicated after a retry). A node
  with `for_each: nodes.<id>.stream` starts as soon as `<id>` starts and runs one item per chunk
  as chunks arrive; it finishes when `<id>` has finished and every item is done. No extra
  broker: the history of the run holds the chunks (at most 1000 per run and consumer).
- **Who sees what** (`backend/app/access.py`): runs and their files are their owner's (who
  started the run, the instance's owner, who must decide or decided one of its requests; admins
  see all). Every endpoint that reads runs, approvals, metrics or files goes through it, and inputs naming a file
  the caller may not open are refused (`invalid_artifact`). Uploads are recorded in `uploads`;
  a service test's files live under `runs/test-<user>-…`.
- **Retention** (`backend/app/retention.py`): a file is kept while something points to it (a
  run's parameters, an instance's settings, a pending approval); runs go
  `FLOWFORGE_RUN_RETENTION_DAYS` after they end, with their `runs/<run>/` files and the uploads
  only they used; unused uploads and service test files go after their own delays. The worker
  runs `retention.clean` on a Temporal schedule (`flowforge-cleanup`, `app/engine/cleanup.py`);
  `python -m app.cli clean-up --dry-run` shows what it would do. `DELETE /api/runs/{id}` and
  `DELETE /api/storage/files?key=` delete by hand. A run whose node outputs look like rag-ingest's
  (`collection`, `total_documents`) is kept while that collection exists.
- **Storage page** (`backend/app/routers/storage.py`, editors): what the file store holds, by
  area (uploads, files runs made, large values) and by run, with **Open**; and the vector
  collections, through the `rag-collections`, `rag-documents` and `rag-search` services when
  they are registered (Flowforge never reads the vector store itself). Read-only: deleting files
  and how long they are kept come later.
- **UI** (`frontend/`): React, TypeScript, Vite and React Flow.

## Quick start (Docker Compose)

```bash
cp .env.example .env          # set FLOWFORGE_SECRET_KEY and the admin password
docker compose up -d --build
```

- **UI: http://localhost:3000** (log in with `FLOWFORGE_ADMIN_EMAIL` / `FLOWFORGE_ADMIN_PASSWORD`)
- API and Swagger UI: http://localhost:8000/docs (log in, then use **Authorize** with the token)
- Demo services: `text-stats` (sync) on :8101, `slow-counter` (stream) on :8102 and
  `gzip-file` (file in, file out) on :8103, `keyed-greeter` (needs a secret API key,
  `open-sesame-1234` by default) on :8104, and `bookshelf`, a plain REST API (not the SDK) to
  import from its OpenAPI document, on :8105, and `llm` (Claude: set `ANTHROPIC_API_KEY` in
  `.env`, or the `api_key` secret on an instance) on :8106, and `rag-ingest` / `rag-search`
  (vector search over your documents) on :8107 / :8108, backed by `vectordb` (pgvector)
- Optional profiles (`docker compose --profile <name> up -d`):
  - `docling`: Docling document conversion (`docling-serve`, CPU) and its `docling` service on :8109
  - `gemma4`: Gemma 4 26B A4B (NVFP4) on NVIDIA's vLLM container, served as `gemma4`
  - `embedgemma2`: EmbeddingGemma 2 on the same container, served as `embedgemma2`

  The two model profiles need an NVIDIA GPU and `HUGGING_FACE_HUB_TOKEN` (Gemma licence
  accepted). They share one GPU: `GEMMA4_GPU_MEMORY_UTILIZATION` (0.55) and
  `EMBEDGEMMA2_GPU_MEMORY_UTILIZATION` (0.15). Weights go to `HF_CACHE_DIR` (`./hf_cache`).
  They are not published on the host. Declare them on the **Models** page (presets provided).
- File storage: SeaweedFS, reachable only inside the compose network (S3 API on `seaweedfs:8333`)
- Workflow engine: Temporal dev server (UI on http://localhost:8233) and one `worker`
  (`docker compose up -d --scale worker=3` for more)

Register the demo services from the UI (**Services → Register service**, URL `http://text-stats:8000`
and `http://slow-counter:8000`), or with curl. Import the bookshelf API with **From OpenAPI**, URL
`http://bookshelf:8000/openapi.json` (its API key is `shelf-key-42`). Inside the compose network
they are reachable by name:

```bash
TOKEN=$(curl -s localhost:8000/api/auth/login -H 'content-type: application/json' \
  -d '{"email":"admin@flowforge.local","password":"admin"}' | jq -r .access_token)
H="Authorization: Bearer $TOKEN"

curl -s localhost:8000/api/services/import -H "$H" -H 'content-type: application/json' \
  -d '{"base_url":"http://text-stats:8000"}'
curl -s localhost:8000/api/services/import -H "$H" -H 'content-type: application/json' \
  -d '{"base_url":"http://slow-counter:8000"}'

# test a service (inputs are validated against its input_schema first)
curl -s localhost:8000/api/services/<id>/test -H "$H" -H 'content-type: application/json' \
  -d '{"inputs":{"text":"hello hello world"},"config":{"top_n":2}}'

# stream service: /test returns a job_id, then follow the events
curl -N localhost:8000/api/services/<id>/jobs/<job_id>/stream -H "$H"
```

## Writing a service

```python
from pydantic import BaseModel
from flowforge_sdk import Service, Context

class In(BaseModel):
    text: str

class Out(BaseModel):
    words: int

svc = Service(name="word-count", version="1.0.0", mode="sync", inputs=In, outputs=Out)

@svc.handler
def run(inputs: In, config: dict, ctx: Context) -> Out:
    return Out(words=len(inputs.text.split()))

app = svc.app        # uvicorn mymodule:app
```

- `mode="async"` or `"stream"`: `invoke` returns a job. Use `ctx.progress(0.4, "msg")`,
  `ctx.emit(chunk)` (stream), `ctx.log("…")` and `ctx.cancelled` / `ctx.check_cancelled()`.
- Raise `ServiceError(message, code=…, retryable=True)` for structured errors.
- An agent? Mark a config field `x-services` (a list of service names): `ctx.tools` gives the tools
  and how to call them through the platform ([contract](service-contract.md#agent-tools)).
- Calling a model? Report each call with `ctx.usage(model, input_tokens, output_tokens, …)`
  (`declared=` the declared model's name): runs show their tokens and cost
  ([contract §2.7](service-contract.md#27-usage-tokens-and-cost)).
- Files: declare fields with the `Artifact` type, read them with `ctx.read_artifact(ref)` and
  produce them with `ctx.write_artifact(data, filename, content_type)` (async: `aread_artifact`,
  `awrite_artifact`). See `services/gzip_file/app.py`.
- Pass `token="…"` to require a bearer token. Register it on the platform with `auth_token`, which is stored encrypted.
- `sdk/` is pip-installable: `pip install ./sdk`. `services/Dockerfile` is a generic image for SDK services.

## Building a workflow

1. **Workflows → New workflow**, then add run parameters in the right panel (e.g. `text: string`).
2. Drag services from the palette onto the canvas (or double-click them). An input whose name
   matches a parameter is pre-mapped to `params.<name>`.
3. Click a node to map its inputs. Suggestions list the parameters and the outputs of every node
   that can feed it, with their types; mismatches are shown in red. Picking an output from a node
   that is not connected yet adds the edge. **Preview with sample data** evaluates the expression
   on data generated from the schemas.
   **Control** (per node):
   - *Run only when*: a condition (`params.enabled`, `nodes.check.outputs.score > \`0.5\``).
     When it is false, null or empty the node is **skipped**, and so are the nodes after it; the
     run still succeeds.
   - *For each*: a list (`params.documents`, `nodes.split.outputs.pages`). The node runs once per
     element, a few at a time (*items at the same time*), with `item` and `index` in its
     mappings; its outputs become a list, one entry per item (`nodes.x.outputs[*].field`). One
     failing item (after its retries) fails the node; items not started yet are skipped.
   - *For each* over `nodes.<id>.stream` (offered for connected `stream` services): items
     start as `<id>` emits them, while it is still running. `item` is typed from the
     service's `stream_schema`. The source's outputs are not available yet in these mappings.
   - A text input can be a **template** (*Text*, next to the input name) instead of a value:
     `Summarise for {{ params.audience }}: {{ nodes.fetch.outputs.text }}`, with Jinja loops
     and conditions. **Insert a value** adds a placeholder; the preview renders it on sample data.
     `{{ today() }}` gives the date (`today("%A %d %B %Y")`, `today(tz="Asia/Riyadh")`) and
     `{{ now() }}` the time, so a prompt can say what day it is.
   - *When an upstream node was skipped*: skip this node too (default), or run anyway with the
     skipped node's outputs read as null, to join the branches of a condition
     (`nodes.a.outputs.x || nodes.b.outputs.x`). A failed upstream node always skips it.
4. **Save** (⌘S) keeps the draft, even with errors. **Publish** freezes it as an immutable version
   once there are no errors. **Versions** lets you view an old version or restore it into the draft.

5. **Run** (in the editor) picks a published version and asks for its parameters (files included).
   The run page shows each node's state on the canvas, live: progress, status changes and log
   lines appear as they happen. Click a node for its resolved inputs, outputs, logs and errors.
   **Runs** lists every run; a running one can be cancelled.

   **Human approval**: the built-in *Approval* node pauses the run until a person decides. Give
   it a title (a template, say `Pay {{ params.vendor }}?`), details and data to review; its
   outputs are `approved`, `decision`, `by`, `comment` and `data`. Approvers are notified in
   the app as requests arrive (a toast, the **bell** with its count and a panel to approve or
   reject at once, the count in the tab title); requests also wait in **Approvals** (the bell's
   *All approvals*) and on the run page; MCP clients see them as
   `list_approvals` and `decide_approval`. Settings: who may decide (e-mails; empty: any editor
   or admin), expiry (72 h; then *on expiry*: reject or approve), *on reject* (skip what
   follows, continue with `approved` false, or fail the run), editable data, and a notify URL
   (Slack or Teams incoming webhook, set as an instance secret).
   An **agent** node can also require approval per tool (*Tool approval*: say, Odoo's
   `create_record` but not `search_records`): each such call waits for a person, who sees the
   arguments, may edit them, approves or refuses; a refusal is the tool's answer to the model.
   Two more agent settings, for tools used on someone's behalf. **Bound arguments** (the input
   `tool_arguments`, `{service name: {argument: value}}`, mapped like any input): the platform sets these
   arguments on every call of that tool, removes them from what the model sees, and signs them
   into the call's token, so the model can neither read nor change them. In a chat assistant,
   `{"hr.my_time_off": {"employee_email": params.chat.user.email}}` scopes the tool to the
   signed-in person; they also override an approver's edits. **Tool config** (the config
   `tool_config`, `{service name: config}`) sets a tool's own config, checked against its config schema
   (a search tool's collection and embedding model, say), with its models resolved as for a node.
   A name that is not one of the node's tools fails the run.

6. **Instances** keep the settings of a workflow you run often: a version (pinned, or always the
   latest), parameter values, per-node config overrides and **secrets**. The instance page lists
   what is missing (a required secret, say) and runs only once nothing is. Runs started from an
   instance show it on the run page and in **Runs**.

7. **Schedules** (on the instance page): a cron expression (`0 9 * * 1-5`, `@hourly`…), a time
   zone, and what to do if the previous run is still going (skip, run once it ends, or run
   anyway). Pause, resume, **Run now**, and see the next fire times and the last run. Scheduled
   runs use the instance's settings as they are when they fire, and are marked with a clock in
   **Runs**. Deleting an instance or a workflow deletes its schedules.

8. **Webhook** (on the instance page): a secret URL (`/api/hooks/ffwh_…`, shown once, stored
   hashed) that starts a run of the instance when something POSTs to it: a script, a mail or scanner
   gateway, another system. A multipart body's files become the file parameters (uploaded as
   artifacts) and its other fields parameters; a JSON body is an object of parameters; both are
   merged over the instance's. `?wait=<s>` (≤ 600) answers with the run's outputs once it ends.
   **New URL** replaces it, **Turn off** removes it. The run is started as the instance owner.

**Models.** Models run apart from the services that use them, and an admin declares them on the
**Models** page: a name (`gemma4`), a kind (chat or embedding), the protocol (any
OpenAI-compatible server: vLLM, NIM, TEI, Ollama…; or Voyage AI), the base URL as the services
reach it (`http://gemma4:8000/v1`), the model id it serves, an optional key (encrypted), and for
embeddings optional query/document prefixes (EmbeddingGemma expects task prefixes). The platform
checks every model each minute (`/models`, and one embedding to learn the vector size) and shows
its health; **Check** tests it at once. In a node, a config field that names a model
(`x-model` in the manifest, `model_field("embedding")` in the SDK) is a list of the declared
models of that kind. Before each call the worker hands the service the chosen model's address
and key (`context.models`), so services hold no model and no key; the editor flags a model that
is unknown, of the wrong kind, or down.

**LLM nodes.** The `llm` service calls a Claude model (default `claude-opus-5-5`), or a declared
chat model when its `chat_model` is set (e.g. `gemma4`), and streams the
answer. Map its `prompt` (usually a template), optionally `system` and `files` (images, PDFs,
text). Its outputs are `text`, `model`, `stop_reason` and `usage` (tokens). Set the
**output_schema** config to a JSON Schema and the model answers with matching JSON, returned as
`data`. The editor then types `nodes.<id>.outputs.data.<field>` for the nodes after it. Other
settings: `effort` (low to max), `max_tokens`, and `fallback` (on by default: if the model declines
for safety reasons, the API answers with a fallback model). An answer that does not match the schema
is retried; a refusal is final. The API key is the `api_key` secret of an instance, or
`ANTHROPIC_API_KEY` on the service.

**Caching.** Tick **Reuse earlier results** on a node (`cache: true`) and a call with the same
service version, inputs (files compared by content) and config reuses the outputs stored by an
earlier one instead of calling the service: useful for LLM and embedding calls, which are slow
and paid. `cache_ttl_s` limits how long results are kept. The run shows the node as *cached*;
the service page shows the cache and can clear it. Only cache services whose answer depends on
their inputs alone (not a "fetch the latest prices" call).

**Documents (Docling).** The `docling` service converts PDF, Word, PowerPoint, Excel, HTML and
images to Markdown with Docling (layout, reading order, tables, OCR), through the `docling-serve`
container of the `docling` profile. Its `document` output (name, Markdown, metadata) maps straight
into `rag-ingest`. Run it with *for each* over the files and **Reuse earlier results** on, and a
file already converted is not converted again.

**RAG (retrieval).** `rag-ingest` cuts texts (the Markdown from Docling, or text files) into
passages, along Markdown headings when there are some (each passage starts with its heading
path, `Report > Costs`), embeds them with the declared embedding model chosen in its config
(`embedgemma2`…) and stores them in a collection of the `vectordb` (pgvector, HNSW index). A
document already in the collection (same content) is skipped, so indexing a folder on every run
only embeds what is new. `rag-search` returns the passages closest in meaning to a query (`hits`:
text, score, document, metadata). A collection keeps the model it was built with: searching or
adding with another model is an error. `rag-collections` and `rag-documents` (one container,
`rag-browse`) list the collections and a collection's documents or one document's passages:
the **Storage** page uses them, and agents can too. A typical indexing workflow is
`convert (docling, for each params.files, cached) → add (rag-ingest, documents:
nodes.convert.outputs[*].document)`. An agentic RAG workflow chains search with LLM nodes:

```
plan   (llm, output_schema {queries: [string]})  prompt: "Write search queries for: {{ params.question }}"
search (rag-search, for each nodes.plan.outputs.data.queries)  query: item
answer (llm)  prompt: "Sources:{% for r in nodes.search.outputs %}{% for h in r.hits %}
               [{{ h.document }}] {{ h.text }}{% endfor %}{% endfor %}
               Question: {{ params.question }}"
```

**Chat assistants.** Any instance can be an assistant people talk to (the *Chat assistant* panel
of the instance page), if its workflow follows a small contract:

| Workflow | |
|---|---|
| `message` parameter (string, required) | the new message |
| `history` parameter (array, optional) | the conversation so far, oldest first: `[{role: user\|assistant, content}]`, the last 20 turns (at most 24,000 characters: `FLOWFORGE_CHAT_HISTORY_TURNS`, `…_CHARS`) |
| `chat` parameter (object, optional) | `{conversation_id, channel: app\|web, user: {email, name} or null}` |
| `attachments` parameter (array of files, optional) | the files and photos sent with this message (`{"type": "array", "items": {"type": "object", "format": "artifact"}}`); declaring it adds an attach button to the chat |
| `reply` output (string) | the answer; the other outputs are kept with the message (signed-in users see them) |

Each message starts a run of the instance (trigger `chat`): a signed-in user's runs are theirs
(viewers can chat too), a visitor's go as the instance's owner. The `llm` and `agent` services take `history` as an input (map `params.history` to it) and
put it before the prompt as earlier turns: map `params.message` to `prompt` and the agent's
`text` to `reply`, and you have an assistant that remembers the conversation and uses your
tools. While the run goes on, the person sees that the assistant is working, or waiting for an
approval (a gated tool call, an approval node). A failed run, or no `reply`, gives a failed
message (with the reason for signed-in users, a generic apology for visitors).

**Files in a chat.** When the workflow declares `attachments`, people attach files and photos
(button, paste or drag and drop; at most 5 per message). Each is uploaded to the conversation
first (`POST /api/conversations/{id}/files`, or `/api/chat/{key}/conversations/{id}/files` with
the visitor's token), then named in the message (`{"content": …, "attachments": [ref, …]}`); a
message may be files alone. Only files uploaded to that conversation can be sent or opened there
(`…/link`). A visitor's files belong to the instance's owner. Types and size:
`FLOWFORGE_CHAT_FILE_TYPES` (default images, PDF, text, CSV, Markdown, Word, Excel, PowerPoint)
and `FLOWFORGE_CHAT_MAX_FILE_MB` (20). `history` carries the text of earlier turns, not their
files: a workflow that needs an earlier photo should keep what it learnt from it in its reply.
Files follow the retention rules: kept with the runs they were sent to.

Signed-in users chat in **Chat**. *Open to visitors* gives the assistant a public key: anyone with
its page link (`/c/<key>`) chats without signing in, and the widget puts that page in a corner of
any website:

```html
<script src="https://flowforge.example.com/widget.js" data-key="<key>" async></script>
```

(`data-color`, `data-label` and `data-position="left"` are optional.) A visitor's conversation
is reached with a token their browser keeps; visitors see only the replies and whether the
assistant is working or waiting, never the run. *Change link* makes a new key (the old page and
widget stop working); *Close to visitors* removes it. Your own services can take a conversation
too: `from flowforge_sdk import Turn, HISTORY_HELP, history_messages`.

Secret config fields (`x-secret` / `format: password`, e.g. a pydantic `SecretStr`) can only be
set on an instance, never in a workflow. They are encrypted in the database (Fernet, key derived
from `FLOWFORGE_SECRET_KEY`), never returned by the API, and never handed to Temporal (whose
history is readable in its UI): the worker reads and decrypts them just before calling the
service. If a service logs a secret or puts it in an error, the platform masks it (`••••••`).
Changing `FLOWFORGE_SECRET_KEY` makes stored secrets unreadable: set them again.

## API overview

| Endpoint | Role |
|---|---|
| `POST /api/auth/login`, `GET /api/auth/me`, `POST /api/auth/me/password` | any |
| `GET/POST/PATCH/DELETE /api/users…` | admin |
| `GET /api/services`, `GET /api/services/{id}`, `GET /api/services/adapters` | viewer+ |
| `POST /api/services` (any adapter, manifest optional for native), `POST /api/services/import` | editor+ |
| `POST /api/services/openapi/preview`, `…/openapi/import` (`{url or document, base_url?, prefix?, operations, auth_token?}`) | editor+ |
| `PATCH`, `DELETE`, `POST …/refresh` on a service | owner or admin |
| `POST /api/services/{id}/test`, `…/jobs/{job}/cancel` | editor+ |
| `GET …/jobs/{job}`, `GET …/jobs/{job}/stream` (SSE relay), `POST …/health` | viewer+ |
| `GET /api/workflows`, `GET /api/workflows/{id}`, `…/versions`, `…/versions/{n}` | viewer+ |
| `POST /api/workflows/validate`, `POST /api/workflows/mapping/evaluate` (JMESPath preview) | viewer+ |
| `POST /api/workflows` | editor+ |
| `PATCH`, `DELETE`, `PUT …/draft`, `POST …/versions` (publish), `POST …/versions/{n}/restore` | owner or admin |

| `POST /api/workflows/{id}/runs` (`{version?, params}`) | editor+ |
| `GET /api/runs?workflow_id=&status=`, `GET /api/runs/{id}` (with node states) | viewer+ |
| `GET /api/metrics/catalog`, `POST /api/metrics/query` (`{metrics, group_by?, by_day?, start, end, tz, workflow_id?, reference_model?, compare?}`) | viewer+ |
| `GET/PUT/DELETE /api/dashboard` (your Overview layout; DELETE: back to the default) | viewer+ |
| `GET/POST /api/me/tokens`, `DELETE /api/me/tokens/{id}` (personal API tokens `ffk_…`, usable as `Bearer` everywhere) | viewer+ |
| `POST /api/mcp` (MCP server: instances offered as tools, plus `get_run`; a request from a web page must come from Flowforge's own origin or `FLOWFORGE_MCP_ORIGINS`, else 403: `app/public_cors.py`) | editor+ to call |
| `GET /.well-known/oauth-protected-resource[/api/mcp]`, `GET /.well-known/oauth-authorization-server`, `POST /oauth/register`, `GET /oauth/authorize`, `POST /oauth/token`, `POST /oauth/revoke` (standard MCP sign-in, OAuth 2.1; at the root, not under `/api`; the `.well-known` documents, `register`, `token` and `revoke` answer any origin, without credentials: `app/public_cors.py`; `authorize` is a page the browser opens, like `/connect`, and needs no CORS) | public (client auth where OAuth asks) |
| `GET/POST /api/oauth/requests/{request}` (the consent page: details, then `{approve, user_id}` to allow or refuse; `user_id` is the account the page shows, 409 if another is signed in; each request is answered once) | viewer+ |
| `GET /api/me/apps`, `DELETE /api/me/apps?client_id=&user_id=` (your connected MCP apps; disconnecting removes every sign-in from that app; `user_id` is the account the page shows, 409 if another is signed in) | viewer+ |
| `GET /api/oauth/clients`, `DELETE /api/oauth/clients?client_id=` (registered MCP apps; signs everyone out of the app, removes a dynamic registration and blocks a metadata client), `POST /api/oauth/clients/unblock?client_id=` | admin |
| `POST /api/tools/call` (agent nodes call their tools; tool token from `context.tools`) | tool token |
| `GET /api/approvals` (`?status=pending\|decided\|all`, `run_id`, `mine`), `GET /api/approvals/{id}` | viewer+ |
| `GET /api/approvals/events` (SSE: `pending`, the requests you may decide, again on every change) | viewer+ |
| `POST /api/approvals/{id}/decision` (`{approve, comment?, data?}`; the run goes on) | approvers: editor+ |
| `GET /api/runs/{id}/events` (SSE: `snapshot`, then `run`, `node`, `logs` changes, `end`) | viewer+ |
| `GET /api/assistants` (chat-enabled instances that can answer) | viewer+ |
| `GET/POST /api/conversations` (`{instance_id}`), `GET/DELETE /api/conversations/{id}` | your own |
| `POST /api/conversations/{id}/messages` (`{content}`: starts the run; the answer comes as a `pending` message) | your own |
| `GET /api/conversations/{id}/events` (SSE: `snapshot`, then `message` on every change, with `progress`) | your own |
| `POST`/`DELETE /api/instances/{id}/chat-key` (open the assistant to visitors, or close it) | instance owner, admin |
| `GET /api/chat/{key}`, `POST /api/chat/{key}/conversations` (returns its `token`), then `GET …/{id}`, `POST …/{id}/messages`, `GET …/{id}/events` with `X-Chat-Token` | anyone with the key |
| `POST /api/runs/{id}/cancel` | who started it, workflow owner, admin |
| `GET /api/instances?workflow_id=`, `GET /api/instances/{id}` (secrets: names only) | viewer+ |
| `POST /api/workflows/{id}/instances` | editor+ |
| `PUT`/`DELETE /api/instances/{id}` (secrets: a string sets, `null` removes) | instance owner, admin |
| `POST /api/instances/{id}/runs` (`{params}` merged over the saved ones) | editor+ |
| `GET /api/schedules?instance_id=&workflow_id=`, `GET /api/schedules/{id}` (with `next_runs`, `last_run`) | viewer+ |
| `POST /api/instances/{id}/schedules` (`{cron, timezone, overlap, paused, note}`) | editor+ |
| `PUT`/`DELETE /api/schedules/{id}` | schedule owner, admin |
| `POST /api/schedules/{id}/trigger` (run now, even when paused) | editor+ |
| `POST /api/artifacts` (multipart upload, returns an artifact reference) | editor+ |
| `POST /api/artifacts/link` (short-lived download link) | viewer+ |

A service used by a workflow (draft or any version) cannot be deleted.

Roles are **admin** (everything, including users), **editor** (creates services and workflows, and edits its own) and **viewer** (read-only).
The first admin is created at start-up from `FLOWFORGE_ADMIN_EMAIL` / `FLOWFORGE_ADMIN_PASSWORD`.

## Development

```bash
pip install -r backend/requirements-dev.txt -e sdk
cd sdk && pytest -q           # SDK + demo services
cd backend && pytest -q       # API (SQLite, in-process services, moto S3, local Temporal server)

cd frontend && npm install
npm run dev                   # http://localhost:5173, /api proxied to localhost:8000 (FLOWFORGE_API to change)
npm test && npm run build     # unit tests, then type-check and production build
```

**Migrations** (Alembic, `backend/migrations`). The API runs `upgrade head` at start-up. A database
created by step 1 (no `alembic_version` table) is stamped at the baseline revision first.
After changing `app/models.py`: `cd backend && alembic revision --autogenerate -m "…"`.

## Roadmap

1. ✅ Foundations: auth, service contract, registry, native adapter, SDK, demo services
2. ✅ React UI: service catalogue and test console, visual workflow editor (React Flow),
   schema-aware JMESPath mapping between nodes, workflow versions. Alembic migrations.
3. Execution on **Temporal**:
   - 3a ✅ run published versions: DAG with parallel branches, retries, timeouts, cancellation,
     crash recovery, run history and run page
   - 3b ✅ instances: saved parameters, config overrides and encrypted secrets
   - 3c ✅ live run view (events instead of polling), per-node logs streaming
   - 3d ✅ conditions (`when`), loops (`for_each`, `item`, `index`), join after skipped branches
4. ✅ Cron schedules on instances (Temporal schedules: time zone, overlap policy, pause, run now),
   streaming between nodes (a loop over what a stream node emits, while it runs; carried by
   Temporal signals and shown through the existing SSE stream, so no Redis or WebSocket).
   Run history and per-node logs came with step 3.
5. Adapters:
   - 5a ✅ `rest`: import an OpenAPI 3 document (JSON or YAML), one service per operation:
     parameters and body become inputs, the response the outputs (JSON, text, or a file stored
     as an artifact); multipart uploads take files; API keys per service or per instance
   - 5b ✅ `mcp`: import an MCP server (streamable HTTP), one service per tool; typed outputs
     from the tools' `outputSchema` (`structuredContent`), text and parsed JSON otherwise; bearer token
   - 5c `docker` and `python` (sandboxed container, no network by default)
   - 5d `grpc` (server reflection)
6. GenAI workflows (issue #8):
   - 6a ✅ text templates for inputs (Jinja, checked like expressions), outputs typed per node
     (`x-schema-from-config`), the `llm` service (Claude, streaming, structured output, files)
   - 6b ✅ caching per node, model registry (declared, health-checked models; `gemma4` and
     `embedgemma2` profiles on NVIDIA vLLM), Docling conversion, pgvector, `rag-ingest` and
     `rag-search`, LLM node on declared chat models
   - ✅ `extract`: a document's fields as JSON matching a schema set on the node (Docling, then a
     declared chat model with constrained decoding, validated, retried with the errors); webhook
     triggers on instances
   - ✅ token and cost tracking: services report their model calls, the worker prices them
     (declared models' prices, Claude list prices) and the run page, run lists and API show
     tokens and cost per node and per run
   - ✅ Overview page: configurable widgets (numbers with trend and change vs the previous
     period, daily charts split by workflow, model, status or trigger, tables), from a catalogue
     of platform metrics: runs, success rate, durations, tokens, cost, Claude-equivalent cost and
     savings; one layout per user
   - ✅ MCP in both directions: Flowforge is an MCP server too (`/api/mcp`): instances offered as
     tools, files inline, personal API tokens, sign-in by URL (standard MCP OAuth, #20); the `agent` node: Claude or a declared chat model
     (gemma4) calling registered services as tools through the platform (REST and MCP ones
     included), typed final answer, tools' tokens counted in the node's usage
   - ✅ human approval: the built-in Approval node pauses a run (durable Temporal wait, no worker
     held) until an approver decides in Approvals, on the run page or over MCP; expiry, reject
     policy, editable data, webhook notification; per-tool approval of agent calls (the platform
     holds the call until a person decides; edited arguments, refusals reach the model)

## Voice input and spoken replies

See [Speaking assistants](multimodal.md) for optional deployment, settings, API, security and validation.

See [Microphone setup and privacy](multimodal.md#phase-2-voice-input) for the optional voice profile.
