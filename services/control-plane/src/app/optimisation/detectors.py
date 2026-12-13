"""Automated Optimisation Lever Detectors & Savings Register (Blueprint §4).

Implements detection signals, savings quantification formulas, priority scoring
(40% annual saving, 20% inverse effort, 20% confidence, 20% inverse risk),
and the CFO savings state machine:
    identified -> estimated -> approved -> in_progress -> realised -> validated | rejected
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from app.connectors.usage import USAGE_SOURCE, request_count
from app.metering.normalizer import NormalizedUsageEvent
from app.rating.engine import RatedUsage

EFFORT_SCORE = {"low": 100.0, "medium": 60.0, "high": 20.0}
CONFIDENCE_SCORE = {"high": 100.0, "medium": 65.0, "low": 30.0}
RISK_SCORE = {"low": 100.0, "medium": 60.0, "high": 20.0}
CENT4 = Decimal("0.0001")

ALLOWED_TRANSITIONS = {
    "identified": {"estimated", "approved", "rejected"},
    "estimated": {"approved", "rejected"},
    "approved": {"in_progress", "rejected"},
    "in_progress": {"realised", "rejected"},
    "realised": {"validated", "rejected"},
    "validated": set(),
    "rejected": set(),
}


@dataclass
class SavingsOpportunity:
    opportunity_id: str
    tenant_id: str
    use_case_id: str | None
    app_id: str | None
    lever_id: str
    lever_name: str
    title: str
    baseline_monthly_usd: Decimal
    est_monthly_saving_usd: Decimal
    est_annual_saving_usd: Decimal
    confidence: str
    effort: str
    risk_level: str
    priority_score: float
    owner: str
    quality_tradeoff: str
    status: str = "identified"
    realised_monthly_saving_usd: Decimal | None = None
    rejection_reason: str | None = None


def score_opportunity(
    est_annual_saving: Decimal,
    max_annual_saving: Decimal,
    effort: str,
    confidence: str,
    risk_level: str,
) -> float:
    """Blueprint Table 24 weighted scoring (40/20/20/20)."""
    norm_saving = float(est_annual_saving / max_annual_saving) * 100.0 if max_annual_saving > 0 else 0.0
    score = (
        0.40 * norm_saving
        + 0.20 * EFFORT_SCORE.get(effort, 50.0)
        + 0.20 * CONFIDENCE_SCORE.get(confidence, 50.0)
        + 0.20 * RISK_SCORE.get(risk_level, 50.0)
    )
    return round(score, 2)


def transition_opportunity(
    opp: SavingsOpportunity,
    new_status: str,
    rejection_reason: str | None = None,
    realised_monthly_saving: Decimal | None = None,
) -> SavingsOpportunity:
    allowed = ALLOWED_TRANSITIONS.get(opp.status, set())
    if new_status not in allowed:
        raise ValueError(f"Invalid transition {opp.status} -> {new_status}")
    if new_status == "rejected" and not rejection_reason:
        raise ValueError("Rejection reason is mandatory")
    if realised_monthly_saving is not None:
        if new_status != "realised":
            raise ValueError("A realised saving is recorded only when marking an opportunity realised")
        if realised_monthly_saving < 0:
            raise ValueError("A realised saving cannot be negative")
        opp.realised_monthly_saving_usd = realised_monthly_saving.quantize(CENT4)
    opp.status = new_status
    if rejection_reason:
        opp.rejection_reason = rejection_reason
    return opp


def compute_realised_unit_saving(
    baseline_unit_cost: Decimal,
    new_unit_cost: Decimal,
    current_period_units: int,
) -> Decimal:
    """Blueprint §4.1: realised saving = (baseline_unit_cost - new_unit_cost) * current_volume."""
    return (baseline_unit_cost - new_unit_cost) * Decimal(current_period_units)


DAYS_PER_MONTH = Decimal("30")


RERUN_WINDOW = timedelta(minutes=15)


def rerun_event_ids(events: list[NormalizedUsageEvent]) -> set[str]:
    """Events that were run again: named by a later call's ``retry_of`` (the request id
    the gateway returned), or followed within 15 minutes by a higher attempt of the same
    application, use case and session."""
    by_request = {e.request_id: e.event_id for e in events}
    out = {by_request[e.retry_of] for e in events if e.retry_of and e.retry_of in by_request}
    by_session: dict[tuple[str | None, str | None, str], list[NormalizedUsageEvent]] = defaultdict(list)
    for e in events:
        if e.session_id_hash:
            by_session[(e.app_id, e.use_case_id, e.session_id_hash)].append(e)
    for group in by_session.values():
        group.sort(key=lambda e: e.ts_start)
        for i, first in enumerate(group):
            for later in group[i + 1 :]:
                if later.ts_start - first.ts_end > RERUN_WINDOW:
                    break
                if later.attempt_number > first.attempt_number:
                    out.add(first.event_id)
                    break
    return out


class LeverDetectorEngine:
    """Scans normalized usage events + rated costs to detect quantified savings opportunities.

    All baselines and savings are 30-day run rates in the reporting currency:
    cost observed in the analysis window x 30 / window_days.

    The saving rates below are planning assumptions, not measurements. Phase 1 replaces
    the batch and right-sizing rates with figures derived from the tenant's price books.
    """

    CACHE_SAVING_RATE = Decimal("0.55")  # ~90% off the cached prefix, blended with output
    BATCH_SAVING_RATE = Decimal("0.50")  # provider batch discount
    RIGHTSIZE_SAVING_RATE = Decimal("0.75")  # frontier -> small/mid model price gap
    NON_PROD_SAVING_RATE = Decimal("0.70")
    BATCH_KEYWORDS = ("batch", "nightly", "etl", "kyc", "extract", "eval")
    # Self-hosted serving has no provider batch discount: its cost is the cluster's.
    NO_BATCH_DISCOUNT_PLATFORMS = frozenset({"vllm", "self_hosted"})

    def detect_all(
        self,
        events: list[NormalizedUsageEvent],
        rated_by_event: dict[str, RatedUsage],
        frontier_models: set[str] | None = None,
        *,
        window_days: Decimal,
        batch_eligible_use_cases: set[str] | None = None,
    ) -> list[SavingsOpportunity]:
        """``window_days`` is the length of the analysis window the events were read from
        (required: inferring it from a handful of events would inflate run rates).
        ``batch_eligible_use_cases`` names use cases known to tolerate asynchronous
        completion. Without it, eligibility falls back to a keyword match on the use-case
        id and the opportunity is marked medium confidence."""
        if window_days <= 0:
            raise ValueError("window_days must be positive")
        frontier_models = frontier_models or {"claude-opus-5-5", "gpt-4o", "gpt-5"}
        scale = DAYS_PER_MONTH / window_days
        opps: list[SavingsOpportunity] = []
        idx = 1

        def next_id() -> str:
            nonlocal idx
            oid = f"opp-auto-{idx:03d}"
            idx += 1
            return oid

        def monthly_cost(group: list[NormalizedUsageEvent]) -> Decimal:
            window_cost = sum(
                (rated_by_event[e.event_id].effective_cost_reporting for e in group if e.event_id in rated_by_event),
                Decimal("0"),
            )
            return (window_cost * scale).quantize(CENT4)

        def add(
            group: list[NormalizedUsageEvent],
            lever_id: str,
            lever_name: str,
            title: str,
            saving_rate: Decimal,
            confidence: str,
            effort: str,
            risk: str,
            owner: str,
            tradeoff: str,
            app_id: str | None = None,
            monthly_saving: Decimal | None = None,
        ) -> None:
            baseline = monthly_cost(group)
            est_save = (baseline * saving_rate if monthly_saving is None else monthly_saving).quantize(CENT4)
            if est_save <= 0:
                return
            opps.append(
                SavingsOpportunity(
                    opportunity_id=next_id(),
                    tenant_id=group[0].tenant_id,
                    use_case_id=group[0].use_case_id,
                    app_id=app_id if app_id is not None else group[0].app_id,
                    lever_id=lever_id,
                    lever_name=lever_name,
                    title=title,
                    baseline_monthly_usd=baseline,
                    est_monthly_saving_usd=est_save,
                    est_annual_saving_usd=est_save * Decimal("12"),
                    confidence=confidence,
                    effort=effort,
                    risk_level=risk,
                    priority_score=0.0,
                    owner=owner,
                    quality_tradeoff=tradeoff,
                )
            )

        def by_owner(group: list[NormalizedUsageEvent]) -> list[list[NormalizedUsageEvent]]:
            """Split a lever's events per (application, use case): each opportunity has one
            owner, and its natural key (lever, app, use case) stays unique."""
            split: dict[tuple[str | None, str | None], list[NormalizedUsageEvent]] = defaultdict(list)
            for ev in group:
                split[(ev.app_id, ev.use_case_id)].append(ev)
            return list(split.values())

        def calls_in(group: list[NormalizedUsageEvent]) -> int:
            """Calls behind a group of events (a provider usage bucket counts its requests)."""
            return sum((request_count(e.raw_usage) or 1) if e.usage_source == USAGE_SOURCE else 1 for e in group)

        def output_cost(e: NormalizedUsageEvent) -> Decimal:
            rated = rated_by_event.get(e.event_id)
            if rated is None:
                return Decimal("0")
            return sum(
                (c.effective_cost_reporting for c in rated.class_costs if c.token_class == "output"),  # noqa: S105
                Decimal("0"),
            )

        def monthly_post_disconnect_cost(group: list[NormalizedUsageEvent]) -> Decimal:
            """Output generated after the client left, where the gateway measured it;
            otherwise the call's whole output cost (an upper bound)."""
            window_cost = Decimal("0")
            for e in group:
                full = output_cost(e)
                output_tokens = e.usage.output or 0
                if e.tokens_after_disconnect is not None and output_tokens > 0:
                    share = min(Decimal(e.tokens_after_disconnect) / Decimal(output_tokens), Decimal("1"))
                    window_cost += full * share
                else:
                    window_cost += full
            return (window_cost * scale).quantize(CENT4)

        # L01: Provider prompt caching (repeated prefix_hash >= 1024 input tokens, neither read
        # from nor written to the cache: a cache write means caching is already on).
        # A prefix repeated at least three times qualifies; the qualifying prefixes of one
        # (application, use case) form one opportunity, so its natural key stays unique.
        def uses_cache(ev: NormalizedUsageEvent) -> bool:
            u = ev.usage
            return bool(u.input_cache_read or u.input_cache_write_5m or u.input_cache_write_1h)

        by_prefix: dict[tuple[str, str | None, str], list[NormalizedUsageEvent]] = defaultdict(list)
        for ev in events:
            if ev.prefix_hash and (ev.usage.input_uncached or 0) >= 1024 and not uses_cache(ev):
                by_prefix[(ev.app_id or "unknown", ev.use_case_id, ev.prefix_hash)].append(ev)
        cacheable: dict[tuple[str, str | None], dict[str, list[NormalizedUsageEvent]]] = defaultdict(dict)
        for (app_id, use_case_id, prefix_h), grp in by_prefix.items():
            if len(grp) >= 3:
                cacheable[(app_id, use_case_id)][prefix_h] = grp
        for (app_id, _use_case_id), prefixes in cacheable.items():
            grp = [ev for g in prefixes.values() for ev in g]
            named = (
                f"repeated prefix {next(iter(prefixes))[:16]}"
                if len(prefixes) == 1
                else f"{len(prefixes)} repeated prefixes"
            )
            add(
                grp,
                "L01",
                "Provider prompt caching",
                f"Enable prompt caching for {named} ({len(grp)} calls)",
                self.CACHE_SAVING_RATE,
                "high",
                "low",
                "low",
                "app-team",
                "None - lossless provider prefix cache",
                app_id=app_id,
            )

        # L02: Batch API eligibility (non-interactive workloads on sync endpoints)
        def batch_eligible(e: NormalizedUsageEvent) -> bool:
            if not e.use_case_id:
                return False
            if {e.provider, e.platform} & self.NO_BATCH_DISCOUNT_PLATFORMS:
                return False
            if batch_eligible_use_cases is not None:
                return e.use_case_id in batch_eligible_use_cases
            return any(k in e.use_case_id.lower() for k in self.BATCH_KEYWORDS)

        batch_events = [e for e in events if e.api_mode == "sync" and not e.stream and batch_eligible(e)]
        for batch_group in by_owner(batch_events):
            add(
                batch_group,
                "L02",
                "Batch API for non-interactive work",
                f"Route {calls_in(batch_group)} non-interactive sync calls to Batch API (50% discount)",
                self.BATCH_SAVING_RATE,
                "high" if batch_eligible_use_cases is not None else "medium",
                "low",
                "low",
                "app-team",
                "Asynchronous completion window (up to 24h)",
            )

        # L03: Model right-sizing (frontier models, short output, low context utilisation).
        # A provider usage bucket aggregates many calls: its output per call is known only
        # where the provider reports the request count; otherwise it is not judged.
        def output_per_call(e: NormalizedUsageEvent) -> Decimal | None:
            if e.usage_source == USAGE_SOURCE:
                calls = request_count(e.raw_usage)
                return Decimal(e.usage.output or 0) / calls if calls else None
            return Decimal(e.usage.output or 0)

        rightsize_events = [
            e
            for e in events
            if e.model_served in frontier_models
            and (per_call := output_per_call(e)) is not None
            and per_call <= 200
            and (e.context_utilization is None or e.context_utilization < 0.20)
        ]
        for rightsize in by_owner(rightsize_events):
            add(
                rightsize,
                "L03",
                "Model right-sizing",
                f"Right-size {calls_in(rightsize)} short-output frontier calls to small/mid model",
                self.RIGHTSIZE_SAVING_RATE,
                "medium",
                "medium",
                "medium",
                "app-team",
                "Requires passing use-case evaluation gate before rollout",
            )

        # Platform-applied waste. Each event counts toward ONE waste lever so totals never
        # double count: abandoned stream (L10) > truncation re-run (L09) > retry/failure (L08).
        abandoned_events = [e for e in events if e.client_disconnected]
        truncated_events = [e for e in events if not e.client_disconnected and e.finish_reason == "length"]
        retried_events = [
            e
            for e in events
            if not e.client_disconnected
            and e.finish_reason != "length"
            and (e.attempt_number > 1 or e.billed_on_failure)
        ]
        for retried in by_owner(retried_events):
            add(
                retried,
                "L08",
                "Retry & billed-failure waste",
                f"Eliminate {len(retried)} wasted retries and billed failures (idempotency, backoff)",
                Decimal("1"),
                "high",
                "low",
                "low",
                "platform-team",
                "None - prevents invalid retries at the gateway",
            )
        rerun = rerun_event_ids(events)
        for truncated in by_owner(truncated_events):
            # A truncated call that was run again is wasted in full; one that was not cost
            # at most its cut-off output (the input bought a usable, if partial, answer).
            rerun_calls = [e for e in truncated if e.event_id in rerun]
            kept_calls = [e for e in truncated if e.event_id not in rerun]
            add(
                truncated,
                "L09",
                "Truncation re-run waste",
                f"Right-size max_tokens on {len(truncated)} truncated calls (finish_reason=length), "
                f"{len(rerun_calls)} run again",
                Decimal("1"),
                "high" if not kept_calls else "medium",
                "low",
                "low",
                "app-team",
                "Output limits must be validated against the use-case evaluation set",
                monthly_saving=(
                    sum(
                        (
                            rated_by_event[e.event_id].effective_cost_reporting
                            for e in rerun_calls
                            if e.event_id in rated_by_event
                        ),
                        Decimal("0"),
                    )
                    + sum((output_cost(e) for e in kept_calls), Decimal("0"))
                )
                * scale,
            )
        for abandoned in by_owner(abandoned_events):
            # Only generation can be cancelled: the saving is the output produced after the
            # client left (measured by the gateway when the provider reported usage).
            add(
                abandoned,
                "L10",
                "Abandoned stream waste",
                f"Cancel upstream generation on {len(abandoned)} client-disconnected streams",
                Decimal("1"),
                "high",
                "low",
                "low",
                "platform-team",
                "None - the client had already gone",
                monthly_saving=monthly_post_disconnect_cost(abandoned),
            )

        # L17: Non-production hygiene (frontier models used in dev/test)
        non_prod_events = [e for e in events if e.environment in ("dev", "test") and e.model_served in frontier_models]
        for non_prod in by_owner(non_prod_events):
            add(
                non_prod,
                "L17",
                "Non-production hygiene",
                f"Enforce small-model allow-list in dev/test ({calls_in(non_prod)} frontier calls)",
                self.NON_PROD_SAVING_RATE,
                "high",
                "low",
                "low",
                "platform-team",
                "None for dev/test; approved exceptions remain configurable",
            )

        max_annual = max((o.est_annual_saving_usd for o in opps), default=Decimal("1"))
        for o in opps:
            o.priority_score = score_opportunity(
                o.est_annual_saving_usd, max_annual, o.effort, o.confidence, o.risk_level
            )
        opps.sort(key=lambda o: o.priority_score, reverse=True)
        return opps
