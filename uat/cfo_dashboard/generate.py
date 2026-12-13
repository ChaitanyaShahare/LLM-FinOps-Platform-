"""Deterministic 101-day dummy dataset for UAT-16 (CFO dashboard).

Turns ``scenario.json`` into what the platform would receive from a small company:

- gateway usage events (one per LLM call) for the applications routed through the
  gateway, with the waste patterns the detectors look for: abandoned streams,
  truncation re-runs, billed failures and retries, an agent runaway, frontier models
  in development, uncached repeated prefixes, batch-eligible work on synchronous
  endpoints and short-output frontier calls;
- provider usage-report pages (OpenAI ``/v1/organization/usage/completions`` shape)
  for an account that no gateway fronts (connectors-first mode), including a key
  nobody has mapped to an application;
- provider cost-report pages for the last seven complete days (Anthropic cents,
  OpenAI dollars), monthly invoice CSVs per provider account and third-party SaaS
  invoices that never pass through the gateway;
- business outcomes per use case (the unit-economics denominator).

The provider bills are computed here from the scenario's own price table, not by the
platform's rating engine, so reconciliation compares two independent calculations.
Same seed, same bytes: ``dataset_sha256`` is checked by the UAT.

    python uat/cfo_dashboard/generate.py      # writes build/cfo_dashboard/dataset/
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import random
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MILLION = Decimal(1_000_000)
CENT = Decimal("0.01")


def load_scenario(path: Path | None = None) -> dict[str, Any]:
    return json.loads((path or HERE / "scenario.json").read_text(encoding="utf-8"))


@dataclass
class Dataset:
    scenario: dict[str, Any]
    gateway_events: list[dict[str, Any]] = field(default_factory=list)
    usage_pages: dict[str, list[dict[str, Any]]] = field(default_factory=dict)  # provider -> daily pages
    anthropic_cost_pages: list[dict[str, Any]] = field(default_factory=list)
    openai_cost_pages: dict[str, list[dict[str, Any]]] = field(default_factory=dict)  # account -> pages
    invoice_csvs: dict[str, dict[str, str]] = field(default_factory=dict)  # month -> account -> CSV text
    outcomes: list[dict[str, Any]] = field(default_factory=list)  # {day, use_case_id, units}
    billed: dict[tuple[str, str, date], Decimal] = field(default_factory=dict)  # provider truth per day

    def sha256(self) -> str:
        """Digest of everything the platform receives, for the determinism check."""
        blob = json.dumps(
            {
                "events": self.gateway_events,
                "usage": self.usage_pages,
                "anthropic_cost": self.anthropic_cost_pages,
                "openai_cost": self.openai_cost_pages,
                "invoices": self.invoice_csvs,
                "outcomes": self.outcomes,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(blob.encode()).hexdigest()


# --------------------------------------------------------------------------- prices


class Prices:
    """The provider's view of prices, used to compute what each provider bills."""

    def __init__(self, scenario: dict[str, Any]) -> None:
        self.books = scenario["price_books"]
        anth = self.books["anthropic_direct"]["contract"]
        self.anthropic_discount_from = date.fromisoformat(anth["effective_from"])
        self.anthropic_factor = 1 - Decimal(anth["discount_pct"]) / 100
        self.bedrock_factor = 1 - Decimal(self.books["aws_bedrock"].get("discount_pct", "0")) / 100
        self.openai_batch_factor = Decimal(self.books["openai_direct"]["batch_factor"])

    def rate(self, platform: str, model: str, token_class: str, day: date, batch: bool = False) -> Decimal:
        book = self.books[platform]["list"][model]
        rate = Decimal(book[token_class])
        if platform == "anthropic_direct" and day >= self.anthropic_discount_from:
            rate *= self.anthropic_factor
        if platform == "aws_bedrock":
            rate *= self.bedrock_factor
        if platform == "openai_direct" and batch:
            rate *= self.openai_batch_factor
        return rate

    def cost(self, platform: str, model: str, classes: dict[str, int], day: date, batch: bool = False) -> Decimal:
        return sum(
            (Decimal(q) * self.rate(platform, model, c, day, batch) / MILLION for c, q in classes.items() if q),
            Decimal("0"),
        )


# --------------------------------------------------------------------------- helpers


def _days(scenario: dict[str, Any]) -> list[date]:
    start = date.fromisoformat(scenario["period"]["start"])
    end = date.fromisoformat(scenario["period"]["end_inclusive"])
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def _ts(day: date, seconds: float) -> str:
    return (
        (datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(seconds=seconds))
        .isoformat()
        .replace("+00:00", "Z")
    )


def _jitter(rng: random.Random, value: int, spread: float = 0.3) -> int:
    return max(1, int(value * rng.uniform(1 - spread, 1 + spread)))


def _volume(rng: random.Random, base: float, day: date, index: int, growth: float, weekend: float) -> int:
    factor = (1 + growth) ** index * (weekend if day.weekday() >= 5 else 1.0) * rng.uniform(0.88, 1.12)
    return int(round(base * factor))


# --------------------------------------------------------------------------- gateway events


class EventFactory:
    def __init__(self, scenario: dict[str, Any], rng: random.Random) -> None:
        self.scenario = scenario
        self.rng = rng
        self.tenant_id = scenario["tenant"]["tenant_id"]
        self.region = scenario["tenant"]["home_region"]

    def base(self, app: dict[str, Any], day: date, n: int, seconds: float, model: str) -> dict[str, Any]:
        lat_lo, lat_hi = app["latency_ms"]
        total = self.rng.randint(lat_lo, lat_hi)
        return {
            "event_id": f"{app['app_id']}-{day:%Y%m%d}-{n:05d}",
            "tenant_id": self.tenant_id,
            "credential_id": f"cred-{app['app_id']}-{app['env']}",
            "app_id": app["app_id"],
            "use_case_id": app["use_case"]["id"],
            "environment": app["env"],
            "project_id": app["team_id"],
            "provider": app["provider"],
            "platform": app["platform"],
            "provider_account_id": app["account"],
            "region": self.region if app["platform"] != "openai_direct" else "global",
            "model_requested": model,
            "model_served": model,
            "service_tier": "standard",
            "api_mode": "sync",
            "stream": bool(app.get("stream")),
            "status": 200,
            "context_window": app["context_window"],
            "latency_ms": {
                "total": total,
                "ttft": int(total * self.rng.uniform(0.12, 0.3)) if app.get("stream") else None,
                "gateway_overhead": self.rng.choice([1, 1, 2, 2, 2, 3, 3, 4, 6]),
            },
            "ts_start": _ts(day, seconds),
            "ts_end": _ts(day, seconds + total / 1000),
        }


def _raw_usage(app: dict[str, Any], classes: dict[str, int], thoughts: int = 0) -> dict[str, Any]:
    """The provider's own usage block for these canonical classes."""
    platform = app["platform"]
    unc, cr, cw, out = (
        classes.get(k, 0) for k in ("input_uncached", "input_cache_read", "input_cache_write_5m", "output")
    )
    if platform == "anthropic_direct":
        return {
            "input_tokens": unc,
            "cache_read_input_tokens": cr,
            "cache_creation_input_tokens": cw,
            "output_tokens": out,
        }
    if platform == "aws_bedrock":
        return {"inputTokens": unc, "cacheReadInputTokens": cr, "cacheWriteInputTokens": cw, "outputTokens": out}
    if platform == "vertex_ai":
        return {"promptTokenCount": unc + cr, "candidatesTokenCount": out - thoughts, "thoughtsTokenCount": thoughts}
    # openai_direct and vllm (OpenAI-compatible): cached tokens are a subset of prompt tokens
    raw: dict[str, Any] = {"prompt_tokens": unc + cr, "completion_tokens": out}
    if cr:
        raw["prompt_tokens_details"] = {"cached_tokens": cr}
    return raw


def generate(scenario: dict[str, Any] | None = None) -> Dataset:
    scenario = scenario or load_scenario()
    rng = random.Random(scenario["seed"])  # noqa: S311 - reproducible dummy data, not security
    prices = Prices(scenario)
    ds = Dataset(scenario)
    factory = EventFactory(scenario, rng)
    growth = scenario["growth_per_day"]
    days = _days(scenario)
    billed: dict[tuple[str, str, date], Decimal] = defaultdict(Decimal)
    outcomes: dict[tuple[date, str], float] = defaultdict(float)

    def bill(app: dict[str, Any], model: str, classes: dict[str, int], day: date) -> None:
        if app["platform"] == "vllm":
            return  # self-hosted: the cost is the GPU bill, not per-token invoicing
        billed[(app["account"], model, day)] += prices.cost(app["platform"], model, classes, day)

    gateway_apps = [a for a in scenario["applications"] if a["capture"] == "gateway"]
    for index, day in enumerate(days):
        for app in gateway_apps:
            model = app["model"]
            after = app.get("model_after")
            if after and day >= date.fromisoformat(after["date"]):
                model = after["model"]
            if "runs_per_day" in app:
                _agent_day(ds, factory, rng, app, model, day, index, growth, bill, outcomes)
                continue
            calls = _volume(rng, app["calls_per_day"], day, index, growth, app["weekend_factor"])
            lo, hi = app["hours"]
            starts = sorted(rng.uniform(lo * 3600, hi * 3600 - 60) for _ in range(calls))
            n = 0
            for seconds in starts:
                n += 1
                n = _one_call(ds, factory, rng, app, model, day, n, seconds, bill)
            outcomes[(day, app["use_case"]["id"])] += calls * app["outcome_per_call"]

    _connector_usage(ds, scenario, rng, prices, days, growth, billed, outcomes)
    _bypass(scenario, billed)
    ds.billed = dict(billed)
    _cost_reports(ds, scenario, billed, days)
    _invoices(ds, scenario, billed, days)
    ds.outcomes = [
        {"day": d.isoformat(), "use_case_id": uc, "units": int(round(units))}
        for (d, uc), units in sorted(outcomes.items())
        if round(units) > 0
    ]
    return ds


def _one_call(
    ds: Dataset,
    factory: EventFactory,
    rng: random.Random,
    app: dict[str, Any],
    model: str,
    day: date,
    n: int,
    seconds: float,
    bill: Any,
) -> int:
    """Append one call (and any re-run it causes). Returns the last sequence number used."""
    tok = app["tokens"]
    pat = app.get("patterns", {})
    classes = {"input_uncached": _jitter(rng, tok["uncached"]), "output": _jitter(rng, tok["output"])}
    thoughts = 0
    if "thoughts" in tok:
        thoughts = _jitter(rng, tok["thoughts"])
        classes["output"] += thoughts
    if "cached_prefix" in tok:
        if rng.random() < 1 / app["cache_write_every"]:
            classes["input_cache_write_5m"] = tok["cached_prefix"]
        else:
            classes["input_cache_read"] = tok["cached_prefix"]
    ev = factory.base(app, day, n, seconds, model)
    if app.get("prefix_hashes"):
        ev["prefix_hash"] = rng.choice(app["prefix_hashes"])
    if app["app_id"] == "support-assistant":
        ev["session_id_hash"] = f"s:{day:%m%d}-{n // 3:04d}"
    ev["finish_reason"] = "stop" if app["provider"] in ("openai", "vllm") else "end_turn"

    # Abandoned stream: the user leaves; generation continues unless the gateway cancels it.
    if rng.random() < pat.get("abandoned_stream_rate", 0):
        ev.update(status=499, client_disconnected=True, billed_on_failure=True)
        ev["tokens_after_disconnect"] = int(classes["output"] * rng.uniform(0.4, 0.8))
    ev["raw_usage"] = _raw_usage(app, classes, thoughts)
    ds.gateway_events.append(ev)
    bill(app, model, classes, day)

    # Billed failure (overloaded / timed out after generation started), then a retry.
    if rng.random() < pat.get("billed_failure_rate", 0) and not ev.get("client_disconnected"):
        ev.update(status=rng.choice([504, 529]), finish_reason=None, error_category="timeout")
        partial = {"input_uncached": classes["input_uncached"], "output": int(classes["output"] * 0.5)}
        ev["raw_usage"] = _raw_usage(app, partial)
        # replace the bill of the full call with the partial one, then bill the retry
        bill(app, model, {k: -v for k, v in classes.items()}, day)
        bill(app, model, partial, day)
        n += 1
        retry = factory.base(app, day, n, seconds + 30, model)
        retry.update(
            attempt=2,
            retry_of=ev["event_id"],
            finish_reason=ev.get("finish_reason") or "end_turn",
            prefix_hash=ev.get("prefix_hash"),
            raw_usage=_raw_usage(app, classes),
        )
        ds.gateway_events.append(retry)
        bill(app, model, classes, day)

    # Truncation: output hits max_tokens; the job runs the same document again.
    if rng.random() < pat.get("truncation_rate", 0):
        cut = {"input_uncached": classes["input_uncached"], "output": pat["max_tokens"]}
        ev.update(finish_reason="length", raw_usage=_raw_usage(app, cut))
        bill(app, model, {k: -v for k, v in classes.items()}, day)
        bill(app, model, cut, day)
        n += 1
        rerun = factory.base(app, day, n, seconds + 90, model)
        rerun.update(attempt=2, retry_of=ev["event_id"], finish_reason="end_turn", raw_usage=_raw_usage(app, classes))
        ds.gateway_events.append(rerun)
        bill(app, model, classes, day)
    return n


def _agent_day(
    ds: Dataset,
    factory: EventFactory,
    rng: random.Random,
    app: dict[str, Any],
    model: str,
    day: date,
    index: int,
    growth: float,
    bill: Any,
    outcomes: dict[tuple[date, str], float],
) -> None:
    runs = _volume(rng, app["runs_per_day"], day, index, growth, app["weekend_factor"])
    runaway = day.isoformat() in app["patterns"].get("runaway_days", [])
    n = 0
    for run in range(runs):
        steps = max(2, int(rng.gauss(app["steps_per_run"], 2)))
        if runaway and run == 0:
            steps = app["patterns"]["runaway_steps"]
        t = rng.uniform(0, 86400 - steps * 40 - 60)
        workflow = f"wf-{day:%Y%m%d}-{run:03d}"
        for step in range(steps):
            n += 1
            classes = {
                "input_uncached": _jitter(rng, app["tokens"]["uncached"]),
                "output": _jitter(rng, app["tokens"]["output"]),
            }
            ev = factory.base(app, day, n, t + step * 35, model)
            ev.update(workflow_id=workflow, agent_run_id=workflow, step_id=f"step-{step + 1}", finish_reason="end_turn")
            if rng.random() < app["patterns"]["billed_failure_rate"]:
                partial = {"input_uncached": classes["input_uncached"], "output": int(classes["output"] * 0.4)}
                ev.update(status=504, finish_reason=None, error_category="timeout", raw_usage=_raw_usage(app, partial))
                ds.gateway_events.append(ev)
                bill(app, model, partial, day)
                n += 1
                retry = factory.base(app, day, n, t + step * 35 + 12, model)
                retry.update(
                    workflow_id=workflow,
                    agent_run_id=workflow,
                    step_id=f"step-{step + 1}",
                    attempt=2,
                    retry_of=ev["event_id"],
                    finish_reason="end_turn",
                    raw_usage=_raw_usage(app, classes),
                )
                ds.gateway_events.append(retry)
            else:
                ev["raw_usage"] = _raw_usage(app, classes)
                ds.gateway_events.append(ev)
            bill(app, model, classes, day)
    outcomes[(day, app["use_case"]["id"])] += runs * app["outcome_per_run"]


# --------------------------------------------------------------------------- connectors-first usage


def _connector_usage(
    ds: Dataset,
    scenario: dict[str, Any],
    rng: random.Random,
    prices: Prices,
    days: list[date],
    growth: float,
    billed: dict[tuple[str, str, date], Decimal],
    outcomes: dict[tuple[date, str], float],
) -> None:
    cfg = scenario["connector_usage"]["openai"]
    account = cfg["account"]
    mappings = cfg["mappings"]
    pages = []
    for index, day in enumerate(days):
        start = int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())
        results = []
        for b in cfg["buckets"]:
            f = (1 + growth) ** index * (b["weekend_factor"] if day.weekday() >= 5 else 1.0) * rng.uniform(0.85, 1.15)
            total_in, cached = int(b["input"] * f), int(b["cached"] * f)
            output, requests = int(b["output"] * f), max(1, int(b["requests"] * f))
            results.append(
                {
                    "object": "organization.usage.completions.result",
                    "input_tokens": total_in,
                    "input_cached_tokens": cached,
                    "output_tokens": output,
                    "input_audio_tokens": 0,
                    "output_audio_tokens": 0,
                    "num_model_requests": requests,
                    "project_id": b["project_id"],
                    "user_id": None,
                    "api_key_id": b["api_key_id"],
                    "model": b["model"],
                    "batch": b["batch"],
                }
            )
            classes = {"input_uncached": total_in - cached, "input_cache_read": cached, "output": output}
            billed[(account, b["model"], day)] += prices.cost("openai_direct", b["model"], classes, day, b["batch"])
            owner = mappings.get(b["api_key_id"]) or mappings.get(b["project_id"])
            if owner and b["outcome_per_request"]:
                outcomes[(day, owner["use_case_id"])] += requests * b["outcome_per_request"]
        pages.append(
            {
                "object": "page",
                "data": [{"object": "bucket", "start_time": start, "end_time": start + 86400, "results": results}],
                "has_more": False,
                "next_page": None,
            }
        )
    ds.usage_pages["openai"] = pages


def _bypass(scenario: dict[str, Any], billed: dict[tuple[str, str, date], Decimal]) -> None:
    """Calls made straight to the provider with a key the gateway never saw."""
    for b in scenario["billing"]["bypass"]:
        d = date.fromisoformat(b["from"])
        while d <= date.fromisoformat(b["to"]):
            billed[(b["account"], b["model"], d)] += Decimal(b["daily_usd"])
            d += timedelta(days=1)


# --------------------------------------------------------------------------- provider cost reports & invoices


def _cost_reports(
    ds: Dataset, scenario: dict[str, Any], billed: dict[tuple[str, str, date], Decimal], days: list[date]
) -> None:
    """Cost-API pages for the last seven complete days."""
    last7 = days[-7:]
    lag = scenario["billing"]["timing_lag_day"]
    for d in last7:
        start_iso = f"{d.isoformat()}T00:00:00Z"
        end_iso = f"{(d + timedelta(days=1)).isoformat()}T00:00:00Z"
        results = [
            {
                "amount": str((amount * 100).quantize(Decimal("0.01"), ROUND_HALF_UP)),
                "currency": "USD",
                "model": model,
                "description": f"{model} usage",
            }
            for (account, model, day), amount in sorted(billed.items())
            if account == "pa-anthropic-main" and day == d
        ]
        ds.anthropic_cost_pages.append(
            {"data": [{"starting_at": start_iso, "ending_at": end_iso, "results": results}], "has_more": False}
        )
        for account in ("pa-openai-main", "pa-openai-marketing"):
            share = (
                Decimal(lag["share_billed"])
                if (account == lag["account"] and d.isoformat() == lag["date"])
                else Decimal(1)
            )
            start = int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp())
            items = [
                {
                    "object": "organization.costs.result",
                    "amount": {"value": float((amount * share).quantize(Decimal("0.000001"))), "currency": "usd"},
                    "line_item": f"{model}, input+output",
                    "project_id": None,
                }
                for (acc, model, day), amount in sorted(billed.items())
                if acc == account and day == d
            ]
            ds.openai_cost_pages.setdefault(account, []).append(
                {
                    "object": "page",
                    "data": [{"object": "bucket", "start_time": start, "end_time": start + 86400, "results": items}],
                    "has_more": False,
                }
            )


def _invoices(
    ds: Dataset, scenario: dict[str, Any], billed: dict[tuple[str, str, date], Decimal], days: list[date]
) -> None:
    """Monthly invoice CSVs for every closed month (the current month is still open)."""
    today = date.fromisoformat(scenario["period"]["today"])
    months = sorted({(d.year, d.month) for d in days if (d.year, d.month) != (today.year, today.month)})
    for year, month in months:
        first = date(year, month, 1)
        last = (date(year + (month == 12), month % 12 + 1, 1)) - timedelta(days=1)
        per_account: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
        for (account, model, day), amount in billed.items():
            if first <= day <= last:
                per_account[account][model] += amount
        for b in scenario["billing"]["saas_invoices"]:
            per_account["pa-saas-tools"][b["meter"]] += Decimal(b["monthly_usd"])
        key = f"{year}-{month:02d}"
        ds.invoice_csvs[key] = {}
        for account in sorted(per_account):
            buf = io.StringIO()
            w = csv.writer(buf, lineterminator="\n")
            w.writerow(
                [
                    "period_start",
                    "period_end",
                    "model_or_meter",
                    "billed_cost",
                    "credits_applied",
                    "tax_amount",
                    "currency",
                ]
            )
            for model, amount in sorted(per_account[account].items()):
                w.writerow(
                    [first.isoformat(), last.isoformat(), model, amount.quantize(CENT, ROUND_HALF_UP), "0", "0", "USD"]
                )
            ds.invoice_csvs[key][account] = buf.getvalue()


# --------------------------------------------------------------------------- CLI


def write(ds: Dataset, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    with (out / "gateway_events.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
        for ev in ds.gateway_events:
            fh.write(json.dumps(ev, sort_keys=True) + "\n")
    (out / "openai_usage_pages.json").write_text(json.dumps(ds.usage_pages["openai"]), encoding="utf-8")
    (out / "anthropic_cost_pages.json").write_text(json.dumps(ds.anthropic_cost_pages), encoding="utf-8")
    (out / "openai_cost_pages.json").write_text(json.dumps(ds.openai_cost_pages), encoding="utf-8")
    for month, accounts in ds.invoice_csvs.items():
        for account, text in accounts.items():
            (out / f"invoice_{month}_{account}.csv").write_text(text, encoding="utf-8", newline="\n")
    (out / "outcomes.json").write_text(json.dumps(ds.outcomes), encoding="utf-8")
    (out / "SHA256").write_text(ds.sha256() + "\n", encoding="utf-8")


if __name__ == "__main__":
    dataset = generate()
    target = ROOT / "build" / "cfo_dashboard" / "dataset"
    write(dataset, target)
    print(f"{len(dataset.gateway_events)} gateway events, {len(dataset.usage_pages['openai'])} usage pages -> {target}")
    print(f"sha256 {dataset.sha256()}")
