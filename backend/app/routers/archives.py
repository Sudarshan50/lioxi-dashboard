from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_admin

router = APIRouter(prefix="/api/archives", tags=["archives"], dependencies=[Depends(get_current_admin)])


class ArchivePeriod(BaseModel):
    label: str


@router.get("", response_model=list[ArchivePeriod])
async def list_archives(db: AsyncSession = Depends(get_db)) -> list[ArchivePeriod]:
    # Raw SQL so the live-row filter does not hide the periods being listed.
    rows = (
        await db.execute(
            text(
                """
                SELECT archive_label
                FROM provider_accounts
                WHERE archive_label IS NOT NULL
                GROUP BY archive_label
                ORDER BY archive_label
                """
            )
        )
    ).all()
    return [ArchivePeriod(label=row[0]) for row in rows]
