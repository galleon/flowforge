"""Token usage and cost: what services report, how the platform prices and adds it up."""
from app import usage
from app.engine.activities import _Progress


def entry(**kw):
    return usage.normalize({"model": "m", **kw})[0]


def test_normalize_drops_junk_and_empty_calls():
    assert usage.normalize(None) == [] and usage.normalize("x") == []
    assert usage.normalize([{"model": "m"}, 3, {"model": "m", "input_tokens": -5}]) == []
    (e,) = usage.normalize({"declared": "local", "input_tokens": "12", "output_tokens": 3})
    assert e["model"] == "local" and e["input_tokens"] == 12 and e["cost_usd"] is None


def test_pricing_order(monkeypatch):
    monkeypatch.setenv("FLOWFORGE_MODEL_PRICES", '{"llama-x": {"input": 1, "output": 1}}')
    es = [entry(declared="cheap", input_tokens=1_000_000),            # declared model's prices
          {**entry(input_tokens=10), "model": "llama-x"},              # settings
          {**entry(output_tokens=1_000_000), "model": "claude-sonnet-5-5-20261001"},  # list prices, dated id
          {**entry(input_tokens=5, cost_usd=0.5)},                     # the service knows best
          {**entry(input_tokens=5), "model": "mystery"}]               # nobody knows
    usage.price(es, {"cheap": {"input": 0.5, "output": 1.0}})
    assert [e["cost_usd"] for e in es] == [0.5, 0.00001, 10.0, 0.5, None]
    assert [e["priced_by"] for e in es][:2] == ["declared", "settings"] and es[3]["priced_by"] == "service"
    s = usage.summarize(es)
    assert s["calls"] == 5 and s["cost_usd"] == 11.00001 and s["unpriced"]
    assert s["by_model"][0]["model"] == "claude-sonnet-5-5-20261001"


def test_cache_tokens_and_long_prompts():
    (e,) = usage.price([entry(input_tokens=1_000_000, cache_read_tokens=1_000_000, cache_write_tokens=1_000_000)],
                       {"d": None})
    assert e["cost_usd"] is None  # model "m" is unknown
    (e,) = usage.price([{**entry(input_tokens=100, cache_read_tokens=1_000_000, cache_write_tokens=1_000_000),
                         "model": "claude-opus-5-5"}], {})
    assert e["cost_usd"] == round((100 * 4 + 1_000_000 * 0.2 + 1_000_000 * 5) / 1e6, 8)
    (e,) = usage.price([{**entry(input_tokens=200_000), "model": "claude-haiku-5-5"}], {})
    assert e["cost_usd"] == 0.1  # over 100K: $0.50 per MTok
    (e,) = usage.price([entry(declared="d", input_tokens=1_000_000, cache_read_tokens=1_000_000)],
                       {"d": {"input": 2.0, "output": 1.0}})
    assert e["cost_usd"] == 4.0  # no cache price: charged as input


def test_a_job_followed_again_is_counted_once():
    p = _Progress("run", "node", -1)
    p.usage_job("call-1")
    p.usage_total([{"model": "m", "input_tokens": 1}])  # a failed sync call
    p.usage_job("job-a")
    p.usage_add({"model": "m", "input_tokens": 2})
    p.usage_add({"model": "m", "input_tokens": 3})
    p.usage_job("job-a")  # the worker restarted and follows the same job
    p.usage_total([{"model": "m", "input_tokens": 2}, {"model": "m", "input_tokens": 3},
                   {"model": "m", "input_tokens": 4}])
    assert [e["input_tokens"] for e in p.usage_prev + p.usage_cur] == [1, 2, 3, 4]
    p.usage_total(None)  # a status without usage changes nothing
    assert len(p.usage_cur) == 3
