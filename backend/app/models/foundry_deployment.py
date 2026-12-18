from sqlalchemy import Boolean, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models.mixins import TimestampMixin


class FoundryDeployment(Base, TimestampMixin):
    """One Foundry model on a portal account, with the TPM/RPM Azure granted."""

    __tablename__ = "foundry_deployments"

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer, index=True)
    model_name: Mapped[str] = mapped_column(String(128))
    sku: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    capacity: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    tpm: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    rpm: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    state: Mapped[str] = mapped_column(String(32), default="available")
    model_format: Mapped[str | None] = mapped_column(String(32), nullable=True, default=None)
    model_version: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    ping_ok: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    error: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    archive_label: Mapped[str | None] = mapped_column(String(32), nullable=True, default=None, index=True)
