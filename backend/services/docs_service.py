import asyncio
import io
import logging
from datetime import datetime
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload
from google.oauth2.credentials import Credentials
from schemas import PaperSummary

logger = logging.getLogger(__name__)


def _build_doc_body(papers: list[PaperSummary], include_figures: bool = True) -> tuple[list[dict], list[dict]]:
    """
    Google Docs API 用のリクエストリストを構築する。
    insertText / updateParagraphStyle と updateTextStyle(link) を分けて返す。
    link は insertText と同一 batchUpdate に含めると適用されないため分離する。
    include_figures=True の場合、figure_url がある論文に insertInlineImage を追加する。
    """
    insert_requests: list[dict] = []
    link_requests: list[dict] = []
    cursor = 1  # 挿入位置（1-indexed）

    def insert(text: str, style: str | None = None) -> None:
        nonlocal cursor
        insert_requests.append(
            {
                "insertText": {
                    "location": {"index": cursor},
                    "text": text,
                }
            }
        )
        end = cursor + len(text)
        if style:
            insert_requests.append(
                {
                    "updateParagraphStyle": {
                        "range": {"startIndex": cursor, "endIndex": end},
                        "paragraphStyle": {"namedStyleType": style},
                        "fields": "namedStyleType",
                    }
                }
            )
        cursor = end

    def insert_image(url: str) -> None:
        nonlocal cursor
        insert_requests.append({
            "insertInlineImage": {
                "location": {"index": cursor},
                "uri": url,
                "objectSize": {
                    "width": {"magnitude": 468, "unit": "PT"},
                },
            }
        })
        cursor += 1  # 画像は index を 1 消費する

    for i, paper in enumerate(papers, 1):
        title_text = f"[{i}] {paper.title}\n"
        title_start = cursor
        insert(title_text, "HEADING_3")
        title_end = cursor - 1  # 末尾の \n を除く
        # リンクは insertText と別の batchUpdate で適用する必要がある
        link_requests.append(
            {
                "updateTextStyle": {
                    "range": {"startIndex": title_start, "endIndex": title_end},
                    "textStyle": {"link": {"url": paper.url}},
                    "fields": "link",
                }
            }
        )

        # Figure 挿入
        if include_figures and paper.figure_url:
            insert_image(paper.figure_url)
            insert("\n")

        insert(f"Authors: {', '.join(paper.authors)}\n")
        if paper.citation_count is not None:
            insert(f"引用数: {paper.citation_count}\n")
        insert(f"\n{paper.summary_ja}\n")
        if paper.abstract:
            insert(f"\nAbstract: {paper.abstract}\n")

    return insert_requests, link_requests


def _upload_one_figure(drive_svc, png_bytes: bytes, filename: str) -> str:
    """PNG を Google Drive にアップロードし、誰でも閲覧可能な公開URLを返す。"""
    mime = "image/jpeg" if png_bytes[:3] == b"\xff\xd8\xff" else "image/png"
    media = MediaIoBaseUpload(io.BytesIO(png_bytes), mimetype=mime, resumable=False)
    file = drive_svc.files().create(
        body={"name": filename},
        media_body=media,
        fields="id",
    ).execute()
    file_id = file["id"]
    drive_svc.permissions().create(
        fileId=file_id,
        body={"type": "anyone", "role": "reader"},
    ).execute()
    return f"https://drive.google.com/uc?export=view&id={file_id}"


async def upload_figures_to_drive(
    creds: Credentials,
    fig_bytes_list: list[bytes | None],
) -> list[str | None]:
    """
    PNG bytes のリストを Google Drive にアップロードし、公開URLリストを返す。
    None のエントリはスキップして None を返す。
    """
    drive_svc = build("drive", "v3", credentials=creds)
    results: list[str | None] = []
    for idx, fb in enumerate(fig_bytes_list):
        if fb is None:
            results.append(None)
            continue
        try:
            url = await asyncio.to_thread(_upload_one_figure, drive_svc, fb, f"figure_{idx}.png")
            logger.info("Figure %d uploaded to Drive: %s", idx, url)
            results.append(url)
        except Exception as e:
            logger.warning("Drive figure upload failed for index %d: %s", idx, e)
            results.append(None)
    return results


async def create_doc(
    creds: Credentials,
    description: str,
    papers: list[PaperSummary],
    folder_id: str | None,
) -> str:
    """Google Docs に新規ドキュメントを作成し、URL を返す。"""
    date_str = datetime.utcnow().strftime("%Y-%m-%d")
    doc_title = f"【{date_str}】{description}"

    docs_svc = build("docs", "v1", credentials=creds)
    drive_svc = build("drive", "v3", credentials=creds)

    # ドキュメント作成
    doc = await asyncio.to_thread(
        lambda: docs_svc.documents().create(body={"title": doc_title}).execute()
    )
    doc_id: str = doc["documentId"]

    insert_requests, link_requests = _build_doc_body(papers, include_figures=True)

    # ① テキスト挿入・段落スタイル（1回目）
    if insert_requests:
        try:
            await asyncio.to_thread(
                lambda: docs_svc.documents().batchUpdate(
                    documentId=doc_id,
                    body={"requests": insert_requests},
                ).execute()
            )
        except Exception as e:
            logger.warning("Doc batchUpdate with figures failed (%s), retrying without figures", e)
            insert_requests, link_requests = _build_doc_body(papers, include_figures=False)
            if insert_requests:
                await asyncio.to_thread(
                    lambda: docs_svc.documents().batchUpdate(
                        documentId=doc_id,
                        body={"requests": insert_requests},
                    ).execute()
                )

    # ② ハイパーリンク適用（2回目）— insertText と同一バッチに含めると無効になる
    if link_requests:
        await asyncio.to_thread(
            lambda: docs_svc.documents().batchUpdate(
                documentId=doc_id,
                body={"requests": link_requests},
            ).execute()
        )

    # フォルダへ移動
    if folder_id:
        file_meta = await asyncio.to_thread(
            lambda: drive_svc.files().get(fileId=doc_id, fields="parents").execute()
        )
        current_parents = ",".join(file_meta.get("parents", []))
        await asyncio.to_thread(
            lambda: drive_svc.files().update(
                fileId=doc_id,
                addParents=folder_id,
                removeParents=current_parents,
                fields="id, parents",
            ).execute()
        )

    return f"https://docs.google.com/document/d/{doc_id}/edit"
