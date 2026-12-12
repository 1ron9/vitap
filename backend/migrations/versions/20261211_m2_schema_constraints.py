"""Relax chk_prescription_source for purged files and enforce DDI severity enum."""

from alembic import op

revision = "20261211_m2_schema_constraints"
down_revision = "20261204_m2_ddi_evidence"
branch_labels = None
depends_on = None


def upgrade():
    # CHG-01: cho phép IMAGE_UPLOAD có original_file_url IS NULL sau khi purge/fail/delete
    op.drop_constraint("chk_prescription_source", "prescriptions", type_="check")
    op.create_check_constraint(
        "chk_prescription_source",
        "prescriptions",
        "(source_type = 'MANUAL_ENTRY' AND original_file_url IS NULL) "
        "OR (source_type = 'IMAGE_UPLOAD' AND ("
        "original_file_url IS NOT NULL "
        "OR status IN ('FAILED', 'DELETED') "
        "OR expires_at IS NOT NULL))",
    )

    # CHG-03: chuẩn hóa dữ liệu seed cũ (nếu có) trước khi siết CHECK constraint
    op.execute(
        "UPDATE drug_interactions SET severity = 'MAJOR' WHERE UPPER(severity) = 'CRITICAL'"
    )
    op.execute("UPDATE drug_interactions SET severity = UPPER(severity)")
    op.create_check_constraint(
        "chk_drug_interactions_severity",
        "drug_interactions",
        "severity IN ('MINOR', 'MODERATE', 'MAJOR', 'CONTRAINDICATED')",
    )


def downgrade():
    op.drop_constraint("chk_drug_interactions_severity", "drug_interactions", type_="check")
    op.drop_constraint("chk_prescription_source", "prescriptions", type_="check")
    # Use NOT VALID so downgrade remains idempotent if DB already contains purged rows.
    op.execute(
        "ALTER TABLE prescriptions ADD CONSTRAINT chk_prescription_source "
        "CHECK ((source_type = 'IMAGE_UPLOAD' AND original_file_url IS NOT NULL) "
        "OR (source_type = 'MANUAL_ENTRY' AND original_file_url IS NULL)) NOT VALID"
    )