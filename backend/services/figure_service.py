import asyncio
import io
import logging
import os
import uuid as uuid_module
from urllib.parse import urljoin
import httpx

logger = logging.getLogger(__name__)

_SEMAPHORE = asyncio.Semaphore(5)
_TIMEOUT = 60.0

# 一時 PNG ストレージ（プロセス内メモリ）
# Render 無料枠はスリープ時にプロセスが落ちるので自動クリアされる
_temp_figures: dict[str, bytes] = {}


def store_temp_figure(image_bytes: bytes) -> str:
    uid = str(uuid_module.uuid4())
    _temp_figures[uid] = image_bytes
    return uid


def get_temp_figure(uid: str) -> bytes | None:
    return _temp_figures.get(uid)


def _backend_url() -> str:
    return os.getenv("BACKEND_URL", "http://localhost:8000").rstrip("/")


# ─── 変換ユーティリティ ──────────────────────────────────────────────────────

def _to_png(image_bytes: bytes, filetype: str) -> bytes | None:
    """SVG / EPS / PDF を PyMuPDF で PNG にラスタライズする。失敗時は None。"""
    try:
        import fitz  # PyMuPDF
        doc = fitz.open(stream=image_bytes, filetype=filetype)
        if doc.page_count == 0:
            return None
        page = doc[0]
        pix = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0))
        return pix.tobytes("png")
    except Exception as e:
        logger.debug("%s→PNG conversion failed: %s", filetype.upper(), e)
    return None


async def _download(url: str, client: httpx.AsyncClient) -> tuple[bytes, str] | None:
    """URL をダウンロードして (bytes, content_type) を返す。失敗時は None。"""
    try:
        resp = await client.get(url, timeout=_TIMEOUT)
        if resp.status_code != 200:
            return None
        return resp.content, resp.headers.get("content-type", "")
    except Exception:
        return None


# ─── HTML figure 取得 ────────────────────────────────────────────────────────

def _find_figure_url(soup: "BeautifulSoup", base_url: str) -> str | None:  # type: ignore[name-defined]
    """HTML から最初の figure 画像 URL を返す。"""
    for figure in soup.find_all("figure"):
        picture = figure.find("picture")
        if picture:
            for source in picture.find_all("source"):
                ct = source.get("type", "")
                if "png" in ct or "jpeg" in ct or "jpg" in ct:
                    src = source.get("srcset") or source.get("src") or ""
                    if src and not src.startswith("data:"):
                        return urljoin(base_url, src) if not src.startswith("http") else src

        img = figure.find("img")
        if not img:
            continue
        src = img.get("src") or ""
        if not src or src.startswith("data:"):
            continue
        return urljoin(base_url, src) if not src.startswith("http") else src
    return None


async def _fetch_html_figure_bytes(
    arxiv_id: str, client: httpx.AsyncClient
) -> tuple[bytes, bool] | None:
    """
    arXiv HTML 版から figure 1 を取得する。
    戻り値: (PNG bytes, is_already_raster)
      is_already_raster=True  → 元が PNG/JPG（変換済み不要）
      is_already_raster=False → SVG/PDF を PNG に変換した
    """
    try:
        resp = await client.get(f"https://arxiv.org/html/{arxiv_id}", timeout=30)
        if resp.status_code != 200 or "html" not in resp.headers.get("content-type", ""):
            return None

        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.text, "html.parser")
        raw_url = _find_figure_url(soup, str(resp.url))
        if not raw_url:
            return None

        result = await _download(raw_url, client)
        if not result:
            return None
        image_bytes, ct = result

        lower = raw_url.lower()
        if "svg" in ct or lower.endswith((".svg", ".eps")):
            png = await asyncio.get_running_loop().run_in_executor(
                None, _to_png, image_bytes, "svg"
            )
            return (png, False) if png else None
        if "pdf" in ct or lower.endswith(".pdf"):
            png = await asyncio.get_running_loop().run_in_executor(
                None, _to_png, image_bytes, "pdf"
            )
            return (png, False) if png else None

        # PNG / JPG: 元 URL を記録しておく（メールで直接使える）
        return (image_bytes, True)

    except Exception as e:
        logger.debug("HTML figure fetch failed for %s: %s", arxiv_id, e)
    return None


# ─── PDF フォールバック ──────────────────────────────────────────────────────

async def _fetch_pdf_page1_bytes(
    arxiv_id: str, client: httpx.AsyncClient
) -> bytes | None:
    """arXiv PDF の1ページ目を PNG bytes で返す。"""
    try:
        result = await _download(f"https://arxiv.org/pdf/{arxiv_id}", client)
        if not result:
            return None
        pdf_bytes, _ = result
        return await asyncio.get_running_loop().run_in_executor(
            None, _to_png, pdf_bytes, "pdf"
        )
    except Exception as e:
        logger.debug("PDF page 1 fetch failed for %s: %s", arxiv_id, e)
    return None


# ─── 公開 API ────────────────────────────────────────────────────────────────

async def fetch_figure_url(arxiv_id: str | None) -> str | None:
    """プレビュー用: arXiv HTML の figure URL、なければ PDF URL を返す。"""
    if not arxiv_id:
        return None

    async with _SEMAPHORE:
        try:
            async with httpx.AsyncClient(
                timeout=30,
                follow_redirects=True,
                headers={"User-Agent": "paper-digest-bot/1.0"},
            ) as client:
                resp = await client.get(f"https://arxiv.org/html/{arxiv_id}")
                if resp.status_code == 200 and "html" in resp.headers.get("content-type", ""):
                    from bs4 import BeautifulSoup
                    url = _find_figure_url(BeautifulSoup(resp.text, "html.parser"), str(resp.url))
                    if url:
                        return url
        except Exception as e:
            logger.debug("preview figure fetch failed for %s: %s", arxiv_id, e)

    return f"https://arxiv.org/pdf/{arxiv_id}"


async def fetch_figures(arxiv_ids: list[str | None]) -> list[str | None]:
    """複数論文の figure URL をまとめて取得する（プレビュー用）。"""
    return list(await asyncio.gather(*[fetch_figure_url(aid) for aid in arxiv_ids]))


async def prepare_figure_for_embed(arxiv_id: str | None) -> tuple[str, bool] | None:
    """
    配信用: figure を PNG bytes にして一時ストアに保存し、
    バックエンドの一時 URL を返す。Drive は使用しない。

    戻り値: (embed_url, email_safe)
      embed_url  → insertInlineImage に渡す URL（バックエンド一時 URL）
      email_safe → True ならメール <img> にも使える（直接 PNG/JPG URL）

    None なら figure なし。
    """
    if not arxiv_id:
        return None

    async with _SEMAPHORE:
        try:
            async with httpx.AsyncClient(
                timeout=_TIMEOUT,
                follow_redirects=True,
                headers={"User-Agent": "paper-digest-bot/1.0"},
            ) as client:
                # 1. arXiv HTML の figure を試みる
                html_result = await _fetch_html_figure_bytes(arxiv_id, client)
                if html_result:
                    png_bytes, _is_raster = html_result
                    uid = store_temp_figure(png_bytes)
                    url = f"{_backend_url()}/figure/temp/{uid}"
                    logger.info("HTML figure prepared for %s: %s", arxiv_id, url)
                    return url, False  # バックエンド一時 URL はメールに不向き

                # 2. PDF 1ページ目フォールバック
                logger.info("No HTML figure for %s, falling back to PDF page 1", arxiv_id)
                pdf_png = await _fetch_pdf_page1_bytes(arxiv_id, client)
                if pdf_png:
                    uid = store_temp_figure(pdf_png)
                    url = f"{_backend_url()}/figure/temp/{uid}"
                    logger.info("PDF page 1 prepared for %s: %s", arxiv_id, url)
                    return url, False

        except Exception as e:
            logger.warning("prepare_figure_for_embed failed for %s: %s", arxiv_id, e)

    return None


async def prepare_figures_for_embed(
    arxiv_ids: list[str | None],
) -> list[str | None]:
    """
    複数論文の figure をまとめて準備する（配信用）。
    戻り値: 各論文の embed_url リスト（取得失敗は None）。
    """
    results = await asyncio.gather(
        *[prepare_figure_for_embed(aid) for aid in arxiv_ids]
    )
    return [r[0] if r else None for r in results]
