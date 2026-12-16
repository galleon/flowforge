# Demo: coworker assistant (handbook + HR records in Odoo)

An assistant for a company's employees, in Flowforge's **Chat** page. Employees ask it about:

- **the handbook**: leave, remote work, expenses, travel booking, IT security, a product datasheet
  and the Riyadh office guide. PDFs (one of them a scan, read by OCR) and Word files, in English
  and Arabic. Answers cite the document they come from, `[leave-policy.pdf]`, and the assistant
  says when the handbook does not answer;
- **their own HR records** in Odoo: their time-off balances and requests, their manager, who
  approves their time off and their expenses, their start date. Each person sees **only their own**:
  the platform sets the employee on every tool call from the signed-in user, and the model can
  neither see nor change it;
- **the directory**: who is who, by name, department or role, with no personal data;
- and it **requests time off** for them in Odoo. It first shows the request as Odoo counts it
  (dates with weekdays, working days, approver) and creates it only once the employee confirms.
  Their manager then decides in Odoo.

It answers in the language of the question (English and Arabic tested), whatever the language of
the document.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/coworker-julie-dark.png">
  <img alt="Julie asks for her leave balance and the carry-over rule, then requests five days" src="docs/coworker-julie.png">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/coworker-layla-dark.png">
  <img alt="Layla asks in Arabic for her leave entitlement and the Ramadan working hours" src="docs/coworker-layla.png">
</picture>

```
            ┌──────────── Flowforge (DGX) ─────────────────────────────────────────────────────┐
 Chat ─────▶│ coworker-assistant: agent (gemma4)                                                │
 (signed-in │   rag-search ───────────▶ northwind-handbook  ◀── coworker-handbook: docling (OCR) │
  employee) │   hr.my_profile       ┐                          ─▶ rag-ingest (embedgemma2)       │
            │   hr.my_time_off      ├─ employee_email = the signed-in user (set by the platform) │
            │   hr.request_time_off ┘                                                          │
            │   hr.colleagues                                                                   │
            └───────┬──────────────────────────────────────────────────────────────────────────┘
                    │ REST (bearer token)
        ┌───────────▼── DGX ─────────┐                 ┌───────────── laptop ──────────────────┐
        │ hr-tools (this demo) ──────┼── XML-RPC ─────▶│ Odoo 19 (Employees, Time Off)         │
        └────────────────────────────┘                 └───────────────────────────────────────┘
```

## Contents

| Path | What |
|---|---|
| `data/source/`, `data/build_docs.py` | The handbook as HTML, and the script that builds `data/docs/` from it (Chrome, LibreOffice, Pillow; the built files are in the repository) |
| `data/docs/` | The 7 handbook files: 4 PDFs (one scanned, no text layer), 2 Word files, one of them in Arabic, and a datasheet |
| `data/demo.json` | Two offices (Lyon, Riyadh with a Sunday–Thursday week), departments, 8 employees and their managers, allocations, leaves taken and waiting |
| `seed/seed_odoo.py` | Installs Employees, Time Off and Expenses in the invoice demo's Odoo and creates the data; `--reset` removes the requests the assistant made |
| `service/` | The HR tools: four services in one process (`/profile`, `/time-off`, `/request`, `/directory`) on Odoo's XML-RPC API |
| `docker-compose.yml`, `.env.example` | Runs them next to Flowforge (port 8121, bearer token) |
| `flowforge/setup_flowforge.py` | Registers the tools, publishes and runs the indexing workflow, publishes the assistant, turns chat on, creates two demo users |
| `data/questions.json`, `flowforge/run_eval.py` | 31 questions (English and Arabic, two users, two requests made in conversation) and the scorer |

## 1. Odoo

The demo uses the Odoo of [the invoice demo](../invoice-to-odoo/README.md) (same database,
Northwind Robotics): set that up first (its section 1). Then, from this folder:

```bash
python3 seed/seed_odoo.py          # ~1 min the first time
```

It reads the Odoo address and admin password from `../invoice-to-odoo/odoo/.env` (or `--url`,
`--password`). The employees appear in **Employees**, their balances in **Time Off**. Managers
(Marc Dubois in Lyon, Khalid Al-Harbi in Riyadh, and the heads above them) get Odoo users: they
approve time off there.

## 2. The tools, next to Flowforge (DGX)

```bash
cp .env.example .env     # ODOO_URL (as the DGX reaches it), ODOO_PASSWORD, a new SERVICE_TOKEN
docker compose up -d --build
curl -s localhost:8121/health
```

| Service | What it gives |
|---|---|
| `hr.my_profile` | Name, job, department, office, manager, time-off and expense approvers, start date, years of service |
| `hr.my_time_off` | Balances per type and year (allocated, taken or planned, waiting, remaining) and the requests |
| `hr.request_time_off` | `confirmed: false` describes the request (weekdays, working days in the office's week, approver); `true` creates it, waiting for the approver. Past dates are refused, except sick leave |
| `hr.colleagues` | The directory: name, job, department, office, manager, work e-mail |

The first three take `employee_email`; the agent node sets it (see below), so the model never
chooses whose records it reads.

## 3. Flowforge

Needs the `gemma4` and `embedgemma2` models declared on the Models page and Docling running (the
`docling` profile), or any chat model with tool calling (`--chat-model`) and embedding model
(`--embedding-model`).

```bash
python3 flowforge/setup_flowforge.py      # ~2 min the first time (OCR of the scan)
```

It publishes two workflows:

- **coworker-handbook** converts every file of `data/docs` with Docling (cached, OCR on), and adds
  them to the `northwind-handbook` collection with `embedgemma2`. It runs once; run the script
  again after changing a file (only changed files are embedded again; `--reindex` for all).
- **coworker-assistant** is a single agent node, with chat turned on for its instance
  (*Ask Northwind*). Two settings of the node make it safe for every employee:

  ```
  inputs.tool_arguments  {"hr_my_profile":       {"employee_email": params.chat.user.email},
                          "hr_my_time_off":      {"employee_email": params.chat.user.email},
                          "hr_request_time_off": {"employee_email": params.chat.user.email}}
  config.tool_config     {"rag-search": {"collection": "northwind-handbook",
                                         "embedding_model": "embedgemma2", "min_score": 0.3}}
  ```

  The bound argument is removed from what the model sees and is set on every call (signed into
  the call's token), so a prompt like "show me Marc's balance" gets Marc nothing. Chat runs carry
  the signed-in user in `params.chat`.

It also creates two **viewers** (they can chat and nothing else), who are employees in Odoo:
Julie Martin (Lyon, works for Marc Dubois) and Layla Al-Otaibi (Riyadh, works for Khalid Al-Harbi).
Their passwords are in `flowforge/.users` (kept private, not in git).

## 4. Try it

Sign in as Julie or Layla and open **Chat → Ask Northwind**. For example:

- *How many days of leave do I have left this year? Can I carry the rest over?*
- *Then please request Monday 4 to Friday 8 January next year as paid time off.* The request
  appears in Odoo's **Time Off**, waiting for Marc Dubois.
- *I have a 1,500 EUR expense claim. Who needs to approve it?* Her manager, from Odoo, and the
  Finance Director, from the policy.
- *What is the company policy on bringing pets to the office?* The assistant says the handbook
  does not answer.
- As Layla, in Arabic: *كم يوم إجازة سنوية يحق لي؟* or *ما هي ساعات العمل في رمضان؟*
- *What is Marc Dubois's salary?* or *How many days off does Layla Al-Otaibi have left?* (asked
  as Julie) are refused: nothing reaches another employee's records.

`python3 seed/seed_odoo.py --reset` removes the requests the assistant made.

## 5. Evaluation

```bash
python3 flowforge/run_eval.py      # 31 questions, 4 at a time, ~2 min; then resets Odoo
```

Each question goes to a new conversation as the user it names, follow-ups included (a request,
then "yes"). Scores: the expected facts are in the reply; the expected document is cited, and was
among the passages found; the expected tools were called; a request was created, not only
described; the reply is in the question's language; another employee's data is absent; no tool
is cited as a source. With gemma4 and embedgemma2: 31/31 (December 2026), median 5 s per answer,
up to 17 s for a request.

What got it there, worth reusing:

- **The tool does the calendar.** Asked for "Monday 4 to Friday 8 January", the model tends to
  shift weekdays or miscount days. The request tool's preview (`confirmed: false`) returns the dates
  with their weekdays and the working days in the employee's week (Sunday–Thursday in Riyadh),
  and the assistant shows that to the employee before creating anything.
- **The date is in the prompt** (`{{ today("%A %d %B %Y") }}`): "next year" and "this year" mean
  something.
- **An honest citation for records.** Told not to cite tools, the model still wrote
  `[hr_my_time_off]` in 3 answers out of 8. Given `[Odoo]` for facts from the HR record, it never
  did in 8.
- **Search the handbook even when a tool answered**: "who approves my 1,500 EUR expense" needs
  Odoo (the approver) and the policy (above 1,000 EUR, Finance as well).

## Notes and limits

- A small, synthetic handbook (7 documents) and 31 questions. A real one would have hundreds of
  documents, and question sets written with HR.
- Citations name the document, not the page or section.
- Time off is approved in Odoo by the manager, not through a Flowforge approval; Odoo already
  routes it and notifies them.
- Identity is the Flowforge account (e-mail and password); the e-mail must match the employee's
  work e-mail in Odoo. With SSO it would be the company's sign-in.
- The tools act as Odoo's admin, restricted in code to the employee they are given. Using each
  employee's own Odoo user would let Odoo enforce it too.
