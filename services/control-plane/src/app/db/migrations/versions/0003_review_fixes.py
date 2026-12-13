"""Review fixes: non-token billing units, invoice credits and tax, and indexed SCIM
sign-in lookups.

- ``price_rate`` accepts audio tokens and web searches as priced classes, with a
  unit (per 1M tokens, per 1k units or per unit).
- ``invoice_line`` keeps the credits and tax of each provider line, which
  reconciliation uses to explain a variance.
- ``scim_user.external_id`` and ``scim_group_member.user_id`` are indexed, so a
  sign-in finds its user and groups without reading every user and group.

Revision ID: 0003
"""

from __future__ import annotations

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

SCHEMA = """
ALTER TABLE price_rate DROP CONSTRAINT price_rate_token_class_check;
ALTER TABLE price_rate ADD CONSTRAINT price_rate_token_class_check CHECK (token_class IN (
    'input_uncached', 'input_cache_read', 'input_cache_write_5m', 'input_cache_write_1h', 'output',
    'audio_input_tokens', 'audio_output_tokens', 'web_search_calls'));
ALTER TABLE price_rate ADD CONSTRAINT price_rate_unit_check
    CHECK (unit IN ('per_1m_tokens', 'per_1k_units', 'per_unit'));

ALTER TABLE invoice_line
    ADD COLUMN credits_applied NUMERIC(20, 10) NOT NULL DEFAULT 0,
    ADD COLUMN tax_amount      NUMERIC(20, 10) NOT NULL DEFAULT 0;

CREATE INDEX scim_user_external_id ON scim_user (tenant_id, external_id) WHERE external_id IS NOT NULL;
CREATE INDEX scim_group_member_user ON scim_group_member (tenant_id, user_id);
"""


def upgrade() -> None:
    op.execute(SCHEMA)


def downgrade() -> None:
    op.execute(
        """ALTER TABLE price_rate DROP CONSTRAINT IF EXISTS price_rate_unit_check;
           DROP INDEX IF EXISTS scim_group_member_user;
           DROP INDEX IF EXISTS scim_user_external_id;
           ALTER TABLE invoice_line DROP COLUMN IF EXISTS tax_amount, DROP COLUMN IF EXISTS credits_applied;"""
    )
