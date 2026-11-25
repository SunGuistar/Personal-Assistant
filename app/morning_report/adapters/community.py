"""公开社区检索适配器：通用网页搜索，不预设站点清单。

默认使用 DuckDuckGo HTML 端点；解析失败或无可展示结果返回空列表，访问失败抛 FetchError。
"""

from __future__ import annotations

import html as html_lib
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from .http_common import fetch_text

DEFAULT_LIMIT = 5

_HREF = re.compile(r'href="([^"]+)"', re.I)
_SNIPPET = re.compile(
    r'<a\b[^>]*class="[^"]*\bresult__snippet\b[^"]*"[^>]*>(.*?)</(?:a|div)>', re.S | re.I)
_ANCHOR_TAGS = re.compile(
    r'<a\b([^>]*class="[^"]*\bresult__a\b[^"]*"[^>]*)>(.*?)</a>', re.S | re.I)
_TAGS = re.compile(r"<[^>]+>")


@dataclass
class CommunityHit:
    title: str
    url: str
    snippet: str
    source: str


def _text(value: str) -> str:
    return re.sub(r"\s+", " ", _TAGS.sub("", html_lib.unescape(value or ""))).strip()


def _safe_url(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    return url


def _unwrap(url: str) -> str:
    parts = urlsplit(url)
    if parts.netloc.endswith("duckduckgo.com") and parts.path.startswith("/l/"):
        target = parse_qs(parts.query).get("uddg")
        if target:
            return target[0]
    return url


def parse_results(page: str) -> list[CommunityHit]:
    anchors = _ANCHOR_TAGS.findall(page or "")
    snippets = _SNIPPET.findall(page or "")
    out: list[CommunityHit] = []
    seen: set[str] = set()
    for index, (attrs, inner) in enumerate(anchors):
        href = _HREF.search(attrs)
        url = _safe_url(_unwrap(href.group(1))) if href else ""
        title = _text(inner)
        if not title or not url or url in seen:
            continue
        seen.add(url)
        out.append(CommunityHit(
            title=title[:200], url=url,
            snippet=_text(snippets[index])[:300] if index < len(snippets) else "",
            source=urlsplit(url).hostname or "",
        ))
    return out


def search(query: str, *, base_url: str, limit: int = DEFAULT_LIMIT) -> list[CommunityHit]:
    page = fetch_text(base_url, params={"q": query})
    return parse_results(page)[:max(1, limit)]