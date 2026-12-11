import json
import os
import re
from typing import Protocol
from google import genai

MODEL_NAME = "gemini-3.1-flash-lite"


class _Paper(Protocol):
    paper_id: str
    title: str
    authors: list[str]
    abstract: str


def _get_client() -> genai.Client:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("GEMINI_API_KEY is not set")
    return genai.Client(api_key=api_key)


def _extract_json(text: str) -> str:
    """LLMレスポンスからJSONブロックを抽出する。"""
    match = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if match:
        return match.group(1).strip()
    return text.strip()


async def summarize_papers(
    papers: list[_Paper],
    extra_prompt: str | None = None,
) -> dict[str, str]:
    """
    論文の日本語要約生成。
    {paper_id: summary_ja} の dict を返す。
    extra_prompt が設定されている場合、基本プロンプトの末尾に追記する。
    """
    client = _get_client()

    papers_text = "\n\n".join(
        f"ID:{p.paper_id}\nTitle: {p.title}\nAuthors: {', '.join(p.authors)}\nAbstract: {p.abstract}"
        for p in papers
    )

    extra_section = f"\n\n## 追加指示\n{extra_prompt}" if extra_prompt else ""

    prompt = f"""あなたは研究論文の本質を簡潔かつ正確に伝えるリサーチエディターです。
以下の論文それぞれについて、Abstract をもとに日本語要約を生成してください。

## 日本語要約の作成ルール（5文程度・300字前後）
1. 1文目: この論文が扱うタスクが何かを、何を入力として何を実現する課題なのかが分かるように明示する。
2. 2文目: そのタスクの背景と、関連研究や既存手法がどこまでできていて何が課題として残っているかを述べる。
3. 3文目: その課題に対処するために、この論文がどのような手法を考えたかを、手法名ではなく仕組みや内容で説明する。
4. 4文目: その手法の新規性、つまり既存手法と何が違うのかを述べる。
5. 5文目: 結果として何がどの程度改善・実現できたかを述べる。
6. Abstract に書かれていない内容や数値は推測で補わない。結果が Abstract に無ければ、その文は書かない。
7. 専門用語は正確に扱い、英語のままの方が正確な用語はアルファベットで書く。括弧書きや注釈は使わない。

## 論文リスト
{papers_text}

## 出力形式
以下のJSON形式で出力してください（コードブロックで囲む）。キーは論文リストの ID: に記載された値をそのまま使ってください:
```json
{{
  "<ID値>": "日本語要約",
  ...
}}
```{extra_section}"""

    response = await client.aio.models.generate_content(
        model=MODEL_NAME,
        contents=prompt,
    )
    raw = _extract_json(response.text)

    try:
        summaries: dict[str, str] = json.loads(raw)
    except json.JSONDecodeError:
        summaries = {p.paper_id: "" for p in papers}

    return summaries
