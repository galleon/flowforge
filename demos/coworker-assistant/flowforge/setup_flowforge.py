#!/usr/bin/env python3
"""Sets up the coworker-assistant demo in Flowforge: the HR tools, the handbook, the assistant, two users.

    python3 flowforge/setup_flowforge.py [--tools-url http://host.docker.internal:8121] [--api http://localhost:8000]
        [--chat-model gemma4] [--embedding-model embedgemma2] [--reindex]

Defaults come from Flowforge's .env (admin sign-in) and ../.env (the tools' SERVICE_TOKEN). Safe to run
again: it re-points the services, publishes a new version only when a graph changed, and indexes only
the handbook files that changed.

    coworker-handbook   convert (docling, for each file, cached) ─▶ add (rag-ingest, collection
                        northwind-handbook, embedgemma2): the files of data/docs, PDF (one scanned),
                        Word, English and Arabic

    coworker-assistant  agent (gemma4) with the tools
                          rag-search            the handbook (collection and model set by the node)
                          hr.my_profile         } the asking employee's own records in Odoo: their
                          hr.my_time_off        } e-mail is bound to the signed-in user, hidden
                          hr.request_time_off   } from the model, so nobody reaches someone else's
                          hr.colleagues         the directory
                        message + history in, reply out: a chat assistant (Chat page)

Two demo users are created (viewers: they can chat, nothing else): Julie Martin (Lyon) and Layla
Al-Otaibi (Riyadh), the employees of the same e-mail in Odoo. Their passwords are written to
flowforge/.users (keep it private).

Standard library only.
"""
import argparse
import json
import mimetypes
import pathlib
import secrets
import sys
import time
import urllib.error
import urllib.request
import uuid

HERE = pathlib.Path(__file__).resolve().parent
DEMO = HERE.parent
REPO = DEMO.parent.parent
DOCS = DEMO / "data" / "docs"
COLLECTION = "northwind-handbook"
TOOLS = {"profile": "hr.my_profile", "time-off": "hr.my_time_off", "request": "hr.request_time_off",
         "directory": "hr.colleagues"}
MINE = ["hr.my_profile", "hr.my_time_off", "hr.request_time_off"]  # bound to the asking employee
DEMO_USERS = [("julie.martin@northwind.example", "Julie Martin"), ("layla.alotaibi@northwind.example", "Layla Al-Otaibi")]


def read_env(path: pathlib.Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.split(" #")[0].strip().strip("'\"")
    return env


class Api:
    def __init__(self, base: str):
        self.base = base.rstrip("/") + "/api"
        self.token = None

    def __call__(self, method: str, path: str, body=None, ok=(200, 201, 204), raw_body: bytes | None = None,
                 content_type: str = "application/json"):
        data = raw_body if raw_body is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": content_type,
                                              **({"Authorization": f"Bearer {self.token}"} if self.token else {})})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                raw, status = r.read(), r.status
        except urllib.error.HTTPError as e:
            raw, status = e.read(), e.code
        except urllib.error.URLError as e:
            sys.exit(f"cannot reach Flowforge at {self.base}: {e.reason}")
        if status not in ok:
            sys.exit(f"{method} {path}: HTTP {status}: {raw.decode(errors='replace')[:800]}")
        return json.loads(raw) if raw else None

    def upload(self, path: pathlib.Path) -> dict:
        boundary = uuid.uuid4().hex
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{path.name}\"\r\n"
                f"Content-Type: {ctype}\r\n\r\n").encode() + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        return self("POST", "/artifacts", raw_body=body, content_type=f"multipart/form-data; boundary={boundary}")


def ensure_tools(api: Api, services: list, base: str, token: str) -> dict:
    ids = {}
    for path, name in TOOLS.items():
        url = f"{base.rstrip('/')}/{path}"
        mine = [s for s in services if s["name"] == name]
        if mine:
            s = api("GET", f"/services/{mine[0]['id']}")
            if s["adapter_config"].get("base_url", "").rstrip("/") != url:
                api("PATCH", f"/services/{s['id']}", {"adapter_config": {"base_url": url}, "auth_token": token})
            api("POST", f"/services/{s['id']}/refresh", {})
            ids[name] = s["id"]
        else:
            ids[name] = api("POST", "/services/import", {"base_url": url, "auth_token": token})["id"]
            print(f"registered {name} from {url}")
    return ids


def ensure_native(api: Api, services: list, name: str, url: str) -> str:
    mine = [s for s in services if s["name"] == name]
    if mine:
        api("POST", f"/services/{mine[0]['id']}/refresh", {})  # (its latest manifest: tool_arguments, tool_config)
        return mine[0]["id"]
    s = api("POST", "/services/import", {"base_url": url})
    print(f"registered {name}@{s['version']} from {url}")
    return s["id"]


def publish(api: Api, name: str, title: str, description: str, g: dict) -> dict:
    wf = next((w for w in api("GET", "/workflows") if w["name"] == name), None)
    if wf is None:
        wf = api("POST", "/workflows", {"name": name, "title": title, "description": description})
        print(f"created workflow {name}")
    draft = api("PUT", f"/workflows/{wf['id']}/draft", g)
    for i in draft["issues"]:
        print(f"  {i['level']}: {i.get('node_id') or ''} {i.get('field') or ''}: {i['message']}")
    if any(i["level"] == "error" for i in draft["issues"]):
        sys.exit(f"the workflow {name} has errors: not published")
    wf = api("GET", f"/workflows/{wf['id']}")
    if wf.get("draft_changed", True) or not wf.get("latest_version"):
        v = api("POST", f"/workflows/{wf['id']}/versions", {"comment": "set up by setup_flowforge.py"})
        print(f"published {name} v{v['version']}")
    else:
        print(f"{name} unchanged (v{wf['latest_version']})")
    return wf


def instance(api: Api, wf: dict, name: str, description: str) -> dict:
    inst = next((i for i in api("GET", f"/instances?workflow_id={wf['id']}") if i["name"] == name), None)
    if inst is None:
        inst = api("POST", f"/workflows/{wf['id']}/instances", {"name": name, "description": description})
        print(f"created instance {name}")
    return inst


# ------------------------------------------------------------------------------------- handbook
def handbook_graph(ids: dict, embedding_model: str, reindex: bool) -> dict:
    return {
        "params_schema": {"type": "object", "required": ["files"], "properties": {
            "files": {"type": "array", "title": "Files", "items": {"type": "object", "format": "artifact"},
                      "description": "Policies, procedures, datasheets: PDF (scanned too), Word, PowerPoint, HTML"}}},
        "nodes": [
            {"id": "convert", "service_id": ids["docling"], "position": {"x": 0, "y": 0}, "for_each": "params.files",
             "inputs": {"file": "item"}, "cache": True, "config": {"ocr": True}},
            {"id": "add", "service_id": ids["rag-ingest"], "position": {"x": 320, "y": 0},
             "inputs": {"documents": "nodes.convert.outputs[*].document", "metadata": "{source: 'handbook'}"},
             "config": {"collection": COLLECTION, "embedding_model": embedding_model, "reindex": reindex}},
        ],
        "edges": [{"source": "convert", "target": "add"}],
        "outputs": {"indexed": "nodes.add.outputs.indexed", "unchanged": "nodes.add.outputs.unchanged",
                    "documents": "nodes.add.outputs.documents[*].{name: name, status: status, chunks: chunks}"},
    }


def index_handbook(api: Api, inst: dict) -> None:
    files = sorted(p for p in DOCS.iterdir() if p.suffix in (".pdf", ".docx"))
    refs = [api.upload(p) for p in files]
    run = api("POST", f"/instances/{inst['id']}/runs", {"params": {"files": refs}})
    print(f"indexing {len(files)} handbook files (Docling with OCR, then EmbeddingGemma): run {run['id']}")
    for _ in range(900):
        r = api("GET", f"/runs/{run['id']}")
        if r["status"] in ("succeeded", "failed", "cancelled"):
            break
        time.sleep(2)
    if r["status"] != "succeeded":
        sys.exit(f"indexing {r['status']}: {json.dumps(r.get('error'))[:600]}")
    for d in r["outputs"]["documents"]:
        print(f"  {d['name']}: {d['status']} ({d['chunks']} passages)")


# ------------------------------------------------------------------------------------ assistant
SYSTEM = """You are the coworker assistant of Northwind Robotics (offices in Lyon, France, and Riyadh, Saudi
Arabia). Employees ask you about company policies and procedures, products, and their own HR matters.
Today is {{ today("%A %d %B %Y") }}.

Your tools:
- rag-search: the company handbook (leave, remote work, travel and expenses, IT security, the Riyadh
  office guide (in Arabic), product datasheets). Search it before answering any question on a policy,
  a procedure or a product, with a precise query; search again with other words if the passages do
  not answer. Search it even when another tool answers part of the question: the handbook adds the
  rules (limits, deadlines, extra approvals above an amount).
- hr_my_profile: the person asking: their office (rules differ between Lyon and Riyadh: check it
  whenever the answer depends on it), manager, who approves their time off and expenses, years of
  service.
- hr_my_time_off: their time-off balances and requests.
- hr_request_time_off: a time-off request for them in Odoo, which their approver then decides. Do
  not work out weekdays or day counts yourself: call it with confirmed=false, tell them what it says
  (the days, with their weekdays, the number of working days, the approver, and anything the policy
  says, e.g. how far ahead to ask) and ask them to confirm; when they agree, call it again with
  confirmed=true.
  Never say a request was made unless the tool answered created=true: when they agree, the call with
  confirmed=true comes first, then your reply.
- hr_colleagues: the company directory (job, department, office, work e-mail, manager).

Rules:
- Answer only from the handbook passages and the tools' answers. If they do not answer the question,
  say you do not know and suggest asking HR (hr@northwind.example). Never make up a rule or a number.
- Cite your sources at the end of the sentence: a handbook document as its file name, e.g.
  [leave-policy.pdf]; what the hr_ tools told you (their own records) as [Odoo]. Never a tool name
  in brackets.
- You only see the records of the person asking; never claim to see anyone else's leave or pay.
- Answer in the language of the question, whatever the language of the documents: an English
  question gets an English answer even from the Arabic guide (translate what it says), an Arabic
  question an Arabic answer even from an English document. Chat style: short, friendly, plain text; lists when useful."""


def assistant_graph(ids: dict, chat_model: str, embedding_model: str) -> dict:
    me = "params.chat.user.email"
    bind = "{" + ", ".join(f'"{t}": {{employee_email: {me}}}' for t in MINE) + "}"
    return {
        "params_schema": {"type": "object", "required": ["message"], "properties": {
            "message": {"type": "string", "title": "Message", "format": "textarea"},
            "history": {"type": "array", "title": "Conversation so far", "default": [],
                        "items": {"type": "object", "properties": {"role": {"type": "string"}, "content": {"type": "string"}}}},
            "chat": {"type": "object", "title": "Chat", "description": "Who is asking (set by the chat)",
                     "properties": {"conversation_id": {"type": "string"}, "channel": {"type": "string"},
                                    "user": {"type": ["object", "null"], "properties": {
                                        "email": {"type": "string"}, "name": {"type": ["string", "null"]}}}}}}},
        "nodes": [
            {"id": "agent", "service_id": ids["agent"], "position": {"x": 0, "y": 0},
             "templates": {"system": SYSTEM},
             "inputs": {"prompt": "params.message", "history": "params.history", "tool_arguments": bind},
             "config": {"chat_model": chat_model, "max_turns": 8, "max_tokens": 2000,
                        "tools": ["rag-search"] + list(TOOLS.values()),
                        "tool_config": {"rag-search": {"collection": COLLECTION, "embedding_model": embedding_model,
                                                       "min_score": 0.3}}}},
        ],
        "edges": [],
        "outputs": {"reply": "nodes.agent.outputs.text",
                    "tool_calls": "nodes.agent.outputs.steps[*].{tool: tool, ok: ok, error: error}",
                    "sources": "nodes.agent.outputs.steps[?tool=='rag-search'].output.hits[][].document",
                    "requested": "nodes.agent.outputs.steps[?tool=='hr_request_time_off' && ok].output.created"},
    }


def demo_users(api: Api) -> None:
    existing = {u["email"]: u for u in api("GET", "/users")}
    out = HERE / ".users"
    lines = out.read_text().splitlines() if out.exists() else []
    for email, name in DEMO_USERS:
        if email in existing:
            continue
        pw = secrets.token_urlsafe(12)
        api("POST", "/users", {"email": email, "password": pw, "full_name": name, "role": "viewer"})
        lines.append(f"{email} {pw}")
        print(f"created user {email} (viewer)")
    if lines:
        out.write_text("\n".join(lines) + "\n")
        out.chmod(0o600)
        print(f"demo users' passwords: {out}")


def main() -> None:
    ff_env, demo_env = read_env(REPO / ".env"), read_env(DEMO / ".env")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", default="http://localhost:8000", help="Flowforge API root")
    ap.add_argument("--email", default=ff_env.get("FLOWFORGE_ADMIN_EMAIL"))
    ap.add_argument("--password", default=ff_env.get("FLOWFORGE_ADMIN_PASSWORD"))
    ap.add_argument("--tools-url", default=f"http://host.docker.internal:{demo_env.get('CW_PORT', '8121')}",
                    help="The HR tools as Flowforge reaches them")
    ap.add_argument("--tools-token", default=demo_env.get("SERVICE_TOKEN"), help="Their SERVICE_TOKEN")
    ap.add_argument("--chat-model", default="gemma4", help="Declared chat model with tool calling")
    ap.add_argument("--embedding-model", default="embedgemma2", help="Declared embedding model")
    ap.add_argument("--reindex", action="store_true", help="embed every handbook file again")
    ap.add_argument("--skip-index", action="store_true", help="do not index the handbook")
    a = ap.parse_args()
    if not a.email or not a.password:
        sys.exit("give --email and --password (Flowforge sign-in)")
    if not a.tools_token:
        sys.exit("give --tools-token (the SERVICE_TOKEN of ../.env)")

    api = Api(a.api)
    api.token = api("POST", "/auth/login", {"email": a.email, "password": a.password})["access_token"]
    models = {m["name"] for m in api("GET", "/models")}
    for m in (a.chat_model, a.embedding_model):
        if m not in models:
            sys.exit(f"no model named {m!r} on the Models page: declare it first")
    services = api("GET", "/services")
    ids = ensure_tools(api, services, a.tools_url, a.tools_token)
    for name, url in (("agent", "http://agent:8000"), ("docling", "http://docling-convert:8000"),
                      ("rag-ingest", "http://rag-ingest:8000"), ("rag-search", "http://rag-search:8000")):
        ids[name] = ensure_native(api, services, name, url)

    wf = publish(api, "coworker-handbook", "Coworker handbook: indexing",
                 "Converts the handbook files with Docling (OCR for scans) and adds them to the northwind-handbook "
                 "collection.", handbook_graph(ids, a.embedding_model, a.reindex))
    if not a.skip_index:
        index_handbook(api, instance(api, wf, "handbook", "The files of data/docs"))

    wf = publish(api, "coworker-assistant", "Coworker assistant",
                 "Answers employees from the handbook and their own HR records in Odoo; requests time off.",
                 assistant_graph(ids, a.chat_model, a.embedding_model))
    inst = instance(api, wf, "coworkers", "For all employees, in Chat")
    inst = api("PUT", f"/instances/{inst['id']}", {"chat_enabled": True, "chat_settings": {
        "title": "Ask Northwind",
        "welcome": "Hi! I know the handbook (leave, remote work, travel and expenses, IT, the Riyadh office) and your "
                   "own HR records: your time off, your manager, who approves what. I can also request time off "
                   "for you. What would you like to know?\n\nمرحباً! يمكنك أن تسألني بالعربية أيضاً.",
        "placeholder": "Ask about a policy, your leave, a colleague…"}})
    for m in inst.get("chat_issues") or []:
        print(f"  chat: {m}")
    demo_users(api)
    print("\nready: sign in as a demo user and open Chat → Ask Northwind")


if __name__ == "__main__":
    main()
