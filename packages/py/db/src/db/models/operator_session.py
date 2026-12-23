import uuid
from datetime import UTC, datetime

from sqlalchemy import Column, DateTime, String, Uuid, func
from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _timestamp() -> Column[datetime]:
    return Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class OperatorSession(SQLModel, table=True):
    __tablename__ = "operator_sessions"

    id: uuid.UUID = Field(
        default_factory=uuid.uuid4, sa_column=Column(Uuid, primary_key=True)
    )
    operator_id: str = Field(sa_column=Column(String(255), nullable=False))
    role: str = Field(sa_column=Column(String(64), nullable=False))
    session_token_hash: str = Field(
        sa_column=Column(String(64), nullable=False, unique=True)
    )
    csrf_secret_hash: str = Field(sa_column=Column(String(64), nullable=False))
    expires_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    created_at: datetime = Field(default_factory=_utcnow, sa_column=_timestamp())
    revoked_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
