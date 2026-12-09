"""Douyin-local candidate collection; preserve source queries and declared codecs."""
import asyncio
import json
from urllib.parse import parse_qs, urlsplit, urlunsplit

from ...exception import DownloadException

from ..gallery import _source_codec
from ...video_codec import normalize_codec

VIDEO_CAPTURE_CLEANUP_TIMEOUT_SECONDS = 5


def _urls(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _urls(item)
    elif isinstance(value, dict):
        for key in ('url_list', 'urlList', 'url', 'src', 'master_url', 'masterUrl',
                    'backup_url', 'backupUrl', 'backup_urls', 'backupUrls'):
            if key in value:
                yield from _urls(value[key])


def video_urls(video: object, preference: str) -> list[str]:
    if not isinstance(video, dict):
        return []
    sources = [(video.get('play_addr'), _source_codec(video)),
               (video.get('play_addr_h264'), 'avc'), (video.get('play_addr_265'), 'hevc')]
    sources.extend((video.get(key), '')
                   for key in ('download_addr', 'video_play_addr', 'play_addr_256'))
    streams = video.get('stream')
    if isinstance(streams, dict):
        sources.extend((streams.get(key), normalize_codec(key)) for key in ('h264', 'h265', 'h266', 'av1'))
    rates = video.get('bit_rate')
    for rate in rates if isinstance(rates, list) else []:
        if isinstance(rate, dict):
            sources.append((rate.get('play_addr'), _source_codec(rate)))
    rows = []
    for address, codec in sources:
        evidence = _source_codec(address) if isinstance(address, dict) else ''
        for url in _urls(address):
            try:
                parsed = urlsplit(url)
                if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
                    continue
                # Only the known playback path is normalized; signed query text is untouched.
                path = parsed.path.replace('/aweme/v1/playwm/', '/aweme/v1/play/')
                rows.append((urlunsplit(parsed._replace(path=path)), evidence or codec))
            except ValueError:
                continue
    if preference in ('avc', 'hevc') and any(codec == preference for _, codec in rows):
        rows = [(url, codec) for url, codec in rows if codec == preference]
    return list(dict.fromkeys(url for url, _ in rows))[:8]


async def capture_video_aweme(render_service, limiter, vid: str, *, timeout: float = 25) -> dict:
    """Observe the normal logged-out frontend; only exact-ID official JSON is accepted."""
    if not vid.isdigit() or not 6 <= len(vid) <= 22:
        raise DownloadException("无效的抖音作品ID")
    domains = ('douyin.com', 'douyinstatic.com', 'douyinpic.com', 'byteimg.com',
               'ibytedtos.com', 'pstatp.com', 'bytegoofy.com', 'snssdk.com',
               'bytedance.com', 'bytedance.net', 'bytetcc.com', 'bytednsdoc.com')
    context = page = None
    tasks = set()
    future = asyncio.get_running_loop().create_future()
    async def route(request_route):
        request = request_route.request
        try:
            p = urlsplit(request.url)
            host = (p.hostname or '').lower()
            allowed = (p.scheme == 'https' and p.port in (None, 443)
                       and not p.username and not p.password
                       and any(host == d or host.endswith('.' + d) for d in domains)
                       and request.method in ('GET', 'HEAD', 'OPTIONS')
                       and '/set/user/settings' not in p.path
                       and getattr(request, 'resource_type', '') != 'media')
        except ValueError:
            allowed = False
        await (request_route.continue_() if allowed else request_route.abort())
    async def capture(response):
        try:
            declared = response.headers.get('content-length') or response.headers.get('Content-Length')
            if declared and int(declared) > 2 * 1024 * 1024:
                return
            body = await response.body()
            if len(body) > 2 * 1024 * 1024:
                return
            data = json.loads(body)
            aweme = data.get('aweme_detail')
            if (data.get('status_code') != 0 or not isinstance(aweme, dict)
                    or str(aweme.get('aweme_id') or aweme.get('awemeId')) != vid
                    or aweme.get('images') or aweme.get('image_post_info')
                    or not video_urls(aweme.get('video'), 'auto')):
                return
            if not future.done():
                future.set_result(aweme)
        except Exception:
            return
    def on_response(response):
        if future.done() or len(tasks) >= 4:
            return
        try:
            p = urlsplit(response.url)
            q = parse_qs(p.query, max_num_fields=100)
            if (response.status != 200 or p.scheme != 'https' or p.hostname != 'www.douyin.com'
                    or p.port not in (None, 443) or p.username or p.password
                    or p.path != '/aweme/v1/web/aweme/detail/' or q.get('aweme_id') != [vid]):
                return
        except ValueError:
            return
        task = asyncio.create_task(capture(response))
        tasks.add(task)
        task.add_done_callback(tasks.discard)
    try:
        async with asyncio.timeout(timeout):
            async with limiter:
                browser = await render_service.get_browser()
                context = await browser.new_context(locale='zh-CN', service_workers='block')
                await context.route('**/*', route)
                page = await context.new_page()
                page.on('response', on_response)
                await page.goto(f'https://www.douyin.com/video/{vid}', wait_until='domcontentloaded', timeout=15000)
                return await future
    except TimeoutError as exc:
        raise DownloadException("抖音官网未及时返回同作品视频详情") from exc
    except Exception as exc:
        raise DownloadException("抖音官网视频详情获取失败") from exc
    finally:
        if page is not None:
            page.remove_listener('response', on_response)
        for task in tuple(tasks):
            task.cancel()
        try:
            async with asyncio.timeout(VIDEO_CAPTURE_CLEANUP_TIMEOUT_SECONDS):
                if tasks:
                    await asyncio.gather(*tuple(tasks), return_exceptions=True)
                if context is not None:
                    await context.close()
        except TimeoutError:
            pass
