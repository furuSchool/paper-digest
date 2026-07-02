import asyncio
import logging
import re
from dataclasses import dataclass
from urllib.parse import urljoin
import httpx

logger = logging.getLogger(__name__)

# 学会設定: CVF は openaccess.thecvf.com、OpenReview は api2.openreview.net
CONFERENCE_CONFIGS: dict[str, dict] = {
    "CVPR2026": {"type": "cvf", "key": "CVPR2026"},
    "CVPR2025": {"type": "cvf", "key": "CVPR2025"},
    "ICCV2025": {"type": "cvf", "key": "ICCV2025"},
    "ICCV2023": {"type": "cvf", "key": "ICCV2023"},
    "ECCV2024": {"type": "cvf", "key": "ECCV2024"},
    "ICLR2026": {"type": "openreview", "venue": "ICLR.cc/2026/Conference"},
    "ICLR2025": {"type": "openreview", "venue": "ICLR.cc/2025/Conference"},
    "NeurIPS2025": {"type": "openreview", "venue": "NeurIPS.cc/2025/Conference"},
    "NeurIPS2024": {"type": "openreview", "venue": "NeurIPS.cc/2024/Conference"},
    "ICML2025": {"type": "openreview", "venue": "ICML.cc/2025/Conference"},
    "ICML2024": {"type": "openreview", "venue": "ICML.cc/2024/Conference"},
}

CONFERENCE_NAMES = list(CONFERENCE_CONFIGS.keys())

_HEADERS = {"User-Agent": "paper-digest-bot/1.0"}
_TIMEOUT = 60.0


@dataclass
class ConferencePaper:
    paper_id: str      # URL or OpenReview ID (unique identifier)
    title: str
    authors: list[str]
    abstract: str
    url: str
    arxiv_id: str | None = None  # arXiv ID if available


def _keyword_match(text: str, keywords: list[str]) -> bool:
    t = text.lower()
    return any(kw.lower() in t for kw in keywords)


async def fetch_conference_papers(
    conference_name: str,
    keywords: list[str],
    max_pool: int = 300,
) -> list[ConferencePaper]:
    """学会論文をキーワードでフィルタリングして返す。"""
    config = CONFERENCE_CONFIGS.get(conference_name)
    if not config:
        raise RuntimeError(f"Unknown conference: {conference_name}")

    if config["type"] == "cvf":
        return await _fetch_cvf(config["key"], keywords, max_pool)
    else:
        return await _fetch_openreview(config["venue"], keywords, max_pool)


# ─── CVF (openaccess.thecvf.com) ───────────────────────────────────────────

async def _fetch_cvf(key: str, keywords: list[str], max_pool: int) -> list[ConferencePaper]:
    from bs4 import BeautifulSoup

    base_url = f"https://openaccess.thecvf.com/{key}"
    async with httpx.AsyncClient(timeout=_TIMEOUT, headers=_HEADERS, follow_redirects=True) as client:
        resp = await client.get(base_url)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        # Parse listing: dt.ptitle (title + link to abstract page), dd (authors)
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
            paper_url = abstract_url or base_url

            if dd:
                # Author text: text nodes before first link
                author_parts = []
                for child in dd.children:
                    if hasattr(child, "name") and child.name == "a":
                        link_href = child.get("href", "")
                        link_text = child.get_text(strip=True).lower()
                        if "arxiv" in link_text or "arxiv.org" in link_href:
                            arxiv_url = link_href
                    elif hasattr(child, "string") and child.string:
                        text = str(child).strip().strip("[],")
                        if text and "pdf" not in text.lower() and "supp" not in text.lower():
                            author_parts.append(text)
                author_str = " ".join(author_parts)
                authors = [a.strip() for a in re.split(r",\s*", author_str) if a.strip()]

            arxiv_id: str | None = None
            if arxiv_url:
                m = re.search(r"abs/(\d{4}\.\d+)", arxiv_url)
                if m:
                    arxiv_id = m.group(1)

            raw.append({
                "title": title,
                "authors": authors,
                "abstract_url": abstract_url,
                "url": paper_url,
                "arxiv_id": arxiv_id,
            })

        logger.info("CVF %s: %d papers parsed from listing", key, len(raw))

        if not keywords:
            return [
                ConferencePaper(
                    paper_id=p["url"],
                    title=p["title"],
                    authors=p["authors"],
                    abstract="",
                    url=p["url"],
                    arxiv_id=p["arxiv_id"],
                )
                for p in raw[:max_pool]
            ]

        # Title filter first
        title_matched = [p for p in raw if _keyword_match(p["title"], keywords)]
        logger.info("CVF %s: %d papers match keywords in title", key, len(title_matched))

        # Fetch abstracts for title-matched papers (up to 200)
        sem = asyncio.Semaphore(10)

        async def fetch_abstract(p: dict) -> str:
            if not p["abstract_url"]:
                return ""
            async with sem:
                try:
                    r = await client.get(p["abstract_url"], timeout=20)
                    if r.status_code != 200:
                        return ""
                    ab_soup = BeautifulSoup(r.text, "html.parser")
                    el = ab_soup.find(id="abstract") or ab_soup.find("div", class_="abstract")
                    return el.get_text(strip=True) if el else ""
                except Exception:
                    return ""

        to_fetch = title_matched[:200]
        abstracts = await asyncio.gather(*[fetch_abstract(p) for p in to_fetch])

        results: list[ConferencePaper] = []
        for p, abstract in zip(to_fetch, abstracts):
            if _keyword_match(p["title"], keywords) or _keyword_match(abstract, keywords):
                results.append(ConferencePaper(
                    paper_id=p["url"],
                    title=p["title"],
                    authors=p["authors"],
                    abstract=abstract,
                    url=p["url"],
                    arxiv_id=p["arxiv_id"],
                ))

        logger.info("CVF %s: %d papers after title+abstract filter", key, len(results))
        return results[:max_pool]


# ─── OpenReview ─────────────────────────────────────────────────────────────

async def _fetch_openreview(venue: str, keywords: list[str], max_pool: int) -> list[ConferencePaper]:
    """OpenReview v2 API でペーパーを取得してキーワードフィルタリングする。"""
    results: list[ConferencePaper] = []
    offset = 0
    limit = 1000

    async with httpx.AsyncClient(timeout=_TIMEOUT, headers=_HEADERS) as client:
        while True:
            params = {
                "content.venueid": venue,
                "offset": offset,
                "limit": limit,
            }
            resp = await client.get("https://api2.openreview.net/notes", params=params)
            if resp.status_code != 200:
                logger.warning("OpenReview API returned %d for %s", resp.status_code, venue)
                break

            data = resp.json()
            notes = data.get("notes", [])
            if not notes:
                break

            for note in notes:
                content = note.get("content", {})

                def _val(field: str) -> str | list:
                    v = content.get(field, {})
                    if isinstance(v, dict):
                        return v.get("value", "")
                    return v or ""

                title = _val("title")
                abstract = _val("abstract")
                authors_raw = _val("authors")
                authors: list[str] = authors_raw if isinstance(authors_raw, list) else [str(authors_raw)]

                if not title:
                    continue

                # キーワードフィルタ（指定なし or タイトル/アブスト一致）
                if keywords and not (_keyword_match(str(title), keywords) or _keyword_match(str(abstract), keywords)):
                    continue

                paper_id = note.get("id", "")
                url = f"https://openreview.net/forum?id={paper_id}" if paper_id else ""

                # arXiv ID があれば取得
                arxiv_id: str | None = None
                for key_name in ("_bibtex", "code", "paper_link"):
                    val = str(content.get(key_name, {}).get("value", ""))
                    m = re.search(r"arxiv\.org/abs/(\d{4}\.\d+)", val, re.IGNORECASE)
                    if m:
                        arxiv_id = m.group(1)
                        break

                results.append(ConferencePaper(
                    paper_id=paper_id or url,
                    title=str(title),
                    authors=authors,
                    abstract=str(abstract),
                    url=url,
                    arxiv_id=arxiv_id,
                ))

                if len(results) >= max_pool:
                    logger.info("OpenReview %s: reached max_pool=%d", venue, max_pool)
                    return results

            total = data.get("count", 0)
            offset += limit
            if offset >= total or offset >= max_pool * 5:
                break

    logger.info("OpenReview %s: %d papers after keyword filter", venue, len(results))
    return results
