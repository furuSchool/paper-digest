import asyncio
import logging
from urllib.parse import urljoin
import httpx

logger = logging.getLogger(__name__)

_SEMAPHORE = asyncio.Semaphore(5)
_TIMEOUT = 30.0
_SKIP_EXTENSIONS = {".svg", ".pdf", ".eps"}


async def fetch_figure_url(arxiv_id: str | None) -> str | None:
    """
    arXiv HTML 版から figure 1 の画像 URL を取得する。
    取得できない場合は None を返す（エラーは無視）。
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

                # HTML でない場合（PDF にリダイレクトされた等）はスキップ
                if "html" not in resp.headers.get("content-type", ""):
                    return None

                from bs4 import BeautifulSoup
                soup = BeautifulSoup(resp.text, "html.parser")

                # リダイレクト後の最終 URL を base として使う
                base_url = str(resp.url)

                for figure in soup.find_all("figure"):
                    img = figure.find("img")
                    if not img:
                        continue
                    src = img.get("src") or ""
                    if not src or src.startswith("data:"):
                        continue
                    # ラスタ形式のみ（SVG/PDF は Google Docs に埋め込めない）
                    lower = src.lower()
                    if any(lower.endswith(ext) for ext in _SKIP_EXTENSIONS):
                        continue

                    # 相対 URL を絶対 URL に変換
                    if not src.startswith("http"):
                        src = urljoin(base_url, src)

                    logger.info("figure URL found for %s: %s", arxiv_id, src)
                    return src

        except Exception as e:
            logger.debug("figure fetch failed for %s: %s", arxiv_id, e)

    return None


async def fetch_figures(arxiv_ids: list[str | None]) -> list[str | None]:
    """複数論文の figure URL をまとめて非同期取得する。"""
    return list(await asyncio.gather(*[fetch_figure_url(aid) for aid in arxiv_ids]))
