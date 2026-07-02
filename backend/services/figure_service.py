import asyncio
import io
import logging
from urllib.parse import urljoin
import httpx
from google.oauth2.credentials import Credentials

logger = logging.getLogger(__name__)

_SEMAPHORE = asyncio.Semaphore(5)
_TIMEOUT = 60.0  # PDF は大きいので長めに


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
        # <picture><source type="image/png"> を優先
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
) -> bytes | None:
    """arXiv HTML 版から figure 1 を PNG bytes で返す（SVG/PDF→PNG 変換含む）。"""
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
            return await asyncio.get_running_loop().run_in_executor(
                None, _to_png, image_bytes, "svg"
            )
        if "pdf" in ct or lower.endswith(".pdf"):
            return await asyncio.get_running_loop().run_in_executor(
                None, _to_png, image_bytes, "pdf"
            )
        return image_bytes  # PNG / JPG はそのまま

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


# ─── Drive アップロード ──────────────────────────────────────────────────────

def _upload_to_drive(image_bytes: bytes, filename: str, creds: Credentials) -> str:
    """画像を Google Drive にアップロードして公開 URL を返す。"""
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseUpload

    drive_svc = build("drive", "v3", credentials=creds)
    media = MediaIoBaseUpload(io.BytesIO(image_bytes), mimetype="image/png")
    file = drive_svc.files().create(
        body={"name": filename}, media_body=media, fields="id"
    ).execute()
    file_id: str = file["id"]

    drive_svc.permissions().create(
        fileId=file_id,
        body={"type": "anyone", "role": "reader"},
    ).execute()

    return f"https://drive.google.com/uc?id={file_id}"


# ─── 公開 API ────────────────────────────────────────────────────────────────

async def fetch_figure_url(arxiv_id: str | None) -> str | None:
    """
    プレビュー用: arXiv HTML から figure URL を返す（Drive アップロードなし）。
    HTML figure が見つからない場合は arXiv PDF URL を返す（フロントでリンク表示用）。
    """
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
                    soup = BeautifulSoup(resp.text, "html.parser")
                    url = _find_figure_url(soup, str(resp.url))
                    if url:
                        return url
        except Exception as e:
            logger.debug("preview figure fetch failed for %s: %s", arxiv_id, e)

    # フォールバック: PDF URL（プレビューではリンクとして使用）
    return f"https://arxiv.org/pdf/{arxiv_id}"


async def fetch_figures(arxiv_ids: list[str | None]) -> list[str | None]:
    """複数論文の figure URL をまとめて取得する（プレビュー用）。"""
    return list(await asyncio.gather(*[fetch_figure_url(aid) for aid in arxiv_ids]))


async def fetch_and_upload_figure(
    arxiv_id: str | None, creds: Credentials
) -> str | None:
    """
    配信用: figure を取得・変換して Drive にアップロード。
    優先順位:
      1. arXiv HTML の figure 1（PNG/JPG/SVG/PDF を PNG に変換）
      2. arXiv PDF の1ページ目（HTML figure が取れない場合のフォールバック）
    どちらも取得できない場合は None。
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
                # 1. HTML figure を試みる
                image_bytes = await _fetch_html_figure_bytes(arxiv_id, client)

                # 2. 取れなければ PDF 1ページ目にフォールバック
                if image_bytes is None:
                    logger.info(
                        "No HTML figure for %s, falling back to PDF page 1", arxiv_id
                    )
                    image_bytes = await _fetch_pdf_page1_bytes(arxiv_id, client)

                if image_bytes is None:
                    logger.debug("No figure available for %s", arxiv_id)
                    return None

                filename = f"figure_{arxiv_id}.png"
                drive_url = await asyncio.get_running_loop().run_in_executor(
                    None, _upload_to_drive, image_bytes, filename, creds
                )
                logger.info("Figure uploaded to Drive for %s: %s", arxiv_id, drive_url)
                return drive_url

        except Exception as e:
            logger.warning("fetch_and_upload_figure failed for %s: %s", arxiv_id, e)

    return None


async def fetch_and_upload_figures(
    arxiv_ids: list[str | None], creds: Credentials
) -> list[str | None]:
    """複数論文の figure を Drive にアップロードして URL リストを返す（配信用）。"""
    return list(
        await asyncio.gather(
            *[fetch_and_upload_figure(aid, creds) for aid in arxiv_ids]
        )
    )
