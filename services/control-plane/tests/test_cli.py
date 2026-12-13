from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from app.cli import apply_config
from app.store.memory import MemoryStore

EXAMPLE = Path(__file__).resolve().parents[3] / "deploy" / "tenant.example.yaml"


def test_example_tenant_config_applies_and_is_idempotent() -> None:
    store = MemoryStore()
    doc = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    counts = apply_config(store, "t1", doc)
    assert counts == {"applications": 2, "use_cases": 2, "provider_accounts": 2, "budgets": 2, "allocation_rules": 2}
    apply_config(store, "t1", doc)
    assert len(store.list_applications("t1")) == 2
    assert store.account_by_provider("t1") == {"anthropic": "pa-anthropic-main", "openai": "pa-openai-main"}
    assert store.batch_eligible_use_cases("t1") == {"uc-nightly-kyc"}
    assert {b.budget_id: b.amount for b in store.budgets("t1")} == {
        "b-tenant": Decimal("7500"),
        "b-support": Decimal("2000"),
    }
    assert store.allocation_registry("t1").app_to_node["kyc-extractor"] == "team-credit-ai"
    assert store.list_audit("t1")[0].action == "config.apply"


@pytest.mark.parametrize(
    "doc",
    [
        {"unknown_section": []},
        {"allocation_rules": [{"rule_type": "pct_split", "match_key": "k", "org_node_id": "a", "weight": "0.5"}]},
    ],
)
def test_invalid_config_is_rejected(doc: dict) -> None:  # type: ignore[type-arg]
    with pytest.raises(ValueError):
        apply_config(MemoryStore(), "t1", doc)
