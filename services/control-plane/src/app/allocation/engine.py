"""6-Tier Cost Allocation Hierarchy & Attribution Coverage Engine (Blueprint §3.7).

Priority order:
1. Direct virtual key -> application -> org node (High)
2. Provider API key / workspace ownership mapping (High)
3. Cloud resource / subscription / account mapping (High)
4. Service principal / IAM role to team mapping (Medium-High)
5. Finance-approved percentage split (Medium)
6. Unallocated / shared pool — shown explicitly, never forced onto an arbitrary team (Low)
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from app.metering.normalizer import NormalizedUsageEvent
from app.rating.engine import RatedUsage

UNALLOCATED_NODE_ID = "unallocated-pool"


@dataclass(frozen=True)
class AllocationRegistry:
    app_to_node: dict[str, str]
    provider_key_to_node: dict[str, str]
    cloud_resource_to_node: dict[str, str]
    service_principal_to_node: dict[str, str]
    approved_pct_splits: dict[str, list[tuple[str, Decimal]]]  # scope_key -> [(org_node_id, weight)]


@dataclass(frozen=True)
class AllocationRecord:
    event_id: str
    tenant_id: str
    org_node_id: str
    allocation_method: str
    confidence: str
    allocated_cost_reporting: Decimal
    reporting_currency: str
    is_direct_attributed: bool  # True for methods 1-4 (counts toward Attribution Coverage KPI)


class AllocationEngine:
    """Applies the 6-tier allocation hierarchy and computes attribution coverage."""

    def allocate_event(
        self,
        event: NormalizedUsageEvent,
        rated: RatedUsage,
        registry: AllocationRegistry,
        provider_key_id: str | None = None,
        cloud_resource_id: str | None = None,
        service_principal: str | None = None,
    ) -> list[AllocationRecord]:
        cost = rated.effective_cost_reporting
        ccy = rated.reporting_currency

        # Tier 1: Direct virtual key -> app -> org node. A provider usage bucket names its
        # application through the provider key or workspace mapping, which is tier 2.
        if event.app_id and event.app_id in registry.app_to_node:
            from_provider_key = event.usage_source == "connector_aggregated"
            return [
                AllocationRecord(
                    event_id=event.event_id,
                    tenant_id=event.tenant_id,
                    org_node_id=registry.app_to_node[event.app_id],
                    allocation_method="provider_key_workspace" if from_provider_key else "direct_virtual_key",
                    confidence="high",
                    allocated_cost_reporting=cost,
                    reporting_currency=ccy,
                    is_direct_attributed=True,
                )
            ]

        # Tier 2: Provider API key / workspace mapping
        if provider_key_id and provider_key_id in registry.provider_key_to_node:
            return [
                AllocationRecord(
                    event_id=event.event_id,
                    tenant_id=event.tenant_id,
                    org_node_id=registry.provider_key_to_node[provider_key_id],
                    allocation_method="provider_key_workspace",
                    confidence="high",
                    allocated_cost_reporting=cost,
                    reporting_currency=ccy,
                    is_direct_attributed=True,
                )
            ]

        # Tier 3: Cloud resource / subscription mapping
        if cloud_resource_id and cloud_resource_id in registry.cloud_resource_to_node:
            return [
                AllocationRecord(
                    event_id=event.event_id,
                    tenant_id=event.tenant_id,
                    org_node_id=registry.cloud_resource_to_node[cloud_resource_id],
                    allocation_method="cloud_resource_account",
                    confidence="high",
                    allocated_cost_reporting=cost,
                    reporting_currency=ccy,
                    is_direct_attributed=True,
                )
            ]

        # Tier 4: Service principal / IAM role mapping
        if service_principal and service_principal in registry.service_principal_to_node:
            return [
                AllocationRecord(
                    event_id=event.event_id,
                    tenant_id=event.tenant_id,
                    org_node_id=registry.service_principal_to_node[service_principal],
                    allocation_method="service_principal",
                    confidence="medium_high",
                    allocated_cost_reporting=cost,
                    reporting_currency=ccy,
                    is_direct_attributed=True,
                )
            ]

        # Tier 5: Finance-approved percentage split
        split_key = f"{event.provider}:{event.platform}"
        if split_key in registry.approved_pct_splits:
            splits = registry.approved_pct_splits[split_key]
            return [
                AllocationRecord(
                    event_id=event.event_id,
                    tenant_id=event.tenant_id,
                    org_node_id=node_id,
                    allocation_method="approved_pct_split",
                    confidence="medium",
                    allocated_cost_reporting=cost * weight,
                    reporting_currency=ccy,
                    is_direct_attributed=False,
                )
                for node_id, weight in splits
            ]

        # Tier 6: Explicit unallocated pool
        return [
            AllocationRecord(
                event_id=event.event_id,
                tenant_id=event.tenant_id,
                org_node_id=UNALLOCATED_NODE_ID,
                allocation_method="unallocated_pool",
                confidence="low",
                allocated_cost_reporting=cost,
                reporting_currency=ccy,
                is_direct_attributed=False,
            )
        ]

    @staticmethod
    def compute_coverage_kpi(allocations: list[AllocationRecord]) -> dict[str, Decimal]:
        total = sum((a.allocated_cost_reporting for a in allocations), Decimal("0"))
        if total == 0:
            return {
                "total_spend": Decimal("0"),
                "direct_attributed_spend": Decimal("0"),
                "unallocated_spend": Decimal("0"),
                "attribution_coverage_pct": Decimal("100"),
            }
        direct = sum((a.allocated_cost_reporting for a in allocations if a.is_direct_attributed), Decimal("0"))
        unalloc = sum(
            (a.allocated_cost_reporting for a in allocations if a.allocation_method == "unallocated_pool"),
            Decimal("0"),
        )
        return {
            "total_spend": total,
            "direct_attributed_spend": direct,
            "unallocated_spend": unalloc,
            "attribution_coverage_pct": (direct / total) * Decimal("100"),
        }


@dataclass(frozen=True)
class AggregateAllocation:
    org_node_id: str
    allocation_method: str
    amount: Decimal
    is_direct_attributed: bool


def allocate_amount(
    app_id: str | None, provider: str, platform: str, amount: Decimal, registry: AllocationRegistry
) -> list[AggregateAllocation]:
    """Allocate an aggregated amount (cost summed over events that share app, provider and
    platform). Applies the tiers that depend only on those attributes, in the same
    order as ``AllocationEngine.allocate_event``: 1 (application), 5 (approved split),
    6 (unallocated). Tiers 2-4 need per-call identifiers and are not applied here."""
    if app_id and app_id in registry.app_to_node:
        return [AggregateAllocation(registry.app_to_node[app_id], "direct_virtual_key", amount, True)]
    splits = registry.approved_pct_splits.get(f"{provider}:{platform}")
    if splits:
        return [AggregateAllocation(node, "approved_pct_split", amount * weight, False) for node, weight in splits]
    return [AggregateAllocation(UNALLOCATED_NODE_ID, "unallocated_pool", amount, False)]
