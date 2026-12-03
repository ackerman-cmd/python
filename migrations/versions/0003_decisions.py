import sqlalchemy as sa
from alembic import op

revision = "0003_decisions"
down_revision = "0002_reliability"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "teacher_decisions",
        sa.Column("decision_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "report_id", sa.String(), sa.ForeignKey("analysis_reports.report_id"), nullable=False
        ),
        sa.Column("teacher_id", sa.String(), nullable=False),
        sa.Column("outcome", sa.String(), nullable=False),
        sa.Column("rationale", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "outcome IN ('no_issue','needs_clarification','policy_violation')",
            name="ck_decision_outcome",
        ),
        sa.CheckConstraint(
            "outcome <> 'policy_violation' OR length(trim(rationale)) > 0",
            name="ck_decision_rationale",
        ),
        sa.CheckConstraint("length(rationale) <= 4000", name="ck_decision_rationale_length"),
    )
    op.create_index(
        "ix_decision_report", "teacher_decisions", ["report_id", "created_at", "decision_id"]
    )


def downgrade() -> None:
    op.drop_table("teacher_decisions")
