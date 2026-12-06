# Flowforge

A web platform to register services (local or remote), assemble them into workflows, and
instantiate and run those workflows. Think n8n, but built around a **typed service contract**
so that any kind of service (REST API, container, MCP tool, gRPC, Python code) plugs in the same way.

> **Status: step 1 of 5.** Backend foundations: users and roles, the service contract, the
> service registry, the native adapter and the Python SDK, plus two demo services.
> The workflow editor, the Temporal execution engine and the other adapters come next (see Roadmap).

## Architecture

```
            ┌──────────── React UI (step 2) ────────────┐
            │  service catalogue · workflow editor · runs │
            └───────────────────────┬────────────────────┘
                                    │ REST + SSE / WebSocket
┌───────────────────────────────────▼───────────────────────────────────┐
│ Flowforge API (FastAPI)                                               │
│  auth (JWT, roles) · service registry · workflows · instances · runs  │
│  adapters: native ✅ · rest · docker · mcp · grpc · python (sandbox)   │
└──────┬───────────────────────────────┬────────────────────────────────┘
       │ SQLAlchemy                     │ Temporal (step 3)
   PostgreSQL                     workers ─ call services via adapters ─▶ remote services
                                                                         MinIO (artifacts)
```

- **Service contract**: [`docs/service-contract.md`](docs/service-contract.md). It covers the manifest
  (JSON Schema inputs/outputs/config), the `sync|async|stream` modes, and the HTTP protocol
  (`/describe`, `/invoke`, `/jobs/{id}`, `/jobs/{id}/stream`, `/jobs/{id}/cancel`, `/health`).
- **SDK** (`sdk/flowforge_sdk`): write a compliant service in ~20 lines with Pydantic models.
- **Adapters** (`backend/app/adapters`): each adapter makes one kind of service look like the contract.

## Quick start (Docker Compose)

```bash
cp .env.example .env          # set FLOWFORGE_SECRET_KEY and the admin password
docker compose up -d --build
```

- API and Swagger UI: http://localhost:8000/docs (log in, then use **Authorize** with the token)
- Demo services: `text-stats` (sync) on :8101 and `slow-counter` (stream) on :8102

Register the demo services. Inside the compose network they are reachable by name:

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
- Pass `token="…"` to require a bearer token. Register it on the platform with `auth_token`, which is stored encrypted.
- `sdk/` is pip-installable: `pip install ./sdk`. `services/Dockerfile` is a generic image for SDK services.

## API overview (step 1)

| Endpoint | Role |
|---|---|
| `POST /api/auth/login`, `GET /api/auth/me`, `POST /api/auth/me/password` | any |
| `GET/POST/PATCH/DELETE /api/users…` | admin |
| `GET /api/services`, `GET /api/services/{id}`, `GET /api/services/adapters` | viewer+ |
| `POST /api/services` (any adapter, manifest optional for native), `POST /api/services/import` | editor+ |
| `PATCH`, `DELETE`, `POST …/refresh` on a service | owner or admin |
| `POST /api/services/{id}/test`, `…/jobs/{job}/cancel` | editor+ |
| `GET …/jobs/{job}`, `GET …/jobs/{job}/stream` (SSE relay), `POST …/health` | viewer+ |

Roles are **admin** (everything, including users), **editor** (creates services and workflows, and edits its own) and **viewer** (read-only).
The first admin is created at start-up from `FLOWFORGE_ADMIN_EMAIL` / `FLOWFORGE_ADMIN_PASSWORD`.

## Development

```bash
pip install -r backend/requirements-dev.txt -e sdk
cd sdk && pytest -q           # SDK + demo services
cd backend && pytest -q       # API (SQLite, demo services mounted in-process)
```

## Roadmap

1. ✅ Foundations: auth, service contract, registry, native adapter, SDK, demo services
2. React UI: service catalogue and test console, visual workflow editor (React Flow),
   schema-aware JMESPath mapping between nodes, workflow versions. Alembic migrations.
3. Instances (input parameters + config + encrypted secrets) and execution on **Temporal**:
   DAG, conditions, loops, parallel branches, retries, crash recovery. MinIO artifacts.
4. Streaming between nodes (Redis Streams to WebSocket), cron schedules, run history, per-node logs.
5. Adapters: `rest` (OpenAPI), `docker`, `mcp`, `grpc`, `python` (sandboxed container, no network by default).
