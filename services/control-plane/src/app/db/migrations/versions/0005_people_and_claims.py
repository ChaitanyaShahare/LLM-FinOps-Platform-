"""Segregation of duties by person, and atomic decisions on change requests.

- ``api_key.owner`` records the person accountable for a key: the person who created
  it (keys created by keys inherit their creator's owner), or the person a platform
  operator named. NULL on keys created before this revision: their owner is taken to
  be ``created_by``.
- ``change_request.requested_by_person`` and ``decided_by_person`` record the people
  behind the requesting and deciding credentials; the database refuses an approval or
  rejection by the requester's person (falling back to the credential when NULL).
- ``change_request.status`` accepts ``approving``: a decision first claims the request
  (pending -> approving) in one statement, so two concurrent approvals cannot both
  apply the change.

Revision ID: 0005
"""

from __future__ import annotations

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

UPGRADE = """
ALTER TABLE api_key ADD COLUMN owner TEXT;

ALTER TABLE change_request
    ADD COLUMN requested_by_person TEXT,
    ADD COLUMN decided_by_person TEXT;
ALTER TABLE change_request DROP CONSTRAINT change_request_status_check;
ALTER TABLE change_request ADD CONSTRAINT change_request_status_check CHECK (status IN (
    'pending', 'approving', 'approved', 'rejected', 'withdrawn', 'expired', 'failed'));
ALTER TABLE change_request ADD CONSTRAINT change_request_distinct_people CHECK (
    status NOT IN ('approved', 'rejected')
    OR COALESCE(decided_by_person, decided_by) IS DISTINCT FROM COALESCE(requested_by_person, requested_by));
"""

DOWNGRADE = """
ALTER TABLE change_request DROP CONSTRAINT IF EXISTS change_request_distinct_people;
ALTER TABLE change_request NO FORCE ROW LEVEL SECURITY;  -- the owner must see every tenant's rows
UPDATE change_request SET status = 'failed' WHERE status = 'approving';
ALTER TABLE change_request FORCE ROW LEVEL SECURITY;
ALTER TABLE change_request DROP CONSTRAINT change_request_status_check;
ALTER TABLE change_request ADD CONSTRAINT change_request_status_check CHECK (status IN (
    'pending', 'approved', 'rejected', 'withdrawn', 'expired', 'failed'));
ALTER TABLE change_request DROP COLUMN IF EXISTS decided_by_person, DROP COLUMN IF EXISTS requested_by_person;
ALTER TABLE api_key DROP COLUMN IF EXISTS owner;
"""


def upgrade() -> None:
    op.execute(UPGRADE)


def downgrade() -> None:
    op.execute(DOWNGRADE)
