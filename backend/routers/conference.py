import asyncio
import logging
from datetime import datetime
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from database import AsyncSessionLocal, get_db
from services import conference_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/conference", tags=["conference"])

# 同期中の学会名を管理（同時実行防止用）
_syncing: set[str] = set()


class SyncStarted(BaseModel):
    conference_name: str
    status: str  # "started" | "already_running"


class ConferenceStatus(BaseModel):
    conference_name: str
    paper_count: int
    last_synced_at: datetime | None
    is_syncing: bool


async def _run_sync_in_background(conference_name: str) -> None:
    """バックグラウンドで同期を実行し、完了後にフラグを解除する。"""
    try:
        async with AsyncSessionLocal() as db:
            count = await conference_service.sync_conference_papers(conference_name, db)
            logger.info("Background sync complete: %s (%d papers)", conference_name, count)
    except Exception as e:
        logger.error("Background sync failed for %s: %s", conference_name, e)
    finally:
        _syncing.discard(conference_name)


@router.post("/sync/{conference_name}", response_model=SyncStarted)
async def sync_conference(
    conference_name: str,
    background_tasks: BackgroundTasks,
) -> SyncStarted:
    """
    指定学会の全論文を DB にキャッシュする。
    処理はバックグラウンドで実行され、すぐにレスポンスを返す。
    /conference/status/{name} で進捗を確認できる。
    """
    if conference_name not in conference_service.CONFERENCE_CONFIGS:
        raise HTTPException(status_code=400, detail=f"Unknown conference: {conference_name}")

    if conference_name in _syncing:
        return SyncStarted(conference_name=conference_name, status="already_running")

    _syncing.add(conference_name)
    background_tasks.add_task(_run_sync_in_background, conference_name)
    return SyncStarted(conference_name=conference_name, status="started")


@router.get("/status/{conference_name}", response_model=ConferenceStatus)
async def conference_status(
    conference_name: str,
    db: AsyncSession = Depends(get_db),
) -> ConferenceStatus:
    """指定学会の同期状況（論文数・最終同期日時・同期中フラグ）を返す。"""
    count, last_synced = await conference_service.get_sync_status(conference_name, db)
    return ConferenceStatus(
        conference_name=conference_name,
        paper_count=count,
        last_synced_at=last_synced,
        is_syncing=conference_name in _syncing,
    )
