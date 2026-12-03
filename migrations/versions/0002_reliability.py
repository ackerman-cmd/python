import sqlalchemy as sa
from alembic import op

revision = "0002_reliability"
down_revision = "0001_analysis"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "analysis_jobs", sa.Column("execution_no", sa.Integer(), nullable=False, server_default="0")
    )
    op.add_column(
        "analysis_jobs", sa.Column("correlation_id", sa.String(), nullable=False, server_default="")
    )
    op.add_column("analysis_jobs", sa.Column("next_retry_at", sa.DateTime(timezone=True)))
    op.execute("UPDATE analysis_jobs SET correlation_id = job_id::text")
    op.alter_column("analysis_jobs", "execution_no", server_default=None)
    op.alter_column("analysis_jobs", "correlation_id", server_default=None)
    op.drop_constraint("ck_job_status", "analysis_jobs", type_="check")
    op.create_check_constraint(
        "ck_job_status",
        "analysis_jobs",
        "status IN ('pending','running','succeeded','failed','cancelled','timed_out','retry_wait')",
    )
    op.create_table(
        "job_attempts",
        sa.Column("job_id", sa.Uuid(), sa.ForeignKey("analysis_jobs.job_id"), primary_key=True),
        sa.Column("attempt_no", sa.Integer(), primary_key=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.String()),
        sa.CheckConstraint("attempt_no >= 1", name="ck_execution_attempt"),
    )
    op.execute("""
        INSERT INTO job_attempts (job_id, attempt_no, status, started_at, finished_at, error_code)
        SELECT job_id, 1, status, started_at, finished_at, error_code
        FROM analysis_jobs WHERE started_at IS NOT NULL
    """)
    op.execute("UPDATE analysis_jobs SET execution_no = 1 WHERE started_at IS NOT NULL")


def downgrade() -> None:
    op.execute(
        "UPDATE analysis_jobs SET status='failed', error_code='interrupted' "
        "WHERE status='retry_wait'"
    )
    op.drop_table("job_attempts")
    op.drop_constraint("ck_job_status", "analysis_jobs", type_="check")
    op.create_check_constraint(
        "ck_job_status",
        "analysis_jobs",
        "status IN ('pending','running','succeeded','failed','cancelled','timed_out')",
    )
    op.drop_column("analysis_jobs", "next_retry_at")
    op.drop_column("analysis_jobs", "correlation_id")
    op.drop_column("analysis_jobs", "execution_no")
