"""Lightweight memory-trimming helpers for long-running Linux containers."""
from __future__ import annotations

import asyncio
import contextlib
import ctypes
import functools
import gc
import sys
import threading
import time
from typing import Any, Iterator

_TRIM_LOCK = threading.Lock()
_LAST_TRIM: float | None = None
_TRIM_IN_FLIGHT = False
_MALLOC_TRIM: Any = None
_LIBC_CHECKED = False

_PIL_ALLOWED_PLUGINS = frozenset({
    "BmpImagePlugin",
    "GifImagePlugin",
    "IcoImagePlugin",
    "JpegImagePlugin",
    "PngImagePlugin",
    "PpmImagePlugin",
    "TiffImagePlugin",
    "WebPImagePlugin",
})


def configure_pil_plugins() -> None:
    """Restrict Pillow's `Image.init()` plugin scan to common raster formats (skipping libavif & ~35 niche plugins)."""
    try:
        from PIL import Image
    except ImportError:
        return
    if getattr(Image, "_initialized", 0) < 2 and isinstance(getattr(Image, "_plugins", None), list):
        Image._plugins[:] = [p for p in Image._plugins if p in _PIL_ALLOWED_PLUGINS]


def _get_malloc_trim():
    global _MALLOC_TRIM, _LIBC_CHECKED
    if not _LIBC_CHECKED:
        _LIBC_CHECKED = True
        if sys.platform == "linux":
            try:
                libc = ctypes.CDLL("libc.so.6")
                fn = libc.malloc_trim
                fn.argtypes = [ctypes.c_size_t]
                fn.restype = ctypes.c_int
                _MALLOC_TRIM = fn
            except (OSError, AttributeError):
                _MALLOC_TRIM = None
    return _MALLOC_TRIM


def trim_memory(*, collect: bool = True) -> bool:
    """Run Python GC (optionally) and ask glibc to return free heap pages to the OS."""
    if collect:
        gc.collect()
    fn = _get_malloc_trim()
    if fn is None:
        return False
    try:
        return bool(fn(0))
    except Exception:
        return False


def _claim_trim_slot(*, min_interval: float) -> bool:
    global _LAST_TRIM, _TRIM_IN_FLIGHT
    now = time.monotonic()
    with _TRIM_LOCK:
        if _TRIM_IN_FLIGHT:
            return False
        if _LAST_TRIM is not None and min_interval > 0 and now - _LAST_TRIM < min_interval:
            return False
        _LAST_TRIM = now
        _TRIM_IN_FLIGHT = True
        return True


def _release_trim_slot() -> None:
    global _TRIM_IN_FLIGHT
    with _TRIM_LOCK:
        _TRIM_IN_FLIGHT = False


def _run_claimed_trim(*, collect: bool) -> bool:
    try:
        return trim_memory(collect=collect)
    finally:
        _release_trim_slot()


def maybe_trim_memory(*, min_interval: float = 15.0, collect: bool = True) -> bool:
    """Rate-limited `trim_memory()` safe to call synchronously from worker threads."""
    if not _claim_trim_slot(min_interval=min_interval):
        return False
    return _run_claimed_trim(collect=collect)


async def maybe_trim_memory_async(*, min_interval: float = 15.0, collect: bool = True) -> bool:
    """Rate-limited `trim_memory()` offloaded to the loop's default executor so it never stalls the event loop."""
    if not _claim_trim_slot(min_interval=min_interval):
        return False
    loop = asyncio.get_running_loop()
    try:
        fut = loop.run_in_executor(None, lambda: _run_claimed_trim(collect=collect))
    except BaseException:
        _release_trim_slot()
        raise
    return await fut


def _consume_trim_future(fut: asyncio.Future) -> None:
    if not fut.cancelled():
        try:
            fut.exception()
        except Exception:
            pass


def schedule_trim_memory(*, min_interval: float = 15.0, collect: bool = True) -> bool:
    """Schedule a rate-limited `trim_memory()` on the loop's default executor without blocking the caller."""
    if not _claim_trim_slot(min_interval=min_interval):
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return _run_claimed_trim(collect=collect)
    try:
        fut = loop.run_in_executor(None, lambda: _run_claimed_trim(collect=collect))
    except Exception:
        _release_trim_slot()
        return False
    fut.add_done_callback(_consume_trim_future)
    return True


# ---------------------------------------------------------------------------
# Suppress eager optional imports (PIL / aiohttp) in Telethon
# ---------------------------------------------------------------------------
def _patch_telethon_uploads_pil() -> None:
    uploads = sys.modules.get("telethon.client.uploads")
    if uploads is None:
        return
    orig = getattr(uploads, "_resize_photo_if_needed", None)
    if orig is None or getattr(orig, "_bridge_lazy_pil", False):
        return

    @functools.wraps(orig)
    def _lazy_resize_photo_if_needed(
        file: Any,
        is_image: Any,
        width: int = 2560,
        height: int = 2560,
        background: tuple[int, int, int] = (255, 255, 255),
    ) -> Any:
        if is_image and getattr(uploads, "PIL", None) is None:
            try:
                import PIL
                import PIL.Image

                configure_pil_plugins()
                uploads.PIL = PIL
            except ImportError:
                pass
        return orig(file, is_image, width=width, height=height, background=background)

    _lazy_resize_photo_if_needed._bridge_lazy_pil = True  # type: ignore[attr-defined]
    uploads._resize_photo_if_needed = _lazy_resize_photo_if_needed


def _patch_telethon_downloads_aiohttp() -> None:
    downloads = sys.modules.get("telethon.client.downloads")
    if downloads is None:
        return
    cls = getattr(downloads, "DownloadMethods", None)
    if cls is None:
        return
    raw = cls.__dict__.get("_download_web_document")
    if raw is None:
        return
    func = raw.__func__ if isinstance(raw, classmethod) else raw
    if getattr(func, "_bridge_lazy_aiohttp", False):
        return

    @functools.wraps(func)
    async def _lazy_download_web_document(cls_arg: Any, web: Any, file: Any, progress_callback: Any) -> Any:
        if getattr(downloads, "aiohttp", None) is None:
            try:
                import aiohttp

                downloads.aiohttp = aiohttp
            except ImportError:
                pass
        return await func(cls_arg, web, file, progress_callback)

    _lazy_download_web_document._bridge_lazy_aiohttp = True  # type: ignore[attr-defined]
    cls._download_web_document = classmethod(_lazy_download_web_document)


@contextlib.contextmanager
def suppress_telethon_optional_imports(*, allow_aiohttp: bool = False) -> Iterator[None]:
    """Suppress Telethon's eager `PIL` (and optionally `aiohttp`) imports during import."""
    if "telethon" in sys.modules:
        _patch_telethon_uploads_pil()
        if not allow_aiohttp:
            _patch_telethon_downloads_aiohttp()
        yield
        return

    blocked = ["PIL", "PIL.Image"]
    if not allow_aiohttp:
        blocked.append("aiohttp")

    injected: list[str] = []
    for name in blocked:
        if name not in sys.modules:
            sys.modules[name] = None  # type: ignore[assignment]
            injected.append(name)
    try:
        yield
    finally:
        for name in injected:
            if sys.modules.get(name) is None:
                sys.modules.pop(name, None)
        _patch_telethon_uploads_pil()
        if not allow_aiohttp:
            _patch_telethon_downloads_aiohttp()
