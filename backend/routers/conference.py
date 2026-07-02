from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from database import get_db
from services import conference_service

router = APIRouter(prefix="/conference", tags=["conference"])


class SyncResult(BaseModel):
    conference_name: str
    synced_count: int


class ConferenceStatus(BaseModel):
    conference_name: str
    paper_count: int
    last_synced_at: datetime | None


@router.post("/sync/{conference_name}", response_model=SyncResult)
async def sync_conference(
    conference_name: str,
    db: AsyncSession = Depends(get_db),
) -> SyncResult:
    """指定学会の全論文を取得して DB にキャッシュする（数分かかる場合あり）。"""
    if conference_name not in conference_service.CONFERENCE_CONFIGS:
        raise HTTPException(status_code=400, detail=f"Unknown conference: {conference_name}")
    try:
        count = await conference_service.sync_conference_papers(conference_name, db)
        return SyncResult(conference_name=conference_name, synced_count=count)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/status/{conference_name}", response_model=ConferenceStatus)
async def conference_status(
    conference_name: str,
    db: AsyncSession = Depends(get_db),
) -> ConferenceStatus:
    """指定学会の同期状況（論文数・最終同期日時）を返す。"""
    count, last_synced = await conference_service.get_sync_status(conference_name, db)
    return ConferenceStatus(
        conference_name=conference_name,
        paper_count=count,
        last_synced_at=last_synced,
    )
