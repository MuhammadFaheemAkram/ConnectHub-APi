"""
Shared building blocks for every database model (carried over from Momentum,
without its sync columns: ConnectHub's rows are created by the server).
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, MetaData, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Predictable constraint names (ck_users_handle_format, fk_..., uq_...) make
# later migrations ("drop constraint X") easy. Without this, PostgreSQL invents names.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Parent of all models. Alembic reads Base.metadata to generate migrations."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class UUIDPrimaryKeyMixin:
    """
    `id` holding a random UUID that the SERVER generates.

    Why UUIDs and not 1, 2, 3? Sequential ids leak business facts ("user 1042
    signed up after user 1041", "there are 1,042 users") and invite scraping
    (GET /users/1, /users/2, ...). Both apps used made-up string ids
    (`user-maya`, `u_ada`); they switch to these UUIDs in their 8A phases.
    """

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)


class TimestampMixin:
    """
    created_at / updated_at, filled by PostgreSQL itself (TIMESTAMPTZ, UTC).

    eager_defaults=True: PostgreSQL computes updated_at during the UPDATE, and
    SQLAlchemy fetches it IN THE SAME STATEMENT (UPDATE ... RETURNING
    updated_at). Without it, reading `user.updated_at` after a commit would
    need a hidden SELECT, which async code can't run (MissingGreenlet).
    """

    __mapper_args__ = {"eager_defaults": True}

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )
