"""Unified aiohttp Telegram Mini App & Web Server.

Hosts all browser / Telegram Mini App features behind a single loopback HTTP listener (`web_app_listen`)
and public HTTPS reverse proxy (`web_app_url`):
  - Real-time WeChat voice/video calls (`calls.py`)
  - Combined chat-history viewer (`history.py`)
  - WeChat Moments viewer (`moments.py`)
  - WeChat Favorites browser & editor (`favorites.py`)
  - WeChat Contact profile & label editor (`contacts.py`)
  - WeChat Group info & management (`groups.py`)
  - WeChat Address Book / Contacts directory (`directory.py`)
  - Link / video reader & in-place redirects (`reader.py`)
"""
from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from aiohttp import web

from .. import article as articles
from .auth import (
    CONTACT_PREFIX,
    DIRECTORY_PREFIX,
    FAVORITES_PREFIX,
    GROUP_PREFIX,
    HISTORY_PREFIX,
    MOMENTS_PREFIX,
    READER_PREFIX,
)
from .calls import CallSession, CallsWebMixin
from .contacts import ContactsWebMixin
from .directory import DirectoryWebMixin
from .favorites import FavoritesWebMixin
from .groups import GroupsWebMixin
from .history import HistoryWebMixin
from .media import WebAvatarMixin
from .moments import MomentsWebMixin
from .reader import ReaderWebMixin

if TYPE_CHECKING:  # pragma: no cover
    from ..core import Bridge

log = logging.getLogger(__name__)


class WebApp(
    CallsWebMixin,
    HistoryWebMixin,
    MomentsWebMixin,
    FavoritesWebMixin,
    ContactsWebMixin,
    GroupsWebMixin,
    DirectoryWebMixin,
    ReaderWebMixin,
    WebAvatarMixin,
):
    """Unified aiohttp server backing Telegram Mini App & web endpoints."""

    def __init__(self, bridge: Bridge, base_url: str, listen: str, app_name: str = ""):
        self.bridge = bridge
        self.base_url = base_url.rstrip("/")
        self.prefix = urlsplit(self.base_url).path.rstrip("/")
        host, _, port = listen.rpartition(":")
        self.host = host.strip("[]")
        self.port = int(port)
        self.app_name = app_name
        # web token -> ("call", call_id) | ("invite", invitation_id) | ("dial", dial_id)
        self.tokens: dict[str, tuple[str, str]] = {}
        self.clients: dict[str, set[web.WebSocketResponse]] = {}  # web token -> open pages
        self._ws_visible: dict[web.WebSocketResponse, bool] = {}  # page ws -> !document.hidden
        self.sessions: dict[str, CallSession] = {}  # call_id -> session
        self.page_diags: dict[str, dict[str, object]] = {}  # web token -> latest client audio diag
        self._ready_holds: int = 0
        self._tasks: set[asyncio.Task] = set()
        self._runner: web.AppRunner | None = None
        self.bound_port = self.port
        self.article_cache = articles.ArticleCache()
        self.article_fetcher = articles.ArticleFetcher(proxy=bridge.cfg.bridge.article_proxy)
        self._article_fetches: dict[str, asyncio.Task] = {}
        self._history_allowed: OrderedDict[
            str, tuple[set[str], dict[str, tuple[str, str, str]], dict[str, list[str]], dict[str, list[str]]]
        ] = OrderedDict()
        self._history_item_locks: dict[tuple[str, str, bool], asyncio.Lock] = {}
        self._history_sticker_cache: OrderedDict[str, tuple[bytes, str, float]] = OrderedDict()
        self._history_sticker_cache_bytes: int = 0
        self._avatar_cache: OrderedDict[str, tuple[bytes, str, float]] = OrderedDict()
        self._avatar_fetches: dict[str, asyncio.Task] = {}
        self._openim_rooms: OrderedDict[str, list[str]] = OrderedDict()
        self._moments_entries: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._moments_allowed_avatars: OrderedDict[str, set[str]] = OrderedDict()
        self._moments_allowed_posts: OrderedDict[str, set[str]] = OrderedDict()
        self._contact_entries: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._group_entries: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._group_allowed_avatars: OrderedDict[str, set[str]] = OrderedDict()
        self._directory_allowed_avatars: OrderedDict[str, set[str]] = OrderedDict()

    # ------------------------------------------------------------------ HTTP lifecycle & routing
    def make_app(self) -> web.Application:
        app = web.Application(client_max_size=64 * 1024)
        p = self.prefix
        app.router.add_get(p + "/", self._page)
        if p:
            app.router.add_get(p, self._page)
        app.router.add_get(p + "/call/{token}", self._page)
        app.router.add_get(p + "/worklet.js", self._worklet)
        app.router.add_get(p + "/read/{aid}", self._read)
        app.router.add_get(p + "/history/{hid}", self._history_page)
        app.router.add_post(p + "/history/{hid}/data", self._history_data)
        app.router.add_get(p + "/history/{hid}/avatar/{uid}", self._history_avatar)
        app.router.add_get(p + "/history/{hid}/item/{item_id}/media", self._history_item_media)
        app.router.add_get(p + "/moments/{eid}", self._moments_page)
        app.router.add_post(p + "/moments/{eid}/data", self._moments_data)
        app.router.add_get(p + "/moments/{eid}/avatar/{uid}", self._moments_avatar)
        app.router.add_get(p + "/moments/{eid}/media/{pid}/{index}", self._moments_media)
        app.router.add_get(p + "/favorites/{eid}", self._favorites_page)
        app.router.add_post(p + "/favorites/{eid}/data", self._favorites_data)
        app.router.add_get(p + "/contact/{eid}", self._contact_page)
        app.router.add_post(p + "/contact/{eid}/data", self._contact_data)
        app.router.add_get(p + "/contact/{eid}/avatar/{uid}", self._contact_avatar)
        app.router.add_get(p + "/group/{eid}", self._group_page)
        app.router.add_post(p + "/group/{eid}/data", self._group_data)
        app.router.add_get(p + "/group/{eid}/avatar/{uid}", self._group_avatar)
        app.router.add_get(p + "/group/{eid}/qr", self._group_qr)
        app.router.add_get(p + "/directory/{eid}", self._directory_page)
        app.router.add_post(p + "/directory/{eid}/data", self._directory_data)
        app.router.add_get(p + "/directory/{eid}/avatar/{uid}", self._directory_avatar)
        app.router.add_get(p + "/ws", self._ws)
        app.router.add_get(p + "/healthz", self._health)
        return app

    async def start(self) -> None:
        if self._runner is not None:
            return
        runner = web.AppRunner(self.make_app(), access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        await site.start()
        self._runner = runner
        self.bound_port = next((addr[1] for addr in runner.addresses if isinstance(addr, tuple)), self.port)
        log.info("Web App server listening on %s:%s (public URL %s)", self.host, self.port, self.base_url)

    async def stop(self) -> None:
        for sess in list(self.sessions.values()):
            await sess.close()
        for task in [*self._tasks, *self._article_fetches.values(), *self._avatar_fetches.values()]:
            task.cancel()
        await self.article_fetcher.close()
        for conns in list(self.clients.values()):
            for ws in list(conns):
                await ws.close()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _health(self, request: web.Request) -> web.Response:
        return web.Response(text="ok")

    async def _page(self, request: web.Request) -> web.Response:
        start = request.query.get("tgWebAppStartParam", "")
        if start.startswith(READER_PREFIX):  # reader links share the Mini App's single URL
            return await self._reader_response(start[len(READER_PREFIX):])
        if start.startswith(HISTORY_PREFIX):  # chat-history viewer links share the Mini App's single URL
            return self._history_shell(start[len(HISTORY_PREFIX):])
        if start.startswith(MOMENTS_PREFIX):  # Moments viewer links share the Mini App's single URL
            return self._moments_shell(start[len(MOMENTS_PREFIX):])
        if start.startswith(FAVORITES_PREFIX):  # Favorites viewer links share the Mini App's single URL
            return self._favorites_shell(start[len(FAVORITES_PREFIX):])
        if start.startswith(CONTACT_PREFIX):  # Contact profile & label editor links share the Mini App's single URL
            return self._contact_shell(start[len(CONTACT_PREFIX):])
        if start.startswith(GROUP_PREFIX):  # Group info & management links share the Mini App's single URL
            return self._group_shell(start[len(GROUP_PREFIX):])
        if start.startswith(DIRECTORY_PREFIX):  # Address book / directory links share the Mini App's single URL
            return self._directory_shell(start[len(DIRECTORY_PREFIX):])
        return self._call_page_response()

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
