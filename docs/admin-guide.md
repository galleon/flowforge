# Flowforge administrator guide

This guide is for the person who installs and runs Flowforge: from an empty machine to a
platform where people sign in, register services and run workflows. It covers the components,
the installation with Docker Compose, every configuration variable, the first users, the
optional model and document-conversion profiles, production hardening, upgrades, backups and
troubleshooting.

Developers writing services should read the [service contract](service-contract.md) instead.

## Contents

1. [What gets installed](#1-what-gets-installed)
2. [Requirements](#2-requirements)
3. [Installation](#3-installation)
4. [Configuration reference](#4-configuration-reference)
5. [Users and first sign-in](#5-users-and-first-sign-in)
6. [Models and optional profiles](#6-models-and-optional-profiles)
7. [Production checklist](#7-production-checklist)
8. [Upgrades](#8-upgrades)
9. [Backups and restore](#9-backups-and-restore)
10. [Troubleshooting](#10-troubleshooting)

## 1. What gets installed

Flowforge runs as a set of containers described in `docker-compose.yml`.

### Core platform

| Container | Role | Published port | Persistent data (volume) |
|---|---|---|---|
| `ui` | Web interface (nginx); also forwards `/api/` to the API | 3000 | none |
| `api` | REST API (FastAPI); applies database migrations at start-up | 8000 | none |
| `worker` | Runs workflow steps: calls services, records results | none | none |
| `postgres` | Flowforge's database: users, services, workflows, runs, encrypted secrets | none | `pgdata` |
| `temporal` | Workflow engine (development server, single node) | 8233 (its web UI) | `temporal` |
| `seaweedfs` | File storage (S3 API) for files passed between steps | none | `seaweed` |

### Services that ship with Flowforge

| Container | Role | Published port | Persistent data |
|---|---|---|---|
| `llm` | LLM node: Claude, or a declared chat model | 8106 | none |
| `extract` | Fields from a document as JSON matching a schema set on the node (Docling, then a declared chat model) | 8110 | none |
| `agent` | Agent node: Claude or a declared chat model calling registered services as tools | 8111 | none |
| `rag-ingest`, `rag-search` | Add documents to, and search, vector collections | 8107, 8108 | none |
| `rag-browse` | Lists the collections and their documents (read-only): `rag-collections` and `rag-documents`, for the **Storage** page | 8112 | none |
| `vectordb` | Vector store for the RAG services (PostgreSQL + pgvector) | none | `vectordata` |
| `text-stats`, `slow-counter`, `gzip-file`, `keyed-greeter`, `bookshelf` | Demo services | 8101 to 8105 | none |

A service container does nothing until a user **registers** it in Flowforge (Services page, by
its URL). You can remove the demo services from the compose file on a real platform.

### Optional profiles

Started only when you ask for them with `--profile` (see [section 6](#6-models-and-optional-profiles)).

| Profile | Containers | Needs |
|---|---|---|
| `docling` | `docling` (docling-serve), `docling-convert` (port 8109) | CPU only; a few GB of disk for the image and its models |
| `gemma4` | `gemma4`: Gemma 4 26B A4B (NVFP4) on NVIDIA's vLLM container | NVIDIA GPU, Hugging Face token |
| `embedgemma2` | `embedgemma2`: EmbeddingGemma 2 on the same container | NVIDIA GPU, Hugging Face token |

### How the parts talk to each other

- Browsers only talk to `ui` (port 3000). It serves the web app and forwards `/api/` to `api`.
- `api` and `worker` share the database, the file storage and the workflow engine.
- `worker` calls the registered services over HTTP, and hands them short-lived signed URLs to
  read and write files in `seaweedfs`. Services never see the database.
- Services that use a model (`llm`, `rag-*`) receive the address and key of the chosen model
  from the worker at each call. The models themselves run in their own containers.

## 2. Requirements

- **A Linux server** (x86-64 or ARM64). macOS and Windows with Docker Desktop work for trials.
- **Docker Engine with the Compose v2 plugin** (`docker compose version`). The old
  `docker-compose` v1 command does not handle this compose file.
- **Resources for the core platform:** 2 CPU cores, 4 GB of RAM, 20 GB of disk, plus the space
  your files and vector collections take.
- **Outbound internet access during installation**, to pull images (Docker Hub, quay.io,
  nvcr.io) and Python and npm packages.
- **For the model profiles:** an NVIDIA GPU with enough memory for the models (the default
  memory shares, 55 % and 15 %, assume both share one large data-centre card: adjust them to
  yours), a recent NVIDIA driver, and the
  [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html).
  Check with `docker run --rm --gpus all ubuntu nvidia-smi`.

## 3. Installation

### 3.1 Get the code

```bash
git clone https://github.com/galleon/flowforge.git
cd flowforge
```

### 3.2 Write the `.env` file

All configuration goes in a `.env` file next to `docker-compose.yml`. Start from the example:

```bash
cp .env.example .env
```

Then set at least these values. Generate each secret with
`python3 -c "import secrets; print(secrets.token_urlsafe(48))"` or `openssl rand -base64 36`.

```dotenv
# Signs sign-in tokens and encrypts stored secrets. Never change it afterwards (see 4.1).
FLOWFORGE_SECRET_KEY=<a long random string>

# The first administrator, created at the very first start.
FLOWFORGE_ADMIN_EMAIL=admin@example.org
FLOWFORGE_ADMIN_PASSWORD=<a temporary password, changed after the first sign-in>

# Database and storage passwords: set them before the first start (see 4.2).
FLOWFORGE_DB_PASSWORD=<random>
FLOWFORGE_S3_ACCESS_KEY=flowforge
FLOWFORGE_S3_SECRET_KEY=<random>
RAG_DB_PASSWORD=<random>
```

Keep `.env` readable only by the administrators (`chmod 600 .env`): it holds secrets.

### 3.3 Start

```bash
docker compose up -d --build
```

The first start builds the images (a few minutes), creates the database tables and the first
administrator. Follow it with:

```bash
docker compose ps                 # every container "Up" (postgres and vectordb "healthy")
docker compose logs -f api        # "created initial admin admin@example.org", then requests
curl http://localhost:3000/api/health
```

The health endpoint answers `{"status": "ok"}` once the API is ready.

### 3.4 Sign in

Open `http://<server>:3000`, sign in with `FLOWFORGE_ADMIN_EMAIL` and
`FLOWFORGE_ADMIN_PASSWORD`, then go on with [section 5](#5-users-and-first-sign-in): change that
password and create the other users.

### 3.5 Register the services you want to offer

On the **Services** page, **Register service** by its URL as the platform reaches it, which
inside the compose network is the container name and port 8000: `http://llm:8000`,
`http://extract:8000`, `http://rag-ingest:8000`, `http://rag-search:8000`,
`http://docling-convert:8000`. Flowforge reads the service's description and checks that it
answers. To browse the vector collections on the **Storage** page, register
`http://rag-browse:8000/collections` and `http://rag-browse:8000/documents`. REST APIs are imported from their OpenAPI document, and MCP servers from their URL, instead
(see [the service contract](service-contract.md), section 4).

## 4. Configuration reference

### Where variables are read

- **`.env` next to `docker-compose.yml`.** Docker Compose reads it to fill the `${…}`
  placeholders of the compose file, and passes it whole to the `api` and `worker` containers.
- **The `environment:` blocks of `docker-compose.yml`** come on top and win. They set the
  addresses of the database, storage and engine inside the compose network. To point Flowforge at
  external ones, override them in a `docker-compose.override.yml` (see 7.4), not in `.env`.
- **Running the API outside Docker** (development), the same `FLOWFORGE_*` variables are read
  from the environment or from a `.env` file in the working directory.

Booleans are `true`/`false`; lists are JSON (`["https://a.example","https://b.example"]`).

### 4.1 Platform settings (`api` and `worker`)

Every variable starts with `FLOWFORGE_`. Give `api` and `worker` the same values: under Docker
Compose they both read `.env`.

| Variable | Default | Description |
|---|---|---|
| `FLOWFORGE_SECRET_KEY` | `change-me-please-change-me-please` | **Required in production.** Signs sign-in tokens and derives the key that encrypts stored secrets: instance secrets, service tokens and model API keys. Changing it signs everyone out and makes every stored secret unreadable; they then have to be entered again. Use 32 random characters or more. |
| `FLOWFORGE_ADMIN_EMAIL` | `admin@flowforge.local` | Email of the first administrator, created at start-up **only when there is no user at all**. Ignored afterwards. |
| `FLOWFORGE_ADMIN_PASSWORD` | `admin` | Password of that first administrator. Same rule: only read when the user table is empty. |
| `FLOWFORGE_JWT_EXPIRE_MINUTES` | `720` (12 h) | How long a sign-in lasts. Disabling a user takes effect on their next request, whatever this value. |
| `FLOWFORGE_DATABASE_URL` | `postgresql+asyncpg://flowforge:flowforge@localhost:5432/flowforge` | Database. Set by `docker-compose.yml` from `FLOWFORGE_DB_PASSWORD`. Must use the `postgresql+asyncpg://` driver (`sqlite+aiosqlite://` works for development only). |
| `FLOWFORGE_CORS_ORIGINS` | `["http://localhost:5173","http://localhost:3000"]` | Web origins allowed to call the API from a browser. Only needed when the web app is served from another origin than the API; the `ui` container serves both from one origin. The MCP sign-in endpoints and `/api/mcp` follow their own rules (6.7). |
| `FLOWFORGE_MCP_ORIGINS` | empty | Web pages, besides Flowforge itself, whose MCP clients may call `/api/mcp` from a browser (`["https://inspector.example.com"]`). Other pages get 403. Clients that are not web pages send no origin and are not affected (6.7). |
| `FLOWFORGE_SERVICE_TIMEOUT_S` | `30` | Timeout of one HTTP request to a service: an invocation, a status poll, a health check. Long jobs are not limited by it: they run as asynchronous or streamed jobs. |
| `FLOWFORGE_S3_ENDPOINT` | none | File storage endpoint (any S3-compatible API: SeaweedFS, AWS S3, Garage, MinIO…). Set by `docker-compose.yml` to the bundled SeaweedFS. Empty: Flowforge runs without file support. |
| `FLOWFORGE_S3_SERVICE_ENDPOINT` | the S3 endpoint | Endpoint written in the signed URLs given to services, when services reach the storage at another address than the API does. |
| `FLOWFORGE_S3_BUCKET` | `flowforge-artifacts` | Bucket for files. Created at start-up when missing. |
| `FLOWFORGE_S3_ACCESS_KEY` | empty | Storage access key. Under Docker Compose it also configures SeaweedFS (default `flowforge`). |
| `FLOWFORGE_S3_SECRET_KEY` | empty | Storage secret key. Under Docker Compose it also configures SeaweedFS (default `change-me-s3-secret`). |
| `FLOWFORGE_S3_REGION` | `us-east-1` | Storage region (AWS S3). |
| `FLOWFORGE_ARTIFACT_URL_TTL_S` | `3600` | How long the signed file URLs handed to services stay valid, in seconds. |
| `FLOWFORGE_MAX_ARTIFACT_MB` | `1024` | Largest file accepted, from users and from services. The `ui` container's nginx also caps uploads at 1 GB (`client_max_body_size` in `frontend/nginx.conf`). |
| `FLOWFORGE_INLINE_VALUE_KB` | `64` | Node outputs and run parameters larger than this go to the file store, the engine keeping a reference (its history takes at most ~2 MB per value). Needs file storage; without it, a run with a value over ~2 MB fails. |
| `FLOWFORGE_CHAT_MAX_FILE_MB` | `20` | Largest file people can attach in a chat (assistants whose workflow takes `attachments`). |
| `FLOWFORGE_CHAT_FILE_TYPES` | images, PDF, text, CSV, Markdown, Word, Excel, PowerPoint | The types accepted in a chat, as JSON: MIME types, `image/*`, or extensions (`[".docx"]`). |
| `FLOWFORGE_RUN_RETENTION_DAYS` | `90` | Runs are deleted this long after they end, with their files and large values, and the uploads only they used (see 5.5). `0`: kept for good. |
| `FLOWFORGE_UPLOAD_RETENTION_DAYS` | `30` | Uploads no run, instance or pending approval uses are deleted this long after the upload. `0`: kept for good. |
| `FLOWFORGE_TEST_FILE_RETENTION_DAYS` | `7` | The files of service tests (Services page, *Test*). `0`: kept for good. |
| `FLOWFORGE_KEEP_COLLECTION_FILES` | `true` | Keep a run that added documents to a vector collection, past its time, while that collection exists, so it can be rebuilt from the same files. |
| `FLOWFORGE_CLEANUP_CRON` | `17 3 * * *` | When the worker cleans up (cron, UTC). Empty: never; clean up with `python -m app.cli clean-up` instead. |
| `FLOWFORGE_TEMPORAL_ADDRESS` | none | Workflow engine (`host:port`). Set by `docker-compose.yml` to `temporal:7233`. Empty: workflows can be edited but not run. |
| `FLOWFORGE_TEMPORAL_NAMESPACE` | `default` | Temporal namespace. |
| `FLOWFORGE_TEMPORAL_TASK_QUEUE` | `flowforge` | Temporal task queue shared by `api` and `worker`. Give each Flowforge installation its own queue if several use one Temporal cluster. |
| `FLOWFORGE_MODEL_CHECK_INTERVAL_S` | `60` | How often the API checks the declared models, in seconds. |
| `FLOWFORGE_FORWARDED_FROM` | `ui` | Callers whose `X-Forwarded-For` the API believes for visitor limits: host names, addresses or networks, comma-separated. Keep the default unless another trusted proxy calls the API directly. The API refreshes names every 30 seconds. If a lookup fails or exceeds two seconds, that name grants no trust until the next refresh. |
| `FLOWFORGE_PUBLIC_URL` | empty | Where people open Flowforge (`https://flowforge.example.com`): links in approval notifications (read by the worker), and the address of the MCP sign-in (6.7), which is off without it unless Flowforge is opened on `localhost`. HTTPS, except on `localhost`. |
| `FLOWFORGE_INTERNAL_API_URL` | `http://api:8000` | The API as service containers reach it: agent nodes call their tools back there. |
| `FLOWFORGE_AGENT_TOOLS_TTL_S` | `3600` | How long an agent node may call its tools (lifetime of its tool token), in seconds. |
| `FLOWFORGE_MCP_WAIT_S` | `240` | How long an MCP tool call waits for its run before answering with the run id (`get_run` then gives the state). |
| `FLOWFORGE_MODEL_PRICES` | none | Prices of models that are not declared, or that differ from the built-in Claude list prices, as JSON: `{"<model id>": {"input": 3, "output": 15, "cache_read": 0.3, "cache_write": 3.75}}`, USD per million tokens (see 6.4). Read by the worker. |
| `FLOWFORGE_CLI_PASSWORD` | none | Password for the `python -m app.cli` commands, so they don't prompt for it (see 5.4). Pass it to one command only; don't keep it in `.env`. |

### 4.2 Docker Compose variables

These variables only fill placeholders in `docker-compose.yml`.

**Passwords of the bundled databases.** PostgreSQL sets a database's password **when its
volume is created**, on the first start. Changing the variable later doesn't change the
password, so the services can no longer connect. To change it afterwards, run `ALTER USER`
inside the database first (see 10), then update `.env`.

| Variable | Default | Used by | Description |
|---|---|---|---|
| `FLOWFORGE_DB_PASSWORD` | `flowforge` | `postgres`, `api`, `worker` | Password of Flowforge's database. |
| `RAG_DB_PASSWORD` | `rag` | `vectordb`, `rag-ingest`, `rag-search`, `rag-browse` | Password of the vector store. |

**Keys of the bundled services.**

| Variable | Default | Used by | Description |
|---|---|---|---|
| `ANTHROPIC_API_KEY` | empty | `llm`, `agent` | Claude API key used when a workflow instance gives none (its `api_key` secret). Leave empty to require a key per instance. |
| `GREETER_API_KEY` | `open-sesame-1234` | `keyed-greeter` (demo) | The key that demo service expects. |
| `BOOKSHELF_API_KEY` | `shelf-key-42` | `bookshelf` (demo) | The key that demo REST API expects. |

**Docling profile.**

| Variable | Default | Description |
|---|---|---|
| `DOCLING_IMAGE` | `quay.io/docling-project/docling-serve-cpu:latest` | docling-serve image. Pin a version in production; use a `-cu128` image to run it on a GPU. |

**Model profiles** (`gemma4`, `embedgemma2`).

| Variable | Default | Description |
|---|---|---|
| `VLLM_NGC_TAG` | `26.12-py3` | Tag of `nvcr.io/nvidia/vllm` used by both model profiles. |
| `HF_CACHE_DIR` | `./hf_cache` | Host folder where model weights are downloaded (tens of GB). Shared by both profiles. |
| `HUGGING_FACE_HUB_TOKEN` | empty | Hugging Face token of an account that accepted the Gemma licence. Required to download the weights. |
| `GEMMA4_MODEL` | `nvidia/Gemma-4-26B-A4B-NVFP4` | Checkpoint served as `gemma4`. |
| `GEMMA4_TENSOR_PARALLEL_SIZE` | `1` | Number of GPUs to split the model over. |
| `GEMMA4_MAX_MODEL_LEN` | `32768` | Longest context, in tokens (prompt plus answer). |
| `GEMMA4_GPU_MEMORY_UTILIZATION` | `0.55` | Share of GPU memory vLLM takes for this model. |
| `GEMMA4_MAX_NUM_SEQS` | `8` | Requests handled at the same time. |
| `GEMMA4_KV_CACHE_DTYPE` | `fp8` | KV cache precision. |
| `VLLM_USE_FLASHINFER_MOE_FP4` | `1` | FP4 mixture-of-experts kernels, required for NVFP4 MoE models such as Gemma 4 26B A4B. |
| `VLLM_FLASHINFER_MOE_BACKEND` | `throughput` | Kernel tuning for those kernels. |
| `EMBEDGEMMA2_MODEL` | `google/embeddinggemma-2` | Checkpoint served as `embedgemma2`. |
| `EMBEDGEMMA2_MAX_MODEL_LEN` | `8192` | Longest text embedded at once, in tokens. |
| `EMBEDGEMMA2_GPU_MEMORY_UTILIZATION` | `0.15` | Share of GPU memory for this model. Together with `GEMMA4_GPU_MEMORY_UTILIZATION` it must stay below 1 when both share a GPU. |

### 4.3 Variables inside service containers

Set in `docker-compose.yml`; listed here for when you run services elsewhere.

| Variable | Container | Description |
|---|---|---|
| `SERVICE_TOKEN` | services built with the Flowforge SDK | When set, the service requires `Authorization: Bearer <token>`. Give the same token when registering the service in Flowforge. |
| `RAG_DATABASE_URL` | `rag-ingest`, `rag-search`, `rag-browse` | Vector store (`postgresql://user:password@host:5432/db`, pgvector installed or installable). Empty: an in-memory store, lost on restart (tests only). |
| `DOCLING_URL` | `docling-convert`, `extract` | Address of docling-serve (default `http://docling:5001`). |
| `ANTHROPIC_API_KEY` | `llm`, `agent` | See 4.2. |

The web app (`ui`) has no variables: it calls the API on its own origin, under `/api/`.

## 5. Users and first sign-in

### 5.1 Roles

| Role | Can |
|---|---|
| `viewer` | Read services, workflows and instances, and the runs they can see (below). |
| `editor` | Everything a viewer can, plus: register services, create workflows, instances and schedules, edit **their own**, and start runs. |
| `admin` | Everything, on everyone's objects, plus: manage users and declare models. |

**Runs and files are private.** A user sees a run when they started it (or own the schedule
that did), own its instance (webhook runs, visitors' chat runs), may decide one of its pending
approval requests, or decided one; a signed-in user's chat runs are theirs. Admins see every run. A run's files
and large values follow the run; an upload is seen by whoever uploaded it and by whoever sees a
run that was given it; a service test's files by whoever ran the test. Anyone else gets "not
found". Inputs that name someone else's file are refused, so a file can't be shared by passing
its reference along. The **Overview** counts the runs you see; on **Runs** and **Storage** an
admin can switch between their own and everyone's. Uploads made before this was recorded show
no owner and only admins see them.

There is no self sign-up and no email: administrators create every account and give people
their password. Passwords have at least 8 characters.

### 5.2 The first administrator

At start-up, if the user table is **empty**, the API creates one administrator from
`FLOWFORGE_ADMIN_EMAIL` and `FLOWFORGE_ADMIN_PASSWORD`, and logs
`created initial admin … — change its password`. It never does it again: once a user exists,
these two variables are ignored. Editing them does not change the existing account.

Right after the first sign-in:

1. Open **Account** (bottom of the side bar) and change the password.
2. Remove `FLOWFORGE_ADMIN_PASSWORD` from `.env`, or replace it with a random value. It is not
   used any more, and a password left in a file can leak.
3. Create a second administrator account for another person. Flowforge refuses to delete or
   demote the last active administrator, but people forget passwords.

### 5.3 Adding users

**From the web app:** **Users** (administrators only) → **Add user**: email, name, a first
password, role. Give the person their password through a channel you trust, and ask them to
change it under **Account**. On the same page you change roles, disable accounts (the person is
signed out on their next request, and their workflows and runs stay) and delete them.

**From the API**, to create many accounts at once:

```bash
TOKEN=$(curl -s http://localhost:3000/api/auth/login -H 'content-type: application/json' \
  -d '{"email":"admin@example.org","password":"…"}' | python3 -c 'import sys,json; print(json.load(sys.stdin)["access_token"])')

curl -s http://localhost:3000/api/users -H "Authorization: Bearer $TOKEN" -H 'content-type: application/json' \
  -d '{"email":"jane@example.org","full_name":"Jane Doe","password":"a-first-password","role":"editor"}'
```

`PATCH /api/users/{id}` changes `role`, `is_active`, `full_name` or `password`;
`DELETE /api/users/{id}` deletes. The full API is described at `http://localhost:8000/docs` on
the server: the compose file publishes port 8000 on the loopback interface only (from elsewhere,
use an SSH tunnel: see 7.2). Everyone else goes through the UI on port 3000, which serves `/api/`.

### 5.4 Command line: rescue and scripting

The `api` image includes administration commands that work without signing in. Use them when
nobody can sign in as an administrator (forgotten password, account disabled), or from
provisioning scripts:

```bash
# Create a user of any role (the password is asked twice)
docker compose exec api python -m app.cli create-user ops@example.org --role admin --name "Ops"

# Reset a password, and re-enable the account if it was disabled
docker compose exec api python -m app.cli set-password admin@example.org --activate

# List the accounts
docker compose exec api python -m app.cli list-users

# Delete the runs and files past their time (--dry-run: only say what; see 5.5)
docker compose exec api python -m app.cli clean-up --dry-run
```

In a script, pass the password in `FLOWFORGE_CLI_PASSWORD` rather than `--password` (which stays
in the shell history), and add `-T` (no terminal), for example
`docker compose exec -T -e FLOWFORGE_CLI_PASSWORD="$PW" api python -m app.cli create-user …`.

### 5.5 How long runs and files are kept

Nothing is kept for good unless you say so. A file stays while something points to it:

| What | Kept | Then |
|---|---|---|
| A run, its files and large values | While it runs, then `FLOWFORGE_RUN_RETENTION_DAYS` (90 days) after it ended | Deleted, with the uploads only it used |
| A run that added documents to a vector collection | As above, and past that while the collection exists (`FLOWFORGE_KEEP_COLLECTION_FILES`) | As above |
| An upload | While a run, an instance's settings or a pending approval uses it | `FLOWFORGE_UPLOAD_RETENTION_DAYS` (30 days) after the upload |
| A service test's files | `FLOWFORGE_TEST_FILE_RETENTION_DAYS` (7 days) | Deleted |
| The files of runs deleted with their workflow | Until the next clean-up | Deleted |

The worker cleans up once a day (`FLOWFORGE_CLEANUP_CRON`, 03:17 UTC) and logs what it removed
(`docker compose logs worker | grep clean-up`). Collections hold passages, not the files: to keep
the files a collection was built from, keep `FLOWFORGE_KEEP_COLLECTION_FILES=true` (if the
collections cannot be listed, those runs are kept).

**Deleting by hand.** The Storage page shows when each run and upload will go, and has a
*Delete* button for:
- a finished run (also on the run's page): who started it, the workflow's owner or an admin.
  Its files and the uploads only it used go with it;
- an upload nothing uses: who uploaded it, or an admin. An upload a run or an instance uses is
  refused: delete that first;
- a service test's files: who ran the test, or an admin.

**Before changing the settings,** see what a clean-up would remove:

```bash
docker compose exec api python -m app.cli clean-up --dry-run --list
docker compose exec api python -m app.cli clean-up            # now, without waiting for the schedule
```

Deleted runs disappear from the Overview's counts and costs. Backups (section 9) keep what they
held: restore one only if you mean to bring deleted personal data back.

## 6. Models and optional profiles

### 6.1 Document conversion (Docling)

```bash
docker compose --profile docling up -d
```

Then register `http://docling-convert:8000` on the **Services** page. The first conversion
downloads Docling's layout and OCR models into the `doclingcache` volume, so it is slower.

### 6.2 Gemma 4 and EmbeddingGemma 2

1. Install the NVIDIA driver and Container Toolkit (see [2](#2-requirements)).
2. On huggingface.co, accept the Gemma licence with the account whose token you use, and set
   `HUGGING_FACE_HUB_TOKEN` in `.env`.
3. Start one or both models:

   ```bash
   docker compose --profile gemma4 --profile embedgemma2 up -d
   docker compose logs -f gemma4      # downloads the weights, then "Application startup complete"
   ```

   The first start downloads the weights into `HF_CACHE_DIR` and can take a long time; the
   health check allows 20 minutes. Neither container is published on the host: only the
   platform's services reach them, on the compose network.
4. In Flowforge, open **Models** → **Declare model**, pick the `gemma4` or `embedgemma2` preset,
   and save. The platform checks the model at once and then every minute; the list shows its
   health and, for embedding models, the vector size.

Each model is served under a fixed name (`gemma4`, `embedgemma2`). Changing `GEMMA4_MODEL`
therefore needs no change in Flowforge, but **an embedding collection must be searched with the
model it was built with**: after switching the embedding checkpoint, build new collections.

### 6.3 Other models

Any server with an OpenAI-compatible API works: another vLLM, an NVIDIA NIM, Text Embeddings
Inference, Ollama, or a hosted API. Declare it with its base URL as the services reach it, the
model id it lists under `/models`, and a key if it needs one. Voyage AI is supported for
embeddings (protocol *Voyage AI*, key required). Keys are stored encrypted and only handed to
the service calls that use the model.

Hosted models (model-as-a-service) work the same way. For OpenRouter, the base URL is
`https://openrouter.ai/api/v1`, the model id is OpenRouter's (e.g. `thinkingmachines/inkling-2-mini`),
and the key is your OpenRouter API key; the `inkling-2-mini` preset fills in the rest, list prices
included. For the agent node, pick a chat model that supports tool calling.

### 6.4 Token usage and cost

The services that call models (`llm`, `extract`, `rag-ingest`, `rag-search`) report each call's
tokens. The run page shows them per node and per run, with the cost; so do the run lists and the
API (`usage` on runs and nodes). Every attempt counts, failed ones too.

Costs are worked out by the worker when it records a call, with the prices of the day:

1. **Declared models**: set *Prices, USD per million tokens* on the Models page (input, output,
   and for chat models cache read and write; an empty cache price is charged as input). Leave
   them empty for a model you run yourself: its tokens are counted, the cost stays *unpriced*.
2. **`FLOWFORGE_MODEL_PRICES`** (4.1), by model id, for models used without being declared.
3. **Claude** models called directly by the `llm` service: the Anthropic API list prices built
   into the worker (`backend/app/usage.py`, dated). Discounts, batch or regional pricing are not
   applied: override with `FLOWFORGE_MODEL_PRICES` if your rates differ.

A total shown with a `+` includes unpriced calls: it is a lower bound. Changing a price applies to
the calls recorded afterwards; earlier runs keep their cost.

### 6.5 Approvals

The *Approval* node is built in: it is registered at start-up (adapter `builtin`, owned by the
platform: it cannot be edited or removed). A run that reaches one waits in Temporal (a durable
timer and a signal: no worker is held, restarts do not matter) until someone decides, the
request expires, or the run is cancelled (the request is then withdrawn).

- **Who decides**: the node's *approvers* (e-mail addresses of editors or admins), or any editor
  or admin when it lists none. Admins can always decide. Viewers see the requests.
- **Notifications**: approvers signed in to Flowforge are told at once (a toast, the bell and its
  count, the count in the browser tab title); the bell's panel approves or rejects, and *All
  approvals* lists every request. A node's
  *notify URL* (an instance secret: webhook URLs are credentials) receives
  `{"text": …, "approval": {…}}` when a request opens; Slack and Teams incoming webhooks show
  the text. Set `FLOWFORGE_PUBLIC_URL` so it carries a link to the request.
- **Agent tool calls**: an agent node's *Tool approval* lists tools whose every call waits for a
  person (the request shows the arguments, editable, and what the agent said). The platform holds
  the call, not the agent, so it cannot be bypassed. Expiry: 24 h by default, then the call is
  refused and the agent is told.
- If the engine cannot be reached when someone decides, the decision is not recorded and they
  are asked to try again.

### 6.6 Chat assistants open to visitors

An instance opened to visitors (*Chat assistant* → *Open to visitors*) answers anyone with its
page link or widget, without signing in, and its runs go as the instance owner: the model tokens
are yours. Before you open one:

- Gate the tools that write (returns, payments...) with *Tool approval*, and let the workflow
  check who it talks to (the customer-service demo asks for the order number and its e-mail).
- Limits per API process: 20 messages per 10 minutes in a conversation, 30 new conversations per
  hour from one address, one message at a time. The UI forwards one client address for visitor and microphone limits.
  The API believes that address only from the `ui` container (`FLOWFORGE_FORWARDED_FROM`); a direct
  caller is known by its own address and cannot choose one. Configure the TLS proxy as described below.
- The widget loads `/widget.js` and the page `/c/<key>` from Flowforge into the website, so the
  site's visitors must reach Flowforge's web address (HTTPS in production).
- *Change link* stops the old page and widget at once; turning chat off closes everything.
- If the workflow takes `attachments`, visitors can send files and photos (at most 20 per 10
  minutes in a conversation, `FLOWFORGE_CHAT_MAX_FILE_MB` each, the types in
  `FLOWFORGE_CHAT_FILE_TYPES`). They are stored as the instance owner's uploads and follow the
  retention rules (5.5). The default types leave out HTML and scripts, and files open in a sandbox.

### 6.7 MCP clients that sign in by URL

Flowforge is an MCP server (`https://<flowforge>/api/mcp`). Clients that take only a URL, such as
the hosted chat assistants, connect with the standard MCP sign-in flow (OAuth 2.1, as the MCP
specification defines it), with Flowforge as its own authorization server:

1. Set `FLOWFORGE_PUBLIC_URL` to the HTTPS origin (for example `https://flowforge.example.com`) and restart the `api`. A path prefix, query or fragment disables MCP sign-in. Without it the
   sign-in is offered only to a Flowforge opened on `localhost` (to try it on one computer).
2. Hosted assistants connect from their provider's servers: that address must be reachable from
   the internet, with a certificate they trust (7.3). The TLS proxy must pass
   `/.well-known/oauth-protected-resource`, `/.well-known/oauth-authorization-server`, `/oauth/`
   and `/connect` to port 3000 like the rest.
   MCP clients that run in a web page sign in the same way:
   - The two `/.well-known/…` documents, `/oauth/register`, `/oauth/token` and `/oauth/revoke`
     answer any origin (CORS `*`, never with credentials). They take no cookies, only a PKCE
     verifier, a refresh token or a client secret.
   - `/api/mcp` checks the page's origin, as the MCP specification requires against DNS
     rebinding. It answers Flowforge's own address (`FLOWFORGE_PUBLIC_URL`) and the pages listed in
     `FLOWFORGE_MCP_ORIGINS`. Without a public address, it also answers pages on this computer
     (`localhost`). Any other page gets 403. Clients that are not web pages (desktop apps, hosted
     assistants' servers) send no origin and are not affected.
   - `/oauth/authorize` and `/connect` are pages the browser opens, not calls, and need none of this.
   - The rest of the API still answers only `FLOWFORGE_CORS_ORIGINS`.
3. A user adds `https://<flowforge>/api/mcp` in the client. The client registers itself (dynamic
   client registration, or a client metadata document at an HTTPS URL), the browser opens
   Flowforge's sign-in page, then a consent page naming the app and the account. Once allowed,
   the client sees the instances offered as tools and runs them as that user (an editor or an
   admin; a viewer sees none). It can also read the status and results of any run that user can
   see, given its ID, not only the runs it started. The consent page cannot be shown inside
   another site's frame, and it answers for the account it shows: if another tab signs in as
   someone else in the meantime, the page shows the new account and asks again.

Access tokens last an hour and work only on `/api/mcp`; the client renews them with a refresh
token that changes at each use (reuse or presentation by another client signs the app out) and lapses after 30 days
unused. Users see and disconnect their apps on the *Account* page: disconnecting an app signs out
every sign-in the user gave it, including any consent it has not yet turned into tokens. Admins see every registered
app on the *Users* page. **Revoke** signs everyone out and removes a dynamic registration.
For metadata clients, **Block** signs everyone out and prevents sign-in from that client URL
until an admin selects **Unblock**. Users must then consent again. Unused registrations expire
after a day once any pending consent requests and authorization codes have expired. Disabling a user stops their apps at once. Personal API tokens keep working
for clients that take a header.

## 7. Production checklist

### 7.1 Secrets

- Set `FLOWFORGE_SECRET_KEY`, `FLOWFORGE_DB_PASSWORD`, `FLOWFORGE_S3_SECRET_KEY` and
  `RAG_DB_PASSWORD` to random values **before the first start**.
- Change the first administrator's password and remove `FLOWFORGE_ADMIN_PASSWORD` (5.2).
- Keep a copy of `FLOWFORGE_SECRET_KEY` with your backups: without it, restored stored secrets
  can't be read.

### 7.2 Network exposure

The compose file publishes several ports for convenience. On a server, publish only the web
entry point, behind HTTPS:

| Port | What | In production |
|---|---|---|
| 3000 | `ui`: web app and `/api/` | Keep, behind a TLS reverse proxy |
| 8000 | `api` directly | Close (the `ui` container already forwards `/api/`) |
| 8233 | Temporal web UI: **no authentication**, shows workflow data | Close, or restrict to administrators |
| 8101 to 8111 | Services, directly | Close: the worker reaches them on the compose network |

To close a port, delete its `ports:` lines in `docker-compose.yml`, or bind it to the loopback
interface (`"127.0.0.1:8233:8233"`) and reach it through an SSH tunnel.

### 7.3 HTTPS

Set `FLOWFORGE_TRUSTED_PROXY` in `.env` to the immediate proxy address as seen by the UI
container (default `127.0.0.1`). Check the nginx access log before enabling it. For a host proxy
this may be the Docker gateway. Only trust an address dedicated to that proxy. Every connection
the host itself makes to port 3000 (`localhost:3000`, other local processes) also arrives from the
gateway, so when you trust it, publish the UI on the loopback interface only, in a
`docker-compose.override.yml` (see 7.4); `!override` replaces the port list instead of adding to it:

```yaml
services:
  ui:
    ports: !override
      - "127.0.0.1:3000:80"
```

The TLS proxy is then the only way in from outside. Recreate the UI
after changes. nginx takes the rightmost `X-Forwarded-For` entry from that peer and ignores
forwarded addresses from other peers. The proxy must supply the actual client address.

Put a reverse proxy with TLS in front of port 3000. With Caddy, for example:

```text
flowforge.example.org {
    reverse_proxy 127.0.0.1:3000 {
        flush_interval -1
    }
}
```

`flush_interval -1` keeps live run views and streamed answers flowing (server-sent events). With
nginx, disable `proxy_buffering` for `/api/` and allow large uploads (`client_max_body_size`).

### 7.4 External database, storage or engine

For high availability, replace the bundled single-node containers with managed ones. Add a
`docker-compose.override.yml` next to the compose file; Docker Compose merges it automatically:

```yaml
services:
  api:
    environment: &external
      FLOWFORGE_DATABASE_URL: postgresql+asyncpg://flowforge:${FLOWFORGE_DB_PASSWORD}@db.internal:5432/flowforge
      FLOWFORGE_S3_ENDPOINT: https://s3.eu-west-3.amazonaws.com
      FLOWFORGE_S3_REGION: eu-west-3
      FLOWFORGE_TEMPORAL_ADDRESS: temporal.internal:7233
  worker:
    environment: *external
```

Then stop the bundled `postgres`, `seaweedfs` or `temporal` you no longer use.

- **Temporal:** the bundled server is the single-node development server, which keeps its
  history in a SQLite file. For production, use a Temporal cluster. The connection is plain
  gRPC: TLS and Temporal Cloud API keys are not supported yet.
- **PostgreSQL:** Flowforge is tested with PostgreSQL 16.
- **S3:** the bucket must accept presigned URLs from the services' network.
- **Scaling:** you can run more `worker` containers (`docker compose up -d --scale worker=3`).

### 7.5 Resource limits and logs

Each container logs to standard output (`docker compose logs <container>`). Configure Docker's
log rotation (`/etc/docker/daemon.json`, `"log-opts": {"max-size": "50m", "max-file": "5"}`),
and add `restart: unless-stopped` to the core containers so they come back after a reboot.

## 8. Upgrades

```bash
cd flowforge
git pull
docker compose up -d --build
```

The API applies database migrations at start-up; the worker waits for them. Back up first
(section 9). Runs in progress survive the restart: Temporal resumes them when the worker is back.

After an upgrade that changes a service, open it on the **Services** page and use **Refresh
manifest** so that workflows see its new inputs and outputs.

## 9. Backups and restore

| What | Where | How |
|---|---|---|
| Flowforge's database (users, services, workflows, runs, encrypted secrets, model declarations) | `postgres`, volume `pgdata` | `pg_dump`, below |
| Files passed between steps | `seaweedfs`, volume `seaweed` | Volume copy while stopped, or an S3 sync tool |
| Vector collections | `vectordb`, volume `vectordata` | `pg_dump`; they can also be rebuilt by indexing the documents again |
| Workflow engine history | `temporal`, volume `temporal` | Volume copy while stopped (only matters for runs in progress) |
| Configuration | `.env`, `docker-compose.override.yml` | Copy them with the backups, kept as secret as `.env` itself |

Database dump and restore:

```bash
docker compose exec -T postgres pg_dump -U flowforge -Fc flowforge > flowforge-$(date +%F).dump
docker compose exec -T vectordb pg_dump -U rag -Fc rag > rag-$(date +%F).dump

# restore into an empty database (stop api and worker first)
docker compose exec -T postgres pg_restore -U flowforge -d flowforge --clean < flowforge-2026-12-08.dump
```

The volumes themselves can be copied with the platform stopped:

```bash
docker compose stop
docker run --rm -v flowforge_seaweed:/data -v "$PWD":/backup alpine tar czf /backup/seaweed.tgz -C /data .
docker compose start
```

## 10. Troubleshooting

| Symptom | Check |
|---|---|
| The web app shows "invalid email or password" for the first administrator | The account is only created on an empty database: if you changed `FLOWFORGE_ADMIN_*` after the first start, the old values still apply. Reset it with `python -m app.cli set-password` (5.4). |
| `api` restarts in a loop, logs mention `password authentication failed` | `FLOWFORGE_DB_PASSWORD` changed after the volume was created (4.2). Put the old value back, or change the password in the database: `docker compose exec postgres psql -U flowforge -c "ALTER USER flowforge PASSWORD '<new>'"`. |
| Runs stay queued, or "cannot reach the workflow engine" | `docker compose ps temporal worker`, then `docker compose logs worker`. The worker logs "waiting for Temporal" until the engine answers. |
| "file storage is not configured" or upload errors | `FLOWFORGE_S3_*` values; `docker compose logs api` shows the storage errors at start-up. |
| Stored secrets are "unreadable" after a restore or a move | `FLOWFORGE_SECRET_KEY` differs from the one they were encrypted with. Put the old key back, or enter the secrets again. |
| A service is "down" on the Services page | It must be reachable **from the `worker` and `api` containers**, at the URL it was registered with: `docker compose exec api python -c "import urllib.request; print(urllib.request.urlopen('http://llm:8000/health').read())"`. |
| A model is "down" on the Models page | The reason is shown under its health (unreachable, model not served…). For the GPU profiles: `docker compose logs gemma4`; the model may still be downloading or loading. |
| Docling nodes fail with "Docling unreachable" | Start the profile: `docker compose --profile docling up -d`. |
| Live run views don't update behind a proxy | The proxy buffers server-sent events: see 7.3. |

The API reports its state at `GET /api/health`, and every container's logs are available with
`docker compose logs <container>`.

## Voice input and spoken replies

See [Speaking assistants](multimodal.md) for optional deployment, settings, API, security and validation.

Configure starting modes, captions and named speech services in
[Workflow chat experience](multimodal.md#workflow-chat-experience). Optional
`FLOWFORGE_TTS_BINDINGS` and `FLOWFORGE_STT_BINDINGS` map deployment names to compatible
private service URLs. They default to empty maps. Recreate the API after changing them.

See [Microphone setup and privacy](multimodal.md#phase-2-voice-input) for the optional voice profile.
