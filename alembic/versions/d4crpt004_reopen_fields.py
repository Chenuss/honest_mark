"""ТП ЧЗ: поля переоткрытия обращений в crpt_support_cases

Revision ID: d4crpt004
Revises: c3crpt003
Create Date: 2026-11-19

Поддержка функционала администратора в разделе crpt-support:
  • reopen_reason — причина переоткрытия (решение ЦРПТ не устроило);
  • reopened_at   — дата/время переоткрытия кейса.

Статусы в enum crptcasestatus НЕ меняются: переоткрытие выполняется
переводом кейса из RESOLVED/CLOSED обратно в IN_PROGRESS (см.
app/services/crpt_email_service.set_case_status), поэтому ALTER TYPE
не требуется.

Миграция идемпотентна: существовавшая БД могла быть обновлена через
ensure_crpt_tables()/create_all, поэтому перед добавлением колонок
выполняется проверка их наличия.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d4crpt004"
down_revision: Union[str, None] = "c3crpt003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table: str, column: str) -> bool:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if table not in insp.get_table_names():
        return False
    return column in {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    if not _has_column("crpt_support_cases", "reopen_reason"):
        op.add_column(
            "crpt_support_cases",
            sa.Column("reopen_reason", sa.Text(), nullable=True),
        )
    if not _has_column("crpt_support_cases", "reopened_at"):
        op.add_column(
            "crpt_support_cases",
            sa.Column("reopened_at", sa.DateTime(), nullable=True),
        )


def downgrade() -> None:
    if _has_column("crpt_support_cases", "reopened_at"):
        op.drop_column("crpt_support_cases", "reopened_at")
    if _has_column("crpt_support_cases", "reopen_reason"):
        op.drop_column("crpt_support_cases", "reopen_reason")
