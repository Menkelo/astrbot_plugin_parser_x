"""B站评论投票解析、过滤保护与卡片渲染测试。"""

from __future__ import annotations

import asyncio
from astrbot_plugin_parser_x.core.comment_filter import CommentFilter
from astrbot_plugin_parser_x.core.comment_settings import CommentFilterSettings
from astrbot_plugin_parser_x.core.parsers.bilibili.comment_canvas import (
    BiliAuthorBadge,
    BiliCommentDocument,
    BiliCommentEntry,
    BiliCommentVote,
    BiliRichPart,
)
from astrbot_plugin_parser_x.core.parsers.bilibili.comment_feed import BiliCommentFeed
from astrbot_plugin_parser_x.core.unified_renderer import UnifiedCardRenderer


class _FakeParser:
    headers: dict[str, str] = {}
    config: dict = {}
    client = None

    def __init__(self, tmp_path):
        self.cache_dir = tmp_path

    @staticmethod
    def norm_bili_img(url):
        return url


def _sample_pinned_vote_item() -> dict:
    return {
        "rpid": 323863383345,
        "oid": 117811523362400,
        "type": 1,
        "mid": 472569792,
        "like": 913,
        "rcount": 59,
        "ctime": 1797866378,
        "member": {
            "mid": "472569792",
            "uname": "Xin8a",
            "avatar": "https://i0.hdslb.com/bfs/face/641fb64ea5f5c41eafaa03f2c5b38faa3b624266.jpg",
            "level_info": {"current_level": 5},
        },
        "content": {
            "message": "{vote:22618568}[脱单doge]",
            "vote": {
                "id": 22618568,
                "title": "大家更希望这个系列以怎样的节奏更新？",
                "cnt": 2379,
                "desc": "",
                "deleted": False,
                "url": "https://t.bilibili.com/vote/h5/index/#/result?vote_id=22618568&from=comment",
            },
            "emote": {
                "[脱单doge]": {
                    "text": "[脱单doge]",
                    "url": "https://i0.hdslb.com/bfs/emote/bf7e00ecab02171f8461ee8cf439c73db9797748.png",
                }
            },
            "jump_url": {},
        },
        "replies": [
            {
                "rpid": 323863465489,
                "oid": 117811523362400,
                "type": 1,
                "mid": 472569792,
                "root": 323863383345,
                "parent": 323863383345,
                "like": 396,
                "ctime": 1797866394,
                "member": {
                    "mid": "472569792",
                    "uname": "Xin8a",
                    "avatar": "https://i0.hdslb.com/bfs/face/641fb64ea5f5c41eafaa03f2c5b38faa3b624266.jpg",
                },
                "content": {
                    "message": "最近同题材作品更新很快，也有不少对我创作风格的模仿，大家希望我保持质量还是加快更新？",
                },
            }
        ],
        "reply_control": {
            "up_reply": True,
            "is_up_top": True,
        },
    }


def test_pinned_vote_comment_is_kept_and_adapted(tmp_path):
    item = _sample_pinned_vote_item()
    raw = BiliCommentFeed._to_raw_feed({"data": {"top_replies": [item], "replies": []}})
    assert [entry["rpid"] for entry in raw.items] == [323863383345]

    feed = BiliCommentFeed(_FakeParser(tmp_path))
    entry = feed.adapt_comment(item, owner_mid="472569792")
    assert entry is not None
    assert entry.pinned is True
    assert entry.author.is_up is True
    assert entry.vote == BiliCommentVote(
        vote_id="22618568",
        title="大家更希望这个系列以怎样的节奏更新？",
        count=2379,
        url="https://t.bilibili.com/vote/h5/index/#/result?vote_id=22618568&from=comment",
    )
    assert [part.kind for part in entry.content] == ["vote", "emote"]
    assert entry.content[0].text == "大家更希望这个系列以怎样的节奏更新？"
    assert entry.content[1].text == "[脱单doge]"
    assert entry.first_reply is not None
    assert "保持质量还是加快更新" in entry.first_reply.content[0].text


def test_vote_renders_inline_link_and_compact_pill_without_duplicate_title(tmp_path):
    feed = BiliCommentFeed(_FakeParser(tmp_path))
    entry = feed.adapt_comment(_sample_pinned_vote_item(), owner_mid="472569792")
    assert entry is not None

    doc = BiliCommentDocument(
        work_title="测试视频",
        cover="",
        total_text="100 条评论",
        entries=[entry],
    )
    html = UnifiedCardRenderer(None).build_html(
        platform_name="哔哩哔哩",
        platform_key="bilibili",
        author_name="Xin8a",
        title="测试视频",
        text="简介",
        comment_document=doc,
    )
    assert "{vote:22618568}" not in html
    assert "#2EB8F0" not in html and "#00AEEC" not in html
    assert ".comment-vote-inline{color:#7B9CD3}" in html
    assert '<span class="comment-vote-inline">' in html
    assert html.count("大家更希望这个系列以怎样的节奏更新？") == 1
    assert '<div class="comment-vote-card comment-vote-pill">' in html
    assert '<span class="comment-vote-tag">投票</span>' in html
    assert '<span class="comment-vote-meta">2379人参与</span>' in html
    assert 'class="comment-emote"' in html
    assert '<div class="reply-card">' in html


def test_deleted_or_dangling_vote_placeholder_is_stripped(tmp_path):
    feed = BiliCommentFeed(_FakeParser(tmp_path))

    # 仅有已删除投票占位符 -> 整条为空被丢弃
    deleted_only = {
        "rpid": 10,
        "member": {"mid": "1", "uname": "A"},
        "content": {
            "message": "{vote:99999}",
            "vote": {"id": 99999, "title": "旧投票", "cnt": 5, "deleted": True},
        },
    }
    assert feed.adapt_comment(deleted_only) is None

    # 投票占位符缺元数据，但保留同条其它文字
    mixed_dangling = {
        "rpid": 11,
        "member": {"mid": "1", "uname": "A"},
        "content": {"message": "来看看 {VOTE:12345} 大家的意见"},
    }
    entry = feed.adapt_comment(mixed_dangling)
    assert entry is not None
    assert entry.vote is None
    assert "".join(part.text for part in entry.content) == "来看看 大家的意见"


def test_vote_only_comment_survives_adapt_and_low_info_filter(tmp_path):
    feed = BiliCommentFeed(_FakeParser(tmp_path))
    vote_only = {
        "rpid": 12,
        "member": {"mid": "1", "uname": "A"},
        "content": {
            "message": "",
            "vote": {"id": 88, "title": "123", "cnt": 12500, "deleted": False},
        },
    }
    entry = feed.adapt_comment(vote_only)
    assert entry is not None
    assert entry.content == []
    assert entry.vote is not None and entry.vote.title == "123"

    comment_filter = CommentFilter(
        _FakeParser(tmp_path),
        CommentFilterSettings.from_config({}),
        platform="B站",
    )
    kept = asyncio.run(comment_filter.apply([entry], limit=5))
    assert len(kept) == 1

    html = UnifiedCardRenderer(None)._render_bili_comment_entry(
        entry, platform_key="bilibili"
    )
    assert '<div class="comment-content">' not in html
    assert '<div class="comment-vote-card">' in html
    assert '<div class="comment-vote-title">123</div>' in html
    assert "投票 · 1.2万人参与" in html


def test_vote_title_escapes_html_and_jinja_delimiters():
    entry = BiliCommentEntry(
        author=BiliAuthorBadge("Xin8a", is_up=True),
        content=[BiliRichPart("vote", text="<script>{{1+1}}</script>")],
        vote=BiliCommentVote(
            vote_id="1",
            title="<script>{{1+1}}</script>",
            count=100_000_000,
        ),
    )
    html = UnifiedCardRenderer(None)._render_bili_comment_entry(
        entry, platform_key="bilibili"
    )
    assert "<script>" not in html
    assert "{{1+1}}" not in html
    assert "&lt;script&gt;&#123;&#123;1+1&#125;&#125;&lt;/script&gt;" in html
    assert "1亿人参与" in html
