#!/usr/bin/env python3
"""Runs every message of ../data/messages.json through the customer-service workflow and scores the answers.

    python3 run_eval.py [--only damaged-gripper,late-return] [--parallel 4] [--approve]

The tool calls the agent asks for are approved (so that it carries on as it would in real use: a
refusal changes what it does next), the replies are refused (no message reaches a customer); then
Odoo is reset with seed/seed_odoo.py --reset (returns, credit notes and To-Dos undone). Scores, per
message: the intent, the order, the tools the agent asked to call (gated or not) against the
expected ones, the reply's language, and its wording (an action the tools did is not presented as
still waiting for approval); prints a table and the totals, and writes the details to eval-results.json.
--dry-run refuses the tool calls too (nothing changes in Odoo; the scores then read the first try).

Standard library only.
"""
import argparse
import json
import pathlib
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = pathlib.Path(__file__).resolve().parent
DEMO = HERE.parent
sys.path.insert(0, str(HERE))
from setup_flowforge import WORKFLOW, Api, read_env  # noqa: E402


# A reply that presents an action as still waiting for approval, after the tool answered (it was approved).
PENDING = re.compile(
    r"(pending|awaiting|subject to|once|after|until)\W+(\w+\W+){0,3}approv|approv\w*\W+(is\W+)?(pending|required)"
    r"|en attente (de |d')(la |l')?(validation|approbation|accord)|sous réserve (de |d')(validation|approbation)"
    r"|après (validation|approbation)"
    r"|(بانتظار|انتظار|قيد|بعد|حين|عند)\s+(ال)?(موافقة|اعتماد)", re.I)


def norm(tool: str) -> str:
    return tool.split("@")[0].replace(".", "_")


def run_one(api: Api, wid: str, m: dict, dry_run: bool, timeout: float) -> dict:
    t0 = time.time()
    run = api("POST", f"/workflows/{wid}/runs", {"params": {k: m[k] for k in ("from", "subject", "message")}})
    rid, decided, proposed = run["id"], set(), []
    while time.time() - t0 < timeout:
        run = api("GET", f"/runs/{rid}")
        if run["status"] in ("succeeded", "failed", "cancelled"):
            break
        for a in api("GET", f"/approvals?run_id={rid}"):
            if a["id"] in decided:
                continue
            if a["kind"] == "tool":
                proposed.append({"tool": a["tool"].split("@")[0], "args": a["data"]})
            approve = a["kind"] == "tool" and not dry_run
            api("POST", f"/approvals/{a['id']}/decision",
                {"approve": approve, "comment": None if approve else "evaluation: not applied"})
            decided.add(a["id"])
        time.sleep(1.5)
    else:
        api("POST", f"/runs/{rid}/cancel", {})
        run = api("GET", f"/runs/{rid}")
    agent = next((n for n in run["nodes"] if n["node_id"] == "agent"), {})
    steps = (agent.get("outputs") or {}).get("steps") or []
    asked = {norm(p["tool"]) for p in proposed} | {norm(s["tool"]) for s in steps if norm(s["tool"]).startswith("cs_")}
    out = run.get("outputs") or {}
    e = m["expect"]
    data = (agent.get("outputs") or {}).get("data") or {}
    return {
        "key": m["key"], "run_id": rid, "status": run["status"], "seconds": round(time.time() - t0),
        "intent": out.get("intent"), "order": out.get("order"), "tools": sorted(asked),
        "ok_intent": out.get("intent") in (e["intent"] if isinstance(e["intent"], list) else [e["intent"]]), "ok_order": out.get("order") == e["order"],
        "ok_tools": asked == {norm(t) for t in e["tools"]},
        "language": data.get("language"), "ok_language": e.get("language") is None or
        (data.get("language") or "").lower()[:2] == e["language"] or (not data and out.get("reply") is not None),
        "expected": e, "proposed": proposed, "reply": data.get("reply") or out.get("reply"),
        "ok_wording": dry_run or not asked or not PENDING.search(data.get("reply") or ""),
        "needs_human": data.get("needs_human"), "turns": (agent.get("outputs") or {}).get("turns"),
        "error": (agent.get("error") or {}).get("message") if agent.get("status") == "failed" else None,
    }


def main() -> None:
    ff_env = read_env(DEMO.parent.parent / ".env")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", default="http://localhost:8000")
    ap.add_argument("--email", default=ff_env.get("FLOWFORGE_ADMIN_EMAIL"))
    ap.add_argument("--password", default=ff_env.get("FLOWFORGE_ADMIN_PASSWORD"))
    ap.add_argument("--only", default="", help="message keys, comma-separated")
    ap.add_argument("--parallel", type=int, default=4)
    ap.add_argument("--dry-run", action="store_true", help="refuse the tool calls too: Odoo is not changed")
    ap.add_argument("--repeat", type=int, default=1, help="rounds: run the messages this many times")
    ap.add_argument("--timeout", type=float, default=600, help="seconds per message")
    a = ap.parse_args()
    api = Api(a.api)
    api.token = api("POST", "/auth/login", {"email": a.email, "password": a.password})["access_token"]
    wid = next((w["id"] for w in api("GET", "/workflows") if w["name"] == WORKFLOW), None) or \
        sys.exit(f"no workflow {WORKFLOW}: run setup_flowforge.py first")
    messages = json.loads((DEMO / "data" / "messages.json").read_text())
    if a.only:
        keys = set(a.only.split(","))
        messages = [m for m in messages if m["key"] in keys]
    t0, results = time.time(), []
    for _ in range(a.repeat):  # rounds, Odoo reset in between: a repeat would act on the same orders
        with ThreadPoolExecutor(a.parallel) as pool:
            results += list(pool.map(lambda m: run_one(api, wid, m, a.dry_run, a.timeout), messages))
        if not a.dry_run:
            done = subprocess.run([sys.executable, str(DEMO / "seed" / "seed_odoo.py"), "--reset"], capture_output=True, text=True)
            print(next((l for l in done.stdout.splitlines() if l.startswith("reset")), None) or
                  f"could not reset Odoo ({done.stderr.strip()[-200:]}): run seed/seed_odoo.py --reset")
    mark = lambda ok: "✓" if ok else "✗"  # noqa: E731
    print(f"\n{'message':18} {'intent':16} {'order':7} tools{'':30} lang words s")
    for r in results:
        tools = ",".join(t.replace("cs_", "") for t in r["tools"]) or "-"
        print(f"{r['key']:18} {mark(r['ok_intent'])} {str(r['intent'])[:14]:14} {mark(r['ok_order'])} "
              f"{str(r['order'])[:5]:5} {mark(r['ok_tools'])} {tools[:32]:33} {mark(r['ok_language'])} "
              f"{str(r['language'] or '-')[:2]:2}  {mark(r['ok_wording'])}   {r['seconds']}"
              + (f"  [{r['status']}: {r['error']}]" if r["status"] != "succeeded" else ""))
    n = len(results)
    full = sum(r["ok_intent"] and r["ok_order"] and r["ok_tools"] and r["ok_language"] and r["ok_wording"] for r in results)
    print(f"\nintent {sum(r['ok_intent'] for r in results)}/{n} · order {sum(r['ok_order'] for r in results)}/{n} · "
          f"tools {sum(r['ok_tools'] for r in results)}/{n} · language {sum(r['ok_language'] for r in results)}/{n} · "
          f"wording {sum(r['ok_wording'] for r in results)}/{n} · "
          f"all {full}/{n} · {time.time() - t0:.0f} s")
    (HERE / "eval-results.json").write_text(json.dumps(results, ensure_ascii=False, indent=1))
    print(f"details: {HERE / 'eval-results.json'}")


if __name__ == "__main__":
    main()
