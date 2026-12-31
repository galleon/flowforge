<h1 align="center">Flowforge</h1>

<p align="center">
  <strong>Workflows and AI agents on the services you already run, with a person in the loop.</strong>
</p>

<p align="center">
  Self-hosted platform to connect your APIs, MCP servers and models into typed, durable workflows:
  agents that act in your systems, and only with your approval.
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="demos/">Demos</a> ·
  <a href="docs/">Documentation</a> ·
  <a href="LICENSE">MIT license</a>
</p>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/screenshot-dark.png">
  <img alt="A customer service run in Flowforge: the agent waits while a person approves a credit note and a return in Odoo"
       src="docs/assets/screenshot-light.png">
</picture>

<p align="center"><sub>A customer message, an agent on Odoo, and two actions waiting for a person's approval.</sub></p>

## Features

- **Any service, one typed contract.** Your own services (a Python SDK, about 20 lines), any REST
  API (OpenAPI import) and any MCP server's tools plug in the same way, with JSON Schema inputs
  and outputs.
- **A visual editor that checks as you build.** Mappings between nodes (JMESPath) and text
  templates (Jinja) are type-checked against the services' schemas. Conditions, loops and
  versioned workflows.
- **Durable runs.** Built on Temporal: parallel branches, retries, timeouts, crash recovery,
  cron schedules, webhooks, streaming between nodes, and a live view of every run.
- **AI agents that use your services.** The agent node calls any registered service as a tool,
  on the model of your choice, hosted or local: any OpenAI-compatible provider (OpenRouter,
  NVIDIA NIM…) or your own vLLM or Ollama. It returns a typed answer.
- **Chat assistants.** Any workflow that takes a message and gives a reply becomes an assistant:
  a chat page for your team, and a public page and a widget for your website. It remembers the
  conversation, and shows when it waits for an approval. Optionally add
  [push-to-talk, spoken replies and a browser avatar](docs/multimodal.md).
- **A person in the loop.** Approval nodes pause a run until someone decides. Agent tool calls
  can require approval too, with arguments editable before they run. Requests arrive as
  notifications in the app, by webhook or over MCP.
- **Documents and RAG.** Docling conversion, field extraction to a JSON Schema, and vector search
  with pgvector.
- **MCP in both directions.** Import MCP servers as services, and offer your workflows as tools
  to any MCP client, which can sign in by URL alone (the standard MCP sign-in, OAuth 2.1).
- **Costs in view.** Tokens and cost per node, run and model, and an Overview page of
  configurable charts.
- **Self-hosted and multi-user.** Roles, encrypted secrets, personal API tokens, files on any
  S3-compatible store. Runs with Docker Compose.

## Quick start

```bash
git clone https://github.com/galleon/flowforge.git && cd flowforge
cp .env.example .env          # set FLOWFORGE_SECRET_KEY and the admin password
docker compose up -d --build
```

Open **http://localhost:3000** and sign in with the admin account from `.env`, then declare a
model on the **Models** page: a hosted one with its API key (presets include Thinking Machines'
Inkling 2 Mini on OpenRouter), or a local one. Local models (Gemma 4, EmbeddingGemma) and Docling
are optional profiles: see the [administrator guide](docs/admin-guide.md).

## Demos

- [**Supplier invoice to Odoo**](demos/invoice-to-odoo/README.md): a PDF invoice is read, the
  vendor checked, and a draft bill created in Odoo, or Finance alerted.
- [**Customer service assistant on Odoo**](demos/customer-service/README.md): an agent answers
  customers in their language, creates returns, credit notes and new delivery dates once a
  person approves, and sends the reviewed reply from Odoo. Also as a chat for the website.
- [**Coworker assistant**](demos/coworker-assistant/README.md): employees ask about the handbook
  (PDFs, a scan, Word, English and Arabic) with cited answers, and about their own time off in
  Odoo, scoped to the signed-in person; it requests time off for them once they confirm.

## Documentation

- [Administrator guide](docs/admin-guide.md): installation, configuration, models, production
- [Developer guide](docs/developer-guide.md): architecture, building workflows, the API, roadmap
- [Service contract](docs/service-contract.md): writing services

## License

Flowforge is released under the [MIT license](LICENSE).
