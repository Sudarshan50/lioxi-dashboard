"""Persist the per-model TPM/RPM summary for a portal account."""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.foundry_deployment import FoundryDeployment


async def list_for_accounts(session: AsyncSession, account_ids: list[int]) -> dict[int, list[FoundryDeployment]]:
    if not account_ids:
        return {}
    rows = (
        await session.execute(
            select(FoundryDeployment)
            .where(FoundryDeployment.account_id.in_(account_ids))
            .order_by(FoundryDeployment.model_name)
        )
    ).scalars().all()
    grouped: dict[int, list[FoundryDeployment]] = {}
    for row in rows:
        grouped.setdefault(row.account_id, []).append(row)
    return grouped


async def replace_summaries(session: AsyncSession, account_id: int, rows: list[dict]) -> list[FoundryDeployment]:
    await session.execute(delete(FoundryDeployment).where(FoundryDeployment.account_id == account_id))
    stored: list[FoundryDeployment] = []
    for row in rows:
        item = FoundryDeployment(
            account_id=account_id,
            model_name=str(row.get("model_name") or ""),
            sku=row.get("sku"),
            capacity=row.get("capacity"),
            tpm=row.get("tpm"),
            rpm=row.get("rpm"),
            state=str(row.get("state") or "available"),
            model_format=row.get("model_format"),
            model_version=row.get("model_version"),
            ping_ok=bool(row.get("ping_ok")),
            error=(str(row["error"])[:500] if row.get("error") else None),
        )
        session.add(item)
        stored.append(item)
    await session.flush()
    return stored
