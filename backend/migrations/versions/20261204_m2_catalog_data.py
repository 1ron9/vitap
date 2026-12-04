"""Preserve DAV catalog fields and DDInter release identifiers."""

import sqlalchemy as sa
from alembic import op

revision = "20261204_m2_catalog_data"
down_revision = "20261204_m2_ddi_evidence"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("drug_sources", "drugs", "ingredients", "drug_interactions"):
        op.add_column(table, sa.Column("external_id", sa.String(100)))
        op.create_unique_constraint(f"uq_{table}_external_id", table, ["external_id"])
    op.add_column("drug_sources", sa.Column("dataset_version", sa.String(100)))
    op.add_column("ingredients", sa.Column("display_name_vn", sa.String(255)))
    op.add_column("ingredients", sa.Column("ddinter_id", sa.String(50)))
    op.add_column("ingredients", sa.Column("source_refs", sa.JSON()))
    op.add_column("drugs", sa.Column("packaging", sa.Text()))
    op.add_column("drugs", sa.Column("is_herbal", sa.Boolean()))
    for name in ("brand_name", "normalized_brand_name", "dosage_form", "manufacturer"):
        op.alter_column("drugs", name, type_=sa.Text())
    op.add_column("drug_ingredients", sa.Column("strength_raw", sa.Text()))
    op.add_column("drug_ingredients", sa.Column("parse_status", sa.String(30)))
    op.add_column("drug_ingredients", sa.Column("source_id", sa.Uuid()))
    op.create_foreign_key("fk_drug_ingredients_source", "drug_ingredients", "drug_sources", ["source_id"], ["id"])
    op.add_column("drug_interactions", sa.Column("severity_raw", sa.String(30)))


def downgrade():
    # Refuse a lossy downgrade when the imported text exceeds the old column sizes.
    for name, length in (("brand_name", 255), ("normalized_brand_name", 255), ("dosage_form", 100), ("manufacturer", 255)):
        op.alter_column("drugs", name, type_=sa.String(length))
    op.drop_column("drug_interactions", "severity_raw")
    op.drop_constraint("fk_drug_ingredients_source", "drug_ingredients", type_="foreignkey")
    for table, columns in {
        "drug_ingredients": ("source_id", "parse_status", "strength_raw"),
        "drugs": ("is_herbal", "packaging"),
        "ingredients": ("source_refs", "ddinter_id", "display_name_vn"),
        "drug_sources": ("dataset_version",),
    }.items():
        for name in columns:
            op.drop_column(table, name)
    for table in ("drug_sources", "drugs", "ingredients", "drug_interactions"):
        op.drop_constraint(f"uq_{table}_external_id", table, type_="unique")
        op.drop_column(table, "external_id")
