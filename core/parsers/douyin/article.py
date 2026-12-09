"""Validated official article_info content, independent of aweme_type numbers."""
from __future__ import annotations

import re
from html import unescape
from urllib.parse import urlsplit

import msgspec

from ...exception import ParseException

_IMAGE = re.compile(
    r"!\[[^\]\r\n]*\]\(\s*(?P<url><[^>\r\n]+>|[^\s)\r\n]+)(?:[ \t]+[^)\r\n]*)?\)"
)


def _image_url(value: str) -> str | None:
    url = value.strip("<>")
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        allowed = any(host == domain or host.endswith("." + domain)
                      for domain in ("douyinpic.com", "byteimg.com"))
        if (parsed.scheme == "https" and allowed and not parsed.username
                and not parsed.password and parsed.port in (None, 443)):
            return url
    except ValueError:
        pass
    return None


def _plain_text(value: str) -> str:
    value = re.sub(r"<br\s*/?>", "\n", value, flags=re.IGNORECASE)
    value = re.sub(r"<[^>]*>", "", value)
    value = re.sub(r"(?m)^\s{0,3}#{1,6}[ \t]+", "", value)
    value = value.replace("**", "").replace("__", "")
    return unescape(value).strip()


def article_parts(aweme: dict, vid: str) -> tuple[str, list[tuple[str, str]], list[str]]:
    info = aweme.get("article_info") or aweme.get("articleInfo")
    if not isinstance(info, dict) or not info:
        raise ParseException("抖音接口未返回文章详情")
    aweme_id = str(aweme.get("aweme_id") or aweme.get("awemeId") or "")
    article_id = str(info.get("article_id") or info.get("articleId") or "")
    if aweme_id != vid or article_id != vid:
        raise ParseException("抖音文章数据与请求的作品 ID 不一致")
    if info.get("has_more") in (True, 1, "1", "true"):
        raise ParseException("抖音网页端只返回了部分文章，未取得完整正文，请在官方 App 内查看")
    content = info.get("article_content") or info.get("articleContent")
    if isinstance(content, str):
        try:
            content = msgspec.json.decode(content)
        except (msgspec.DecodeError, ValueError) as exc:
            raise ParseException("抖音文章正文数据无效") from exc
    markdown = content.get("markdown") if isinstance(content, dict) else None
    if not isinstance(markdown, str) or not markdown.strip():
        raise ParseException("抖音网页端未返回文章正文（可能需要登录或安全验证），请在官方 App 内查看")
    title = str(info.get("article_title") or info.get("articleTitle") or "抖音文章").strip()
    flow: list[tuple[str, str]] = []
    images: list[str] = []
    position = 0
    for matched in _IMAGE.finditer(markdown):
        if text := _plain_text(markdown[position:matched.start()]):
            flow.append(("text", text))
        if url := _image_url(matched.group("url")):
            flow.append(("image", url))
            if url not in images:
                images.append(url)
        position = matched.end()
    if text := _plain_text(markdown[position:]):
        flow.append(("text", text))
    if not flow:
        raise ParseException("抖音网页端未返回可用的文章正文")
    return title, flow, images
