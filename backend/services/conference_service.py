import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urljoin
import httpx
from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

CONFERENCE_CONFIGS: dict[str, dict] = {
    # CVF 系 (openaccess.thecvf.com をスクレイピング)
    # CVF 未公開の場合は fallback で Semantic Scholar を使用
    "CVPR2027": {"type": "cvf", "key": "CVPR2027", "fallback": {"type": "semantic_scholar", "venue": "CVPR", "year": 2027}},
    "CVPR2026": {"type": "cvf", "key": "CVPR2026"},
    "CVPR2025": {"type": "cvf", "key": "CVPR2025"},
    "ICCV2027": {"type": "cvf", "key": "ICCV2027", "fallback": {"type": "semantic_scholar", "venue": "ICCV", "year": 2027}},
    "ICCV2025": {"type": "cvf", "key": "ICCV2025"},
    "ICCV2023": {"type": "cvf", "key": "ICCV2023"},
    # ECCV2026: CVF未公開のため ecva.net/Conferences/2026/AcceptedPapers を使用
    "ECCV2026": {"type": "ecva", "year": 2026},
    "ECCV2024": {"type": "cvf", "key": "ECCV2024"},
    # AI/ML 系 (OpenReview v2 API を使用。未採択期間は fallback で Semantic Scholar)
    "ICLR2027": {"type": "openreview", "venueid": "ICLR.cc/2027/Conference", "fallback": {"type": "semantic_scholar", "venue": "ICLR", "year": 2027}},
    "ICLR2026": {"type": "openreview", "venueid": "ICLR.cc/2026/Conference", "fallback": {"type": "semantic_scholar", "venue": "ICLR", "year": 2026}},
    "ICLR2025": {"type": "openreview", "venueid": "ICLR.cc/2025/Conference"},
    "NeurIPS2026": {"type": "openreview", "venueid": "NeurIPS.cc/2026/Conference", "fallback": {"type": "semantic_scholar", "venue": "NeurIPS", "year": 2026}},
    "NeurIPS2025": {"type": "openreview", "venueid": "NeurIPS.cc/2025/Conference"},
    "NeurIPS2024": {"type": "openreview", "venueid": "NeurIPS.cc/2024/Conference"},
    "ICML2027": {"type": "openreview", "venueid": "ICML.cc/2027/Conference", "fallback": {"type": "semantic_scholar", "venue": "ICML", "year": 2027}},
    "ICML2026": {"type": "openreview", "venueid": "ICML.cc/2026/Conference", "fallback": {"type": "semantic_scholar", "venue": "ICML", "year": 2026}},
    "ICML2025": {"type": "openreview", "venueid": "ICML.cc/2025/Conference"},
    "ICML2024": {"type": "openreview", "venueid": "ICML.cc/2024/Conference"},
}

CONFERENCE_NAMES = list(CONFERENCE_CONFIGS.keys())

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}
_TIMEOUT = 60.0


@dataclass
class ConferencePaper:
    paper_id: str
    title: str
    authors: list[str]
    abstract: str
    url: str
    arxiv_id: str | None = None


# ─── DB 操作 ────────────────────────────────────────────────────────────────

async def sync_conference_papers(conference_name: str, db: AsyncSession) -> int:
    """学会の全論文を取得して DB にキャッシュする。登録件数を返す。"""
    from models import ConferencePaperCache

    config = CONFERENCE_CONFIGS.get(conference_name)
    if not config:
        raise RuntimeError(f"Unknown conference: {conference_name}")

    papers = await _fetch_by_config(config)
    if not papers and config.get("fallback"):
        logger.info("%s: primary fetch returned 0, trying fallback", conference_name)
        papers = await _fetch_by_config(config["fallback"])

    now = datetime.now(timezone.utc)
    upsert_sql = text("""
        INSERT INTO conference_papers
            (conference_name, paper_id, title, abstract, authors, url, arxiv_id, synced_at)
        VALUES
            (:conf, :pid, :title, :abstract, :authors, :url, :arxiv_id, :synced_at)
        ON CONFLICT(conference_name, paper_id) DO UPDATE SET
            title      = excluded.title,
            abstract   = excluded.abstract,
            authors    = excluded.authors,
            url        = excluded.url,
            arxiv_id   = excluded.arxiv_id,
            synced_at  = excluded.synced_at
    """)

    batch_size = 100
    for i in range(0, len(papers), batch_size):
        batch = papers[i : i + batch_size]
        for p in batch:
            await db.execute(
                upsert_sql,
                {
                    "conf": conference_name,
                    "pid": p.paper_id,
                    "title": p.title,
                    "abstract": p.abstract,
                    "authors": json.dumps(p.authors, ensure_ascii=False),
                    "url": p.url,
                    "arxiv_id": p.arxiv_id,
                    "synced_at": now,
                },
            )
        await db.commit()

    logger.info("Synced %d papers for %s", len(papers), conference_name)
    return len(papers)


async def query_conference_papers(
    conference_name: str,
    keywords: list[str],
    max_pool: int,
    db: AsyncSession,
) -> list[ConferencePaper]:
    """DB からキーワードで論文を検索する。未同期の場合は RuntimeError。"""
    from models import ConferencePaperCache

    stmt = select(ConferencePaperCache).where(
        ConferencePaperCache.conference_name == conference_name
    )

    if keywords:
        kw_conditions = [
            or_(
                ConferencePaperCache.title.ilike(f"%{kw}%"),
                ConferencePaperCache.abstract.ilike(f"%{kw}%"),
            )
            for kw in keywords
        ]
        stmt = stmt.where(or_(*kw_conditions))
        stmt = stmt.limit(max_pool)
    # キーワードなしの場合は LIMIT を掛けない
    # → 全件を返し、呼び出し側 (digest.py) の random.sample で件数を絞る

    result = await db.execute(stmt)
    rows = result.scalars().all()

    if not rows:
        count_result = await db.execute(
            select(func.count()).where(
                ConferencePaperCache.conference_name == conference_name
            )
        )
        total = count_result.scalar_one()
        if total == 0:
            raise RuntimeError(
                f"{conference_name} の論文が同期されていません。"
                "ソース設定の「同期する」ボタンを押してください。"
            )

    return [
        ConferencePaper(
            paper_id=row.paper_id,
            title=row.title,
            authors=json.loads(row.authors) if row.authors else [],
            abstract=row.abstract,
            url=row.url,
            arxiv_id=row.arxiv_id,
        )
        for row in rows
    ]


async def get_sync_status(
    conference_name: str, db: AsyncSession
) -> tuple[int, datetime | None]:
    """(paper_count, last_synced_at) を返す。"""
    from models import ConferencePaperCache

    result = await db.execute(
        select(
            func.count(ConferencePaperCache.id),
            func.max(ConferencePaperCache.synced_at),
        ).where(ConferencePaperCache.conference_name == conference_name)
    )
    count, last_synced = result.one()
    return (count or 0, last_synced)


# ─── フェッチ共通ディスパッチャ ─────────────────────────────────────────────

async def _fetch_by_config(cfg: dict) -> list[ConferencePaper]:
    if cfg["type"] == "cvf":
        return await _fetch_all_cvf(cfg["key"])
    if cfg["type"] == "ecva":
        return await _fetch_all_ecva(cfg["year"])
    if cfg["type"] == "semantic_scholar":
        return await _fetch_all_semantic_scholar(cfg["venue"], cfg["year"])
    if cfg["type"] == "openreview":
        return await _fetch_all_openreview(cfg["venueid"])
    return []


# ─── CVF スクレイピング ──────────────────────────────────────────────────────

async def _fetch_cvf_listing(key: str, client: httpx.AsyncClient) -> list[dict]:
    """CVF メインページから全論文のメタ情報を取得する（abstract 未取得）。"""
    from bs4 import BeautifulSoup

    # トップページは日付リンクしかないため ?day=all で全論文一覧を取得
    resp = await client.get(f"https://openaccess.thecvf.com/{key}?day=all")
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    raw: list[dict] = []
    for dt in soup.find_all("dt", class_="ptitle"):
        a = dt.find("a")
        if not a:
            continue
        title = a.get_text(strip=True)
        href = a.get("href", "")
        abstract_url = urljoin("https://openaccess.thecvf.com", href) if href else None

        dd = dt.find_next_sibling("dd")
        authors: list[str] = []
        arxiv_url: str | None = None
        pdf_href: str | None = None

        if dd:
            author_parts: list[str] = []
            for child in dd.children:
                if hasattr(child, "name") and child.name == "a":
                    link_href = child.get("href", "")
                    link_text = child.get_text(strip=True).lower()
                    if "arxiv" in link_text or "arxiv.org" in link_href:
                        arxiv_url = link_href
                    elif "pdf" in link_text and ".pdf" in link_href and "supp" not in link_text:
                        pdf_href = link_href
                elif hasattr(child, "string") and child.string:
                    t = str(child).strip().strip("[],")
                    if t and "pdf" not in t.lower() and "supp" not in t.lower():
                        author_parts.append(t)
            author_str = " ".join(author_parts)
            authors = [a.strip() for a in re.split(r",\s*", author_str) if a.strip()]

        arxiv_id: str | None = None
        if arxiv_url:
            m = re.search(r"abs/(\d{4}\.\d+)", arxiv_url)
            if m:
                arxiv_id = m.group(1)

        pdf_url: str | None = None
        if pdf_href:
            pdf_url = urljoin("https://openaccess.thecvf.com", pdf_href)

        if arxiv_id:
            paper_url = f"https://arxiv.org/abs/{arxiv_id}"
        elif pdf_url:
            paper_url = pdf_url
        else:
            paper_url = abstract_url or f"https://openaccess.thecvf.com/{key}"

        raw.append(
            {
                "title": title,
                "authors": authors,
                "abstract_url": abstract_url,
                "url": paper_url,
                "arxiv_id": arxiv_id,
                "pdf_url": pdf_url,
            }
        )

    logger.info("CVF %s: %d papers in listing", key, len(raw))
    return raw


async def _fetch_cvf_abstract(
    p: dict, client: httpx.AsyncClient, sem: asyncio.Semaphore
) -> str:
    """CVF の論文 abstract ページから abstract テキストを取得する。"""
    from bs4 import BeautifulSoup

    if not p.get("abstract_url"):
        return ""
    async with sem:
        try:
            r = await client.get(p["abstract_url"], timeout=20)
            if r.status_code != 200:
                return ""
            soup = BeautifulSoup(r.text, "html.parser")
            el = soup.find(id="abstract") or soup.find("div", class_="abstract")
            return el.get_text(strip=True) if el else ""
        except Exception:
            return ""


async def _fetch_all_cvf(key: str) -> list[ConferencePaper]:
    """CVF の全論文（タイトル + abstract）を取得する。"""
    async with httpx.AsyncClient(
        timeout=_TIMEOUT, headers=_HEADERS, follow_redirects=True
    ) as client:
        raw = await _fetch_cvf_listing(key, client)
        sem = asyncio.Semaphore(10)
        abstracts = await asyncio.gather(
            *[_fetch_cvf_abstract(p, client, sem) for p in raw]
        )

    papers = [
        ConferencePaper(
            paper_id=p["url"],
            title=p["title"],
            authors=p["authors"],
            abstract=abstract,
            url=p["url"],
            arxiv_id=p["arxiv_id"],
        )
        for p, abstract in zip(raw, abstracts)
    ]
    logger.info("CVF %s: fetched %d papers with abstracts", key, len(papers))
    return papers


# ─── ECVA virtual proceedings (ECCV 2026 以降、CVF 公開前) ──────────────────

async def _fetch_all_ecva(year: int) -> list[ConferencePaper]:
    """eccv.ecva.net/Conferences/{year}/AcceptedPapers からタイトル・著者を取得する。
    abstract は要ログインのため空。CVF open access 公開後は cvf タイプに切り替える。
    """
    url = f"https://eccv.ecva.net/Conferences/{year}/AcceptedPapers"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
    }

    async with httpx.AsyncClient(timeout=_TIMEOUT, headers=headers, follow_redirects=True) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        html = resp.text

    pattern = (
        r'href="(/virtual/\d+/poster/(\d+))">([^<]+)</a>'
        r'.*?<div class="indented">\s*<i>\s*(.*?)\s*</i>'
        r'.*?<td class="elc-keywords">\s*(.*?)\s*</td>'
    )
    matches = re.findall(pattern, html, re.DOTALL)
    logger.info("ECVA %d: %d papers parsed", year, len(matches))

    papers: list[ConferencePaper] = []
    for url_path, paper_id, title_raw, authors_raw, keywords_raw in matches:
        title = re.sub(r"\s+", " ", title_raw).strip()
        authors = [
            a.strip()
            for a in re.split(r"[⋅,]", re.sub(r"\s+", " ", authors_raw))
            if a.strip()
        ]
        keywords = re.sub(r"<[^>]+>", "", keywords_raw).strip()
        if not keywords:
            continue
        paper_url = f"https://eccv.ecva.net{url_path}"
        papers.append(
            ConferencePaper(
                paper_id=paper_id,
                title=title,
                authors=authors,
                abstract=keywords,  # キーワードカテゴリを abstract に格納
                url=paper_url,
                arxiv_id=None,
            )
        )

    return papers


# ─── Semantic Scholar (ICLR / NeurIPS / ICML など) ──────────────────────────

_SS_BASE = "https://api.semanticscholar.org/graph/v1"
_SS_PAGE_SIZE = 1000


def _ss_headers() -> dict[str, str]:
    import os
    key = os.getenv("SEMANTIC_SCHOLAR_API_KEY", "")
    return {"x-api-key": key} if key else {}


async def _fetch_all_semantic_scholar(venue_query: str, year: int) -> list[ConferencePaper]:
    """Semantic Scholar の venue 検索で学会論文を全件取得する。"""
    papers: list[ConferencePaper] = []
    token: str | None = None

    async with httpx.AsyncClient(timeout=_TIMEOUT, headers=_HEADERS) as client:
        while True:
            params: dict[str, object] = {
                "query": "*",
                "venue": venue_query,
                "fields": "title,abstract,authors,externalIds",
                "year": str(year),
                "limit": _SS_PAGE_SIZE,
            }
            if token:
                params["token"] = token

            resp = await client.get(
                f"{_SS_BASE}/paper/search/bulk",
                params=params,
                headers=_ss_headers(),
            )
            if resp.status_code != 200:
                logger.warning(
                    "Semantic Scholar API %d for venue=%s year=%d",
                    resp.status_code, venue_query, year,
                )
                break

            data = resp.json()
            for paper in data.get("data", []):
                title = paper.get("title") or ""
                if not title:
                    continue
                abstract = paper.get("abstract") or ""
                authors = [a.get("name", "") for a in paper.get("authors", [])]
                ext = paper.get("externalIds") or {}
                arxiv_id: str | None = ext.get("ArXiv")
                paper_id = paper.get("paperId", "")
                url = (
                    f"https://arxiv.org/abs/{arxiv_id}"
                    if arxiv_id
                    else f"https://www.semanticscholar.org/paper/{paper_id}"
                )
                papers.append(
                    ConferencePaper(
                        paper_id=paper_id or url,
                        title=title,
                        authors=authors,
                        abstract=abstract,
                        url=url,
                        arxiv_id=arxiv_id,
                    )
                )

            token = data.get("token")
            if not token:
                break

    logger.info(
        "Semantic Scholar venue=%s year=%d: fetched %d papers",
        venue_query, year, len(papers),
    )
    return papers


# ─── OpenReview API ──────────────────────────────────────────────────────────

def _openreview_val(content: dict, field: str) -> str | list:
    v = content.get(field, {})
    if isinstance(v, dict):
        return v.get("value", "")
    return v or ""


_openreview_token: str | None = None


async def _get_openreview_token(client: httpx.AsyncClient) -> str | None:
    global _openreview_token
    if _openreview_token:
        return _openreview_token
    import os
    user = os.getenv("OPENREVIEW_USERNAME", "")
    pwd  = os.getenv("OPENREVIEW_PASSWORD", "")
    if not user or not pwd:
        return None
    try:
        r = await client.post(
            "https://api2.openreview.net/login",
            json={"id": user, "password": pwd},
            timeout=15,
        )
        if r.status_code == 200:
            _openreview_token = r.json().get("token")
            return _openreview_token
    except Exception:
        pass
    return None


async def _fetch_all_openreview(venue: str) -> list[ConferencePaper]:
    """OpenReview v2 API から全論文を取得する（キーワードフィルタなし）。"""
    papers: list[ConferencePaper] = []
    offset = 0
    limit = 1000

    async with httpx.AsyncClient(timeout=_TIMEOUT, headers=_HEADERS) as client:
        token = await _get_openreview_token(client)
        auth_headers = {"Authorization": f"Bearer {token}"} if token else {}

        while True:
            resp = await client.get(
                "https://api2.openreview.net/notes",
                params={"content.venueid": venue, "offset": offset, "limit": limit},
                headers=auth_headers,
            )
            if resp.status_code != 200:
                logger.warning("OpenReview API %d for %s", resp.status_code, venue)
                break

            data = resp.json()
            notes = data.get("notes", [])
            if not notes:
                break

            for note in notes:
                content = note.get("content", {})
                title = _openreview_val(content, "title")
                abstract = _openreview_val(content, "abstract")
                authors_raw = _openreview_val(content, "authors")
                authors: list[str] = (
                    authors_raw if isinstance(authors_raw, list) else [str(authors_raw)]
                )

                if not title:
                    continue

                paper_id = note.get("id", "")
                url = f"https://openreview.net/forum?id={paper_id}" if paper_id else ""

                arxiv_id: str | None = None
                for field_name in ("_bibtex", "code", "paper_link"):
                    val = str(content.get(field_name, {}).get("value", ""))
                    m = re.search(r"arxiv\.org/abs/(\d{4}\.\d+)", val, re.IGNORECASE)
                    if m:
                        arxiv_id = m.group(1)
                        break

                papers.append(
                    ConferencePaper(
                        paper_id=paper_id or url,
                        title=str(title),
                        authors=authors,
                        abstract=str(abstract),
                        url=url,
                        arxiv_id=arxiv_id,
                    )
                )

            total = data.get("count", 0)
            offset += limit
            if offset >= total:
                break

    logger.info("OpenReview %s: fetched %d papers", venue, len(papers))
    return papers
