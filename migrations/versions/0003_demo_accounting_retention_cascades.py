"""demo accounting, retention cascades

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-28 12:37:46.454341
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "api_keys",
        sa.Column("kind", sa.String(length=16), server_default="standard", nullable=False),
    )
    op.add_column(
        "documents", sa.Column("is_sample", sa.Boolean(), server_default="false", nullable=False)
    )
    op.create_index(op.f("ix_documents_created_at"), "documents", ["created_at"], unique=False)
    op.add_column("jobs", sa.Column("visitor_id", sa.String(length=64), nullable=True))
    op.add_column("jobs", sa.Column("client_ip_hash", sa.String(length=64), nullable=True))
    op.add_column("jobs", sa.Column("cost_usd", sa.Float(), server_default="0", nullable=False))
    op.add_column("jobs", sa.Column("cached_from", sa.Uuid(), nullable=True))
    op.create_index("ix_jobs_client_ip", "jobs", ["client_ip_hash", "created_at"], unique=False)
    op.create_index("ix_jobs_created", "jobs", ["created_at"], unique=False)
    op.create_index(op.f("ix_jobs_document_id"), "jobs", ["document_id"], unique=False)
    op.create_index("ix_jobs_visitor", "jobs", ["visitor_id", "created_at"], unique=False)
    op.drop_constraint(op.f("jobs_document_id_fkey"), "jobs", type_="foreignkey")
    op.create_foreign_key(
        "jobs_document_id_fkey", "jobs", "documents", ["document_id"], ["id"], ondelete="CASCADE"
    )
    op.drop_constraint(op.f("reviews_job_id_fkey"), "reviews", type_="foreignkey")
    op.create_foreign_key(
        "reviews_job_id_fkey", "reviews", "jobs", ["job_id"], ["id"], ondelete="CASCADE"
    )
    op.drop_constraint(
        op.f("webhook_deliveries_job_id_fkey"), "webhook_deliveries", type_="foreignkey"
    )
    op.create_foreign_key(
        "webhook_deliveries_job_id_fkey",
        "webhook_deliveries",
        "jobs",
        ["job_id"],
        ["id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    op.drop_constraint("webhook_deliveries_job_id_fkey", "webhook_deliveries", type_="foreignkey")
    op.create_foreign_key(
        op.f("webhook_deliveries_job_id_fkey"), "webhook_deliveries", "jobs", ["job_id"], ["id"]
    )
    op.drop_constraint("reviews_job_id_fkey", "reviews", type_="foreignkey")
    op.create_foreign_key(op.f("reviews_job_id_fkey"), "reviews", "jobs", ["job_id"], ["id"])
    op.drop_constraint("jobs_document_id_fkey", "jobs", type_="foreignkey")
    op.create_foreign_key(
        op.f("jobs_document_id_fkey"), "jobs", "documents", ["document_id"], ["id"]
    )
    op.drop_index("ix_jobs_visitor", table_name="jobs")
    op.drop_index(op.f("ix_jobs_document_id"), table_name="jobs")
    op.drop_index("ix_jobs_created", table_name="jobs")
    op.drop_index("ix_jobs_client_ip", table_name="jobs")
    op.drop_column("jobs", "cached_from")
    op.drop_column("jobs", "cost_usd")
    op.drop_column("jobs", "client_ip_hash")
    op.drop_column("jobs", "visitor_id")
    op.drop_index(op.f("ix_documents_created_at"), table_name="documents")
    op.drop_column("documents", "is_sample")
    op.drop_column("api_keys", "kind")
