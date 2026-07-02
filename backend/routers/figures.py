from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from services import figure_service

router = APIRouter(prefix="/figure", tags=["figure"])


@router.get("/temp/{uid}")
async def get_temp_figure(uid: str) -> Response:
    """一時保存した figure PNG を返す（Google Docs の insertInlineImage 用）。"""
    data = figure_service.get_temp_figure(uid)
    if data is None:
        raise HTTPException(status_code=404, detail="Figure not found or expired")
    return Response(content=data, media_type="image/png")
