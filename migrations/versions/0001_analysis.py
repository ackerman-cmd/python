"""Immutable submissions, job attempts and their committed reports."""

import sqlalchemy as sa
from alembic import op

revision = "0001_analysis"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "submissions",
        sa.Column("submission_id", sa.String(), primary_key=True),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
    )
    op.create_table(
        "analysis_jobs",
        sa.Column("job_id", sa.Uuid(), primary_key=True),
        sa.Column(
            "submission_id", sa.String(), sa.ForeignKey("submissions.submission_id"), nullable=False
        ),
        sa.Column("submission_hash", sa.String(64), nullable=False),
        sa.Column("analyzer_id", sa.String(), nullable=False),
        sa.Column("analyzer_version", sa.String(), nullable=False),
        sa.Column("config_hash", sa.String(64), nullable=False),
        sa.Column("assignment", sa.JSON(), nullable=False),
        sa.Column("config_version", sa.String(), nullable=False),
        sa.Column("owner", sa.String(), nullable=False),
        sa.Column("request_key", sa.String(), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.String()),
        sa.UniqueConstraint("owner", "request_key", name="uq_job_request"),
        sa.UniqueConstraint(
            "submission_hash", "analyzer_id", "config_hash", "attempt_no", name="uq_job_attempt"
        ),
        sa.CheckConstraint("attempt_no >= 1", name="ck_job_attempt"),
        sa.CheckConstraint(
            "status IN ('pending','running','succeeded','failed','cancelled','timed_out')",
            name="ck_job_status",
        ),
    )
    op.create_index("ix_job_dispatch", "analysis_jobs", ["status", "created_at", "job_id"])
    op.create_index("ix_job_submission", "analysis_jobs", ["submission_id"])
    op.create_table(
        "analysis_reports",
        sa.Column("job_id", sa.Uuid(), sa.ForeignKey("analysis_jobs.job_id"), primary_key=True),
        sa.Column("report_id", sa.String(), unique=True, nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("analysis_reports")
    op.drop_table("analysis_jobs")
    op.drop_table("submissions")
