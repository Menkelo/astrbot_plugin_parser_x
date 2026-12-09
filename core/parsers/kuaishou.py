import asyncio
import re
from random import choice
from typing import ClassVar, TypeAlias
from urllib.parse import parse_qs, urlsplit

import msgspec
from astrbot.api import logger
from astrbot.core.config.astrbot_config import AstrBotConfig
from msgspec import Struct, field

from ..card_flow import apply_author_block, build_card_extra
from ..comment_settings import CommentSettings
from ..nonwork_guard import is_nonwork_url
from .kuaishou_comment import KuaishouCommentFeed
from ..data import Platform, VideoContent
from ..download import Downloader
from .base import BaseParser, ParseException, SkipParseException, handle


class KuaiShouParser(BaseParser):
    platform: ClassVar[Platform] = Platform(name="kuaishou", display_name="快手")

    def __init__(self, config: AstrBotConfig, downloader: Downloader):
        super().__init__(config, downloader)
        self.comment_settings = CommentSettings.from_config(config, "kuaishou")
        cookies = config.get("cookies", {})
        cookie = cookies.get("kuaishou_cookie", "") if isinstance(cookies, dict) else ""
        self.kuaishou_cookie = cookie.strip() if isinstance(cookie, str) else ""
        self.comment_feed = KuaishouCommentFeed(self)
        self.ios_headers.update(
            {
                "Referer": "https://v.kuaishou.com/",
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 13_2_3 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/13.0.3 Mobile/15E148 Safari/604.1",
            }
        )

    @staticmethod
    def _is_live_url(url: str | None) -> bool:
        u = (url or "").lower()
        return any(
            key in u
            for key in (
                "live.kuaishou.com",
                "/live/",
                "/fw/live/",
                "livestream",
            )
        )

    def _source_mentions_live(self) -> bool:
        text = self.source_text or ""
        low = text.lower()
        return any(
            key in text
            for key in (
                "正在直播",
                "直接观看直播",
                "观看直播",
                "直播很精彩",
                "来看直播",
            )
        ) or any(
            key in low
            for key in (
                "live.kuaishou.com",
                "/live/",
                "livestream",
            )
        )

    @handle("v.kuaishou", r"v\.kuaishou\.com/[A-Za-z\d._?%&+\-=/#]+")
    @handle("kuaishou", r"(?:www\.)?kuaishou\.com/[A-Za-z\d._?%&+\-=/#]+")
    @handle("chenzhongtech", r"(?:v\.m\.)?chenzhongtech\.com/fw/[A-Za-z\d._?%&+\-=/#]+")
    async def _parse_v_kuaishou(self, searched: re.Match[str]):
        url = f"https://{searched.group(0)}"

        if is_nonwork_url(url) or self._is_live_url(url) or self._source_mentions_live():
            raise SkipParseException()

        real_url = None
        last_err = None

        for i in range(3):
            try:
                resp = await self.client.get(
                    url, headers=self.ios_headers, allow_redirects=False, timeout=30
                )
                if resp.status_code in (301, 302):
                    real_url = resp.headers.get("Location")
                else:
                    real_url = str(resp.url)

                if real_url:
                    break
            except Exception as e:
                last_err = e
                logger.debug(f"[快手] 获取重定向失败 (尝试 {i + 1}/3): {e}")
                await asyncio.sleep(1)

        if not real_url:
            raise ParseException(f"获取重定向失败: {last_err}")

        if is_nonwork_url(real_url) or self._is_live_url(real_url):
            raise SkipParseException()

        real_url = real_url.replace("/fw/long-video/", "/fw/photo/")
        logger.debug(f"[快手] 目标页面: {real_url}")

        response_text = ""
        try:
            resp = await self.client.get(real_url, headers=self.ios_headers, timeout=30)
            if resp.status_code >= 400:
                raise ParseException(f"获取页面失败 {resp.status_code}")
            response_text = resp.text
        except Exception as e:
            raise ParseException(f"网络请求失败: {e}")

        try:
            pattern = r"window\.INIT_STATE\s*=\s*(.*?)</script>"
            matched = re.search(pattern, response_text)
            if matched:
                json_str = matched.group(1).strip()
                init_state = msgspec.json.decode(json_str, type=KuaishouInitState)
                photo = next(
                    (d.photo for d in init_state.values() if d.photo is not None), None
                )
                if photo:
                    return self._build_result_from_photo(photo, real_url)
        except Exception as e:
            logger.debug(f"[快手] INIT_STATE 解析失败: {e}，尝试正则提取")

        video_url = None
        if match := re.search(r'"srcNoMark":"(https?://[^"]+)"', response_text):
            video_url = match.group(1).encode("utf-8").decode("unicode_escape")
        elif match := re.search(r'"src":"(https?://[^"]+)"', response_text):
            video_url = match.group(1).encode("utf-8").decode("unicode_escape")

        if video_url:
            title = "快手视频"
            if match := re.search(r'"caption":"([^"]+)"', response_text):
                try:
                    title = match.group(1).encode("utf-8").decode("unicode_escape")
                except Exception:
                    pass

            author = "快手用户"
            if match := re.search(r'"userName":"([^"]+)"', response_text):
                try:
                    author = match.group(1).encode("utf-8").decode("unicode_escape")
                except Exception:
                    pass

            contents = [
                VideoContent(
                    self.downloader.download_video(
                        video_url, ext_headers=self.ios_headers
                    ),
                    None,  # cover task
                )
            ]

            return self.result(
                title=title,
                author=self.create_author(author),
                contents=contents,
                url=real_url,
                extra=self._comment_extra(self._card_extra_with_author(
                    {"render_text_card": True}, author, None, None
                ), self._photo_id_from_url(real_url)),
            )

        # INFO-level deployments otherwise lose all evidence of an empty/changed
        # upstream page. Never log query strings, cookies or the response body.
        page_url = urlsplit(str(resp.url))
        logger.warning(
            f"[快手] 页面无可用视频: status={resp.status_code} "
            f"host={page_url.hostname} path={page_url.path} bytes={len(resp.content)} "
            f"init_state={'window.INIT_STATE' in response_text}"
        )
        raise ParseException("快手解析失败: 未找到视频信息")

    @staticmethod
    def _photo_id_from_url(url: str | None) -> str:
        parsed = urlsplit(url or "")
        host = parsed.hostname or ""
        # Lite shares resolve to rotating *.m.chenzhongtech.com hosts. Keep
        # the dot boundary; this only extracts an ID, not a comment request host.
        first_party = host in {
            "kuaishou.com", "www.kuaishou.com", "v.kuaishou.com",
            "chenzhongtech.com", "m.chenzhongtech.com",
        } or host.endswith(".m.chenzhongtech.com")
        if parsed.scheme not in {"http", "https"} or not first_party:
            return ""
        if match := re.fullmatch(r"/(?:short-video|fw/photo|fw/long-video)/([A-Za-z0-9_-]+)/?", parsed.path):
            return match.group(1)
        identity = parse_qs(parsed.query).get("photoId", [""])[0]
        return identity if re.fullmatch(r"[A-Za-z0-9_-]+", identity) else ""

    def _comment_extra(self, extra: dict, photo_id: str, owner_id: str = "") -> dict:
        if self.comment_settings.enabled and re.fullmatch(r"[A-Za-z0-9_-]+", photo_id):
            extra["text_card_comment_factory"] = lambda: self.comment_feed.fetch_document(
                photo_id, owner_id=owner_id,
            )
            extra["comment_timeout"] = self.comment_settings.timeout
        return extra

    def _build_result_from_photo(self, photo, url: str | None = None):
        contents = []
        video_url = photo.video_url
        cover_url = photo.cover_url
        photo_image_urls = photo.img_urls
        single_image_url = photo.single_image_url
        if video_url:
            contents.append(
                # BaseParser 已修改，create_video_content 会自动忽略传入的 cover
                self.create_video_content(
                    video_url,
                    cover_url,
                    photo.duration,
                    ext_headers=self.ios_headers,
                )
            )
        if img_urls := photo_image_urls:
            contents.extend(
                self.create_image_contents(img_urls, ext_headers=self.ios_headers)
            )
        elif single_image_url:
            contents.extend(
                self.create_image_contents(
                    [single_image_url], ext_headers=self.ios_headers
                )
            )

        author = self.create_author(
            photo.name, photo.head_url, ext_headers=self.ios_headers
        )
        return self.result(
            title=photo.caption,
            author=author,
            contents=contents,
            timestamp=photo.timestamp // 1000,
            url=url,
            # 快手正文是整块配文、图片附在后面：单图升为头图，多图堆叠则拆图。
            extra=self._comment_extra(self._card_extra_with_author(
                build_card_extra(
                    [
                        ("text", photo.caption or ""),
                        *[
                            ("image", url)
                            for url in (
                                [single_image_url] if single_image_url else []
                            )
                        ],
                    ],
                    cover=cover_url if video_url else None,
                ),
                photo.name,
                photo.head_url,
                photo.timestamp // 1000,
            ), str(photo.id or self._photo_id_from_url(url)) if video_url else "", str(photo.user_id or "")),
        )


    def _card_extra_with_author(
        self,
        extra: dict,
        name: str | None,
        avatar: str | None,
        timestamp: object,
        location: str | None = None,
    ) -> dict:
        """给正文卡补上署名行（头像 + 发布日 + 归属地），全平台同一套。"""

        return apply_author_block(
            extra, avatar=avatar, timestamp=timestamp, location=location
        )


class CdnUrl(Struct):
    cdn: str
    url: str | None = None


class Atlas(Struct):
    music_cdn_list: list[CdnUrl] = field(name="musicCdnList", default_factory=list)
    cdn_list: list[CdnUrl] = field(name="cdnList", default_factory=list)
    size: list[dict] = field(name="size", default_factory=list)
    img_route_list: list[str] = field(name="list", default_factory=list)

    @property
    def img_urls(self):
        if len(self.cdn_list) == 0 or len(self.img_route_list) == 0:
            return []
        cdn = choice(self.cdn_list).cdn
        return [f"https://{cdn}/{url}" for url in self.img_route_list]


class ExtParams(Struct):
    atlas: Atlas = field(default_factory=Atlas)


class Photo(Struct):
    caption: str
    timestamp: int
    duration: int = 0
    id: str | int | None = None
    user_id: str | int | None = field(default=None, name="userId")
    user_name: str = field(default="未知用户", name="userName")
    head_url: str | None = field(default=None, name="headUrl")
    cover_urls: list[CdnUrl] = field(name="coverUrls", default_factory=list)
    main_mv_urls: list[CdnUrl] = field(name="mainMvUrls", default_factory=list)
    single_picture: bool = field(default=False, name="singlePicture")
    photo_type: str = field(default="", name="photoType")
    ext_params: ExtParams = field(name="ext_params", default_factory=ExtParams)

    @property
    def name(self) -> str:
        return self.user_name.replace("\u3164", "").strip()

    @property
    def cover_url(self):
        return choice(self.cover_urls).url if len(self.cover_urls) != 0 else None

    @property
    def video_url(self):
        return choice(self.main_mv_urls).url if len(self.main_mv_urls) != 0 else None

    @property
    def img_urls(self):
        return self.ext_params.atlas.img_urls

    @property
    def single_image_url(self):
        if self.single_picture or self.photo_type == "SINGLE_PICTURE":
            return self.cover_url
        return None


class TusjohData(Struct):
    result: int
    photo: Photo | None = None


KuaishouInitState: TypeAlias = dict[str, TusjohData]
