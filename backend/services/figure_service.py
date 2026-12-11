import asyncio
import logging
import os
import uuid as uuid_module
from urllib.parse import urljoin
import httpx

logger = logging.getLogger(__name__)

_SEMAPHORE = asyncio.Semaphore(2)
_TIMEOUT = 60.0
_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)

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
    return (
        os.getenv("RENDER_EXTERNAL_URL")
        or os.getenv("BACKEND_URL", "http://localhost:8000")
    ).rstrip("/")


# ─── 変換ユーティリティ ──────────────────────────────────────────────────────

def _cvf_html_to_pdf_url(url: str) -> str | None:
    """CVF の abstract HTML URL を PDF URL に変換する。
    例: .../content/ICCV2025/html/xxx.html → .../content/ICCV2025/papers/xxx.pdf
    """
    import re
    m = re.match(
        r"(https://openaccess\.thecvf\.com/content/[^/]+)/html/(.+?)\.html$",
        url,
    )
    if m:
        return f"{m.group(1)}/papers/{m.group(2)}.pdf"
    return None


def _openreview_to_pdf_url(url: str) -> str | None:
    """OpenReview の forum URL を PDF URL に変換する。
    例: https://openreview.net/forum?id=XXX → https://openreview.net/pdf?id=XXX
    """
    import re
    m = re.match(r"https://openreview\.net/forum\?id=([^&]+)", url)
    if m:
        return f"https://openreview.net/pdf?id={m.group(1)}"
    return None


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


_MAX_IMAGE_BYTES = 8 * 1024 * 1024
_MAX_IMAGE_SIDE = 2000


def _normalize_image(data: bytes) -> bytes | None:
    """
    Google Docs が受け付ける PNG/JPEG・サイズ上限内に正規化する。
    WebP/GIF/巨大画像などは PNG に変換し、変換不能なら None。
    1枚でも不正な画像があると Docs の batchUpdate 全体が失敗するため必須。
    """
    try:
        import fitz
        is_png = data[:8] == b"\x89PNG\r\n\x1a\n"
        is_jpg = data[:3] == b"\xff\xd8\xff"
        pix = fitz.Pixmap(data)
        if (is_png or is_jpg) and len(data) <= _MAX_IMAGE_BYTES and max(pix.width, pix.height) <= _MAX_IMAGE_SIDE:
            return data
        if pix.alpha or pix.colorspace is None or pix.colorspace.n not in (1, 3):
            pix = fitz.Pixmap(fitz.csRGB, pix)
        longest = max(pix.width, pix.height)
        if longest > _MAX_IMAGE_SIDE:
            # 縮小は fitz.Pixmap.shrink (2^n 分の1) を使う
            n = 0
            while longest / (2 ** (n + 1)) >= _MAX_IMAGE_SIDE / 1.5 and n < 4:
                n += 1
            if n:
                pix.shrink(n)
        out = pix.tobytes("png")
        return out if len(out) <= _MAX_IMAGE_BYTES * 2 else None
    except Exception as e:
        logger.warning("image normalize failed: %s", e)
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


# ─── タイトルから arXiv ID を解決 ────────────────────────────────────────────

def _norm_title(t: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", "", t.lower())


def _title_match(a: str, b: str) -> bool:
    """正規化後のタイトルがほぼ一致するか（camera-ready での微修正を許容）。"""
    import difflib
    na, nb = _norm_title(a), _norm_title(b)
    if not na or not nb:
        return False
    return na == nb or difflib.SequenceMatcher(None, na, nb).ratio() >= 0.93


_ARXIV_API_LOCK = asyncio.Lock()
_arxiv_api_last = 0.0


async def _arxiv_api_get(client: httpx.AsyncClient, params: dict) -> httpx.Response:
    """arXiv API は 3秒に1回までなので直列化し、429 時は1回だけ待って再試行する。"""
    import time
    global _arxiv_api_last
    async with _ARXIV_API_LOCK:
        for attempt in range(2):
            wait = 3.1 - (time.monotonic() - _arxiv_api_last)
            if wait > 0:
                await asyncio.sleep(wait)
            resp = await client.get("https://export.arxiv.org/api/query", params=params)
            _arxiv_api_last = time.monotonic()
            if resp.status_code != 429:
                return resp
            await asyncio.sleep(5)
        return resp


async def lookup_arxiv_by_title(title: str) -> tuple[str, str] | None:
    """
    arXiv ID を持たない学会論文(ECCV2026 / NeurIPS2026 等)のために、
    タイトルで arXiv / Semantic Scholar を検索して arXiv ID を解決する。
    タイトルが正規化後に完全一致した場合のみ採用。失敗時は None。
    """
    import re
    target = _norm_title(title)
    if not target:
        return None
    async with httpx.AsyncClient(
        timeout=20, follow_redirects=True, headers={"User-Agent": _BROWSER_UA}
    ) as client:
        # 1. arXiv API
        try:
            q = re.sub(r'["\s]+', " ", title).strip()
            resp = await _arxiv_api_get(
                client, {"search_query": f'ti:"{q}"', "max_results": 3}
            )
            if resp.status_code == 200:
                for entry in re.findall(r"<entry>(.*?)</entry>", resp.text, re.DOTALL):
                    t = re.search(r"<title>(.*?)</title>", entry, re.DOTALL)
                    i = re.search(r"<id>https?://arxiv\.org/abs/([^<]+?)(?:v\d+)?</id>", entry)
                    if t and i and _title_match(t.group(1), title):
                        sm = re.search(r"<summary>(.*?)</summary>", entry, re.DOTALL)
                        return i.group(1), re.sub(r"\s+", " ", sm.group(1)).strip() if sm else ""
        except Exception as e:
            logger.debug("arXiv title lookup failed for %r: %s", title, e)
        # 2. Semantic Scholar
        try:
            key = os.getenv("SEMANTIC_SCHOLAR_API_KEY", "")
            resp = await client.get(
                "https://api.semanticscholar.org/graph/v1/paper/search",
                params={"query": title, "limit": 3, "fields": "title,externalIds,abstract"},
                headers={"x-api-key": key} if key else {},
            )
            if resp.status_code == 200:
                for p in resp.json().get("data", []):
                    aid = (p.get("externalIds") or {}).get("ArXiv")
                    if aid and _title_match(p.get("title") or "", title):
                        return aid, p.get("abstract") or ""
        except Exception as e:
            logger.debug("S2 title lookup failed for %r: %s", title, e)
    return None


async def resolve_arxiv_id_by_title(title: str) -> str | None:
    r = await lookup_arxiv_by_title(title)
    return r[0] if r else None


# ─── 公開 API ────────────────────────────────────────────────────────────────

async def fetch_figure_url(arxiv_id: str | None, paper_url: str | None = None) -> str | None:
    """プレビュー用: arXiv HTML の figure URL、なければ PDF URL を返す。"""
    if arxiv_id:
        async with _SEMAPHORE:
            try:
                async with httpx.AsyncClient(
                    timeout=30,
                    follow_redirects=True,
                    headers={"User-Agent": _BROWSER_UA},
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

    if paper_url:
        if paper_url.lower().endswith(".pdf"):
            return paper_url
        cvf_pdf = _cvf_html_to_pdf_url(paper_url)
        if cvf_pdf:
            return cvf_pdf
        or_pdf = _openreview_to_pdf_url(paper_url)
        if or_pdf:
            return or_pdf

    return None


async def fetch_figures(papers: list[tuple[str | None, str | None]]) -> list[str | None]:
    """複数論文の figure URL をまとめて取得する（プレビュー用）。"""
    return list(await asyncio.gather(*[fetch_figure_url(aid, url) for aid, url in papers]))


async def _prepare_figure_bytes_raw(
    arxiv_id: str | None, paper_url: str | None = None
) -> bytes | None:
    """
    配信用: figure を PNG bytes で返す。呼び出し元で Drive 等にアップロードする。

    arxiv_id がある場合は arXiv HTML → arXiv PDF の順で試みる。
    arxiv_id がなく paper_url が .pdf の場合はそのPDFの1ページ目を使う。

    None なら figure なし。
    """
    if not arxiv_id and not paper_url:
        return None

    async with _SEMAPHORE:
        try:
            async with httpx.AsyncClient(
                timeout=_TIMEOUT,
                follow_redirects=True,
                headers={"User-Agent": _BROWSER_UA},
            ) as client:
                if arxiv_id:
                    # 1. arXiv HTML の figure を試みる
                    html_result = await _fetch_html_figure_bytes(arxiv_id, client)
                    if html_result:
                        png_bytes, _is_raster = html_result
                        logger.info("HTML figure fetched for %s (%d bytes)", arxiv_id, len(png_bytes))
                        return png_bytes

                    # 2. arXiv PDF 1ページ目フォールバック
                    logger.info("No HTML figure for %s, falling back to PDF page 1", arxiv_id)
                    pdf_png = await _fetch_pdf_page1_bytes(arxiv_id, client)
                    if pdf_png:
                        logger.info("PDF page 1 fetched for %s (%d bytes)", arxiv_id, len(pdf_png))
                        return pdf_png

                # 3. 非arXiv論文(CVF/OpenReview等): PDF URL を解決して1ページ目を取得
                effective_pdf_url: str | None = None
                if paper_url:
                    if paper_url.lower().endswith(".pdf"):
                        effective_pdf_url = paper_url
                    else:
                        effective_pdf_url = (
                            _cvf_html_to_pdf_url(paper_url)
                            or _openreview_to_pdf_url(paper_url)
                        )

                if effective_pdf_url:
                    result = await _download(effective_pdf_url, client)
                    if not result and "openreview.net" in effective_pdf_url:
                        # 未認証だと 403 になるため、資格情報があればトークン付きで再試行
                        try:
                            from services.conference_service import _get_openreview_token
                            token = await _get_openreview_token(client)
                            if token:
                                r = await client.get(
                                    effective_pdf_url,
                                    headers={"Authorization": f"Bearer {token}"},
                                    timeout=_TIMEOUT,
                                )
                                if r.status_code == 200:
                                    result = (r.content, r.headers.get("content-type", ""))
                        except Exception as e:
                            logger.debug("openreview authed pdf failed: %s", e)
                    if not result:
                        logger.info("PDF download failed: %s", effective_pdf_url)
                    if result:
                        pdf_bytes, _ = result
                        png = await asyncio.get_running_loop().run_in_executor(
                            None, _to_png, pdf_bytes, "pdf"
                        )
                        if png:
                            logger.info(
                                "CVF PDF figure fetched for %s (%d bytes)",
                                effective_pdf_url, len(png),
                            )
                            return png

        except Exception as e:
            logger.warning(
                "prepare_figure_bytes failed for arxiv=%s url=%s: %s",
                arxiv_id, paper_url, e,
            )

    return None


async def prepare_figures_for_embed(
    papers: list[tuple[str | None, str | None]],
) -> list[bytes | None]:
    """
    複数論文の figure PNG bytes をまとめて取得する（配信用）。
    papers: [(arxiv_id, paper_url), ...] のリスト。
    戻り値: 各論文の PNG bytes リスト（取得失敗は None）。
    """
    return list(await asyncio.gather(
        *[prepare_figure_bytes(arxiv_id, paper_url) for arxiv_id, paper_url in papers]
    ))


async def prepare_figure_bytes(
    arxiv_id: str | None, paper_url: str | None = None
) -> bytes | None:
    """配信用 figure PNG/JPEG bytes（Docs が受け付ける形式に正規化済み）。None なら図なし。"""
    raw = await _prepare_figure_bytes_raw(arxiv_id, paper_url)
    if raw is None:
        logger.info("No figure obtained for arxiv=%s url=%s", arxiv_id, paper_url)
        return None
    norm = await asyncio.get_running_loop().run_in_executor(None, _normalize_image, raw)
    if norm is None:
        logger.warning("Figure unusable after normalize for arxiv=%s url=%s", arxiv_id, paper_url)
    return norm
