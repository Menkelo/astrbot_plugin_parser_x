import asyncio
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import parse_qs, urlparse

import msgspec
from astrbot.api import logger
from astrbot.core.config.astrbot_config import AstrBotConfig

from ...card_flow import apply_author_block, build_card_extra
from ...comment_settings import CommentSettings
from ...data import DynamicContent, GraphicsContent, ImageContent, VideoContent
from ...download import Downloader
from ...exception import DownloadException, DownloadLimitException
from .media import video_urls
from ...html_renderer import HtmlRenderService
from ...utils import cookies_str_to_netscape
from ...nonwork_guard import is_nonwork_url
from ...platform_emotes import load_platform_emotes, select_text_emotes
from ...video_codec import codec_preference
from ..base import BaseParser, ParseException, Platform, SkipParseException, handle
from ..gallery import (
    first_media_url, live_photo, motion_url, ordered_media_plan, preferred_motion_url,
)
from .comment_feed import DouyinCommentFeed
from .extractor import (
    extract_id_from_query,
    extract_router_data_json_str,
    extract_static_image_urls_deep,
    pick_primary_aweme,
)

if TYPE_CHECKING:
    from ...data import ParseResult


# At most eight URLs per source, one refresh; this budget covers all attempts.
VIDEO_DOWNLOAD_TIMEOUT_SECONDS = 300

# 图文作品里单条幻灯片的类型：2=静态图，4=视频。
# 注意：实况图（Live Photo）的 clip_type 也可能是 4，所以判定视频幻灯片
# 不能只看 clip_type，必须以 video.duration 作为硬门槛。
_CLIP_TYPE_VIDEO = 4
# 视频幻灯片最小时长（毫秒）。低于此值视为实况图（Live Photo），仍按静态图交付，
# 因为 QQ 侧没有实况图消息类型，动态片段单独发出去反而破坏"图 + 动图"的配对。
_VIDEO_SLIDE_MIN_MS = 3000


def _slide_duration(item: dict) -> int:
    video = item.get("video")
    if not isinstance(video, dict):
        return 0
    try:
        return int(video.get("duration") or 0)
    except (TypeError, ValueError):
        return 0


def _is_video_slide(item: dict) -> bool:
    """判断图文里的一条媒体是不是真正的视频幻灯片。

    抖音 slidesinfo 接口对视频幻灯片会给出带 `duration` 的完整 video 对象，
    `clip_type` 为 4；实况图（Live Photo）同样带 video 对象且 clip_type 也可能是 4，
    但时长只有 1~3 秒，必须按静态图交付，否则会把实况图误当视频发出去。
    因此时长是唯一的硬门槛，clip_type 只作为补充证据。
    """
    if not isinstance(item, dict) or not isinstance(item.get("video"), dict):
        return False
    duration = _slide_duration(item)
    if duration < _VIDEO_SLIDE_MIN_MS:
        # 实况图或无时长信息：一律按静态图交付。
        return False
    return True


class _SSRDataError(ParseException):
    """A fetched share page has no usable SSR payload."""


class DouyinParser(BaseParser):
    platform: ClassVar[Platform] = Platform(name="douyin", display_name="抖音")
    DAILY_UNSUPPORTED_TEXT: ClassVar[str] = "无法解析抖音限时日常内容"
    UNRECOGNIZED_TEXT: ClassVar[str] = (
        "插件无法识别到当前抖音内容（可能是私密、已删除或需登录可见的作品），请换一个试试！"
    )

    def __init__(self, config: AstrBotConfig, downloader: Downloader):
        super().__init__(config, downloader)

        self.cookies = ""
        self._cookiefile: Path | None = None
        ck_conf = config.get("cookies", {})
        if isinstance(ck_conf, dict):
            self.cookies = ck_conf.get("douyin_ck", "")

        if self.cookies:
            self._set_cookies(self.cookies)
            self._cookiefile = self._write_cookiefile(self.cookies)

        comment_settings = CommentSettings.from_config(config, "douyin")
        self.enable_comment_card = comment_settings.enabled
        self.comment_limit = comment_settings.display_count
        self.comment_timeout = comment_settings.timeout
        self.render_service = HtmlRenderService.from_config(config)
        self._article_browser_limit = asyncio.Semaphore(1)
        self.comment_feed = DouyinCommentFeed(
            self,
            limit=self.comment_limit,
        )

    def set_render_service(self, render_service: HtmlRenderService) -> None:
        self.render_service = render_service

    def _comment_extra(
        self,
        aweme_id: str,
        *,
        title: str,
        cover: str | None,
        owner: dict | None,
    ) -> dict:
        if not self.enable_comment_card or not self.cookies or not aweme_id:
            return {}

        async def build_comment_document():
            return await self.comment_feed.build_document(
                str(aweme_id),
                work_title=title,
                cover=cover,
                owner=owner or {},
            )

        return {
            "text_card_comment_factory": build_comment_document,
            "comment_timeout": self.comment_timeout,
        }

    def _set_cookies(self, cookies: str):
        cleaned = cookies.replace("\n", "").replace("\r", "").strip()
        if cleaned:
            self.ios_headers["Cookie"] = cleaned
            self.android_headers["Cookie"] = cleaned

    def _write_cookiefile(self, cookies: str) -> Path | None:
        """
        将用户配置的 douyin_ck 写成 yt-dlp 可读的 Netscape cookiefile，
        供 _parse_with_ytdlp 兜底时传给 ytdlp_extract_info / download_video。
        """
        if not cookies:
            return None
        try:
            path = self.cache_dir / "douyin_cookies.txt"
            path.write_text(
                cookies_str_to_netscape(cookies),
                encoding="utf-8",
            )
            return path
        except Exception as e:
            logger.warning(f"[Douyin] cookie 文件写入失败: {e}")
            return None

    @staticmethod
    def _build_iesdouyin_url(ty: str, vid: str) -> str:
        return f"https://www.iesdouyin.com/share/{ty}/{vid}"

    @staticmethod
    def _build_m_douyin_url(ty: str, vid: str) -> str:
        return f"https://m.douyin.com/share/{ty}/{vid}"

    @staticmethod
    def _is_live_url(url: str) -> bool:
        u = (url or "").lower()
        live_keys = [
            "live.douyin.com",
            "webcast.douyin.com",
            "webcast.amemv.com",
            "/live/",
            "reflow/",
            "live_room",
            "enterfrom=live",
        ]
        return any(k in u for k in live_keys)

    @staticmethod
    def _is_profile_url(url: str | None) -> bool:
        """
        抖音用户主页（非作品）判定。

        用户主页落点形如：
        - https://www.iesdouyin.com/share/user/MS4wLjABAAAA...
        - https://www.douyin.com/user/MS4wLjABAAAA...?sec_uid=...
        - https://www.douyin.com/user/self?showTab=post

        这类链接不是作品，解析必然失败；且主页的 sec_uid 是
        "MS4wLjABAAAA..." 这种非纯数字串，以前会被 extract_id_from_query
        末尾的 `/(\\d+)$` 规则误当成作品 ID，最后抛出
        "短链解析失败，无法识别最终链接"，把一句"不用解析"变成了报错。
        """
        u = (url or "").strip().lower()
        if not u:
            return False
        if re.search(r"(?:douyin|iesdouyin)\.com/(?:share/)?(?:user|profile)/", u):
            return True
        if re.search(r"douyin\.com/@[^/?#]+", u):
            return True
        return "sec_uid=" in u and not re.search(r"/share/(?:video|note|slides)/", u)

    def _create_image_contents_with_headers(
        self, urls: list[str], headers: dict[str, str]
    ):
        """
        兼容不同版本 BaseParser.create_image_contents：
        - 支持 ext_headers 就带 headers；
        - 不支持就退回旧调用。
        """
        if not urls:
            return []

        try:
            return self.create_image_contents(urls, ext_headers=headers)
        except TypeError:
            return self.create_image_contents(urls)

    @staticmethod
    def _dedupe_urls(urls: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []

        for u in urls:
            if not u or u in seen:
                continue
            seen.add(u)
            out.append(u)

        return out

    @staticmethod
    def _is_audio_like_url(url: str) -> bool:
        low = (url or "").lower()
        return any(
            x in low
            for x in (
                ".mp3",
                ".m4a",
                ".aac",
                ".wav",
                "mime_type=audio",
                "ies-music",
            )
        )

    @staticmethod
    def _is_video_like_url(url: str) -> bool:
        low = (url or "").lower()
        if DouyinParser._is_audio_like_url(url):
            return False
        if DouyinParser._has_url_as_video_id(url):
            return False
        return any(
            x in low
            for x in (
                ".mp4",
                ".m3u8",
                "video_id=",
                "mime_type=video",
                "/video/",
                "playwm",
                "aweme/v1/play",
                "api-play",
                "is_play_url=1",
            )
        )

    @staticmethod
    def _has_url_as_video_id(url: str) -> bool:
        try:
            query = parse_qs(urlparse(url).query)
        except Exception:
            return False

        for key in ("video_id", "vid"):
            for value in query.get(key) or []:
                if isinstance(value, str) and value.lower().startswith(
                    ("http://", "https://")
                ):
                    return True

        return False

    @staticmethod
    def _has_image_album(aweme: dict) -> bool:
        images = aweme.get("images")
        return isinstance(images, list) and len(images) > 0

    @classmethod
    def _unsupported_daily_result(cls) -> "ParseResult":
        return cls.result(
            text=cls.DAILY_UNSUPPORTED_TEXT,
            extra={"plain_text_only": True},
        )

    @staticmethod
    def _looks_like_daily_share_url(text: str | None) -> bool:
        if not text:
            return False

        candidates = re.findall(r"https?://[^\s\"'<>]+", text)
        if not candidates:
            candidates = [text]

        for candidate in candidates:
            try:
                query = parse_qs(urlparse(candidate).query, keep_blank_values=True)
            except Exception:
                continue

            activity_text = " ".join(query.get("activity_info") or []).lower()
            extra_text = " ".join(query.get("share_extra_params") or []).lower()
            compact_extra = re.sub(r"\s+", "", extra_text)

            has_social_activity = any(
                key in activity_text
                for key in (
                    "social_author_id",
                    "social_share_id",
                    "social_share_time",
                    "social_share_user_id",
                )
            )
            has_daily_schema = (
                '"schema_type":"1"' in compact_extra
                or "'schema_type':'1'" in compact_extra
            )
            has_empty_title_type = any(
                value == "" for value in query.get("titleType") or []
            )

            if has_social_activity and has_daily_schema and has_empty_title_type:
                return True

        return False

    @staticmethod
    def _is_fresh_cookies_error(error: Exception) -> bool:
        text = str(error).lower()
        return "fresh cookies" in text and "needed" in text

    @staticmethod
    def _is_cookie_error(error: Exception) -> bool:
        text = str(error).lower()
        return any(kw in text for kw in ("cookie", "douyin_ck", "fresh cookies"))

    @staticmethod
    def _is_profile_share_text(text: str | None) -> bool:
        """
        从分享文案判断链接指向的是"某人主页"而不是某个作品。

        抖音"分享主页"的固定文案：
        长按复制此条消息，打开抖音搜索，查看TA的更多作品。
        这类文案里的短链落点是 /share/user/<sec_uid>，本来就不该解析。
        """
        if not text:
            return False
        if "更多作品" in text:
            return True
        low = text.lower()
        return "复制此条消息，打开抖音搜索" in low and "的" in low

    @classmethod
    def _is_unsupported_share_text(cls, text: str | None) -> bool:
        """分享文案已明示"无需解析"（用户主页）时，直接跳过。"""
        return cls._is_profile_share_text(text)

    def _terminal_parse_exception(self, error: Exception) -> ParseException:
        """
        把兜底链路的原始报错转换成用户可读提示。

        抖音对私密/已删除/需登录可见的作品，无论有没有带 cookie，
        yt-dlp 都统一抛 "Fresh cookies ... are needed"，文本里带 cookie 字样。
        以前只要命中 cookie 关键词就提示"未配置 douyin_ck"，
        对已经配好 cookie 的用户是纯误导。只有确实没配 cookie 时才提示去配置，
        否则一律按"内容无法识别"处理。
        """
        if not self.cookies and self._is_cookie_error(error):
            return ParseException("未配置抖音 cookie (douyin_ck)，无法解析")
        return ParseException(self.UNRECOGNIZED_TEXT)

    async def _ytdlp_fallback(self, vid: str):
        """ytdlp 是最后一道兜底，它失败即为终态，不再向用户暴露原始报错。"""
        try:
            return await self._parse_with_ytdlp(vid)
        except SkipParseException:
            raise
        except Exception as e:
            logger.warning(f"[Douyin] ytdlp 兜底失败 vid={vid}: {e}")
            raise self._terminal_parse_exception(e) from e

    async def _resolve_final_url_by_head(self, url: str) -> str | None:
        """
        抖音短链只需要最终落点。优先用 HEAD 跟随跳转，避免像 get_final_url
        那样把整页 HTML 正文全部下载下来再丢弃（短链解析的主要耗时点）。
        HEAD 被拒或拿不到可用 URL 时返回 None，调用方回退到 GET 方案。
        """
        try:
            resp = await self.client.head(
                url,
                headers=self.ios_headers,
                allow_redirects=True,
                timeout=5,
                verify=False,
            )
        except Exception as e:
            logger.debug(f"[Douyin] HEAD 短链解析失败: {url} | {e}")
            return None

        if getattr(resp, "status_code", 0) >= 400:
            return None

        final_url = str(getattr(resp, "url", "") or "").strip()
        if not final_url or final_url == url:
            return None

        return final_url

    def _is_short_link_target_unsupported(self, url: str | None) -> bool:
        """短链落点是否属于"无需解析"的链接（直播 / 用户主页等）。"""
        return is_nonwork_url(url) or self._is_live_url(url or "") or self._is_profile_url(url)

    @handle("v.douyin", r"v\.douyin\.com/[a-zA-Z0-9_\-]+")
    @handle("jx.douyin", r"jx\.douyin\.com/[a-zA-Z0-9_\-]+")
    async def _parse_short_link(self, searched: re.Match[str]):
        short_url = f"https://{searched.group(0)}"

        # 分享文案已经明示是"主页/直播"时，连跳转都不必做。
        if self._is_unsupported_share_text(searched.string):
            raise SkipParseException()

        # HEAD 优先（不下载正文），失败再退回完整 GET 跟随重定向。
        _t0 = time.monotonic()
        final_url = await self._resolve_final_url_by_head(short_url)
        if not final_url:
            final_url = await self.get_final_url(
                short_url,
                headers=self.ios_headers,
                timeout=8,
                retries=1,
            )
            logger.debug(
                f"[Douyin][计时] 短链解析(HEAD失败→GET兜底) "
                f"{time.monotonic() - _t0:.2f}s → {final_url}"
            )
        else:
            logger.debug(
                f"[Douyin][计时] 短链解析(HEAD) "
                f"{time.monotonic() - _t0:.2f}s → {final_url}"
            )

        if self._is_short_link_target_unsupported(final_url):
            logger.debug(f"[Douyin] 短链落点为直播/用户主页，跳过长链解析 {final_url}")
            raise SkipParseException()

        try:
            keyword, m = self.search_url(final_url)
        except Exception:
            keyword, m = None, None

        if keyword and m:
            if keyword == "article":
                return await self.parse(keyword, m)
            try:
                return await self.parse(keyword, m)
            except SkipParseException:
                raise
            except Exception as e:
                logger.warning(f"[Douyin] 短链路由后解析失败，尝试ID兜底: {e}")

        vid = extract_id_from_query(final_url)
        if vid and not self._is_short_link_target_unsupported(final_url):
            try:
                return await self._parse_by_id_fallback(vid)
            except SkipParseException:
                raise
            except Exception as e:
                if self._looks_like_daily_share_url(
                    final_url
                ) and self._is_fresh_cookies_error(e):
                    return self._unsupported_daily_result()
                logger.warning(f"[Douyin] 短链ID兜底失败: {e} | 最终链接: {final_url}")
                raise self._terminal_parse_exception(e) from e

        raise ParseException(f"短链解析失败，无法识别最终链接: {final_url}")

    @handle(
        "modal_id",
        r"(?:https?://)?(?:www\.)?douyin\.com/\S*[?&]modal_id=(?P<vid>\d+)",
    )
    async def _parse_modal(self, searched: re.Match[str]):
        # www.douyin.com/jingxuan?modal_id=xxx 这类"精选/弹窗"链接：
        # 视频 ID 在 query 的 modal_id 里，路径不是 /video/ 或 /note/，
        # 此前所有 handler 都匹配不上 → 整条消息被静默忽略、无任何响应。
        # 直接取出 ID，走稳定的 m / iesdouyin 解析路径。
        vid = searched.group("vid")
        if not vid:
            raise ParseException("未能从链接中提取抖音视频 ID(modal_id)")
        return await self._parse_by_id_fallback(vid)

    @handle("抖音", r"长按复制打开抖音[，,]\s*即可阅读文章\s*[ˇ※]{1,4}(?P<share_code>[A-Za-z0-9]{8,32})[ˇ※]{1,4}")
    async def _article_share_code(self, searched: re.Match[str]):
        if any(keyword == "article" and pattern.search(searched.string)
               for keyword, pattern in self._key_patterns):
            raise SkipParseException()
        raise ParseException("这是一条抖音文章口令，当前无法可靠转换成真实文章链接，请在 App 打开后发送 douyin.com/article/数字ID 的完整文章链接")

    @handle(
        "article",
        r"(?<![A-Za-z0-9_./:@-])(?:https?://)?(?:www\.)?douyin\.com/article/(?P<vid>\d+)(?=[/?#\s]|$)",
    )
    async def _parse_article(self, searched: re.Match[str]):
        return await self.parse_article(searched.group("vid"))

    @handle("douyin", r"douyin\.com/(?P<ty>video|note)/(?P<vid>\d+)")
    @handle("iesdouyin", r"iesdouyin\.com/share/(?P<ty>slides|video|note)/(?P<vid>\d+)")
    @handle("m.douyin", r"m\.douyin\.com/share/(?P<ty>slides|video|note)/(?P<vid>\d+)")
    async def _parse_douyin(self, searched: re.Match[str]):
        ty, vid = searched.group("ty"), searched.group("vid")

        if ty == "slides":
            return await self.parse_slides(vid)

        # 移动端分享域名(m / iesdouyin)更稳定，www.douyin.com 反爬较重。
        # 以前是串行逐个尝试，m 慢或失败就要等满单域名超时(8s)才试下一个，
        # 最坏可累计 ~24s。现改为三域名并发竞速：谁先成功用谁、取消其余，
        # 总耗时≈最快可用域名的单次耗时。
        try:
            result = await self._race_parse_video(
                [
                    self._build_m_douyin_url(ty, vid),
                    self._build_iesdouyin_url(ty, vid),
                    f"https://www.douyin.com/{ty}/{vid}",
                ],
                vid,
            )
        except SkipParseException:
            raise
        except Exception as last_err:
            logger.warning(f"[Douyin] 直连解析失败，切换 ytdlp 兜底: {last_err}")
            return await self._ytdlp_fallback(vid)

        return await self._enrich_gallery_video_slides(result, vid)

    def _build_article_result(self, aweme: dict, vid: str):
        from .article import article_parts

        title, flow, images = article_parts(aweme, vid)
        owner = aweme.get("author") if isinstance(aweme.get("author"), dict) else {}
        avatar = first_media_url(owner.get("avatar_thumb") or owner.get("avatar_medium"))
        timestamp = aweme.get("create_time") or aweme.get("createTime") or 0
        extra = build_card_extra(
            flow,
            extra=self._comment_extra(vid, title=title, cover=images[0] if images else None, owner=owner),
        )
        extra = apply_author_block(extra, avatar=avatar, timestamp=timestamp)
        return self.result(
            title=title,
            author=self.create_author(str(owner.get("nickname") or "抖音作者"), avatar),
            contents=self._create_image_contents_with_headers(images, self.ios_headers),
            timestamp=timestamp,
            url=f"https://www.douyin.com/article/{vid}",
            extra=extra,
        )

    async def parse_article(self, vid: str):
        if not re.fullmatch(r"\d+", vid):
            raise ParseException("抖音文章需要真实数字作品 ID，不能将分享口令当作链接")
        if self.cookies:
            try:
                return self._build_article_result(await self._fetch_article_api(vid), vid)
            except ParseException:
                pass
        try:
            return self._build_article_result(await self._fetch_article_browser(vid), vid)
        except ParseException:
            raise
        except Exception as exc:
            raise ParseException("抖音网页端未返回完整文章，请在官方 App 内查看") from exc

    async def _fetch_article_browser(self, vid: str, *, timeout: float = 25):
        """Capture a verified official detail response in an isolated, logged-out context."""
        from .article import article_parts

        context = page = None
        tasks: set[asyncio.Task] = set()
        future = asyncio.get_running_loop().create_future()
        allowed_domains = (
            "douyin.com", "douyinstatic.com", "douyinpic.com", "byteimg.com",
            "bytedance.com", "bytedance.net", "bytednsdoc.com", "pstatp.com",
            "snssdk.com", "bytetcc.com", "douyincdn.com", "amemv.com", "bytegoofy.com",
        )

        async def route(request_route):
            request = request_route.request
            try:
                parsed = urlparse(request.url)
                host = (parsed.hostname or "").lower()
                allowed = (parsed.scheme == "https" and parsed.port in (None, 443)
                           and not parsed.username and not parsed.password
                           and any(host == domain or host.endswith("." + domain)
                                   for domain in allowed_domains))
            except ValueError:
                allowed = False
            if (not allowed or request.method not in ("GET", "HEAD", "OPTIONS")
                    or "/set/" in parsed.path.lower() or "/user/settings" in parsed.path.lower()):
                await request_route.abort()
            else:
                await request_route.continue_()

        async def capture(response):
            try:
                raw = await response.body()
                if len(raw) > 2 * 1024 * 1024:
                    return
                payload = msgspec.json.decode(raw)
                if not isinstance(payload, dict) or payload.get("status_code") != 0:
                    return
                aweme = payload.get("aweme_detail")
                if not isinstance(aweme, dict):
                    return
                article_parts(aweme, vid)
                if not future.done():
                    future.set_result(aweme)
            except (ParseException, msgspec.DecodeError, ValueError):
                pass
            except Exception:
                # A closed context or unavailable response body is not a successful article.
                pass

        def on_response(response):
            if future.done() or len(tasks) >= 4:
                return
            try:
                parsed = urlparse(response.url)
                query = parse_qs(parsed.query, max_num_fields=100)
                if (response.status != 200 or parsed.scheme != "https"
                        or parsed.hostname != "www.douyin.com" or parsed.port not in (None, 443)
                        or parsed.username or parsed.password
                        or parsed.path != "/aweme/v1/web/aweme/detail/"
                        or query.get("aweme_id") != [vid]):
                    return
            except ValueError:
                return
            task = asyncio.create_task(capture(response))
            tasks.add(task)
            task.add_done_callback(tasks.discard)

        try:
            async with asyncio.timeout(timeout):
                async with self._article_browser_limit:
                    browser = await self.render_service.get_browser()
                    context = await browser.new_context(locale="zh-CN", service_workers="block")
                    await context.route("**/*", route)
                    page = await context.new_page()
                    page.on("response", on_response)
                    try:
                        await page.goto(f"https://www.douyin.com/article/{vid}", wait_until="domcontentloaded", timeout=15000)
                    except Exception:
                        if not future.done():
                            raise ParseException("抖音文章网页加载失败，请在官方 App 内查看")
                    return await future
        except TimeoutError as exc:
            raise ParseException("抖音网页端未返回完整文章（可能需要安全验证），请在官方 App 内查看") from exc
        finally:
            if page is not None:
                page.remove_listener("response", on_response)
            for task in tuple(tasks):
                task.cancel()
            if tasks:
                await asyncio.gather(*tuple(tasks), return_exceptions=True)
            if context is not None:
                await context.close()

    async def _fetch_article_api(self, vid: str):
        if not self.cookies:
            raise ParseException("抖音文章 detail API 需要有效网页环境")
        response = await self.http_get(
            "https://www.douyin.com/aweme/v1/web/aweme/detail/",
            params={"aweme_id": vid, "aid": "6383"},
            headers={**self.headers, "Referer": f"https://www.douyin.com/article/{vid}", "Cookie": self.cookies},
            allow_redirects=False, timeout=8, retries=1,
        )
        if response.status_code != 200:
            raise ParseException(f"抖音文章接口请求失败（HTTP {response.status_code}）")
        try:
            payload = msgspec.json.decode(response.text)
        except (msgspec.DecodeError, ValueError) as exc:
            raise ParseException("抖音文章接口未返回有效数据") from exc
        if not isinstance(payload, dict) or payload.get("status_code") != 0:
            raise ParseException("抖音文章接口未返回有效作品")
        aweme = payload.get("aweme_detail")
        if not isinstance(aweme, dict):
            raise ParseException("抖音文章接口未返回文章详情")
        return aweme

    async def _parse_by_id_fallback(self, vid: str):
        # video / note 两种类型 × m / iesdouyin 两个域名，共 4 个候选。
        # 旧实现 4 个串行 await，最坏累计 ~32s；改为全部并发竞速。
        candidates = [self._build_m_douyin_url(ty, vid) for ty in ("video", "note")] + [
            self._build_iesdouyin_url(ty, vid) for ty in ("video", "note")
        ]

        try:
            return await self._race_parse_video(candidates, vid)
        except SkipParseException:
            raise
        except Exception as last_err:
            logger.warning(
                f"[Douyin] _parse_by_id_fallback 失败，切换 ytdlp: {last_err}"
            )
            return await self._ytdlp_fallback(vid)

    async def _fetch_router_resp(self, url: str, timeout: int = 8):
        """
        仅负责抓取抖音分享页并做直播/状态码校验，返回响应对象。
        与解析处理拆开，便于多域名竞速。
        """
        if self._is_live_url(url):
            raise SkipParseException()

        resp = await self.http_get(
            url,
            headers=self.ios_headers,
            allow_redirects=True,
            timeout=timeout,
            retries=1,
        )

        if resp.status_code != 200:
            raise ParseException(f"页面请求失败 Status: {resp.status_code}")

        final_resp_url = str(getattr(resp, "url", "") or "")
        if self._is_live_url(final_resp_url):
            raise SkipParseException()

        return resp

    async def _race_parse_video(self, urls: list[str], vid: str):
        """
        多域名并发竞速解析：同时向所有候选分享域名发起抓取，
        谁先成功就用谁，立即取消其余在途请求。

        这是抖音解析提速的关键点：旧实现是串行 for 循环逐个 await，
        m.douyin 一旦慢/失败就要等满单域名超时(8s)才试下一个，最坏
        3 个域名串行可累计 ~24s。改为并发后总耗时≈最快可用域名的单次耗时。

        语义保持与原串行版本一致：
        - 任一域名抛 SkipParseException(直播等) → 立即上抛，不再等其它；
        - SSR 数据不可用且没有明确 ParseException → 汇总后只调用一次 detail API；
        - 明确解析错误优先保留，其余全部失败交由上层走原有 ytdlp 兜底。
        """
        urls = [u for u in urls if u]
        if not urls:
            raise ParseException("没有可用的抖音解析域名")

        _start = time.monotonic()

        tasks = [
            asyncio.create_task(self._parse_video_ssr(url, vid), name=f"douyin_parse:{url}")
            for url in urls
        ]
        pending = set(tasks)
        last_err: Exception | None = None
        ssr_unavailable = False
        terminal_err: ParseException | None = None
        result = None

        try:
            while pending:
                done, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    try:
                        result = task.result()
                    except SkipParseException:
                        # 直播等场景：语义上应直接跳过，不再尝试其它域名。
                        raise
                    except _SSRDataError:
                        ssr_unavailable = True
                        continue
                    except ParseException as e:
                        terminal_err = e
                        last_err = e
                        continue
                    except Exception as e:
                        last_err = e
                        continue

                    if result is not None:
                        logger.debug(
                            f"[Douyin][计时] 并发解析成功 {task.get_name()} "
                            f"/ {time.monotonic() - _start:.2f}s"
                        )
                        return result
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            # 回收已取消任务，避免 "Task was destroyed but it is pending" 噪声。
            await asyncio.gather(*tasks, return_exceptions=True)

        logger.debug(
            f"[Douyin][计时] 并发解析全部失败 / {time.monotonic() - _start:.2f}s"
        )
        if terminal_err is not None:
            raise terminal_err
        if ssr_unavailable:
            return await self._parse_via_detail_api(vid)
        if last_err:
            raise last_err
        raise ParseException("抖音多域名解析均失败")

    async def _parse_video_ssr(self, url: str, vid: str):
        resp = await self._fetch_router_resp(url)
        return await self._process_router_resp(resp, vid)

    async def parse_video(self, url: str, vid: str):
        try:
            return await self._parse_video_ssr(url, vid)
        except _SSRDataError:
            logger.debug(f"[Douyin] SSR 数据无效，回退 detail API: {vid}")
            return await self._parse_via_detail_api(vid)

    async def _parse_via_detail_api(self, vid: str):
        """
        抖音分享页 SSR 改版后不再内嵌 aweme 数据，回退到 detail API。
        需要 PC UA + Referer + Cookie。

        图文作品(notes)在默认参数下会被 filter_reason="images_base" 过滤，
        加 aid=6383 可绕过该过滤，返回完整图文数据。
        """
        if not self.cookies:
            raise ParseException("detail API 需要 cookie，但未配置 douyin_ck")

        base_headers = {
            "User-Agent": self.headers.get("User-Agent", ""),
            "Referer": "https://www.douyin.com/",
            "Cookie": self.cookies,
        }

        # 先用默认参数；图文被过滤时带 aid=6383 重试
        for params in (
            {"aweme_id": vid},
            {"aweme_id": vid, "aid": "6383"},
        ):
            resp = await self.http_get(
                "https://www.douyin.com/aweme/v1/web/aweme/detail/",
                params=params,
                headers=base_headers,
                allow_redirects=True,
                timeout=10,
                retries=1,
            )

            if resp.status_code in (401, 403, 404, 410):
                raise ParseException(f"detail API 请求失败 Status: {resp.status_code}")
            if resp.status_code != 200:
                continue

            try:
                data = msgspec.json.decode(resp.text)
            except Exception as e:
                raise ParseException(f"detail API JSON 解析失败: {e}")

            aweme = data.get("aweme_detail") if isinstance(data, dict) else None
            if aweme and isinstance(aweme, dict):
                return await self._build_result_from_aweme(aweme, vid)

            filter_reason = ""
            fd = data.get("filter_detail") if isinstance(data, dict) else None
            if isinstance(fd, dict):
                filter_reason = fd.get("filter_reason") or ""

            if "images" not in filter_reason:
                # 不是图文过滤导致的空，没必要再试 aid=6383
                raise ParseException("detail API 未返回 aweme_detail")

        raise ParseException("detail API 未返回 aweme_detail (图文过滤已绕过仍为空)")

    async def _process_router_resp(self, resp, vid: str):
        from .video import recursive_collect_videos

        try:
            raw_data = msgspec.json.decode(extract_router_data_json_str(resp.text))
        except (ValueError, msgspec.DecodeError) as e:
            raise _SSRDataError("SSR 数据无效") from e
        targets = recursive_collect_videos(raw_data, prefer_vid=vid, limit=50)
        if not targets:
            raise _SSRDataError("未找到 aweme 数据")

        aweme = pick_primary_aweme(targets, vid)
        try:
            return await self._build_result_from_aweme(aweme, vid)
        except msgspec.ValidationError as e:
            raise _SSRDataError("SSR aweme 结构无效") from e

    def _gallery_contents(self, aweme: dict, headers: dict):
        post = aweme.get("image_post_info")
        post = post if isinstance(post, dict) else {}
        items = (
            post.get("images")
            or post.get("image_list")
            or aweme.get("images")
            or aweme.get("image_list")
            or aweme.get("image_infos")
            or []
        )
        contents = []
        seen = set()
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            still = next(
                (
                    url
                    for key in (
                        "url_list",
                        "origin_image",
                        "display_image",
                        "download_url_list",
                    )
                    if (url := first_media_url(item.get(key)))
                ),
                None,
            )
            preference = codec_preference(self.config)
            motion = motion_url(item.get("video"), preference) or motion_url(item, preference)
            if not still and isinstance(item.get("video"), dict):
                still = first_media_url(item["video"].get("cover"))
            key = ("live" if motion else "image", motion or still)
            if not key[1] or key in seen:
                continue
            seen.add(key)
            if motion and _is_video_slide(item):
                # 图文作品里的「视频幻灯片」（clip_type=4，时长通常十几秒）是一段
                # 独立短视频，不是实况图。slidesinfo 接口会给出完整 video 对象，
                # 但 SSR 回流数据会把它剥掉；这里必须按视频交付，否则会被
                # live_photo() 压成封面静图，看起来像"视频被解析成图片"。
                cover = first_media_url((item.get("video") or {}).get("cover"))
                contents.append(
                    self.create_video_content(
                        motion,
                        cover_url=cover,
                        duration=_slide_duration(item) / 1000.0,
                        ext_headers=headers,
                    )
                )
            elif motion:
                contents.append(live_photo(self, motion, still, headers=headers))
            elif still:
                contents.extend(
                    self._create_image_contents_with_headers([still], headers)
                )
        return contents

    async def _download_video_candidates(self, aweme: dict, vid: str, headers: dict):
        try:
            async with asyncio.timeout(VIDEO_DOWNLOAD_TIMEOUT_SECONDS):
                return await self._download_video_sources(aweme, vid, headers)
        except TimeoutError as exc:
            raise DownloadException("抖音视频候选下载超时") from exc

    async def _download_video_sources(self, aweme: dict, vid: str, headers: dict):
        last_error = None
        attempted = set()
        for source_round in range(2):
            for url in video_urls(aweme.get("video"), codec_preference(self.config)):
                if url in attempted:
                    continue
                attempted.add(url)
                try:
                    return await self.downloader.download_video(
                        url, video_name=f"douyin_{vid}.mp4",
                        ext_headers={**headers, "Referer": "https://www.douyin.com/"},
                    )
                except DownloadLimitException:
                    raise
                except DownloadException as exc:
                    last_error = exc
            if source_round == 0:
                try:
                    fresh = await self._fetch_video_browser(vid)
                except (ParseException, DownloadException) as exc:
                    raise last_error or DownloadException("抖音官网未返回可用的视频地址") from exc
                if (not isinstance(fresh, dict)
                        or str(fresh.get("aweme_id") or fresh.get("awemeId")) != vid
                        or fresh.get("images") or fresh.get("image_post_info")
                        or not video_urls(fresh.get("video"), codec_preference(self.config))):
                    raise DownloadException("抖音官网视频详情与原作品不一致")
                aweme = fresh
                # Logged-out frontend media needs Referer, not the user's account cookie.
                headers = {key: value for key, value in headers.items() if key.lower() != "cookie"}
        raise last_error or DownloadException("未找到可用的抖音视频地址")

    async def _fetch_video_browser(self, vid: str, *, timeout: float = 25):
        from .media import capture_video_aweme
        return await capture_video_aweme(self.render_service, self._article_browser_limit, vid, timeout=timeout)

    async def _build_result_from_aweme(self, aweme: dict, vid: str, *, media_headers=None):
        """从单个 aweme dict 构建 ParseResult，SSR 与 detail API 共用。"""
        from .video import VideoData

        meta = msgspec.convert(aweme, VideoData)
        if meta.id and vid and str(meta.id) != str(vid):
            raise ParseException("抖音视频详情ID与请求作品ID不一致")

        headers = media_headers or self.ios_headers
        contents = []
        video_url = preferred_motion_url(
            aweme.get("video"), codec_preference(self.config)
        ) or meta.video_url
        gallery = self._gallery_contents(aweme, headers)
        image_urls = meta.image_urls or extract_static_image_urls_deep(aweme)

        if gallery:
            contents.extend(gallery)

        elif video_url and self._is_video_like_url(video_url):
            task = asyncio.create_task(
                self._download_video_candidates(aweme, meta.id or vid, headers),
                name=f"douyin_video_candidates | {meta.id or vid}",
            )
            contents.append(
                self.create_video_content(
                    task,
                    None,
                    meta.video.duration if meta.video else 0,
                )
            )

        elif image_urls:
            contents.extend(
                self._create_image_contents_with_headers(
                    image_urls,
                    headers,
                )
            )

        author = self.create_author(
            meta.author.nickname,
            meta.avatar_url,
            ext_headers=headers,
        )
        comment_cover = meta.cover_url or (image_urls[0] if image_urls else None)
        extra = self._comment_extra(
            meta.id or vid,
            title=meta.desc,
            cover=comment_cover,
            owner=aweme.get("author") if isinstance(aweme, dict) else None,
        )
        delivery = None
        if any(isinstance(item, DynamicContent) for item in contents):
            delivery = ordered_media_plan(contents)
            extra["native_delivery"] = True
        # 图文与视频都出正文卡：媒体本身直发/进投递计划，
        # 卡片作为「头图 + 正文」与评论区一起进合并转发。
        # 抖音配图不是交错正文，原图已由 contents 独立投递。
        # 封面可能是另一个资产，不能依赖封面/原图 ID 相同来去重。
        extra = build_card_extra(
            [("text", meta.desc or "")],
            cover=comment_cover,
            is_video=bool(meta.video_url),
            extra=extra,
        )
        # 图文作品里既有静图又有视频幻灯片时属于「混合媒体作品」：正文卡是内容卡，
        # 不是纯视频的评论卡；原图也必须保留，不能被投递层以
        # "视频预览自带封面，别重发原图"为由整批丢弃。
        # 标记语义与微博 mixed_post_body_card 完全一致，共用同一条投递链路。
        if any(isinstance(item, (ImageContent, GraphicsContent)) for item in contents) and any(
            isinstance(item, (VideoContent, DynamicContent)) for item in contents
        ):
            extra["mixed_post_body_card"] = True
        # 卡片署名行：头像 + 发布日期（抖音接口不返回归属地）
        extra = apply_author_block(
            extra,
            avatar=meta.avatar_url,
            timestamp=meta.create_time,
        )
        # 抖音正文表情是 `[开心]` 这类 token，浅色面板目录只在评论链路里加载过；
        # 这里按需挂一次，卡片渲染才能把 token 换成官方表情图，取不到就原样保留。
        description = str(meta.desc or "")
        if description and "[" in description:
            emotes = await load_platform_emotes(self, "douyin")
            selected = select_text_emotes(description, "douyin", emotes)
            if selected:
                extra["card_emotes"] = selected
        return self.result(
            title=meta.desc,
            author=author,
            contents=contents,
            delivery=delivery,
            timestamp=meta.create_time,
            url=f"https://www.douyin.com/video/{meta.id or vid}",
            extra=extra,
        )

    async def parse_slides(self, video_id: str):
        resp = await self.http_get(
            "https://www.iesdouyin.com/web/api/v2/aweme/slidesinfo/",
            params={"aweme_ids": f"[{video_id}]", "request_source": "200"},
            headers=self.android_headers,
            allow_redirects=True,
            timeout=10,
            retries=1,
        )
        if resp.status_code >= 400:
            raise ParseException(f"API Error: {resp.status_code}")
        payload = msgspec.json.decode(resp.content)
        details = payload.get("aweme_details") if isinstance(payload, dict) else None
        if not details or not isinstance(details[0], dict):
            raise ParseException("图集数据为空")
        result = await self._build_result_from_aweme(
            details[0], video_id, media_headers=self.android_headers
        )
        result.url = f"https://www.douyin.com/note/{video_id}"
        return result

    async def _fetch_slides_aweme(self, video_id: str) -> dict | None:
        """取 slidesinfo 里的 aweme（失败返回 None，调用方按原结果继续）。"""
        try:
            resp = await self.http_get(
                "https://www.iesdouyin.com/web/api/v2/aweme/slidesinfo/",
                params={"aweme_ids": f"[{video_id}]", "request_source": "200"},
                headers=self.android_headers,
                allow_redirects=True,
                timeout=10,
                retries=1,
            )
        except Exception as exc:  # 网络问题不应影响已经解析成功的结果
            logger.debug(f"[Douyin] slidesinfo 请求失败 {video_id}: {exc}")
            return None
        if resp.status_code >= 400:
            logger.debug(f"[Douyin] slidesinfo 状态异常 {video_id}: {resp.status_code}")
            return None
        try:
            payload = msgspec.json.decode(resp.content)
        except Exception:
            return None
        details = payload.get("aweme_details") if isinstance(payload, dict) else None
        if not details or not isinstance(details[0], dict):
            return None
        return details[0]

    @staticmethod
    def _has_video_slide(aweme: dict) -> bool:
        if not isinstance(aweme, dict):
            return False
        post = aweme.get("image_post_info")
        post = post if isinstance(post, dict) else {}
        items = (
            post.get("images")
            or post.get("image_list")
            or aweme.get("images")
            or aweme.get("image_list")
            or aweme.get("image_infos")
            or []
        )
        return any(_is_video_slide(item) for item in items if isinstance(item, dict))

    async def _enrich_gallery_video_slides(self, result, vid: str):
        """图文作品的 SSR 回流数据会剥掉视频幻灯片的 video 对象。

        `https://www.douyin.com/note/<id>` 这类地址不会走 parse_slides，
        拿到的是降级后的 SSR 数据：视频幻灯片只留下封面静图，
        用户看到的结果就是"本该是视频的被解析成了图片"。
        slidesinfo 接口保留完整 video 对象，这里按需补一次：
        仅当结果里没有视频、且有图片时才请求，避免给纯视频作品多打一次请求。
        """
        if result is None or getattr(result, "has_video", False):
            return result
        images = [
            content
            for content in getattr(result, "contents", []) or []
            if isinstance(content, ImageContent)
        ]
        if not images:
            return result
        aweme = await self._fetch_slides_aweme(vid)
        if not aweme or not self._has_video_slide(aweme):
            return result
        try:
            enriched = await self._build_result_from_aweme(
                aweme, vid, media_headers=self.android_headers
            )
        except Exception as exc:
            logger.debug(f"[Douyin] slidesinfo 结果构建失败 {vid}: {exc}")
            return result
        if not getattr(enriched, "has_video", False):
            return result
        logger.debug(f"[Douyin] 已用 slidesinfo 补回视频幻灯片: {vid}")
        enriched.url = result.url or f"https://www.douyin.com/note/{vid}"
        return enriched

    async def _parse_with_ytdlp(self, vid: str):
        if not self.cookies:
            raise ParseException("未配置抖音 cookie (douyin_ck)")

        url = f"https://www.douyin.com/video/{vid}"
        cookiefile = self._cookiefile

        try:
            info = await self.downloader.ytdlp_extract_info(url, cookiefile)
        except Exception as e:
            if self._looks_like_daily_share_url(
                self.source_text
            ) and self._is_fresh_cookies_error(e):
                return self._unsupported_daily_result()
            raise

        contents = []

        if info.duration:
            task = self.downloader.download_video(
                url,
                use_ytdlp=True,
                video_name=f"douyin_{vid}.mp4",
                cookiefile=cookiefile,
            )
            contents.append(
                self.create_video_content(
                    task,
                    None,
                    info.duration,
                )
            )

        title = info.title or "抖音视频"
        author_name = info.uploader or "抖音用户"
        author = self.create_author(author_name)
        extra = self._comment_extra(
            vid,
            title=title,
            cover=info.thumbnail,
            owner={"nickname": author_name},
        )
        return self.result(
            title=title,
            text=info.description or "",
            author=author,
            contents=contents,
            timestamp=info.timestamp,
            url=url,
            extra=extra,
        )
