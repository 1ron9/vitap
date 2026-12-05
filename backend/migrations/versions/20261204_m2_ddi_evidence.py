"""Store a traceable locator for each sourced interaction."""

import sqlalchemy as sa
from alembic import op

revision = "20261204_m2_ddi_evidence"
down_revision = "20261124_m3_citations"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("drug_interactions", sa.Column("evidence_locator", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("drug_interactions", "evidence_locator")
