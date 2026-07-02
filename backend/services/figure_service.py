import asyncio
import io
import logging
from urllib.parse import urljoin
import httpx
from google.oauth2.credentials import Credentials

logger = logging.getLogger(__name__)

_SEMAPHORE = asyncio.Semaphore(5)
_TIMEOUT = 30.0


async def _download_image(url: str, client: httpx.AsyncClient) -> tuple[bytes, str] | None:
    """URL から画像をダウンロードして (bytes, content_type) を返す。失敗時は None。"""
    try:
        resp = await client.get(url, timeout=_TIMEOUT)
        if resp.status_code != 200:
            return None
        ct = resp.headers.get("content-type", "")
        return resp.content, ct
    except Exception:
        return None


def _svg_to_png(svg_bytes: bytes) -> bytes | None:
    """SVG を PNG に変換する。変換できない場合は None。"""
    try:
        import cairosvg  # type: ignore[import-untyped]
        return cairosvg.svg2png(bytestring=svg_bytes, output_width=640)
    except Exception:
        pass

    try:
        from svglib.svglib import svg2rlg  # type: ignore[import-untyped]
        from reportlab.graphics import renderPM  # type: ignore[import-untyped]
        drawing = svg2rlg(io.BytesIO(svg_bytes))
        if drawing is None:
            return None
        out = io.BytesIO()
        renderPM.drawToFile(drawing, out, fmt="PNG")
        return out.getvalue()
    except Exception:
        pass

    return None


def _upload_to_drive(image_bytes: bytes, filename: str, creds: Credentials) -> str:
    """画像を Google Drive にアップロードして公開 URL を返す。"""
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseUpload

    drive_svc = build("drive", "v3", credentials=creds)
    media = MediaIoBaseUpload(io.BytesIO(image_bytes), mimetype="image/png")
    file = drive_svc.files().create(
        body={"name": filename},
        media_body=media,
        fields="id",
    ).execute()
    file_id: str = file["id"]

    drive_svc.permissions().create(
        fileId=file_id,
        body={"type": "anyone", "role": "reader"},
    ).execute()

    return f"https://drive.google.com/uc?id={file_id}"


async def fetch_figure_url(arxiv_id: str | None) -> str | None:
    """
    arXiv HTML から figure 1 の URL を取得する（プレビュー用・Drive 未アップロード）。
    PNG/JPG/SVG いずれも返す。取得できない場合は None。
    """
    if not arxiv_id:
        return None

    html_url = f"https://arxiv.org/html/{arxiv_id}"
    async with _SEMAPHORE:
        try:
            async with httpx.AsyncClient(
                timeout=_TIMEOUT,
                follow_redirects=True,
                headers={"User-Agent": "paper-digest-bot/1.0"},
            ) as client:
                resp = await client.get(html_url)
                if resp.status_code != 200:
                    return None
                if "html" not in resp.headers.get("content-type", ""):
                    return None

                from bs4 import BeautifulSoup
                soup = BeautifulSoup(resp.text, "html.parser")
                base_url = str(resp.url)

                for figure in soup.find_all("figure"):
                    # <picture><source type="image/png"> を優先
                    picture = figure.find("picture")
                    if picture:
                        for source in picture.find_all("source"):
                            ct = source.get("type", "")
                            if "png" in ct or "jpeg" in ct or "jpg" in ct:
                                src = source.get("srcset") or source.get("src") or ""
                                if src and not src.startswith("data:"):
                                    if not src.startswith("http"):
                                        src = urljoin(base_url, src)
                                    return src

                    img = figure.find("img")
                    if not img:
                        continue
                    src = img.get("src") or ""
                    if not src or src.startswith("data:"):
                        continue
                    if not src.startswith("http"):
                        src = urljoin(base_url, src)
                    return src

        except Exception as e:
            logger.debug("figure fetch failed for %s: %s", arxiv_id, e)

    return None


async def fetch_figures(arxiv_ids: list[str | None]) -> list[str | None]:
    """複数論文の figure URL をまとめて取得する（プレビュー用）。"""
    return list(await asyncio.gather(*[fetch_figure_url(aid) for aid in arxiv_ids]))


async def fetch_and_upload_figure(
    arxiv_id: str | None, creds: Credentials
) -> str | None:
    """
    arXiv HTML から figure 1 を取得し、PNG に変換して Google Drive にアップロード。
    Drive の公開 URL を返す。失敗時は None。
    """
    raw_url = await fetch_figure_url(arxiv_id)
    if not raw_url:
        return None

    async with _SEMAPHORE:
        try:
            async with httpx.AsyncClient(
                timeout=_TIMEOUT,
                follow_redirects=True,
                headers={"User-Agent": "paper-digest-bot/1.0"},
            ) as client:
                result = await _download_image(raw_url, client)
                if not result:
                    return None

                image_bytes, content_type = result

                # SVG/EPS は PNG に変換
                lower_url = raw_url.lower()
                is_svg = "svg" in content_type or lower_url.endswith(".svg")
                is_eps = lower_url.endswith(".eps")

                if is_svg or is_eps:
                    png_bytes = await asyncio.get_running_loop().run_in_executor(
                        None, _svg_to_png, image_bytes
                    )
                    if png_bytes is None:
                        logger.debug(
                            "SVG→PNG conversion not available for %s, skipping", arxiv_id
                        )
                        return None
                    image_bytes = png_bytes

                filename = f"figure_{arxiv_id or 'unknown'}.png"
                drive_url = await asyncio.get_running_loop().run_in_executor(
                    None, _upload_to_drive, image_bytes, filename, creds
                )
                logger.info("Uploaded figure to Drive for %s: %s", arxiv_id, drive_url)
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
