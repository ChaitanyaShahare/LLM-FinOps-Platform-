"""Connectors-first mode: provider usage reports as connector sources.

- ``connector_run.source`` accepts ``anthropic_usage_report`` and ``openai_usage``, the
  runs of the worker's usage pulls, which record provider usage buckets as usage events.

Revision ID: 0004
"""

from __future__ import annotations

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

UPGRADE = """
ALTER TABLE connector_run DROP CONSTRAINT connector_run_source_check;
ALTER TABLE connector_run ADD CONSTRAINT connector_run_source_check CHECK (source IN (
    'openai_costs', 'anthropic_cost_report', 'invoice_csv', 'cur_2_0', 'azure_export',
    'gcp_bigquery', 'vllm_prometheus', 'anthropic_usage_report', 'openai_usage'));
"""

DOWNGRADE = """
DELETE FROM connector_run WHERE source IN ('anthropic_usage_report', 'openai_usage');
ALTER TABLE connector_run DROP CONSTRAINT connector_run_source_check;
ALTER TABLE connector_run ADD CONSTRAINT connector_run_source_check CHECK (source IN (
    'openai_costs', 'anthropic_cost_report', 'invoice_csv', 'cur_2_0', 'azure_export',
    'gcp_bigquery', 'vllm_prometheus'));
"""


def upgrade() -> None:
    op.execute(UPGRADE)


def downgrade() -> None:
    op.execute(DOWNGRADE)
