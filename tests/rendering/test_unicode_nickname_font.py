"""Regression tests for rare Unicode cuneiform glyphs in card nicknames."""
from __future__ import annotations

import asyncio

from playwright.async_api import async_playwright

from astrbot_plugin_parser_x.core import browser_backend as bb
from astrbot_plugin_parser_x.core.comment_canvas import (
    DOUYIN_THEME,
    CommentAuthor,
    CommentDocument,
    CommentEntry,
    CommentRichPart,
    SocialCommentCanvas,
)
from astrbot_plugin_parser_x.core.unified_renderer import UnifiedCardRenderer

RARE_NAME = "\U0001242b" * 10
TWIN_RARE_NAME = "\U00012219" * 3
EXPECTED_NICKNAME_STACK = (
    "'Noto Sans SC','Noto Sans CJK SC','WenQuanYi Zen Hei',"
    "'Noto Color Emoji','Parser X Unicode Symbols',sans-serif"
)


def _douyin_document() -> CommentDocument:
    reply = CommentEntry(
        author=CommentAuthor(nickname=RARE_NAME),
        content=[CommentRichPart(kind="text", text="色")],
    )
    root = CommentEntry(
        author=CommentAuthor(nickname="侠名"),
        content=[CommentRichPart(kind="text", text="嘿嘿")],
        first_reply=reply,
    )
    mixed = CommentEntry(
        author=CommentAuthor(nickname=f"孤独的猫\U0001242b🎉"),
        content=[CommentRichPart(kind="text", text="正常中文")],
    )
    twin = CommentEntry(
        author=CommentAuthor(nickname=TWIN_RARE_NAME),
        content=[CommentRichPart(kind="text", text="测试")],
    )
    return CommentDocument(
        theme=DOUYIN_THEME,
        work_title="",
        cover="",
        total_text="3",
        entries=[root, mixed, twin],
    )


def test_symbol_font_face_is_inlined_and_unicode_ranged():
    bb._font_css_cache = None
    css = bb._font_face_css()

    assert bb.SYMBOL_FONT_FAMILY == "Parser X Unicode Symbols"
    assert (bb.PLUGIN_FONT_DIR / bb.SYMBOL_FONT_FILE).is_file()
    assert f"font-family:'{bb.SYMBOL_FONT_FAMILY}'" in css
    assert "unicode-range:U+12219,U+1242B;" in css
    assert "font-display:block;" in css
    assert "data:font/woff2;base64," in css


def test_unified_card_and_comment_canvas_scope_symbol_fallback_to_nicknames():
    doc = _douyin_document()
    unified_html = UnifiedCardRenderer(None).build_html(
        platform_name="抖音",
        platform_key="douyin",
        author_name="孤独的猫M滨海鹿",
        text="给小鹿挠痒痒",
        comment_document=doc,
    )
    comment_html = SocialCommentCanvas(DOUYIN_THEME).build_html(doc)

    author_rule = next(
        line for line in unified_html.splitlines() if line.startswith(".author{")
    )
    unified_nick_rule = next(
        line
        for line in unified_html.splitlines()
        if line.startswith(".comment-nickname-text{")
    )
    unified_content_rule = next(
        line
        for line in unified_html.splitlines()
        if line.startswith(".comment-content{")
    )
    unified_body_rule = next(
        line for line in unified_html.splitlines() if line.startswith("body{")
    )

    assert f"font-family:{EXPECTED_NICKNAME_STACK}" in author_rule
    assert f"font-family:{EXPECTED_NICKNAME_STACK}" in unified_nick_rule
    assert bb.SYMBOL_FONT_FAMILY not in unified_content_rule
    assert bb.SYMBOL_FONT_FAMILY not in unified_body_rule
    assert "'Noto Sans SC','Noto Sans CJK SC'" in unified_body_rule

    canvas_nick_rule = next(
        line
        for line in comment_html.splitlines()
        if line.startswith(".nickname-text{")
    )
    canvas_content_rule = next(
        line
        for line in comment_html.splitlines()
        if line.startswith(".comment-content{")
    )
    assert f"font-family:{EXPECTED_NICKNAME_STACK}" in canvas_nick_rule
    assert bb.SYMBOL_FONT_FAMILY not in canvas_content_rule


def test_chromium_renders_rare_nickname_with_cuneiform_and_keeps_chinese_noto():
    async def run():
        bb._font_css_cache = None
        html = UnifiedCardRenderer(None).build_html(
            platform_name="抖音",
            platform_key="douyin",
            author_name="孤独的猫M滨海鹿",
            text="给小鹿挠痒痒",
            comment_document=_douyin_document(),
        )
        async with async_playwright() as p:
            browser = await p.chromium.launch(args=["--no-sandbox"])
            try:
                page = await browser.new_page(viewport={"width": 900, "height": 1400})
                await page.set_content(bb._inject_font_css(html), wait_until="load")
                await page.evaluate("document.fonts.ready")
                session = await page.context.new_cdp_session(page)
                await session.send("DOM.enable")
                await session.send("CSS.enable")
                root = (await session.send("DOM.getDocument"))["root"]["nodeId"]

                async def families(selector: str) -> set[str]:
                    nid = (
                        await session.send(
                            "DOM.querySelector", {"nodeId": root, "selector": selector}
                        )
                    )["nodeId"]
                    result = await session.send(
                        "CSS.getPlatformFontsForNode", {"nodeId": nid}
                    )
                    return {font["familyName"] for font in result.get("fonts", [])}

                reply_nick_fonts = await families(".reply-card .comment-nickname-text")
                reply_body_fonts = await families(".reply-card .comment-content")
                mixed_nick_fonts = await families(
                    ".comment-card:nth-of-type(2) .comment-nickname-text"
                )
                twin_nick_fonts = await families(
                    ".comment-card:nth-of-type(3) .comment-nickname-text"
                )
                cn_nick_fonts = await families(
                    ".comment-card:nth-of-type(1) > .comment-body .comment-nickname-text"
                )

                assert "Noto Sans Cuneiform" in reply_nick_fonts
                assert "Noto Sans Cuneiform" in twin_nick_fonts
                assert "Noto Sans Cuneiform" in mixed_nick_fonts
                assert "Noto Sans SC Thin" in mixed_nick_fonts
                assert "Noto Color Emoji" in mixed_nick_fonts
                assert cn_nick_fonts == {"Noto Sans SC Thin"}
                assert reply_body_fonts == {"Noto Sans SC Thin"}
            finally:
                await browser.close()

    asyncio.run(run())
