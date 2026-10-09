"""One-off script: ECCV 2026 論文を DB に同期する。
Usage: cd backend && uv run python sync_eccv2026.py
"""
import asyncio
import sys
import os

sys.path.insert(0, os.path.dirname(__file__))


async def main() -> None:
    from database import AsyncSessionLocal, init_db
    from services.conference_service import sync_conference_papers

    await init_db()
    async with AsyncSessionLocal() as db:
        count = await sync_conference_papers("ECCV2026", db)
    print(f"Done: {count} papers synced to DB.")


if __name__ == "__main__":
    asyncio.run(main())
