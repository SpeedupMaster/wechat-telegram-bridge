"""Mini App link reader & in-place redirect routes (Xiaohongshu, Douyin, Bilibili, general links)."""
from __future__ import annotations

import asyncio
import logging
import secrets
from urllib.parse import quote, urlsplit

from aiohttp import web

from .. import article as articles
from .. import bilibili, douyin, xhs
from ..formatting import MEDIA_REASONS
from ..wechat import WeChatError
from .auth import READER_PREFIX, _ARTICLE_ID_RE

log = logging.getLogger(__name__)

# Telegram's own links already open natively; sending them through the Mini App would only get in the way.
_NATIVE_HOSTS = ("t.me", "telegram.me", "telegram.dog", "telegram.org")
MAX_LINK_LEN = 4096


def _is_plain_link(url: str | None) -> bool:
    url = (url or "").strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host or len(url) > MAX_LINK_LEN or any(c.isspace() for c in url):
        return False
    return not any(host == d or host.endswith("." + d) for d in _NATIVE_HOSTS)


class ReaderWebMixin:
    """Mini App article/video reader and redirector routes mixed into `WebApp`."""

    def reader_kind(self, url: str | None) -> str | None:
        """How the Mini App shows a link: "fetch" (note / embedded video, resolved ahead of time), "link" (any
        other web page, Official Account articles included, opened in place), or None (not through the Mini App)."""
        cfg = self.bridge.cfg.bridge
        if (cfg.xhs_reader and xhs.is_note_url(url) or cfg.douyin_reader and douyin.is_video_url(url)
                or cfg.bilibili_reader and bilibili.is_video_url(url)):
            return "fetch"
        if cfg.links_in_app and _is_plain_link(url):
            return "link"
        return None

    def article_link(self, url: str | None, *, message_id: str | None = None) -> str | None:
        """t.me Mini App link for a link card's button (None = keep the plain URL)."""
        kind = self.reader_kind(url) if self.app_name else None
        is_daemon_oa = bool(
            self.app_name
            and message_id
            and self.bridge.cfg.bridge.article_reader
            and articles.is_oa_article_url(url)
        )
        me = getattr(self.bridge, "bot_me", None)
        if (kind is None and not is_daemon_oa) or not (me and me.username):
            return None
        # other pages (and OA URLs) keep their exact URL; site readers use the canonical https form
        key = articles.normalize_url(url) if kind == "fetch" else url.strip()
        aid = self.bridge.store.article_id(key, wx_msg_id=str(message_id or ""))
        if kind == "fetch":  # share tokens expire; resolve while the card is fresh
            self._prefetch(key)
        return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={READER_PREFIX}{aid}"

    def _prefetch(self, url: str) -> None:
        """Load a note while its share link's xsec_token is still fresh; the result lands in the cache."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if self.article_cache.get(url) is None and url not in self._article_fetches:
            self._spawn(self._load_article(url))

    async def _read(self, request: web.Request) -> web.Response:
        retry = request.query.get("retry", "") in ("1", "true", "yes")
        return await self._reader_response(request.match_info["aid"], force_refresh=retry)

    async def _reader_response(self, aid: str, *, force_refresh: bool = False) -> web.Response:
        url = self.bridge.store.article_url(aid) if _ARTICLE_ID_RE.fullmatch(aid) else None
        nonce = secrets.token_urlsafe(12)
        status = 200
        if url is None:
            page = articles.render_page(None, error="文章链接已失效", nonce=nonce)
            status = 404
        elif (
            articles.is_oa_article_url(url)
            and self.bridge.cfg.bridge.article_reader
            and (wx_msg_id := self.bridge.store.article_message_id(aid))
        ):
            retry_url = f"{self.prefix}/read/{aid}?retry=1"
            result = await self._load_oa_article(url, wx_msg_id, force_refresh=force_refresh)
            if isinstance(result, articles.Article):
                page = articles.render_page(result, nonce=nonce, retry_url=retry_url)
            elif result.fallback_original:
                page = articles.render_redirect_page(url, reason=str(result), retry_url=retry_url, nonce=nonce)
                status = 200
            else:
                page = articles.render_page(None, error=str(result), source_url=url,
                                            nonce=nonce, retry_url=retry_url)
                status = 502
        elif self.reader_kind(url) in ("link", None):  # nothing to render: open the page itself, in place
            page = articles.render_redirect_page(url, reason="正在打开链接…", nonce=nonce, open_label="立即打开")
        else:
            retry_url = f"{self.prefix}/read/{aid}?retry=1"
            result = await self._load_article(url, force_refresh=force_refresh)
            if isinstance(result, articles.Article):
                # embedded videos hand over to the official player page; everything else is rendered here
                page = douyin.render_player(result, nonce=nonce) or bilibili.render_player(result, nonce=nonce)
                if page is None:
                    page = articles.render_page(result, nonce=nonce, retry_url=retry_url)
            elif result.fallback_original:
                page = articles.render_redirect_page(url, reason=str(result), retry_url=retry_url, nonce=nonce)
                status = 200
            else:
                page = articles.render_page(None, error=str(result), source_url=url,
                                            nonce=nonce, retry_url=retry_url)
                status = 502
        return web.Response(
            text=page, status=status, content_type="text/html", charset="utf-8",
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
                     "Content-Security-Policy": (
                         "default-src 'none'; img-src https: data:; media-src https:; font-src https: data:; "
                         f"frame-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'; "
                         "base-uri 'none'; form-action 'none'")},
        )

    async def _load_article(self, url: str, *, force_refresh: bool = False) -> articles.Article | articles.ArticleError:
        if force_refresh:
            self.article_cache.delete(url)
            self.bridge.store.delete_cached_article(url)
        else:
            cached = self.article_cache.get(url)
            if cached is not None:
                return cached
            stored = self.bridge.store.get_cached_article(url)
            if stored is not None:
                art = articles.Article(
                    url=stored["url"], title=stored["title"], account=stored["account"],
                    author=stored["author"], published=stored["published"], cover=stored["cover"],
                    description=stored["description"], content=stored["content"],
                )
                self.article_cache.put(url, art)
                return art
        task = self._article_fetches.get(url)
        if task is None:  # one download per article even if the button is tapped repeatedly
            task = asyncio.create_task(self._fetch_article(url))
            self._article_fetches[url] = task
            task.add_done_callback(lambda _t: self._article_fetches.pop(url, None))
        return await asyncio.shield(task)  # a closed page must not cancel the shared download

    async def _fetch_article(self, url: str) -> articles.Article | articles.ArticleError:
        try:
            with articles.use_fetcher(self.article_fetcher):
                result: articles.Article | articles.ArticleError = await articles.fetch_article(url)
        except articles.ArticleError as e:
            log.info("Reader could not load %s: [%s] %s", url, e.code, e)
            result = e
        except Exception as e:
            log.exception("Reader fetch of %s failed", url)
            result = articles.ArticleError(f"加载失败（{type(e).__name__}）")
        self.article_cache.put(url, result)
        if isinstance(result, articles.Article):
            self.bridge.store.save_cached_article(url, {
                "url": result.url, "title": result.title, "account": result.account,
                "author": result.author, "published": result.published, "cover": result.cover,
                "description": result.description, "content": result.content,
            })
        return result

    async def _load_oa_article(
        self, url: str, wx_msg_id: str, *, force_refresh: bool = False,
    ) -> articles.Article | articles.ArticleError:
        """Load a WeChat Official Account article via `agent-wechat` (`GET /messages/{id}/article`, >= 4.2.0)."""
        if force_refresh:
            self.article_cache.delete(url)
            self.bridge.store.delete_cached_article(url)
        else:
            cached = self.article_cache.get(url)
            if cached is not None:
                return cached
            stored = self.bridge.store.get_cached_article(url)
            if stored is not None:
                art = articles.Article(
                    url=stored["url"], title=stored["title"], account=stored["account"],
                    author=stored["author"], published=stored["published"], cover=stored["cover"],
                    description=stored["description"], content=stored["content"],
                )
                self.article_cache.put(url, art)
                return art
        task = self._article_fetches.get(url)
        if task is None:
            task = asyncio.create_task(self._fetch_oa_article(url, wx_msg_id))
            self._article_fetches[url] = task
            task.add_done_callback(lambda _t: self._article_fetches.pop(url, None))
        return await asyncio.shield(task)

    async def _fetch_oa_article(self, url: str, wx_msg_id: str) -> articles.Article | articles.ArticleError:
        if not getattr(self.bridge, "wx_ready", False):
            return articles.ArticleError("微信尚未登录，正在打开原文…", code="auth_required", fallback_original=True)
        try:
            payload = await self.bridge.wx.message_article(wx_msg_id)
            art = articles.article_from_daemon_payload(payload, fallback_url=url)
            if not art.content:
                result: articles.Article | articles.ArticleError = articles.ArticleError(
                    "正文为空，正在打开原文…", code="empty_article", fallback_original=True,
                )
            else:
                result = art
        except WeChatError as e:
            reason = MEDIA_REASONS.get(e.code) or "暂无法加载文章正文"
            log.info("Daemon OA article fetch failed for %s (%s): %s", wx_msg_id, url, e.code)
            result = articles.ArticleError(f"{reason}，正在打开原文…", code=e.code, fallback_original=True)
        except Exception as e:
            log.exception("Daemon OA article fetch failed for %s (%s)", wx_msg_id, url)
            result = articles.ArticleError(f"读取失败（{type(e).__name__}），正在打开原文…", fallback_original=True)
        self.article_cache.put(url, result)
        if isinstance(result, articles.Article):
            self.bridge.store.save_cached_article(url, {
                "url": result.url, "title": result.title, "account": result.account,
                "author": result.author, "published": result.published, "cover": result.cover,
                "description": result.description, "content": result.content,
            })
        return result
