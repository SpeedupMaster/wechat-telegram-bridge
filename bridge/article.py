"""Shared reader plumbing for the Mini App: one fetch session, caches, and the reader / handoff pages.

Site modules (xhs, douyin, bilibili) produce an `Article` via direct fetch; WeChat Official Account articles
are fetched through `agent-wechat` (`GET /messages/{id}/article`, >= 4.2.0) and rendered from Markdown here.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import html
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from .mem import maybe_trim_memory
from .web import load_text

_UNSET = object()
_CurlAsyncSession: Any = _UNSET
_CURL_ERRORS: tuple[type[BaseException], ...] = ()


def _load_curl_cffi() -> tuple[Any, tuple[type[BaseException], ...]]:
    """Lazily import curl_cffi (libcurl-impersonate + BoringSSL) on first reader fetch."""
    global _CurlAsyncSession, _CURL_ERRORS
    if _CurlAsyncSession is _UNSET:
        try:
            from curl_cffi.requests import AsyncSession as _Session
            from curl_cffi.requests.exceptions import CurlError as _CurlBaseError, RequestException as _CurlReqError
            _CurlAsyncSession = _Session
            _CURL_ERRORS = (_CurlBaseError, _CurlReqError)
        except ImportError:  # pragma: no cover
            _CurlAsyncSession = None
            _CURL_ERRORS = ()
    return _CurlAsyncSession, _CURL_ERRORS


MAX_PAGE_BYTES = 12 * 1024 * 1024  # note pages are mostly inline script; several MB is common
FETCH_TIMEOUT = 20.0
MAX_REDIRECTS = 5
MAX_FETCH_CONCURRENCY = 2
SESSION_IDLE_TIMEOUT = 300.0  # close idle curl_cffi / httpx session after 5 min to free TLS/pool buffers
IMPERSONATE_BROWSER = "safari_ios"
USER_AGENT = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
              "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")


class ArticleError(Exception):
    """A user-facing reason why the article could not be shown."""

    def __init__(self, message: str, *, code: str = "error", fallback_original: bool = False):
        super().__init__(message)
        self.code = code
        self.fallback_original = fallback_original


@dataclass
class Article:
    url: str
    title: str
    account: str = ""
    author: str = ""
    published: int = 0
    cover: str = ""
    description: str = ""
    content: str = ""  # sanitized HTML of the article body ("" = show the description + cover only)


def normalize_url(url: str) -> str:
    """https, lowercase host, no fragment: the cache / article-id key for a reader URL."""
    parts = urlsplit(html.unescape(url.strip()))
    return urlunsplit(("https", parts.netloc.lower(), parts.path, parts.query, ""))


def is_oa_article_url(url: str | None) -> bool:
    """True for `mp.weixin.qq.com` Official Account article URLs."""
    raw = (url or "").strip()
    if not raw:
        return False
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and (parts.hostname or "").lower() == "mp.weixin.qq.com"


_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_MD_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_MD_UL_RE = re.compile(r"^\s*[-*+]\s+(.*)$")
_MD_OL_RE = re.compile(r"^\s*\d+\.\s+(.*)$")
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$")
_MD_IMG_ONLY_RE = re.compile(r"^\s*!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)\s*$")
_MD_CODE_SPAN_RE = re.compile(r"`([^`]+)`")
_MD_INLINE_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_MD_INLINE_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_MD_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_MD_STRIKE_RE = re.compile(r"~~(.+?)~~")
_MD_ITALIC_RE = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")


def _safe_md_url(raw: str, *, upgrade_wx_img: bool = False) -> str:
    u = html.unescape(raw.strip())
    if not u.startswith(("http://", "https://")):
        return ""
    if upgrade_wx_img and u.startswith("http://"):
        try:
            host = (urlsplit(u).hostname or "").lower()
            if host.endswith((".qpic.cn", ".qlogo.cn", ".weixin.qq.com")):
                u = "https://" + u[len("http://"):]
        except ValueError:
            pass
    return u


def _md_inline(text: str) -> str:
    """Render inline Markdown safely (HTML-escaped first, zero raw HTML injection)."""
    placeholders: list[str] = []

    def _stash(fragment: str) -> str:
        idx = len(placeholders)
        placeholders.append(fragment)
        return f"\x00MD{idx}\x00"

    escaped = html.escape(text, quote=True)
    escaped = _MD_CODE_SPAN_RE.sub(lambda m: _stash(f"<code>{m.group(1)}</code>"), escaped)

    def _img_sub(m: re.Match) -> str:
        u = _safe_md_url(m.group(2), upgrade_wx_img=True)
        if not u:
            return m.group(1)
        return _stash(
            f'<img src="{html.escape(u, quote=True)}" alt="{m.group(1)}" loading="lazy" referrerpolicy="no-referrer">'
        )

    escaped = _MD_INLINE_IMG_RE.sub(_img_sub, escaped)

    def _link_sub(m: re.Match) -> str:
        u = _safe_md_url(m.group(2))
        if not u:
            return m.group(1)
        return _stash(f'<a href="{html.escape(u, quote=True)}">{m.group(1)}</a>')

    escaped = _MD_INLINE_LINK_RE.sub(_link_sub, escaped)
    escaped = _MD_BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    escaped = _MD_STRIKE_RE.sub(r"<del>\1</del>", escaped)
    escaped = _MD_ITALIC_RE.sub(r"<em>\1</em>", escaped)

    for idx, frag in enumerate(placeholders):
        escaped = escaped.replace(f"\x00MD{idx}\x00", frag)
    return escaped


def _split_table_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [cell.strip() for cell in s.split("|")]


def markdown_to_html(md: str) -> str:
    """Convert `agent-wechat` Official Account article Markdown into sanitized HTML for `reader.html`."""
    lines = (md or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    i, n = 0, len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        # Fenced code block
        if stripped.startswith("```"):
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            out.append(f"<pre><code>{html.escape(chr(10).join(code_lines), quote=False)}</code></pre>")
            continue

        # Heading
        if m := _MD_HEADING_RE.match(stripped):
            lvl = min(4, max(2, len(m.group(1)) + 1))
            out.append(f"<h{lvl}>{_md_inline(m.group(2).strip())}</h{lvl}>")
            i += 1
            continue

        # Horizontal rule
        if _MD_HR_RE.match(stripped):
            out.append("<hr>")
            i += 1
            continue

        # Standalone image
        if m := _MD_IMG_ONLY_RE.match(line):
            u = _safe_md_url(m.group(2), upgrade_wx_img=True)
            if u:
                alt = html.escape(m.group(1).strip(), quote=True)
                out.append(
                    f'<figure class="wx-pic"><img src="{html.escape(u, quote=True)}" '
                    f'alt="{alt}" loading="lazy" referrerpolicy="no-referrer"></figure>'
                )
            i += 1
            continue

        # Pipe table
        if "|" in line and i + 1 < n and _MD_TABLE_SEP_RE.match(lines[i + 1]):
            headers = _split_table_row(line)
            i += 2
            rows: list[list[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(_split_table_row(lines[i]))
                i += 1
            thead = "<tr>" + "".join(f"<th>{_md_inline(c)}</th>" for c in headers) + "</tr>"
            tbody = "".join(
                "<tr>" + "".join(f"<td>{_md_inline(c)}</td>" for c in r) + "</tr>"
                for r in rows
            )
            out.append(f"<table><thead>{thead}</thead><tbody>{tbody}</tbody></table>")
            continue

        # Blockquote
        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            q_html = "<br>".join(_md_inline(ql) for ql in q_lines if ql.strip())
            if q_html:
                out.append(f"<blockquote><p>{q_html}</p></blockquote>")
            continue

        # Unordered list
        if _MD_UL_RE.match(line):
            items: list[str] = []
            while i < n and (um := _MD_UL_RE.match(lines[i])):
                items.append(f"<li>{_md_inline(um.group(1).strip())}</li>")
                i += 1
            out.append(f"<ul>{''.join(items)}</ul>")
            continue

        # Ordered list
        if _MD_OL_RE.match(line):
            items = []
            while i < n and (om := _MD_OL_RE.match(lines[i])):
                items.append(f"<li>{_md_inline(om.group(1).strip())}</li>")
                i += 1
            out.append(f"<ol>{''.join(items)}</ol>")
            continue

        # Paragraph
        para: list[str] = []
        while i < n:
            cur = lines[i]
            cs = cur.strip()
            if (
                not cs
                or cs.startswith("```")
                or cs.startswith(">")
                or _MD_HEADING_RE.match(cs)
                or _MD_HR_RE.match(cs)
                or _MD_UL_RE.match(cur)
                or _MD_OL_RE.match(cur)
                or _MD_IMG_ONLY_RE.match(cur)
                or ("|" in cur and i + 1 < n and _MD_TABLE_SEP_RE.match(lines[i + 1]))
            ):
                break
            para.append(_md_inline(cs))
            i += 1
        if para:
            out.append(f"<p>{'<br>'.join(para)}</p>")

    return "\n".join(out)


def article_from_daemon_payload(payload: dict, fallback_url: str = "") -> Article:
    """Convert `GET /messages/{id}/article` (`MessageArticle`) into a renderable `Article`."""
    url = str(payload.get("url") or fallback_url or "").strip()
    title = str(payload.get("title") or "").strip() or "公众号文章"
    account = str(payload.get("accountName") or "").strip()
    author = str(payload.get("author") or "").strip()
    published = 0
    raw_pub = str(payload.get("publishedAt") or "").strip()
    if raw_pub:
        try:
            dt = datetime.fromisoformat(raw_pub.replace("Z", "+00:00"))
            published = int(dt.timestamp())
        except ValueError:
            published = 0
    md = str(payload.get("markdown") or "").strip()
    content = markdown_to_html(md) if md else ""
    return Article(
        url=url,
        title=title,
        account=account,
        author=author,
        published=published,
        content=content,
    )


_CURRENT_FETCHER: contextvars.ContextVar[ArticleFetcher | None] = contextvars.ContextVar(
    "_CURRENT_FETCHER", default=None)


async def _fetch_with_session(url: str, session: Any, *, uses_curl: bool) -> Article:
    from . import bilibili, douyin, xhs  # they import this module; keep the dependency one-way at import time
    net_errors = _load_curl_cffi()[1] if uses_curl else _CURL_ERRORS
    if xhs.is_note_url(url):
        return await xhs.fetch_note(url, session, uses_curl=uses_curl, net_errors=net_errors)
    for site in (douyin, bilibili):
        if site.is_video_url(url):
            return await site.fetch_video(url, session, uses_curl=uses_curl, net_errors=net_errors)
    raise ArticleError("此链接不支持阅读模式", code="invalid_url")


class ArticleFetcher:
    """Reusable session (curl_cffi TLS impersonation + cookies, or httpx fallback) with concurrency cap."""

    def __init__(self, *, proxy: str = "", max_concurrency: int = MAX_FETCH_CONCURRENCY,
                 impersonate: str = IMPERSONATE_BROWSER, idle_timeout: float = SESSION_IDLE_TIMEOUT):
        self.proxy = (proxy or "").strip()
        self.impersonate = impersonate
        self._max_concurrency = max(1, int(max_concurrency))
        self._idle_timeout = max(0.0, float(idle_timeout))
        self._sem: asyncio.Semaphore | None = None
        self._session: Any = None
        self._uses_curl = False
        self._active_fetches = 0
        self._idle_handle: asyncio.TimerHandle | None = None
        self._idle_close_task: asyncio.Task | None = None

    def _cancel_idle_close(self) -> None:
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None

    def _schedule_idle_close(self) -> None:
        self._cancel_idle_close()
        if self._idle_timeout <= 0 or self._session is None or self._active_fetches > 0:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._idle_handle = loop.call_later(self._idle_timeout, self._on_idle_timeout)

    def _on_idle_timeout(self) -> None:
        self._idle_handle = None
        if self._active_fetches > 0 or self._session is None:
            return
        self._idle_close_task = asyncio.create_task(self._close_on_idle())

    async def _close_on_idle(self) -> None:
        try:
            await self._close_session()
        finally:
            self._idle_close_task = None
            maybe_trim_memory(min_interval=0.0)

    def _ensure_session(self) -> tuple[Any, bool]:
        if self._session is None:
            curl_cls, _ = _load_curl_cffi()
            if curl_cls is not None:
                self._session = curl_cls(
                    impersonate=self.impersonate,
                    timeout=FETCH_TIMEOUT,
                    allow_redirects=False,
                    proxy=self.proxy or None,
                    default_headers=True,
                )
                self._uses_curl = True
            else:
                self._session = httpx.AsyncClient(
                    timeout=FETCH_TIMEOUT,
                    follow_redirects=False,
                    proxy=self.proxy or None,
                    trust_env=False,
                )
                self._uses_curl = False
        return self._session, self._uses_curl

    async def fetch(self, url: str) -> Article:
        self._cancel_idle_close()
        self._active_fetches += 1
        try:
            if self._idle_close_task is not None and not self._idle_close_task.done():
                await self._idle_close_task
            if self._sem is None:
                self._sem = asyncio.Semaphore(self._max_concurrency)
            async with self._sem:
                session, uses_curl = self._ensure_session()
                return await _fetch_with_session(url, session, uses_curl=uses_curl)
        finally:
            self._active_fetches -= 1
            if self._active_fetches == 0:
                self._schedule_idle_close()

    async def _close_session(self) -> None:
        if self._session is None:
            return
        sess, self._session = self._session, None
        if hasattr(sess, "aclose"):
            await sess.aclose()
        elif hasattr(sess, "close"):
            res = sess.close()
            if asyncio.iscoroutine(res):
                await res

    async def close(self) -> None:
        self._cancel_idle_close()
        task = self._idle_close_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            await task
        await self._close_session()


@contextlib.contextmanager
def use_fetcher(fetcher: ArticleFetcher | None):
    """Bind a reusable ArticleFetcher for calls to fetch_article() inside this context."""
    tok = _CURRENT_FETCHER.set(fetcher)
    try:
        yield
    finally:
        _CURRENT_FETCHER.reset(tok)


async def fetch_article(url: str, client: Any = None, *, proxy: str = "") -> Article:
    """Fetch a note / video page through the site module that handles its URL."""
    if isinstance(client, ArticleFetcher):
        return await client.fetch(url)
    if client is not None:
        return await _fetch_with_session(url, client, uses_curl=False)
    if (ctx_fetcher := _CURRENT_FETCHER.get()) is not None:
        return await ctx_fetcher.fetch(url)
    fetcher = ArticleFetcher(proxy=proxy)
    try:
        return await fetcher.fetch(url)
    finally:
        await fetcher.close()


class ArticleCache:
    """Small in-memory cache of parsed articles (and recent failures, briefly)."""

    def __init__(self, size: int = 16, ttl: float = 1800.0, fail_ttl: float = 60.0):
        self.size, self.ttl, self.fail_ttl = size, ttl, fail_ttl
        self._items: dict[str, tuple[float, Article | ArticleError]] = {}

    def get(self, url: str) -> Article | ArticleError | None:
        hit = self._items.get(url)
        if hit is None:
            return None
        ts, value = hit
        if time.monotonic() - ts > (self.fail_ttl if isinstance(value, ArticleError) else self.ttl):
            self._items.pop(url, None)
            return None
        self._items[url] = self._items.pop(url)  # LRU bump
        return value

    def put(self, url: str, value: Article | ArticleError) -> None:
        self._items.pop(url, None)
        self._items[url] = (time.monotonic(), value)
        while len(self._items) > self.size:
            self._items.pop(next(iter(self._items)))

    def delete(self, url: str) -> None:
        self._items.pop(url, None)


# ---------------------------------------------------------------------- reader page
_CHINA_TZ = timezone(timedelta(hours=8))  # the supported sites show publish times in Beijing time


def _fmt_date(ts: int) -> str:
    return datetime.fromtimestamp(ts, _CHINA_TZ).strftime("%Y-%m-%d %H:%M") if ts > 0 else ""


def _safe_js_literal(value: str) -> str:
    return json.dumps(value, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")


def render_page(article: Article | None, *, error: str = "", source_url: str = "",
                nonce: str = "", retry_url: str = "") -> str:
    url = article.url if article else source_url
    if article is not None:
        meta = " · ".join(x for x in (article.account, article.author if article.author != article.account else "",
                                      _fmt_date(article.published)) if x)
        if article.content:
            body = article.content
        else:
            body = (f'<p>{html.escape(article.description)}</p>' if article.description else "") + \
                   (f'<p><img src="{html.escape(article.cover)}" referrerpolicy="no-referrer"></p>'
                    if article.cover else "") + \
                   '<p class="wx-media">［此类文章暂不支持阅读模式，请打开原文查看］</p>'
        head = (f'<h1 class="title">{html.escape(article.title)}</h1>'
                + (f'<div class="meta">{html.escape(meta)}</div>' if meta else ""))
        title = article.title
        retry_btn = ""
    else:
        title = "无法打开文章"
        head = '<h1 class="title">无法打开文章</h1>'
        body = f'<p class="err">{html.escape(error or "文章不存在或链接已失效")}</p>'
        retry_btn = (f'<a class="retry" data-inapp="1" href="{html.escape(retry_url)}">重试</a>'
                     if retry_url else "")
    open_btn = (f'<a class="open" id="open" data-inapp="1" href="{html.escape(url)}">打开原文</a>'
                if url else "")
    bar_inner = f'<div class="bar-inner">{retry_btn}{open_btn}</div>' if (retry_btn or open_btn) else ""
    return (READER_HTML.replace("__TITLE__", html.escape(title)).replace("__HEAD__", head)
            .replace("__BAR__", bar_inner).replace("__NONCE__", nonce).replace("__BODY__", body))


def render_redirect_page(source_url: str, *, reason: str = "", retry_url: str = "", nonce: str = "",
                         open_label: str = "立即打开原文") -> str:
    """Mini App handoff page: expands the Mini App and navigates in place to the original URL."""
    safe_url = html.escape(source_url, quote=True)
    safe_reason = html.escape(reason or "正在打开原文…")
    retry_btn = (f'<a class="retry" data-inapp="1" href="{html.escape(retry_url, quote=True)}">重试阅读模式</a>'
                 if retry_url else "")
    open_btn = (f'<a class="open" data-inapp="1" href="{safe_url}">{html.escape(open_label)}</a>'
                if source_url else "")
    return (REDIRECT_HTML
            .replace("__REASON__", safe_reason)
            .replace("__URL_ATTR__", safe_url)
            .replace("__URL_JS__", _safe_js_literal(source_url))
            .replace("__RETRY__", retry_btn)
            .replace("__OPEN__", open_btn)
            .replace("__NONCE__", nonce))


READER_HTML = load_text("reader.html")
REDIRECT_HTML = load_text("redirect.html")
