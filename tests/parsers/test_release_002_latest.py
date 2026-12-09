"""Offline regressions for the production contracts shipped in Parser X 0.0.2."""

import asyncio
import json

import pytest

from astrbot_plugin_parser_x.core.data import ImageContent, VideoContent
from astrbot_plugin_parser_x.core.exception import ParseException, SkipParseException
from astrbot_plugin_parser_x.core.parsers.base import BaseParser
from astrbot_plugin_parser_x.core.parsers.bilibili import BilibiliParser
from astrbot_plugin_parser_x.core.parsers.douyin import DouyinParser
from astrbot_plugin_parser_x.core.parsers.douyin.article import _image_url, article_parts
from astrbot_plugin_parser_x.core.parsers.kuaishou import CdnUrl, KuaiShouParser, Photo
from astrbot_plugin_parser_x.core.parsers.xiaoheihe import XiaoHeiHeParser


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch):
    """Fail immediately instead of opening HTTP sessions or browser fallbacks."""
    def no_client(_parser):
        pytest.fail("release regressions must not open an HTTP client")

    async def no_request(*args, **kwargs):
        pytest.fail("release regressions must not request network or browser data")

    monkeypatch.setattr(BaseParser, "client", property(no_client))
    monkeypatch.setattr(BaseParser, "http_get", no_request)
    monkeypatch.setattr(DouyinParser, "_fetch_article_api", no_request)
    monkeypatch.setattr(DouyinParser, "_fetch_article_browser", no_request)
    monkeypatch.setattr(DouyinParser, "_fetch_video_browser", no_request)


class OfflineImages:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.calls = []

    def download_img(self, url, **kwargs):
        path = self.tmp_path / f"image-{len(self.calls)}.jpg"
        self.calls.append((url, kwargs, path))
        return path

    def download_video(self, *args, **kwargs):
        pytest.fail("static image regressions must not download motion media")


def parser_config(tmp_path):
    return {"cache_dir": str(tmp_path), "cookies": {}, "comments": {"enabled": False}}


@pytest.mark.parametrize("host", [
    "chenzhongtech.com", "m.chenzhongtech.com", "v.m.chenzhongtech.com",
    "v3.m.chenzhongtech.com", "v12.m.chenzhongtech.com",
])
@pytest.mark.parametrize("route", ["fw/photo", "fw/long-video"])
def test_kuaishou_lite_rotating_hosts_extract_photo_id(host, route):
    url = f"https://{host}/{route}/3xpkhctg8zvz7vk?shareToken=opaque"
    assert KuaiShouParser._photo_id_from_url(url) == "3xpkhctg8zvz7vk"


@pytest.mark.parametrize("url, expected", [
    ("https://www.kuaishou.com/short-video/work_123-abc/", "work_123-abc"),
    ("http://v3.m.chenzhongtech.com/fw/photo/work_123-abc", "work_123-abc"),
    ("https://v12.m.chenzhongtech.com/fw/share?photoId=work_123-abc", "work_123-abc"),
    ("https://v12.m.chenzhongtech.com/fw/photo/path-id?photoId=query-id", "path-id"),
    ("https://v12.m.chenzhongtech.com/fw/share?photoId=bad%2Fid", ""),
    ("https://v12.m.chenzhongtech.com/fw/share?photoId=", ""),
    ("https://v12.m.chenzhongtech.com/fw/photo/bad.id", ""),
    ("https://v12.m.chenzhongtech.com/fw/photo/id/extra", ""),
    ("ftp://v12.m.chenzhongtech.com/fw/photo/work-id", ""),
    ("https://v12.m.chenzhongtech.com/f/opaque-token", ""),
    ("https://v12.m.chenzhongtech.com/fw/photo/", ""),
])
def test_kuaishou_photo_identity_uses_validated_path_or_query(url, expected):
    assert KuaiShouParser._photo_id_from_url(url) == expected


@pytest.mark.parametrize("host", [
    "evilm.chenzhongtech.com", "evilchenzhongtech.com", "v3.chenzhongtech.com",
    "v3.m.chenzhongtech.com.evil.example", "chenzhongtech.com.evil.example",
    "evil.example", "evil-kuaishou.com",
])
def test_kuaishou_lite_host_boundary_rejects_lookalikes(host):
    assert KuaiShouParser._photo_id_from_url(f"https://{host}/fw/photo/work-id") == ""
    assert KuaiShouParser._photo_id_from_url(f"https://{host}/fw/share?photoId=work-id") == ""


def test_kuaishou_lite_result_keeps_validated_comment_identity(tmp_path, monkeypatch):
    config = parser_config(tmp_path)
    config["comments"]["enabled"] = True
    parser = KuaiShouParser(config, OfflineImages(tmp_path))
    video = VideoContent(tmp_path / "video.mp4")
    monkeypatch.setattr(parser, "create_video_content", lambda *args, **kwargs: video)
    calls = []
    document = object()

    async def fetch_document(photo_id, *, owner_id=""):
        calls.append((photo_id, owner_id))
        return document

    monkeypatch.setattr(parser.comment_feed, "fetch_document", fetch_document)
    photo = Photo(caption="Lite 作品", timestamp=0, user_id=42,
                  main_mv_urls=[CdnUrl(cdn="cdn", url="https://cdn.example/video.mp4")])
    result = parser._build_result_from_photo(
        photo, "https://v12.m.chenzhongtech.com/fw/photo/3xpkhctg8zvz7vk")
    assert result.contents == [video]
    assert calls == []
    assert asyncio.run(result.extra["text_card_comment_factory"]()) is document
    assert calls == [("3xpkhctg8zvz7vk", "42")]


@pytest.mark.parametrize("with_cover", [False, True])
def test_xiaoheihe_live_image_extensions_keep_still_and_body_order(tmp_path, with_cover):
    downloader = OfflineImages(tmp_path)
    parser = XiaoHeiHeParser(parser_config(tmp_path), downloader)
    still = "https://imgheybox.max-c.com/web/bbs/2026/12/09/live/still.jpg"
    cover = "https://imgheybox.max-c.com/web/bbs/2026/12/09/head/cover.jpg"
    link = {"thumb": cover if with_cover else None, "text": json.dumps([
        {"type": "text", "text": "前文", "future_text_metadata": {"version": 2}},
        {"type": "img", "url": still, "live_url": "https://cdn.example/live.mp4",
         "is_live": True, "width": 1080, "height": 1440, "future_image_metadata": [1, 2]},
        {"type": "text", "text": "后文"},
        {}, None, "ignored non-segment",
    ])}
    text, contents, flow, actual_cover = parser._parse_body(link)
    expected_urls = ([cover] if with_cover else []) + [still]
    assert text == "前文\n后文"
    assert flow == [("text", "前文"), ("image", still), ("text", "后文")]
    assert actual_cover == (cover if with_cover else "")
    assert [type(content) for content in contents] == [ImageContent] * len(expected_urls)
    assert [call[0] for call in downloader.calls] == expected_urls
    assert [content.path_task for content in contents] == [call[2] for call in downloader.calls]
    assert all(call[1] == {"ext_headers": parser.headers} for call in downloader.calls)


@pytest.mark.parametrize("url", [
    "https://douyinpic.com/image.jpg",
    "https://p3-pc-sign.douyinpic.com/image.jpg?x-signature=kept%2Bvalue",
    "https://byteimg.com/image.jpg",
    "https://p3.byteimg.com:443/image.jpg",
    "https://P3.BYTEIMG.COM/image.jpg",
])
def test_douyin_article_image_url_allows_only_official_https_sources(url):
    assert _image_url(url) == url
    assert _image_url(f"<{url}>") == url


@pytest.mark.parametrize("url", [
    "http://p3.douyinpic.com/image.jpg", "//p3.douyinpic.com/image.jpg",
    "https://evil-douyinpic.com/image.jpg", "https://douyinpic.com.evil.example/image.jpg",
    "https://evilbyteimg.com/image.jpg", "https://byteimg.com.evil.example/image.jpg",
    "https://cdn.example/image.jpg", "https://user@p3.douyinpic.com/image.jpg",
    "https://user:pass@p3.byteimg.com/image.jpg", "https://p3.byteimg.com:80/image.jpg",
    "https://p3.byteimg.com:444/image.jpg", "https://p3.byteimg.com:bad/image.jpg",
    "https://[invalid/image.jpg", "data:image/png;base64,AAA", "/image.jpg",
])
def test_douyin_article_image_url_rejects_spoofing_credentials_and_ports(url):
    assert _image_url(url) is None


def article_aweme(vid="7701254865620172362", markdown="完整正文"):
    return {"aweme_id": vid, "author": {"nickname": "文章作者"},
            "article_info": {"article_id": vid, "article_title": "文章标题",
                             "article_content": {"markdown": markdown}}}


@pytest.mark.parametrize("camel_case", [False, True])
@pytest.mark.parametrize("json_content", [False, True])
def test_douyin_article_parts_validate_ids_and_preserve_body_flow(camel_case, json_content):
    vid = "7701254865620172362"
    image = "https://p3.douyinpic.com/one.jpg?sign=original"
    markdown = (f"# 第一段 &amp; **重点**\n![图](<{image}> \"标题\")\n"
                f"<p>第二段</p>\n![重复]({image})\n尾段\n"
                "![不可信](https://douyinpic.com.evil.example/asset.jpg)")
    aweme = article_aweme(vid, markdown)
    info = aweme["article_info"]
    if json_content:
        info["article_content"] = json.dumps(info["article_content"])
    if camel_case:
        aweme["awemeId"] = aweme.pop("aweme_id")
        aweme["articleInfo"] = aweme.pop("article_info")
        for old, new in [("article_id", "articleId"), ("article_title", "articleTitle"),
                         ("article_content", "articleContent")]:
            info[new] = info.pop(old)
    title, flow, images = article_parts(aweme, vid)
    assert title == "文章标题"
    assert flow == [("text", "第一段 & 重点"), ("image", image),
                    ("text", "第二段"), ("image", image), ("text", "尾段")]
    assert images == [image]


@pytest.mark.parametrize("field", ["aweme_id", "article_id"])
@pytest.mark.parametrize("identity", [None, "", "999", "share-code"])
def test_douyin_article_parts_reject_missing_or_mismatched_identity(field, identity):
    aweme = article_aweme()
    target = aweme if field == "aweme_id" else aweme["article_info"]
    if identity is None:
        target.pop(field)
    else:
        target[field] = identity
    with pytest.raises(ParseException, match="抖音文章数据与请求的作品 ID 不一致"):
        article_parts(aweme, "7701254865620172362")


@pytest.mark.parametrize("has_more", [True, 1, "1", "true"])
def test_douyin_article_parts_reject_partial_official_body(has_more):
    aweme = article_aweme()
    aweme["article_info"]["has_more"] = has_more
    with pytest.raises(ParseException, match="只返回了部分文章"):
        article_parts(aweme, "7701254865620172362")


@pytest.mark.parametrize(
    "content", [None, {}, {"markdown": ""}, {"markdown": []}, "{}"],
)
def test_douyin_article_parts_reject_missing_markdown(content):
    aweme = article_aweme()
    aweme["article_info"]["article_content"] = content
    with pytest.raises(ParseException, match="未返回文章正文"):
        article_parts(aweme, "7701254865620172362")


def test_douyin_article_parts_reject_invalid_json_and_unusable_images():
    aweme = article_aweme()
    aweme["article_info"]["article_content"] = "{broken-json"
    with pytest.raises(ParseException, match="抖音文章正文数据无效"):
        article_parts(aweme, "7701254865620172362")
    with pytest.raises(ParseException, match="未返回可用的文章正文"):
        article_parts(article_aweme(markdown="![图](https://evil.example/picture.jpg)"),
                      "7701254865620172362")


@pytest.mark.parametrize("vid", ["", "share-code", "123abc", "123/456", " 123 ", "ˇabcdefghˇ"])
def test_douyin_article_entry_rejects_non_numeric_ids_before_network(tmp_path, vid):
    parser = DouyinParser(parser_config(tmp_path), OfflineImages(tmp_path))
    with pytest.raises(ParseException, match="需要真实数字作品 ID"):
        asyncio.run(parser.parse_article(vid))


@pytest.mark.parametrize("url", [
    "https://www.douyin.com/article/7701254865620172362?share=1",
    "https://douyin.com/article/7701254865620172362#detail",
    "douyin.com/article/7701254865620172362",
])
def test_douyin_article_route_builds_validated_official_result(tmp_path, monkeypatch, url):
    downloader = OfflineImages(tmp_path)
    parser = DouyinParser(parser_config(tmp_path), downloader)
    image = "https://p3.douyinpic.com/article.jpg?sign=kept"
    aweme = article_aweme(markdown=f"前文\n![图]({image})\n后文")
    calls = []

    async def fetch_browser(vid):
        calls.append(vid)
        return aweme

    monkeypatch.setattr(parser, "_fetch_article_browser", fetch_browser)
    keyword, matched = parser.search_url(url)
    assert keyword == "article"
    result = asyncio.run(parser.parse(keyword, matched))
    assert calls == ["7701254865620172362"]
    assert result.url == "https://www.douyin.com/article/7701254865620172362"
    assert result.title == "文章标题"
    assert result.author.name == "文章作者"
    assert [type(content) for content in result.contents] == [ImageContent]
    assert [call[0] for call in downloader.calls] == [image]


@pytest.mark.parametrize("url", [
    "https://evil-douyin.com/article/123", "https://douyin.com.evil.example/article/123",
    "https://evil.example/douyin.com/article/123", "https://douyin.com/article/123abc",
])
def test_douyin_article_router_rejects_host_and_id_lookalikes(url):
    with pytest.raises(ParseException):
        DouyinParser.search_url(url)


@pytest.mark.parametrize("url", [
    "https://www.bilibili.com/bangumi/play/ep12345",
    "https://m.bilibili.com/zh-Hans/bangumi/play/ss12345?from=share",
    "https://mall.bilibili.com/detail.html?itemsId=12345",
])
def test_bilibili_pgc_and_product_routes_are_silent_before_network(tmp_path, url):
    parser = BilibiliParser(parser_config(tmp_path), OfflineImages(tmp_path))
    keyword, matched = parser.search_url(url)
    with pytest.raises(SkipParseException):
        asyncio.run(parser.parse(keyword, matched))


@pytest.mark.parametrize("target", [
    "https://www.bilibili.com/bangumi/play/ep12345",
    "https://mall.bilibili.com/detail.html?itemsId=12345",
])
def test_bilibili_shortlinks_to_pgc_and_products_remain_silent(tmp_path, monkeypatch, target):
    parser = BilibiliParser(parser_config(tmp_path), OfflineImages(tmp_path))
    calls = []

    async def resolve(url):
        calls.append(url)
        return target

    monkeypatch.setattr(parser, "_resolve_short_link_by_head", resolve)
    keyword, matched = parser.search_url("https://b23.tv/abc123")
    with pytest.raises(SkipParseException):
        asyncio.run(parser.parse(keyword, matched))
    assert calls == ["https://b23.tv/abc123"]


@pytest.mark.parametrize("raw_info, expected", [
    ({"redirect_url": "https://www.bilibili.com/bangumi/play/ep12345"}, True),
    ({"redirect_url": "https://m.bilibili.com/zh-Hant/bangumi/play/ss12345/"}, True),
    ({"is_stein_gate": 1}, False),
    ({"redirect_url": "https://www.bilibili.com/video/BV1234567890", "is_stein_gate": 1}, False),
    ({"redirect_url": "https://bilibili.com.evil.example/bangumi/play/ep12345"}, False),
    ({"redirect_url": "https://evil.example/bilibili.com/bangumi/play/ep12345"}, False),
    ({"redirect_url": "https://www.bilibili.com/bangumi/play/ep12345/extra"}, False),
    ({"redirect_url": None}, False),
])
def test_bilibili_pgc_redirect_requires_exact_first_party_route(raw_info, expected):
    assert BilibiliParser._is_pgc_redirect(raw_info) is expected
