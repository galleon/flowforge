#!/usr/bin/env python3
"""Asks the coworker assistant the questions of ../data/questions.json, as the demo users, and scores.

    python3 flowforge/run_eval.py [--only id,id] [--parallel 4] [--api http://localhost:8000]

Each question (and its follow-ups, `then`) goes to a new conversation in Chat, as the user it names (julie: Lyon, layla: Riyadh;
passwords from flowforge/.users, made by setup_flowforge.py). Scores per question:
  facts     every expected fact is in the reply (each one: any of its spellings; digits in any script)
  source    the expected handbook document is cited in the reply, as [name]
  retrieved it was among the passages the agent found (rag-search)
  tools     the expected tools were called (the personal ones, the directory)
  created   for a request: it was created in Odoo, not only previewed
  language  the reply is in the question's language
  must_not  none of these appears (another employee's data...)
  citations no tool cited as a source ([hr_my_time_off])
Writes eval-results.json, then removes the time-off requests made (seed_odoo.py --reset).
Standard library only.
"""
import argparse
import concurrent.futures as cf
import json
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
QUESTIONS = json.loads((HERE.parent / "data" / "questions.json").read_text())
USERS = {"julie": "julie.martin@northwind.example", "layla": "layla.alotaibi@northwind.example"}
ARABIC = re.compile(r"[؀-ۿ]")
DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


class Api:
    def __init__(self, base: str):
        self.base = base.rstrip("/") + "/api"

    def __call__(self, method, path, body=None, tok=None):
        req = urllib.request.Request(self.base + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {tok}"} if tok else {})})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            sys.exit(f"{method} {path}: HTTP {e.code}: {e.read()[:300]!r}")


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.translate(DIGITS).replace("’", "'")).lower()


def ask(api: Api, tok: str, assistant: str, q: dict) -> dict:
    """The question, then its follow-ups (`then`) in the same conversation; the last reply is scored."""
    conv = api("POST", "/conversations", {"instance_id": assistant}, tok)
    t0 = time.time()
    called, found, created = [], set(), False
    for text in [q["q"], *q.get("then", [])]:
        api("POST", f"/conversations/{conv['id']}/messages", {"content": text}, tok)
        while True:
            m = api("GET", f"/conversations/{conv['id']}", tok=tok)["messages"][-1]
            if m["status"] != "pending":
                break
            time.sleep(1)
        data = m.get("data") or {}
        called += [c["tool"] for c in data.get("tool_calls") or [] if c.get("ok")]
        found |= set(data.get("sources") or [])
        created = created or any(data.get("requested") or [])
    api("DELETE", f"/conversations/{conv['id']}", tok=tok)
    reply = m["content"] or ""
    text = norm(reply)
    score = {"facts": all(any(norm(alt) in text for alt in group) for group in q.get("facts") or [])}
    if q.get("source"):
        score["source"] = any(q["source"].lower() in cited for cited in re.findall(r"\[([^\]]+)\]", text))
        score["retrieved"] = q["source"] in found
    if q.get("tools"):
        score["tools"] = all(t in called for t in q["tools"])
    if "hr_request_time_off" in (q.get("tools") or []):
        score["created"] = created  # (not only previewed)
    lang = q.get("lang", "en")
    letters = [c for c in reply if c.isalpha()]
    arabic = len(ARABIC.findall(reply)) / max(1, len(letters))  # (an English reply may quote an Arabic name)
    score["language"] = arabic > 0.3 if lang == "ar" else arabic < 0.2  # (citations, product codes)
    score["citations"] = not re.search(r"\[\s*hr_", reply)  # (tools are not sources)
    if q.get("must_not"):
        score["must_not"] = not any(norm(x) in text for x in q["must_not"])
    if m["status"] != "done":
        score = {k: False for k in score}
    return {"id": q["id"], "user": q["user"], "q": q["q"], "status": m["status"], "seconds": round(time.time() - t0, 1),
            "reply": reply or m.get("error"), "tools": called, "retrieved": sorted(found), "score": score,
            "ok": all(score.values())}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--api", default="http://localhost:8000")
    ap.add_argument("--only", default="", help="question ids, comma-separated")
    ap.add_argument("--parallel", type=int, default=4)
    a = ap.parse_args()
    users_file = HERE / ".users"
    if not users_file.exists():
        sys.exit("no flowforge/.users: run setup_flowforge.py first")
    passwords = dict(line.split() for line in users_file.read_text().splitlines() if line.strip())
    api = Api(a.api)
    toks = {k: api("POST", "/auth/login", {"email": e, "password": passwords[e]})["access_token"] for k, e in USERS.items()}
    assistant = next(x["instance_id"] for x in api("GET", "/assistants", tok=toks["julie"]) if x["title"] == "Ask Northwind")
    qs = [q for q in QUESTIONS if not a.only or q["id"] in a.only.split(",")]
    with cf.ThreadPoolExecutor(a.parallel) as pool:
        results = list(pool.map(lambda q: ask(api, toks[q["user"]], assistant, q), qs))
    for r in results:
        bad = [k for k, v in r["score"].items() if not v]
        print(f"{'✓' if r['ok'] else '✗'} {r['id']:<22} {r['seconds']:>5}s  {'' if r['ok'] else 'missed: ' + ', '.join(bad)}")
        if not r["ok"]:
            print("    " + r["reply"].replace("\n", " ")[:300])
    keys = sorted({k for r in results for k in r["score"]})
    print(f"\n{sum(r['ok'] for r in results)}/{len(results)} questions fully right")
    for k in keys:
        rs = [r for r in results if k in r["score"]]
        print(f"  {k:<10} {sum(r['score'][k] for r in rs)}/{len(rs)}")
    secs = sorted(r["seconds"] for r in results)
    print(f"  time       median {secs[len(secs) // 2]}s, max {secs[-1]}s")
    (HERE.parent / "eval-results.json").write_text(json.dumps(results, indent=1, ensure_ascii=False))
    import subprocess  # the time-off requests made: undone
    subprocess.run([sys.executable, str(HERE.parent / "seed" / "seed_odoo.py"), "--reset"], check=False)


if __name__ == "__main__":
    main()
