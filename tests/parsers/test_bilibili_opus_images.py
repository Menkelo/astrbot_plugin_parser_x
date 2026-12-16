import asyncio
from unittest.mock import AsyncMock

from astrbot_plugin_parser_x.core.data import (
    Author,
    ImageContent,
    ParseResult,
    Platform,
)
from astrbot_plugin_parser_x.core.parsers.bilibili.dynamic_service import (
    BiliDynamicService,
)


def _make_parser(tmp_path, *, enable_comment_card: bool = False):
    class FakeParser:
        headers = {"User-Agent": "test-agent"}
        bili_ck = ""
        comment_timeout = 10

        def __init__(self):
            self.enable_comment_card = enable_comment_card
            self.requested_image_urls: list[str] = []
            self.comment_feed = type(
                "FakeCommentFeed",
                (),
                {"build_document": AsyncMock(return_value=None)},
            )()

        def create_image_contents(self, urls, **_kwargs):
            self.requested_image_urls = list(urls)
            return [
                ImageContent(tmp_path / f"image-{index}.jpg")
                for index, _url in enumerate(urls)
            ]

        @staticmethod
        def create_author(name, _avatar):
            return Author(name=name)

        @staticmethod
        def result(**kwargs):
            return ParseResult(
                platform=Platform(name="bilibili", display_name="B站"),
                **kwargs,
            )

    return FakeParser()


def _opus_detail_payload(
    *,
    title: str = "法天象地小老师",
    author_name: str = "雄伟的混沌大臣",
    paragraphs: list[dict],
    top_pics: list[dict] | None = None,
) -> dict:
    modules: list[dict] = [
        {"module_type": "MODULE_TYPE_TITLE", "module_title": {"text": title}},
        {
            "module_type": "MODULE_TYPE_AUTHOR",
            "module_author": {
                "name": author_name,
                "face": "http://i0.hdslb.com/bfs/face/member/noface.jpg",
                "pub_ts": "1797408895",
                "mid": 8189170,
            },
        },
        {
            "module_type": "MODULE_TYPE_CONTENT",
            "module_content": {"paragraphs": paragraphs},
        },
    ]
    if top_pics:
        modules.insert(
            0,
            {
                "module_type": "MODULE_TYPE_TOP",
                "module_top": {"display": {"album": {"pics": top_pics}}},
            },
        )
    return {
        "item": {
            "id_str": "1282350511623766037",
            "type": "DYNAMIC_TYPE_ARTICLE",
            "basic": {
                "comment_type": 12,
                "comment_id_str": "54410571",
                "title": f"{title} - 哔哩哔哩",
            },
            "modules": modules,
        }
    }


def _text_para(words: str) -> dict:
    return {
        "para_type": 1,
        "text": {
            "nodes": [
                {
                    "type": "TEXT_NODE_TYPE_WORD",
                    "word": {"words": words},
                }
            ]
        },
    }


def _pic_para(*urls: str) -> dict:
    return {
        "para_type": 2,
        "text": None,
        "pic": {"pics": [{"url": url} for url in urls]},
    }


def test_bilibili_opus_article_recovers_inline_image_instead_of_placeholder(tmp_path):
    parser = _make_parser(tmp_path)
    service = BiliDynamicService(parser)

    detail_item = {
        "id_str": "1282350511623766037",
        "type": "DYNAMIC_TYPE_ARTICLE",
        "basic": {"comment_id_str": "54410571", "comment_type": 12},
        "modules": {
            "module_author": {
                "name": "雄伟的混沌大臣",
                "face": "http://i0.hdslb.com/bfs/face/member/noface.jpg",
                "pub_ts": "1797408895",
                "mid": 8189170,
            },
            "module_dynamic": {
                "desc": None,
                "major": {
                    "type": "MAJOR_TYPE_OPUS",
                    "opus": {
                        "jump_url": "//www.bilibili.com/opus/1282350511623766037",
                        "title": "法天象地小老师",
                        "summary": {
                            "text": "猴子和杨戬看了都得跪\n[图片]",
                            "rich_text_nodes": [
                                {"type": "RICH_TEXT_NODE_TYPE_TEXT", "text": "猴子和杨戬看了都得跪"},
                                {"type": "RICH_TEXT_NODE_TYPE_TEXT", "text": "\n"},
                                {"type": "RICH_TEXT_NODE_TYPE_TEXT", "text": "[图片]"},
                            ],
                            "paragraphs": [_text_para("猴子和杨戬看了都得跪"), _text_para("[图片]")],
                            "has_more": False,
                        },
                        "pics": [],
                        "fold_action": ["全文"],
                    },
                },
            },
        },
    }

    opus_raw = _opus_detail_payload(
        paragraphs=[
            _text_para("猴子和杨戬看了都得跪"),
            _pic_para("http://i0.hdslb.com/bfs/new_dyn/e41abeb42476c174b09f7a05d5c7e6728189170.png"),
        ]
    )

    service._fetch_dynamic_raw = AsyncMock(return_value={"item": detail_item})
    service._fetch_opus_page_raw = AsyncMock(return_value=opus_raw)
    service.img_to_data_uri = AsyncMock(return_value="data:image/png;base64,YXZhdGFy")

    result = asyncio.run(service.parse_dynamic(1282350511623766037))

    assert result.title == "法天象地小老师"
    assert result.text == "猴子和杨戬看了都得跪"
    assert "[图片]" not in (result.text or "")
    expected_url = (
        "https://i0.hdslb.com/bfs/new_dyn/"
        "e41abeb42476c174b09f7a05d5c7e6728189170.png@1280w_85q.jpg"
    )
    assert parser.requested_image_urls == [expected_url]
    assert len(result.contents) == 1
    assert result.extra["card_kind"] == "动态 · 图文"
    assert result.extra["text_card_media"] == expected_url
    assert result.extra["image_post_card_in_forward"] is True


def test_bilibili_opus_image_only_article_drops_placeholder_text(tmp_path):
    parser = _make_parser(tmp_path)
    service = BiliDynamicService(parser)

    detail_item = {
        "id_str": "1282350511623766038",
        "type": "DYNAMIC_TYPE_ARTICLE",
        "modules": {
            "module_author": {"name": "作者", "pub_ts": "1797408895"},
            "module_dynamic": {
                "major": {
                    "type": "MAJOR_TYPE_OPUS",
                    "opus": {
                        "title": "纯图专栏",
                        "summary": {"text": "[图片]", "has_more": False},
                        "pics": [],
                        "fold_action": ["全文"],
                    },
                }
            },
        },
    }
    opus_raw = _opus_detail_payload(
        title="纯图专栏",
        author_name="作者",
        paragraphs=[_pic_para("https://i0.hdslb.com/bfs/new_dyn/only_pic.png")],
    )

    service._fetch_dynamic_raw = AsyncMock(return_value={"item": detail_item})
    service._fetch_opus_page_raw = AsyncMock(return_value=opus_raw)
    service.img_to_data_uri = AsyncMock(return_value=None)

    result = asyncio.run(service.parse_dynamic(1282350511623766038))

    assert result.text == "（无正文）"
    assert "[图片]" not in (result.text or "")
    assert parser.requested_image_urls == [
        "https://i0.hdslb.com/bfs/new_dyn/only_pic.png@1280w_85q.jpg"
    ]


def test_bilibili_folded_opus_preserves_full_reading_order_and_dedupes_preview_pics(tmp_path):
    parser = _make_parser(tmp_path)
    service = BiliDynamicService(parser)

    detail_item = {
        "id_str": "1282350511623766039",
        "type": "DYNAMIC_TYPE_DRAW",
        "modules": {
            "module_author": {"name": "长图文作者", "pub_ts": "1797408895"},
            "module_dynamic": {
                "major": {
                    "type": "MAJOR_TYPE_OPUS",
                    "opus": {
                        "summary": {
                            "text": "第一段\n[图片]\n第二段...",
                            "has_more": True,
                        },
                        "pics": [{"url": "https://i0.hdslb.com/bfs/new_dyn/pic2.jpg"}],
                        "fold_action": ["全文"],
                    },
                }
            },
        },
    }
    opus_raw = _opus_detail_payload(
        title="长图文",
        author_name="长图文作者",
        paragraphs=[
            _text_para("第一段"),
            _pic_para("http://i0.hdslb.com/bfs/new_dyn/pic1.jpg"),
            _text_para("第二段完整正文"),
            _pic_para(
                "https://i0.hdslb.com/bfs/new_dyn/pic2.jpg",
                "https://i0.hdslb.com/bfs/new_dyn/pic3.jpg",
            ),
        ],
    )

    service._fetch_dynamic_raw = AsyncMock(return_value={"item": detail_item})
    service._fetch_opus_page_raw = AsyncMock(return_value=opus_raw)
    service.img_to_data_uri = AsyncMock(return_value=None)

    result = asyncio.run(service.parse_dynamic(1282350511623766039))

    assert result.text == "第一段\n\n第二段完整正文"
    assert parser.requested_image_urls == [
        "https://i0.hdslb.com/bfs/new_dyn/pic1.jpg@1280w_85q.jpg",
        "https://i0.hdslb.com/bfs/new_dyn/pic2.jpg@1280w_85q.jpg",
        "https://i0.hdslb.com/bfs/new_dyn/pic3.jpg@1280w_85q.jpg",
    ]


def test_bilibili_forwarded_opus_article_enriches_original_without_changing_comment_target(tmp_path):
    parser = _make_parser(tmp_path, enable_comment_card=True)
    service = BiliDynamicService(parser)

    orig_article = {
        "id_str": "1282350511623766037",
        "type": "DYNAMIC_TYPE_ARTICLE",
        "basic": {"comment_id_str": "54410571", "comment_type": 12},
        "modules": {
            "module_author": {"name": "雄伟的混沌大臣", "pub_ts": "1797408895"},
            "module_dynamic": {
                "major": {
                    "type": "MAJOR_TYPE_OPUS",
                    "opus": {
                        "title": "法天象地小老师",
                        "summary": {"text": "猴子和杨戬看了都得跪\n[图片]"},
                        "pics": [],
                        "fold_action": ["全文"],
                    },
                }
            },
        },
    }
    forward_item = {
        "id_str": "999999999999",
        "type": "DYNAMIC_TYPE_FORWARD",
        "basic": {"comment_id_str": "999999999999", "comment_type": 17},
        "modules": {
            "module_author": {"name": "转发者", "pub_ts": "1797409999", "mid": 77},
            "module_dynamic": {"desc": {"text": "哈哈哈真离谱"}},
        },
        "orig": orig_article,
    }
    orig_opus_raw = _opus_detail_payload(
        paragraphs=[
            _text_para("猴子和杨戬看了都得跪"),
            _pic_para("https://i0.hdslb.com/bfs/new_dyn/repost_pic.png"),
        ]
    )

    service._fetch_dynamic_raw = AsyncMock(return_value={"item": forward_item})
    service._fetch_opus_page_raw = AsyncMock(return_value=orig_opus_raw)
    service.img_to_data_uri = AsyncMock(return_value=None)

    result = asyncio.run(service.parse_dynamic(999999999999))

    service._fetch_opus_page_raw.assert_awaited_once_with(1282350511623766037)
    assert result.text == "哈哈哈真离谱\n\n转发自 ＠雄伟的混沌大臣：\n猴子和杨戬看了都得跪"
    assert "[图片]" not in (result.text or "")
    assert parser.requested_image_urls == [
        "https://i0.hdslb.com/bfs/new_dyn/repost_pic.png@1280w_85q.jpg"
    ]
    asyncio.run(result.extra["text_card_comment_factory"]())
    assert parser.comment_feed.build_document.await_args.args == (999999999999, 17)


def test_bilibili_opus_content_paragraphs_take_precedence_over_summary():
    modules = {
        "module_dynamic": {
            "major": {
                "opus": {
                    "summary": {"text": "正文\n[图片]"},
                    "content": {
                        "paragraphs": [
                            _text_para("完整正文段落"),
                            _pic_para("https://i0.hdslb.com/bfs/new_dyn/a.png"),
                        ]
                    },
                }
            }
        }
    }
    assert BiliDynamicService.extract_dynamic_text({"modules": modules}, modules) == "完整正文段落"


def test_bilibili_opus_image_only_content_paragraphs_ignore_summary_placeholder():
    modules = {
        "module_dynamic": {
            "major": {
                "opus": {
                    "summary": {"text": "[图片]"},
                    "content": {
                        "paragraphs": [
                            _pic_para("https://i0.hdslb.com/bfs/new_dyn/a.png"),
                        ]
                    },
                }
            }
        }
    }
    assert BiliDynamicService.extract_dynamic_text({"modules": modules}, modules) == "（无正文）"
    assert BiliDynamicService.extract_dynamic_image_urls({"modules": modules}, modules) == [
        "https://i0.hdslb.com/bfs/new_dyn/a.png"
    ]


def test_bilibili_opus_detail_api_falls_back_to_page_and_degrades_gracefully(tmp_path, monkeypatch):
    import astrbot_plugin_parser_x.core.parsers.bilibili.dynamic_service as ds_mod

    parser = _make_parser(tmp_path)

    async def _cred():
        return None

    parser.credential = _cred()
    service = BiliDynamicService(parser)

    opus_raw = _opus_detail_payload(
        paragraphs=[
            _text_para("来自页面兜底"),
            _pic_para("https://i0.hdslb.com/bfs/new_dyn/fallback.png"),
        ]
    )

    class FailingOpus:
        def __init__(self, _id, _cred):
            pass

        async def get_info(self):
            raise RuntimeError("-352 risk control")

    monkeypatch.setattr(ds_mod, "Opus", FailingOpus)
    service._fetch_opus_page_raw = AsyncMock(return_value=opus_raw)

    fetched = asyncio.run(service._fetch_opus_detail_raw(1282350511623766037))
    assert fetched is opus_raw
    service._fetch_opus_page_raw.assert_awaited_once_with(1282350511623766037)

    # Also verify graceful degradation when both opus detail and page fallback return None
    detail_item = {
        "id_str": "1282350511623766040",
        "type": "DYNAMIC_TYPE_ARTICLE",
        "modules": {
            "module_author": {"name": "作者", "pub_ts": "1797408895"},
            "module_dynamic": {
                "major": {
                    "type": "MAJOR_TYPE_OPUS",
                    "opus": {
                        "title": "容错文章",
                        "summary": {"text": "原始摘要\n[图片]"},
                        "pics": [],
                        "fold_action": ["全文"],
                    },
                }
            },
        },
    }
    parser2 = _make_parser(tmp_path)
    service2 = BiliDynamicService(parser2)
    service2._fetch_dynamic_raw = AsyncMock(return_value={"item": detail_item})
    service2._fetch_opus_page_raw = AsyncMock(return_value=None)
    service2.img_to_data_uri = AsyncMock(return_value=None)

    result = asyncio.run(service2.parse_dynamic(1282350511623766040))
    assert result.title == "容错文章"
    assert result.text == "原始摘要\n[图片]"
    assert result.contents == []


def test_bilibili_opus_detail_reads_async_credential_property_once(tmp_path, monkeypatch):
    import gc
    import warnings

    import astrbot_plugin_parser_x.core.parsers.bilibili.dynamic_service as ds_mod

    base_parser = _make_parser(tmp_path)
    credential = object()

    class ParserWithCredential(type(base_parser)):
        credential_reads = 0

        @property
        async def credential(self):
            self.credential_reads += 1
            return credential

    parser = ParserWithCredential()
    service = BiliDynamicService(parser)
    opus_raw = _opus_detail_payload(paragraphs=[_text_para("完整 API 正文")])
    calls = []

    class SuccessfulOpus:
        def __init__(self, dynamic_id, actual_credential):
            calls.append((dynamic_id, actual_credential))

        async def get_info(self):
            return opus_raw

    monkeypatch.setattr(ds_mod, "Opus", SuccessfulOpus)
    service._fetch_opus_page_raw = AsyncMock(
        side_effect=AssertionError("successful detail must not fetch the page")
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        fetched = asyncio.run(service._fetch_opus_detail_raw(1282350511623766037))
        gc.collect()

    assert fetched is opus_raw
    assert parser.credential_reads == 1
    assert calls == [(1282350511623766037, credential)]
    service._fetch_opus_page_raw.assert_not_awaited()
    assert not [warning for warning in caught if issubclass(warning.category, RuntimeWarning)]


def test_bilibili_normal_short_draw_dynamic_does_not_fetch_opus_detail(tmp_path):
    parser = _make_parser(tmp_path)
    service = BiliDynamicService(parser)

    detail_item = {
        "id_str": "123456789",
        "type": "DYNAMIC_TYPE_DRAW",
        "modules": {
            "module_author": {"name": "普通UP", "pub_ts": "1797408895"},
            "module_dynamic": {
                "major": {
                    "type": "MAJOR_TYPE_OPUS",
                    "opus": {
                        "summary": {"text": "普通带图动态", "has_more": False},
                        "pics": [{"url": "https://i0.hdslb.com/bfs/new_dyn/normal.jpg"}],
                        "fold_action": [],
                    },
                }
            },
        },
    }

    service._fetch_dynamic_raw = AsyncMock(return_value={"item": detail_item})
    service._fetch_opus_page_raw = AsyncMock(
        side_effect=AssertionError("should not fetch opus page for normal draw dynamic")
    )
    service.img_to_data_uri = AsyncMock(return_value=None)

    result = asyncio.run(service.parse_dynamic(123456789))

    assert result.text == "普通带图动态"
    assert parser.requested_image_urls == [
        "https://i0.hdslb.com/bfs/new_dyn/normal.jpg@1280w_85q.jpg"
    ]
