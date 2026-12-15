"""Token usage and cost of model calls, as services report them.

A service reports one entry per model call, next to its outputs (see the service contract):

    {"model": "claude-opus-5-5", "declared": null, "input_tokens": 1200, "output_tokens": 350,
     "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": null}

- `model`: the model id that ran (at the provider or the server).
- `declared`: the name of the declared model used (Models page), when it was one.
- `input_tokens` counts **uncached** input only; tokens read from or written to a prompt cache are
  `cache_read_tokens` / `cache_write_tokens` (the Anthropic convention; an OpenAI-compatible
  server's `prompt_tokens` includes its `cached_tokens`, so services subtract them).
- `cost_usd`: optional; when the service knows the price (an API that returns it), it wins.

The platform prices the others when it records them, so a run keeps the prices of its day:
1. a declared model's prices (Models page, USD per million tokens);
2. FLOWFORGE_MODEL_PRICES (JSON: {"<model id>": {"input": …, "output": …, "cache_read": …,
   "cache_write": …}}), for models not declared on the platform or to override the table below;
3. the built-in table of Claude list prices (Anthropic API, standard speed).
Entries priced by none of these keep `cost_usd: null`: their tokens count, their cost is unknown.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Iterable

log = logging.getLogger("flowforge.usage")

TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
PRICE_FIELDS = ("input", "output", "cache_read", "cache_write")

#: Claude list prices on the Anthropic API, USD per million tokens: input, output, cache reads,
#: 5-minute cache writes (standard speed, no batch discount). As published on PRICES_AS_OF.
PRICES_AS_OF = "2026-11-03"
CLAUDE_PRICES: dict[str, tuple[float, float, float, float]] = {
    "claude-fable-5-2": (8.0, 40.0, 0.20, 10.0),
    "claude-mythos-5-2": (8.0, 40.0, 0.20, 10.0),
    "claude-fable-5-1": (10.0, 50.0, 0.25, 12.5),
    "claude-mythos-5-1": (10.0, 50.0, 0.25, 12.5),
    "claude-fable-5": (10.0, 50.0, 1.0, 12.5),
    "claude-mythos-5": (10.0, 50.0, 1.0, 12.5),
    "claude-opus-5-5": (4.0, 20.0, 0.20, 5.0),
    "claude-opus-5": (5.0, 25.0, 0.50, 6.25),
    "claude-opus-4-8": (5.0, 25.0, 0.50, 6.25),
    "claude-opus-4-7": (5.0, 25.0, 0.50, 6.25),
    "claude-opus-4-6": (5.0, 25.0, 0.50, 6.25),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10, 2.5),
    "claude-sonnet-5": (2.0, 10.0, 0.20, 2.5),
    "claude-sonnet-4-6": (3.0, 15.0, 0.30, 3.75),
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
    "claude-haiku-4-5": (1.0, 5.0, 0.10, 1.25),
}
#: Claude Haiku 5.5 has a second rate card for prompts over 100K tokens.
LONG_PROMPT = {"claude-haiku-5-5": (100_000, (0.50, 2.50, 0.05, 0.625))}


def _int(v: Any) -> int:
    try:
        return max(0, int(v or 0))
    except (TypeError, ValueError):
        return 0


def normalize(raw: Any) -> list[dict]:
    """What a service reported (an entry or a list of them), cleaned; bad entries are dropped."""
    items = raw if isinstance(raw, list) else [raw] if isinstance(raw, dict) else []
    out = []
    for e in items:
        if not isinstance(e, dict):
            continue
        model = str(e.get("model") or e.get("declared") or "").strip()[:200]
        entry = {"model": model or "unknown", "declared": (str(e["declared"])[:64] if e.get("declared") else None)}
        entry |= {f: _int(e.get(f)) for f in TOKEN_FIELDS}
        cost = e.get("cost_usd")
        entry["cost_usd"] = float(cost) if isinstance(cost, (int, float)) and cost >= 0 else None
        entry["priced_by"] = "service" if entry["cost_usd"] is not None else None
        if any(entry[f] for f in TOKEN_FIELDS) or entry["cost_usd"]:
            out.append(entry)
    return out


def _override_prices() -> dict[str, dict]:
    raw = os.environ.get("FLOWFORGE_MODEL_PRICES", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return {k: v for k, v in data.items() if isinstance(v, dict)}
    except (ValueError, AttributeError):
        log.warning("FLOWFORGE_MODEL_PRICES is not a JSON object: ignored")
        return {}


def _claude_rates(model: str, prompt_tokens: int) -> tuple[float, ...] | None:
    key = next((k for k in sorted(CLAUDE_PRICES, key=len, reverse=True)
                if model == k or model.startswith(k + "-") or model.startswith("anthropic." + k)), None)
    if key is None:
        return None
    if key in LONG_PROMPT and prompt_tokens > LONG_PROMPT[key][0]:
        return LONG_PROMPT[key][1]
    return CLAUDE_PRICES[key]


def _cost(entry: dict, rates: Iterable[float | None]) -> float | None:
    inp, out_, cr, cw = list(rates)
    if inp is None and out_ is None:
        return None
    inp, out_ = inp or 0.0, out_ or 0.0
    cr = cr if cr is not None else inp  # unknown cache prices: charge them as input
    cw = cw if cw is not None else inp
    total = (entry["input_tokens"] * inp + entry["output_tokens"] * out_
             + entry["cache_read_tokens"] * cr + entry["cache_write_tokens"] * cw)
    return round(total / 1_000_000, 8)


def price(entries: list[dict], declared: dict[str, dict | None]) -> list[dict]:
    """Fill in `cost_usd` where the service did not. `declared`: declared model name -> its prices."""
    overrides = _override_prices()
    for e in entries:
        if e.get("cost_usd") is not None:
            continue
        prompt = e["input_tokens"] + e["cache_read_tokens"] + e["cache_write_tokens"]
        p = declared.get(e.get("declared") or "") or declared.get(e["model"])
        if p and (p.get("input") is not None or p.get("output") is not None):
            e["cost_usd"], e["priced_by"] = _cost(e, (p.get(f) for f in PRICE_FIELDS)), "declared"
        elif e["model"] in overrides:
            o = overrides[e["model"]]
            e["cost_usd"], e["priced_by"] = _cost(e, (o.get(f) for f in PRICE_FIELDS)), "settings"
        elif (rates := _claude_rates(e["model"], prompt)) is not None:
            e["cost_usd"], e["priced_by"] = _cost(e, rates), f"list prices {PRICES_AS_OF}"
    return entries


def summarize(entries: Iterable[dict]) -> dict | None:
    """Totals of a node or a run, and per model. None when nothing was reported."""
    entries = [e for e in entries if isinstance(e, dict)]
    if not entries:
        return None
    by: dict[str, dict] = {}
    for e in entries:
        key = e.get("declared") or e.get("model") or "unknown"
        m = by.setdefault(key, {"model": key, "calls": 0, **{f: 0 for f in TOKEN_FIELDS}, "cost_usd": 0.0,
                                "unpriced": False})
        m["calls"] += 1
        for f in TOKEN_FIELDS:
            m[f] += _int(e.get(f))
        if e.get("cost_usd") is None:
            m["unpriced"] = True
        else:
            m["cost_usd"] += e["cost_usd"]
    models = sorted(by.values(), key=lambda m: -m["cost_usd"])
    total = {f: sum(m[f] for m in models) for f in ("calls", *TOKEN_FIELDS)}
    total["cost_usd"] = round(sum(m["cost_usd"] for m in models), 8)
    total["unpriced"] = any(m["unpriced"] for m in models)
    for m in models:
        m["cost_usd"] = round(m["cost_usd"], 8)
    return {**total, "by_model": models}
