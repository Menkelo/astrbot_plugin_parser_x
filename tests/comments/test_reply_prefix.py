from __future__ import annotations

import asyncio
import unicodedata
from dataclasses import replace
from types import SimpleNamespace

import pytest

from core.comment_canvas import CommentAuthor, CommentEntry, CommentRichPart
from core.comment_filter import CommentFilter
from core.comment_settings import CommentFilterSettings
from core.parsers.xiaohongshu_comment import XiaohongshuCommentFeed
from core.parsers.bilibili.comment_feed import BiliCommentFeed
from core.parsers.bilibili.comment_canvas import (
    BiliAuthorBadge,
    BiliCommentEntry,
    BiliRichPart,
)


def _filter(mode: str = "balanced") -> CommentFilter:
    # Production config embeds a balanced policy. Construct settings directly
    # here so strict/off exercise the filter rather than ignored config keys.
    settings = CommentFilterSettings(
        enabled=True,
        mention_mode=mode,
        qrcode=False,
        ads=False,
        duplicates=False,
        low_information=False,
        ad_threshold=6,
    )
    return CommentFilter(object(), settings, platform="测试")


@pytest.mark.parametrize("mode", ["balanced", "strict", "off"])
@pytest.mark.parametrize("bilibili", [False, True])
@pytest.mark.parametrize("prefix", [
    [("text", "回复 "), ("highlight", "@某人"), ("text", "：")],
    [("text", "回"), ("highlight", "复 ＠某人"), ("text", ": ")],
    [("highlight", "回复 @某人：")],
])
def test_nested_unproven_split_reply_prefix_obeys_mention_policy(mode, bilibili, prefix):
    part_type = BiliRichPart if bilibili else CommentRichPart
    entry_type = BiliCommentEntry if bilibili else CommentEntry
    author = BiliAuthorBadge("用户") if bilibili else CommentAuthor("用户")
    body = [
        part_type("text", "正文回复:保留"),
        part_type("emote", "[微笑]", "https://img.example/emote.png"),
        part_type("line-break"),
        part_type("highlight", "第二行回复没关系", "https://example.com/body"),
    ]
    original = [part_type(kind, text) for kind, text in prefix] + body
    reply = entry_type(author, original.copy())
    main = entry_type(author, [part_type("text", "主评论")], first_reply=reply)

    result = asyncio.run(_filter(mode).apply([main], limit=1))

    assert len(result) == 1
    assert result[0].content == [part_type("text", "主评论")]
    if mode == "strict":
        # Nested placement and highlight styling are not native reply evidence.
        assert result[0].first_reply is None
    else:
        assert result[0].first_reply is reply
        assert result[0].first_reply.content == [
            replace(part, text=unicodedata.normalize("NFKC", part.text))
            for part in original
        ]


@pytest.mark.parametrize("mode", ["balanced", "strict", "off"])
def test_original_reply_words_without_target_are_preserved(mode):
    body = [
        CommentRichPart("text", "回复：正文原话"),
        CommentRichPart("line-break"),
        CommentRichPart("text", "这条回复很有用，回复:不是结构前缀"),
        CommentRichPart("emote", "[微笑]", "https://img.example/emote.png"),
    ]
    entry = CommentEntry(CommentAuthor("用户"), body.copy())

    result = asyncio.run(_filter(mode).apply([entry], limit=1))

    # The sanitizer applies NFKC without interpreting authored reply words.
    assert result[0].content == [
        replace(part, text=unicodedata.normalize("NFKC", part.text)) for part in body
    ]


def test_unproven_split_prefix_keeps_all_part_kinds_and_body_boundary():
    entry = BiliCommentEntry(BiliAuthorBadge("用户"), [
        BiliRichPart("text", "回复 "),
        BiliRichPart("highlight", "@某人"),
        BiliRichPart("highlight", "：正文回复词保留", "https://example.com/body"),
        BiliRichPart("line-break"),
        BiliRichPart("emote", "[微笑]", "https://img.example/emote.png"),
    ])

    result = asyncio.run(_filter().apply([entry], limit=1))

    assert len(result) == 1
    assert result[0].content == [
        BiliRichPart("text", "回复 "),
        BiliRichPart("highlight", "@某人"),
        BiliRichPart("highlight", ":正文回复词保留", "https://example.com/body"),
        BiliRichPart("line-break"),
        BiliRichPart("emote", "[微笑]", "https://img.example/emote.png"),
    ]


@pytest.mark.parametrize("bilibili", [False, True])
@pytest.mark.parametrize("kind", ["emote", "highlight"])
@pytest.mark.parametrize("with_break", [False, True])
def test_unproven_reply_prefix_keeps_unlabelled_rich_media(bilibili, kind, with_break):
    part_type = BiliRichPart if bilibili else CommentRichPart
    entry_type = BiliCommentEntry if bilibili else CommentEntry
    author = BiliAuthorBadge("用户") if bilibili else CommentAuthor("用户")
    media = part_type(kind, "", "https://img.example/body.png")
    body = [media]
    if with_break:
        body.append(part_type("line-break"))
    body.append(part_type("text", " 正文"))
    entry = entry_type(author, [part_type("text", "回复 @某人：")] + body)
    result = asyncio.run(_filter().apply([entry], limit=1))
    # Classification probes must not replace content or trim body fragments.
    assert len(result) == 1
    assert result[0].content == [part_type("text", "回复 @某人:"), *body]


def _bili_feed() -> BiliCommentFeed:
    parser = SimpleNamespace(headers={}, norm_bili_img=lambda value: value)
    return BiliCommentFeed(parser)


def _native_bili_reply(message: str = "回复 @某人 :正文内容") -> dict:
    return {
        "rpid": 3,
        "root": 1,
        "parent": 2,
        "member": {"mid": 30, "uname": "用户"},
        "parent_reply_member": {"mid": 20, "name": "某人"},
        "content": {"message": message, "at_name_to_mid": {"某人": 20}},
    }


@pytest.mark.parametrize("mode", ["balanced", "strict", "off"])
@pytest.mark.parametrize("raw_name", ["某人", "甲&amp;乙"])
def test_bilibili_native_reply_evidence_strips_only_ui_prefix_before_rich_text(mode, raw_name):
    name = "甲&乙" if raw_name == "甲&amp;乙" else raw_name
    message = f"回复 @{raw_name} :正文回复：保留&amp;amp;[微笑]\nhttps://example.com/body"
    item = _native_bili_reply(message)
    item["parent_reply_member"]["name"] = raw_name
    item["content"].update(
        at_name_to_mid={name: 20},
        emote={"[微笑]": {"url": "https://img.example/emote.png"}},
        jump_url={"https://example.com/body": {"title": "第二行回复没关系"}},
    )
    reply = _bili_feed().adapt_comment(item, nested=True, reply_members={"2": "20"})
    assert reply is not None
    assert reply.content == [
        BiliRichPart("text", "正文回复：保留&amp;"),
        BiliRichPart("emote", "[微笑]", "https://img.example/emote.png"),
        BiliRichPart("line-break"),
        BiliRichPart("highlight", "第二行回复没关系"),
    ]
    assert (reply.comment_id, reply.root_comment_id, reply.parent_comment_id) == ("3", "1", "2")
    assert (reply.reply_to_comment_id, reply.reply_to_user_id, reply.reply_to_name) == ("2", "20", name)
    main = BiliCommentEntry(BiliAuthorBadge("楼主"), [BiliRichPart("text", "主评论")], first_reply=reply)

    result = asyncio.run(_filter(mode).apply([main], limit=1))

    assert len(result) == 1
    assert result[0].first_reply is reply
    assert reply.content == [
        BiliRichPart("text", "正文回复:保留&amp;"),
        BiliRichPart("emote", "[微笑]", "https://img.example/emote.png"),
        BiliRichPart("line-break"),
        BiliRichPart("highlight", "第二行回复没关系"),
    ]
    # Native slicing must not mutate the API payload or double-unescape it.
    assert item["content"]["message"] == message
    assert reply.reply_to_name == name


@pytest.mark.parametrize("mode", ["balanced", "strict", "off"])
def test_bilibili_native_prefix_removal_does_not_exempt_authored_body_mentions(mode):
    item = _native_bili_reply("回复 @某人 :@另一个用户 这段分析是对的")
    item["content"]["at_name_to_mid"]["另一个用户"] = 40
    reply = _bili_feed().adapt_comment(item, nested=True, reply_members={"2": "20"})
    assert reply is not None
    main = BiliCommentEntry(BiliAuthorBadge("楼主"), [BiliRichPart("text", "主评论")], first_reply=reply)

    result = asyncio.run(_filter(mode).apply([main], limit=1))

    assert len(result) == 1
    assert result[0].content == [BiliRichPart("text", "主评论")]
    if mode == "strict":
        assert result[0].first_reply is None
    else:
        assert result[0].first_reply is reply
        assert reply.content == [
            BiliRichPart("highlight", "@另一个用户"),
            BiliRichPart("text", " 这段分析是对的"),
        ]
        assert reply.reply_to_name == "某人"


@pytest.mark.parametrize("case", [
    "not_nested", "missing_root", "missing_parent", "self_parent",
    "missing_parent_member", "invalid_parent_mid", "unlinked_mention",
    "mismatched_linked_uid", "conflicting_string_mapping", "conflicting_parent_uid",
    "non_native_prefix",
])
def test_bilibili_incomplete_or_conflicting_evidence_preserves_authored_prefix(case):
    item = _native_bili_reply()
    nested = case != "not_nested"
    reply_members = {"2": "20"}
    if case == "missing_root":
        item["root"] = 0
    elif case == "missing_parent":
        item["parent"] = 0
    elif case == "self_parent":
        item["parent"] = item["rpid"]
    elif case == "missing_parent_member":
        item.pop("parent_reply_member")
    elif case == "invalid_parent_mid":
        item["parent_reply_member"]["mid"] = True
    elif case == "unlinked_mention":
        item["content"].pop("at_name_to_mid")
    elif case == "mismatched_linked_uid":
        item["content"]["at_name_to_mid"]["某人"] = 99
    elif case == "conflicting_string_mapping":
        item["content"]["at_name_to_mid_str"] = {"某人": "99"}
    elif case == "conflicting_parent_uid":
        reply_members["2"] = "99"
    elif case == "non_native_prefix":
        item["content"]["message"] = "回复 ＠某人：正文内容"
    original_message = item["content"]["message"]
    reply = _bili_feed().adapt_comment(item, nested=nested, reply_members=reply_members)
    assert reply is not None

    result = asyncio.run(_filter().apply([reply], limit=1))

    assert len(result) == 1
    assert "".join(part.text for part in result[0].content) == unicodedata.normalize("NFKC", original_message)
    assert item["content"]["message"] == original_message


@pytest.mark.parametrize("target_key", ["target_comment", "targetComment"])
def test_xiaohongshu_nested_reply_does_not_prepend_target_name(tmp_path, target_key):
    class FakeParser:
        headers = {}
        cache_dir = tmp_path

    feed = XiaohongshuCommentFeed(FakeParser())
    item = {
        "content": "回复：这是正文[微笑R]\n第二行回复仍保留",
        "user_info": {"nickname": "用户"},
        target_key: {"user_info": {"nickname": "被回复者"}},
    }
    emotes = {"[微笑R]": "https://img.example/emote.png"}
    expected = feed.adapt_comment(item, "", emote_map=emotes)

    result = feed.adapt_comment(item, "", nested=True, emote_map=emotes)

    assert result is not None and expected is not None
    assert result.content == expected.content
    assert any(part.kind == "emote" for part in result.content)
    assert any(part.kind == "line-break" for part in result.content)
    assert "被回复者" not in "".join(part.text for part in result.content)
