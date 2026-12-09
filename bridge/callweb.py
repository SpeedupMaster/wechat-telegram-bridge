"""Answer WeChat voice calls from a Telegram Mini App (or any browser) and relay the call audio.

    browser page  <--WebSocket: JSON + binary PCM16-->  CallWeb (aiohttp)  <--calls media socket-->  agent-wechat

The page is served by a small aiohttp server that listens on loopback (`call_web_listen`); put an HTTPS
reverse proxy in front of it (`call_web_url`), because browsers only grant microphone access to secure pages.

Every call / group-call invitation gets an unguessable web token. The token in the link authorises the page;
when the page runs as a Telegram Mini App its signed initData must additionally belong to the bridge owner.
"""
from __future__ import annotations

import array
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import struct
import sys
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, quote, urlsplit

from aiohttp import WSMsgType, web

from . import article as articles
from . import bilibili, douyin, stickers, xhs
from .emojis import replace_wx_emojis, unicode_to_wx_emojis
from .favorites import (
    _describe_fav_change,
    _fav_api_error,
    _fav_preview_title,
    _fav_type_meta,
    _fmt_bytes as _fmt_fav_bytes,
    validate_fav_tag_name,
)
from .formatting import (
    MEDIA_REASONS,
    ChatHistoryItem,
    ParsedChatHistory,
    _avatar_photo,
    _is_channels_placeholder,
    _is_openim,
    enrich_history_items_from_sources,
    extract_channels_meta,
    history_items_from_sources,
    parse_chat_history,
)
from .moments import _format_location as _format_moment_location, _moment_api_error, _share_meta as _moment_share_meta
from .web import load_text
from .wechat import (
    APP,
    APP_CHANNELS,
    CALL_WATCH_MIN_VERSION,
    VIDEO,
    WXCM_KIND_H264,
    WXCM_KIND_H265,
    WXCM_KIND_JPEG,
    WXCM_KIND_PCM_S16LE,
    WXCM_MAX_VIDEO_PAYLOAD,
    Media,
    WeChatError,
    _eligible_asset,
    encode_wxcm_frame,
    is_group_id,
    is_sticker_message,
    is_wecom_group_id,
)

if TYPE_CHECKING:  # pragma: no cover
    from .core import Bridge

log = logging.getLogger(__name__)

# How long a connected call survives without any page holding its audio before it is hung up.
DETACH_GRACE_SECONDS = 20.0
# How long to wait for an answered call to reach "connected".
CONNECT_TIMEOUT_SECONDS = 45.0
# How long an outgoing call may ring before we give up (WeChat itself stops ringing after about a minute).
OUTGOING_CONNECT_TIMEOUT_SECONDS = 90.0
# How long a /call link stays usable before the call is placed.
DIAL_REQUEST_TTL = 600.0
# agent-wechat accepts 1-100 invitees when starting a group call.
MAX_INVITEES = 100
INIT_DATA_MAX_AGE = 24 * 3600
HANDOFF_TICKET_TTL = 1800.0
MAX_PCM_CHUNK = 65536
MAX_VIDEO_FRAME = WXCM_MAX_VIDEO_PAYLOAD + 4096
# Browser <-> CallWeb binary video frame header (20 bytes, big endian):
# magic ("WXV1"), kind (2=h265, 3=h264, 4=jpeg), flags (low 8 bits of WXCM flags), reserved (u16),
# trackId (RX) or generation (TX) (u32), timestampMicros (u64).
WXV1_MAGIC = b"WXV1"
WXV1_HEADER_STRUCT = struct.Struct("!4sBBHIQ")
_WXV1_VIDEO_KINDS = (WXCM_KIND_H265, WXCM_KIND_H264, WXCM_KIND_JPEG)
_WXV1_ALLOWED_CODECS = ("h264", "jpeg")
_DEFAULT_VIDEO_CAPS = {
    "sendCodecs": ["jpeg"],
    "receiveCodecs": ["jpeg"],
    "maxWidth": 640,
    "maxHeight": 480,
    "maxFps": 15,
}
# How long after the media socket attaches to check that audio is flowing both ways (logged, not enforced).
AUDIO_CHECK_SECONDS = 8
# Grace window when /media closes before /socket reports call.state(ending/ended) (e.g. remote conference teardown).
MEDIA_CLOSE_GRACE_SECONDS = 5.0
# Retain /media briefly while call.state is "ending" until "ended" arrives so agent-wechat does not drop /calls/socket.
ENDING_MEDIA_GRACE_SECONDS = 5.0
# Minimum PCM16 peak amplitude (~ -60 dBFS) expected from a live microphone stream.
SILENT_MIC_PEAK_THRESHOLD = 32
# agent-wechat sends one uplink frame per wall-clock tick and never trims its queue, so mic audio that arrives
# faster than real time (page clock drift, a burst after a WebView/network stall) becomes permanent delay for the
# WeChat side. The bridge mirrors that queue and drops surplus chunks: quiet ones above the soft limit, any above
# the hard limit.
TX_BACKLOG_SOFT_MS = 120
TX_BACKLOG_HARD_MS = 300
# Peak below which a mic chunk counts as quiet (~ -38 dBFS) and is preferred for trimming.
TX_QUIET_PEAK = 400
# Max queued socket bytes before dropping video frames so real-time audio never stalls behind video.
VIDEO_WS_MAX_BUFFER = 64 * 1024
KEYFRAME_REQ_COOLDOWN = 2.0
INITIAL_KEYFRAME_WAIT_SECONDS = 0.35


def encode_wxv1_frame(track_or_gen: int, kind: int, flags: int, timestamp_micros: int, payload: bytes) -> bytes:
    """Pack a browser <-> CallWeb binary WXV1 video frame."""
    if kind not in _WXV1_VIDEO_KINDS or not payload or len(payload) > WXCM_MAX_VIDEO_PAYLOAD:
        raise ValueError("Invalid WXV1 video frame")
    return WXV1_HEADER_STRUCT.pack(
        WXV1_MAGIC, kind, flags & 0x0F, 0, track_or_gen & 0xFFFFFFFF, max(0, int(timestamp_micros)),
    ) + payload


def decode_wxv1_frame(data: bytes) -> dict | None:
    """Parse a browser <-> CallWeb WXV1 binary video frame, or None for non-WXV1 / malformed data."""
    if len(data) <= WXV1_HEADER_STRUCT.size or not data.startswith(WXV1_MAGIC):
        return None
    _, kind, flags, _, track_or_gen, ts_micros = WXV1_HEADER_STRUCT.unpack_from(data, 0)
    payload = data[WXV1_HEADER_STRUCT.size:]
    if kind not in _WXV1_VIDEO_KINDS or not payload or len(payload) > WXCM_MAX_VIDEO_PAYLOAD:
        return None
    return {
        "kind": kind,
        "flags": flags & 0x0F,
        "id": track_or_gen,
        "timestampMicros": ts_micros,
        "payload": payload,
    }


def _sanitize_video_caps(raw: dict | None) -> dict:
    """Validate browser-advertised video codecs/bounds into a daemon-compatible CallVideoCapabilities dict."""
    if not isinstance(raw, dict):
        return dict(_DEFAULT_VIDEO_CAPS)

    def clean_codecs(val) -> list[str]:
        out: list[str] = []
        if isinstance(val, list):
            for c in val:
                if c in _WXV1_ALLOWED_CODECS and c not in out:
                    out.append(c)
        return out or ["jpeg"]

    def clamp(val, lo: int, hi: int, default: int) -> int:
        try:
            return max(lo, min(hi, int(val)))
        except (TypeError, ValueError):
            return default

    return {
        "sendCodecs": clean_codecs(raw.get("sendCodecs")),
        "receiveCodecs": clean_codecs(raw.get("receiveCodecs")),
        "maxWidth": clamp(raw.get("maxWidth"), 64, 640, 640),
        "maxHeight": clamp(raw.get("maxHeight"), 64, 480, 480),
        "maxFps": clamp(raw.get("maxFps"), 1, 15, 15),
    }
# Mini App start parameters that open the article reader instead of a call: "r_" + Store.article_id().
READER_PREFIX = "r_"
HISTORY_PREFIX = "h_"
MOMENTS_PREFIX = "m_"
FAVORITES_PREFIX = "f_"
_ARTICLE_ID_RE = re.compile(r"[A-Za-z0-9]{8,32}")
_MOMENT_ENTRY_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
_MOMENT_ID_RE = re.compile(r"^[0-9]{1,32}$")
_MOMENT_AUTHOR_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{1,56}$")
_FAV_ENTRY_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
_FAV_TYPE_RE = re.compile(r"^[a-z_]{1,24}$")
_CHINA_TZ = timezone(timedelta(hours=8))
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

CALL_ERRORS = {
    "offer_expired": "来电已结束或已过期",
    "stale": "来电状态已变化，请重试",
    "already_claimed": "来电已被其他设备接听",
    "not_owner": "通话已被其他设备接管",
    "busy": "当前有其他未结束的通话",
    "forbidden": "API Token 缺少 calls 权限",
    "unsupported": "当前 agent-wechat 不支持该操作",
    "media_not_ready": "通话音频尚未就绪",
    "capacity": "agent-wechat 通话容量已满",
    "outcome_unknown": "操作结果未确认，请在手机上查看",
    "invalid_request": "请求无效",
    "closed": "通话连接已关闭",
}
# Reasons agent-wechat gives on the media socket right before closing it mid-call, where they mean
# something narrower than the same code on a call command.
MEDIA_ERRORS = {
    "capacity": "发往微信的音频积压超过 agent-wechat 的 8 秒上限",
}


class CallActionError(Exception):
    """A user-facing reason why answering / joining / hanging up failed."""


class CallPending(CallActionError):
    """The same action is already in flight (e.g. a double tap); the page just gets the current state back."""


def verify_init_data(init_data: str, bot_token: str, *, max_age: float = INIT_DATA_MAX_AGE,
                     now: float | None = None) -> int | None:
    """Check Telegram Mini App initData (HMAC-SHA256 keyed by the bot token); return the user id or None."""
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    data = dict(pairs)
    received = data.pop("hash", "")
    if not received or len(data) + 1 != len(pairs):
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None
    try:
        auth_date = int(data.get("auth_date", "0"))
        user = json.loads(data.get("user") or "{}")
        uid = int(user["id"])
    except (ValueError, KeyError, TypeError):
        return None
    if max_age and abs((time.time() if now is None else now) - auth_date) > max_age:
        return None
    return uid


def make_handoff_ticket(token: str, bot_token: str, *, ttl: float = HANDOFF_TICKET_TTL,
                        now: float | None = None) -> str:
    """Sign a short-lived browser handoff ticket bound to `token` after verified Mini App auth."""
    exp = int((time.time() if now is None else now) + ttl)
    payload = f"{token}:{exp}"
    secret = hmac.new(b"CallHandoff", bot_token.encode(), hashlib.sha256).digest()
    sig = hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def verify_handoff_ticket(ticket: str, token: str, bot_token: str, *, now: float | None = None) -> bool:
    """Verify a browser handoff ticket issued by `make_handoff_ticket`."""
    if not ticket or not token or not bot_token:
        return False
    exp_s, sep, sig = ticket.partition(".")
    if not sep or not exp_s.isdigit() or not sig:
        return False
    exp = int(exp_s)
    cur = time.time() if now is None else now
    if cur > exp:
        return False
    payload = f"{token}:{exp}"
    secret = hmac.new(b"CallHandoff", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


def make_history_sig(hid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/history/{hid}?sig=...` links when `call_web_app` is unset."""
    secret = hmac.new(b"HistoryLink", bot_token.encode(), hashlib.sha256).digest()
    return hmac.new(secret, hid.encode(), hashlib.sha256).hexdigest()[:24]


def verify_history_sig(sig: str, hid: str, bot_token: str) -> bool:
    if not sig or not hid or not bot_token:
        return False
    return hmac.compare_digest(make_history_sig(hid, bot_token), sig)


def make_moments_sig(eid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/moments/{eid}?sig=...` links when `call_web_app` is unset."""
    secret = hmac.new(b"MomentsLink", bot_token.encode(), hashlib.sha256).digest()
    return hmac.new(secret, eid.encode(), hashlib.sha256).hexdigest()[:24]


def verify_moments_sig(sig: str, eid: str, bot_token: str) -> bool:
    if not sig or not eid or not bot_token:
        return False
    return hmac.compare_digest(make_moments_sig(eid, bot_token), sig)


def make_favorites_sig(eid: str, bot_token: str) -> str:
    """HMAC tag authenticating browser-mode `/favorites/{eid}?sig=...` links when `call_web_app` is unset."""
    secret = hmac.new(b"FavoritesLink", bot_token.encode(), hashlib.sha256).digest()
    return hmac.new(secret, eid.encode(), hashlib.sha256).hexdigest()[:24]


def verify_favorites_sig(sig: str, eid: str, bot_token: str) -> bool:
    if not sig or not eid or not bot_token:
        return False
    return hmac.compare_digest(make_favorites_sig(eid, bot_token), sig)


def _format_fav_cn_date(ts: object, *, include_time: bool = False) -> str:
    try:
        val = int(ts)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    dt = datetime.fromtimestamp(val, tz=timezone(timedelta(hours=8)))
    if include_time:
        return f"{dt.year}年{dt.month}月{dt.day}日 {dt.hour:02d}:{dt.minute:02d}"
    return f"{dt.year}年{dt.month}月{dt.day}日"


def _format_wx_moment_rel_time(ts: object, *, now: float | None = None) -> str:
    """WeChat Moments style timestamp: `刚刚` / `15分钟前` / `13小时前` / `7天前` / `2025年11月3日`."""
    try:
        val = int(ts)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    cur = time.time() if now is None else float(now)
    diff = max(0, int(cur - val))
    if diff < 60:
        return "刚刚"
    if diff < 3600:
        return f"{diff // 60}分钟前"
    if diff < 86400:
        return f"{diff // 3600}小时前"
    if diff < 30 * 86400:
        return f"{diff // 86400}天前"
    dt = datetime.fromtimestamp(val, tz=timezone(timedelta(hours=8)))
    now_dt = datetime.fromtimestamp(cur, tz=timezone(timedelta(hours=8)))
    if dt.year == now_dt.year:
        return f"{dt.month}月{dt.day}日"
    return f"{dt.year}年{dt.month}月{dt.day}日"


_HISTORY_ITEM_ID_RE = re.compile(r"^[0-9]+(?:_[0-9]+)*$")
_MINUTE_ONLY_TS_RE = re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}\s+\d{1,2}:\d{2}$")
_RANGE_RE = re.compile(r"^\s*bytes=(\d*)-(\d*)\s*$")
_HISTORY_STICKER_CACHE_MAX_ITEMS = 32
_HISTORY_STICKER_CACHE_MAX_BYTES = 8 * 1024 * 1024
_HISTORY_STICKER_CACHE_ITEM_MAX_BYTES = 2 * 1024 * 1024


def _is_minute_only_sent_at(sent_at: str, sent_at_text: str) -> bool:
    return not (sent_at or "").strip() and bool(_MINUTE_ONLY_TS_RE.match((sent_at_text or "").strip()))


def _source_msg_matches_kind(src: dict, kind: str) -> bool:
    if not isinstance(src, dict) or not str(src.get("id") or "").strip():
        return False
    t = src.get("type")
    if t is None:
        return True
    if kind == "sticker":
        return is_sticker_message(src)
    if kind == "channels":
        return t == APP and src.get("appMessageType") == APP_CHANNELS
    return True


def _sniff_web_image_mime(raw: bytes, fallback: str = "image/jpeg") -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    fb = (fallback or "").split(";")[0].strip().lower()
    return fb if fb.startswith("image/") and fb != "image/x-wxgf" else "image/jpeg"


def _parse_ts(val: object) -> int:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        ts = int(val)
        return ts // 1000 if ts > 10_000_000_000 else ts
    if isinstance(val, str) and val.strip():
        s = val.strip()
        if s.isdigit():
            ts = int(s)
            return ts // 1000 if ts > 10_000_000_000 else ts
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
                try:
                    dt = datetime.strptime(s, fmt).replace(tzinfo=_CHINA_TZ)
                    return int(dt.timestamp())
                except ValueError:
                    continue
            return 0
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_CHINA_TZ)
        return int(dt.timestamp())
    return 0


def _fmt_history_date(ts: int) -> str:
    if ts <= 0:
        return ""
    dt = datetime.fromtimestamp(ts, _CHINA_TZ)
    return f"{dt.year}年{dt.month}月{dt.day}日"


def _fmt_history_hm(ts: int) -> str:
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts, _CHINA_TZ).strftime("%H:%M")


def _fmt_history_md_hm(ts: int, *, with_year: bool = False) -> str:
    if ts <= 0:
        return ""
    dt = datetime.fromtimestamp(ts, _CHINA_TZ)
    hm = dt.strftime("%H:%M")
    if with_year:
        return f"{dt.year}年{dt.month}月{dt.day}日 {hm}"
    return f"{dt.month}月{dt.day}日 {hm}"


def _compute_history_dates(items: list[ChatHistoryItem]) -> tuple[str, bool, bool, list[int]]:
    """Compute header date range (`dateText`), `multiDay`, `crossYear`, and per-item Unix timestamps."""
    ts_list = [_parse_ts(it.sent_at) or _parse_ts(it.sent_at_text) for it in items]
    valid_ts = [ts for ts in ts_list if ts > 0]
    multi_day = False
    cross_year = False
    date_text = ""
    if valid_ts:
        dts = [datetime.fromtimestamp(ts, _CHINA_TZ) for ts in valid_ts]
        distinct_dates = {(d.year, d.month, d.day) for d in dts}
        distinct_years = {d.year for d in dts}
        multi_day = len(distinct_dates) > 1
        cross_year = len(distinct_years) > 1
        head_date = _fmt_history_date(valid_ts[0])
        tail_date = _fmt_history_date(valid_ts[-1])
        if multi_day:
            if head_date == tail_date:
                head_date = _fmt_history_date(min(valid_ts))
                tail_date = _fmt_history_date(max(valid_ts))
            date_text = f"{head_date} 至 {tail_date}"
        else:
            date_text = head_date
    return date_text, multi_day, cross_year, ts_list


def _find_history_item(items: list[ChatHistoryItem], item_id: str) -> ChatHistoryItem | None:
    for it in items:
        if it.item_id == item_id:
            return it
        if it.nested_items:
            if hit := _find_history_item(it.nested_items, item_id):
                return hit
    return None


def _parse_single_range(header: str | None, total: int) -> tuple[int, int] | None | str:
    """Parse a single HTTP `Range` header -> `(start, end)` inclusive, `None` if absent, or `'invalid'`."""
    if not header:
        return None
    m = _RANGE_RE.match(header)
    if not m or total <= 0:
        return "invalid"
    raw_start, raw_end = m.group(1), m.group(2)
    if not raw_start and not raw_end:
        return "invalid"
    if not raw_start:
        suffix = int(raw_end)
        if suffix <= 0:
            return "invalid"
        return max(0, total - suffix), total - 1
    start = int(raw_start)
    if start >= total:
        return "invalid"
    end = min(total - 1, int(raw_end)) if raw_end else total - 1
    if end < start:
        return "invalid"
    return start, end


def _content_disposition_attachment(filename: str) -> str:
    clean = re.sub(r'[\x00-\x1f\x7f"\\]', "_", os.path.basename((filename or "file.bin").replace("\\", "/"))).strip()
    if not clean:
        clean = "file.bin"
    ascii_name = "".join(ch if 32 <= ord(ch) < 127 and ch not in '";\\' else "_" for ch in clean).strip(" ._")
    if not ascii_name:
        ext = os.path.splitext(clean)[1]
        ascii_ext = "".join(ch for ch in ext if 32 <= ord(ch) < 127 and ch not in '";\\') if len(ext) <= 16 else ""
        ascii_name = "file" + ascii_ext
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(clean, safe="")}'


def _openim_wordings(obj: object) -> list[str]:
    """Extract localized WeCom company/org labels from `agent-wechat`'s `classification.openIm.wordings`."""
    if not isinstance(obj, dict):
        return []
    cls = obj.get("classification")
    if not isinstance(cls, dict):
        return []
    oi = cls.get("openIm")
    if not isinstance(oi, dict):
        return []
    out: list[str] = []
    for w in oi.get("wordings") or ():
        if not isinstance(w, dict):
            continue
        txt = str(w.get("text") or w.get("wording") or "").strip()
        if txt and txt not in out:
            out.append(txt)
    return out


def _sender_name_stems(name: str) -> tuple[list[str], bool]:
    """Derive fallback name stems by stripping WeCom `@公司` / `＠公司` and parenthetical suffixes.

    Returns `(stems, prefer_openim)`. Callers always try an exact match on `name` first.
    """
    stems: list[str] = []
    prefer_openim = False

    def add(val: str) -> None:
        v = val.strip()
        if v and v != name and v not in stems:
            stems.append(v)

    for sep in ("@", "＠"):
        if sep in name:
            left = name.split(sep, 1)[0].strip()
            if left:
                prefer_openim = True
                add(left)
                for psep in ("（", "("):
                    if psep in left:
                        add(left.split(psep, 1)[0])
    for psep in ("（", "("):
        if psep in name:
            left = name.split(psep, 1)[0].strip()
            if left:
                add(left)
                for sep in ("@", "＠"):
                    if sep in left:
                        inner = left.split(sep, 1)[0].strip()
                        if inner:
                            prefer_openim = True
                            add(inner)
    return stems, prefer_openim


def _err_text(code: str | None, default: str) -> str:
    return CALL_ERRORS.get(code or "", f"{default}（{code or 'error'}）")


_DIAG_KEYS = (
    "engine", "ctxState", "sampleRate", "currentTime", "ticks", "hasIn",
    "txFrames", "txNonZero", "inPeak", "txPeak", "rxFrames", "rxUnder", "rxBufMs", "aec",
    "recovery", "stalled", "trackState", "trackMuted", "gum", "cam", "ageMs", "gumMs", "err",
)


def _sanitize_page_diag(raw: dict) -> dict[str, object]:
    out: dict[str, object] = {}
    for k in _DIAG_KEYS:
        if k not in raw or raw[k] is None:
            continue
        v = raw[k]
        if isinstance(v, bool):
            out[k] = v
        elif isinstance(v, int):
            out[k] = v
        elif isinstance(v, float):
            out[k] = round(v, 3)
        elif isinstance(v, str):
            clean = re.sub(r"[\r\n\t]+", " ", v).strip()[:120]
            if clean:
                out[k] = clean
    return out


def _format_page_diag(diag: dict[str, object]) -> str:
    return ", ".join(f"{k}={diag[k]}" for k in _DIAG_KEYS if k in diag)


def _find_audio_send_track(ready: dict) -> dict:
    """Extract the audio send track from v3 media.ready sendTracks[]."""
    tracks = ready.get("sendTracks")
    if isinstance(tracks, list):
        for t in tracks:
            if isinstance(t, dict) and t.get("media") == "audio" and t.get("direction") == "send":
                return t
    return {}


def _find_video_send_track(ready: dict) -> dict | None:
    """Extract the video send track from v3 media.ready sendTracks[], if present."""
    tracks = ready.get("sendTracks")
    if isinstance(tracks, list):
        for t in tracks:
            if isinstance(t, dict) and t.get("media") == "video" and t.get("direction") == "send":
                return t
    return None


class CallSession:
    """One call answered/joined from Telegram: owns the media socket and the page that plays its audio/video."""

    def __init__(self, web_: CallWeb, entry: dict, owner_token: str, readied: bool, *,
                 camera_enabled: bool = False, video_receive: bool = False):
        self.web = web_
        self.entry = entry
        self.call_id: str = entry["call_id"]
        self.owner_token = owner_token
        self.readied = readied
        self.media = None
        self.send_track: int | None = None
        self.send_gen: int | None = None
        self.rate = 16000
        self.frame = 320
        self._tx_seq = 0
        self._tx_samples = 0
        self._tx_last_ts = -1
        # Video tracks (Calls Protocol v3)
        self.camera_enabled: bool = bool(camera_enabled)
        self.video_receive: bool = bool(video_receive)
        self.watching: bool = True
        self.unwatched_tracks: set[int] = set()
        self._local_watching: bool = True
        self._daemon_watching: bool = True
        self._daemon_unwatched_tracks: set[int] = set()
        self._watch_lock = asyncio.Lock()
        self._ever_unwatched: bool = False
        self.video_send_track: int | None = None
        self.video_send_gen: int | None = None
        self.video_send_format: dict | None = None
        self.video_send_active: bool = False
        self._video_started_key: tuple[int, int] | None = None
        self._vtx_seq = 0
        self.video_rx_tracks: dict[int, dict] = {}  # trackId -> track metadata for UI
        self._rx_seen_kf: set[int] = set()
        self._rx_need_kf: set[int] = set()
        self._rx_last_kf_req: dict[int, float] = {}
        self._initial_kf_tasks: dict[int, asyncio.Task] = {}
        self._tx_need_kf: bool = False
        self._tx_last_kf_req: float = 0.0
        self.active_ws: web.WebSocketResponse | None = None
        self.muted = False
        self.changed = asyncio.Event()
        self.task: asyncio.Task | None = None
        self.grace_task: asyncio.Task | None = None
        self.closed = False
        # audio/video flow, for the "no sound/video" diagnosis
        self.rx_chunks = 0
        self.rx_to_page = 0
        self.tx_chunks = 0
        self.tx_nonzero_chunks = 0
        self.tx_peak = 0
        self.tx_trimmed_samples = 0
        self._tx_backlog = 0.0  # estimated samples queued in agent-wechat's uplink
        self._tx_backlog_at = 0.0
        self.rx_video_frames = 0
        self.tx_video_frames = 0
        self.page_diag: dict[str, object] = {}
        self.watch_task: asyncio.Task | None = None
        self.ending_task: asyncio.Task | None = None

    @property
    def attached(self) -> bool:
        return self.media is not None and not self.closed

    def effective_watching(self) -> bool:
        """True when an attached, visible page wants incoming video."""
        if self.closed or self.entry["terminal"] or self.active_ws is None or self.active_ws.closed:
            return False
        if not self.web.is_ws_visible(self.active_ws):
            return False
        return self.watching

    def watches_track(self, track_id: int) -> bool:
        return self.effective_watching() and track_id not in self.unwatched_tracks

    async def _participant_name(self, participant_id: str | None) -> str:
        if not participant_id:
            return self.entry.get("caller_name") or ""
        contact_id = ""
        part_display = ""
        for p in self.entry.get("participants") or []:
            if isinstance(p, dict) and participant_id in (p.get("participantId"), p.get("contactId")):
                contact_id = str(p.get("contactId") or "")
                part_display = str(p.get("displayName") or p.get("nickname") or "").strip()
                break
        cid = contact_id or participant_id
        for mapping in (self.entry.get("invitees"), self.entry.get("participant_names")):
            if isinstance(mapping, dict) and cid in mapping and mapping[cid]:
                return str(mapping[cid])
        if remark := self.web.bridge._known_remark(cid):
            return remark
        thread_id = self.entry.get("thread_id") or ""
        if cached := self.web.bridge.names.get((thread_id, cid)):
            return cached
        if part_display:
            return part_display
        if self.entry.get("kind") != "conference":
            return self.entry.get("caller_name") or cid
        if cid == self.entry.get("caller_id") and self.entry.get("caller_name"):
            return str(self.entry["caller_name"])
        try:
            name = await self.web.bridge._sender_name({
                "threadId": thread_id,
                "senderId": cid,
            })
            if not contact_id and name == cid:
                # Avoid caching an unresolved opaque participantId before call.state maps it to contactId.
                self.web.bridge.names.pop((thread_id, cid), None)
            return name or cid
        except Exception:
            return cid

    async def refresh_participant_names(self) -> None:
        for meta in list(self.video_rx_tracks.values()):
            pid = meta.get("participantId")
            if pid:
                name = await self._participant_name(pid)
                if name and name != meta.get("name"):
                    meta["name"] = name

    async def _register_video_rx_track(self, track: dict) -> None:
        tid = track.get("id")
        if not isinstance(tid, int) or tid <= 0:
            return
        self.video_receive = True
        fmt = track.get("format") or {}
        pid = track.get("participantId")
        name = await self._participant_name(str(pid) if pid else None)
        self.video_rx_tracks[tid] = {
            "id": tid,
            "codec": fmt.get("codec") or "jpeg",
            "mode": fmt.get("mode") or "",
            "participantId": str(pid) if pid else "",
            "name": name,
            "active": bool(track.get("active", True)),
        }

    def video_send_state(self) -> dict | None:
        if self.video_send_track is None or self.video_send_gen is None:
            return None
        fmt = self.video_send_format or {}
        return {
            "id": self.video_send_track,
            "generation": self.video_send_gen,
            "codec": fmt.get("codec") or "jpeg",
            "mode": fmt.get("mode") or "transcoded",
            "maxWidth": int(fmt.get("maxWidth") or 640),
            "maxHeight": int(fmt.get("maxHeight") or 480),
            "maxFps": int(fmt.get("maxFps") or 15),
            "bitrateKbps": int(fmt.get("bitrateKbps") or 600),
            "active": bool(self.video_send_active),
        }

    def video_tracks_state(self) -> list[dict]:
        return [
            {**t, "watching": self.watches_track(tid)}
            for tid, t in self.video_rx_tracks.items()
            if t.get("active", True)
        ]

    async def run(self) -> None:
        bridge = self.web.bridge
        try:
            loop = asyncio.get_running_loop()
            outgoing = self.entry.get("direction") == "outgoing"
            deadline = loop.time() + (OUTGOING_CONNECT_TIMEOUT_SECONDS if outgoing else CONNECT_TIMEOUT_SECONDS)
            while self.entry["stage"] != "connected":
                if self.entry["terminal"] or self.closed:
                    return
                remaining = deadline - loop.time()
                if remaining <= 0:
                    if outgoing:
                        await self.web.hangup(self.entry, quiet=True, status="⚪ 对方长时间未接听，已取消呼叫")
                    else:
                        await self.web.report(self.entry, "通话长时间未接通，已挂断")
                        await self.web.hangup(self.entry, quiet=True)
                    return
                self.changed.clear()
                try:
                    await asyncio.wait_for(self.changed.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    pass
            if self.entry["terminal"] or self.closed:
                return
            sock, ready = await bridge.wx.call_media(self.call_id, bridge._calls_client_id, self.owner_token)
            self.media = sock
            send = _find_audio_send_track(ready)
            fmt = send.get("format") or bridge._calls_audio_format
            if int(fmt.get("channels") or 1) != 1:
                raise CallActionError(f"不支持的通话音频格式：{fmt}")
            self.rate = int(fmt.get("sampleRate") or 16000)
            self.frame = max(1, self.rate * int(fmt.get("frameMs") or 20) // 1000)
            self.send_track = send.get("id")
            self.send_gen = send.get("generation")
            vsend = _find_video_send_track(ready)
            if vsend is not None:
                self.video_send_track = vsend.get("id")
                self.video_send_gen = vsend.get("generation")
                self.video_send_format = vsend.get("format") if isinstance(vsend.get("format"), dict) else {}
                self.video_send_active = bool(vsend.get("active", self.camera_enabled))
            for rtrack in ready.get("receiveTracks") or []:
                if isinstance(rtrack, dict) and rtrack.get("media") == "video":
                    await self._register_video_rx_track(rtrack)
            if self.closed:
                return
            await self._start_send()
            if self.video_send_active and self.camera_enabled:
                await self._start_video_send()
            await self.web.sync_watch(self)
            for tid, meta in list(self.video_rx_tracks.items()):
                if meta.get("active", True) and meta.get("codec") in ("h264", "h265") and self.watches_track(tid):
                    self._schedule_initial_keyframe(tid)
            await self.web.push_state(self.entry)
            log.info("Call %s media attached: %d Hz, frame %d, send track %s, video send %s%s",
                     self.call_id, self.rate, self.frame, self.send_track, self.video_send_track,
                     f", video receive {self._rx_tracks_desc()}" if self.video_rx_tracks else "")
            self.watch_task = asyncio.create_task(self._watch_audio())
            media_error = None
            async for ev in sock.events():
                etype = ev.get("type")
                if etype in ("call.error", "protocol.error"):
                    # agent-wechat >= 3.5.0 names the reason before it closes the media socket mid-call.
                    media_error = ev.get("code") or etype
                    log.warning("Call %s media error from agent-wechat: %s%s", self.call_id, media_error,
                                " (uplink audio queue full)" if media_error == "capacity" else "")
                elif etype == "audio.chunk":
                    await self._to_page(ev)
                elif etype == "video.frame":
                    await self._video_to_page(ev)
                elif etype in ("track.added", "track.updated"):
                    await self.on_track_event(ev)
                elif etype == "track.removed":
                    await self._on_track_removed(ev.get("trackId"))
                elif etype == "video.keyframe_requested":
                    await self._send_page_json({
                        "type": "keyframe_requested",
                        "trackId": ev.get("trackId"),
                        "generation": ev.get("generation"),
                    })
            if not self.closed and not self.entry["terminal"] and MEDIA_CLOSE_GRACE_SECONDS > 0:
                grace_deadline = loop.time() + MEDIA_CLOSE_GRACE_SECONDS
                while not self.closed and not self.entry["terminal"]:
                    remaining = grace_deadline - loop.time()
                    if remaining <= 0:
                        break
                    self.changed.clear()
                    try:
                        await asyncio.wait_for(self.changed.wait(), timeout=remaining)
                    except asyncio.TimeoutError:
                        break
            if not self.closed and not self.entry["terminal"]:
                log.warning("Call %s media socket closed while the call was still live", self.call_id)
                reason = MEDIA_ERRORS.get(media_error) or CALL_ERRORS.get(media_error)
                await self.web.report(self.entry, f"通话音频连接已断开：{reason}" if reason else "通话音频连接已断开")
                await self.web.hangup(self.entry, quiet=True)
        except asyncio.CancelledError:
            raise
        except CallActionError as e:
            await self.web.report(self.entry, str(e))
            await self.web.hangup(self.entry, quiet=True)
        except (OSError, WeChatError, asyncio.TimeoutError, ValueError) as e:
            log.warning("Call %s media failed: %s", self.call_id, e)
            if not self.entry["terminal"]:
                await self.web.report(self.entry, f"通话音频连接失败：{e}")
                await self.web.hangup(self.entry, quiet=True)
        except Exception:
            log.exception("Call %s media relay crashed", self.call_id)
            if not self.entry["terminal"]:
                await self.web.report(self.entry, "通话媒体中转异常中断")
                await self.web.hangup(self.entry, quiet=True)
        finally:
            await self.close()

    async def _watch_audio(self) -> None:
        """Log once if, shortly after the media socket attached, audio is not flowing in some direction."""
        await asyncio.sleep(AUDIO_CHECK_SECONDS)
        if self.closed or self.entry["terminal"]:
            return
        await self._watch_video()
        if not self.rx_chunks:
            log.warning("Call %s: no audio from WeChat %ds after the media socket attached", self.call_id,
                        AUDIO_CHECK_SECONDS)
        elif not self.rx_to_page:
            log.warning("Call %s: WeChat audio is arriving but no call page is attached to play it", self.call_id)
        if not self.tx_chunks:
            diag_str = _format_page_diag(self.page_diag)
            extra = f", {diag_str}" if diag_str else ""
            log.warning("Call %s: no microphone audio from the call page %ds after the media socket attached "
                        "(page attached: %s, muted: %s%s)", self.call_id, AUDIO_CHECK_SECONDS,
                        self.active_ws is not None, self.muted, extra)
        elif not self.muted and (not self.tx_nonzero_chunks or self.tx_peak < SILENT_MIC_PEAK_THRESHOLD):
            diag_str = _format_page_diag(self.page_diag)
            extra = f", {diag_str}" if diag_str else ""
            log.warning("Call %s: %d microphone chunks arrived in %ds but audio is silent "
                        "(nonzero: %d, peak: %d, muted: %s%s)", self.call_id, self.tx_chunks,
                        AUDIO_CHECK_SECONDS, self.tx_nonzero_chunks, self.tx_peak, self.muted, extra)

    def _rx_tracks_desc(self) -> str:
        """Compact "id codec/mode" list of the video receive tracks, for logs."""
        return ", ".join(
            f"{tid} {meta.get('codec') or '?'}/{meta.get('mode') or '?'}"
            + ("" if meta.get("active", True) else " inactive")
            for tid, meta in self.video_rx_tracks.items()
        )

    async def _watch_video(self) -> None:
        """Warn (and nudge a keyframe) if an active video receive track has delivered no frames yet."""
        active = [tid for tid, meta in self.video_rx_tracks.items() if meta.get("active", True)]
        if self.rx_video_frames or not active or self._ever_unwatched or not self.effective_watching():
            return
        log.warning("Call %s: no video from WeChat %ds after the media socket attached (receive tracks: %s); "
                    "agent-wechat produced no frames -- set WX_CALL_VIDEO_TRACE=1 on agent-wechat to see why "
                    "(a jpeg/transcoded track needs FFmpeg with the hevc/h264 decoders and the mjpeg encoder)",
                    self.call_id, AUDIO_CHECK_SECONDS, self._rx_tracks_desc())
        for tid in active:
            await self._maybe_request_keyframe(tid)

    async def _start_send(self) -> None:
        if self.media is not None and self.send_track is not None and self.send_gen is not None:
            self._tx_seq = 0
            self._tx_samples = 0
            self._tx_last_ts = -1
            self._tx_backlog = 0.0
            await self.media.send_json({"type": "track.start", "trackId": self.send_track, "generation": self.send_gen})

    async def _start_video_send(self) -> None:
        if self.media is None or self.video_send_track is None or self.video_send_gen is None:
            return
        key = (self.video_send_track, self.video_send_gen)
        if self._video_started_key == key:
            return
        self._vtx_seq = 0
        self._tx_need_kf = False
        self._video_started_key = key
        await self.media.send_json({
            "type": "track.start",
            "trackId": self.video_send_track,
            "generation": self.video_send_gen,
        })

    def _schedule_initial_keyframe(self, track_id: int) -> None:
        if (self.closed or track_id <= 0 or track_id in self._rx_seen_kf
                or track_id in self._initial_kf_tasks or not self.watches_track(track_id)):
            return

        async def _wait_and_req() -> None:
            try:
                await asyncio.sleep(INITIAL_KEYFRAME_WAIT_SECONDS)
                if (not self.closed and not self.entry["terminal"] and track_id not in self._rx_seen_kf
                        and self.watches_track(track_id)
                        and self.video_rx_tracks.get(track_id, {}).get("active", True)):
                    await self._maybe_request_keyframe(track_id)
            finally:
                self._initial_kf_tasks.pop(track_id, None)

        self._initial_kf_tasks[track_id] = asyncio.create_task(_wait_and_req())

    async def _on_track_removed(self, track_id) -> None:
        if isinstance(track_id, int) and track_id in self.video_rx_tracks:
            self.video_rx_tracks.pop(track_id, None)
            self.unwatched_tracks.discard(track_id)
            self._daemon_unwatched_tracks.discard(track_id)
            self._rx_seen_kf.discard(track_id)
            self._rx_need_kf.discard(track_id)
            self._rx_last_kf_req.pop(track_id, None)
            if kf_task := self._initial_kf_tasks.pop(track_id, None):
                kf_task.cancel()
            await self._send_page_json({"type": "video_drop", "trackId": track_id})
            await self.web.push_state(self.entry)
            return
        await self._send_page_json({"type": "drop", "trackId": track_id})

    async def on_track_event(self, event: dict) -> None:
        etype = event.get("type")
        if etype == "track.removed":
            await self._on_track_removed(event.get("trackId"))
            return
        track = event.get("track")
        if not isinstance(track, dict):
            return
        media = track.get("media")
        direction = track.get("direction")
        if media == "video":
            if direction == "send":
                self.video_send_track = track.get("id")
                self.video_send_gen = track.get("generation")
                if isinstance(track.get("format"), dict):
                    self.video_send_format = track["format"]
                self.video_send_active = bool(track.get("active", self.camera_enabled))
                if self.video_send_active and self.camera_enabled:
                    try:
                        await self._start_video_send()
                    except (OSError, WeChatError) as e:
                        log.info("Could not restart video send track for %s: %s", self.call_id, e)
                await self.web.push_state(self.entry)
            elif direction == "receive":
                tid = track.get("id")
                was_active = bool(isinstance(tid, int) and self.video_rx_tracks.get(tid, {}).get("active"))
                await self._register_video_rx_track(track)
                if not track.get("active", True):
                    if isinstance(tid, int):
                        self._rx_seen_kf.discard(tid)
                        if kf_task := self._initial_kf_tasks.pop(tid, None):
                            kf_task.cancel()
                    await self._send_page_json({"type": "video_drop", "trackId": tid})
                elif isinstance(tid, int):
                    if tid in self.unwatched_tracks:
                        await self.web.sync_watch(self)
                    elif (not was_active and self.watches_track(tid)
                          and self.video_rx_tracks.get(tid, {}).get("codec") in ("h264", "h265")):
                        self._schedule_initial_keyframe(tid)
                await self.web.push_state(self.entry)
            return
        await self.on_track_updated(track)

    async def on_track_updated(self, track: dict) -> None:
        if (track.get("media") != "audio"
                or track.get("direction") != "send"
                or track.get("id") != self.send_track):
            return
        self.send_gen = track.get("generation")
        try:
            await self._start_send()
        except (OSError, WeChatError) as e:
            log.info("Could not restart send track for %s: %s", self.call_id, e)

    async def _to_page(self, ev: dict) -> None:
        self.rx_chunks += 1
        ws = self.active_ws
        if ws is None or ws.closed:
            return
        raw_pcm = ev.get("pcm")
        if not isinstance(raw_pcm, (bytes, bytearray)) or not raw_pcm:
            return
        try:
            await ws.send_bytes(struct.pack("<I", int(ev.get("trackId") or 0)) + bytes(raw_pcm))
            self.rx_to_page += 1
        except (ConnectionError, RuntimeError):
            pass

    async def _maybe_request_keyframe(self, track_id: int) -> None:
        if track_id <= 0:
            return
        now = time.monotonic()
        if now - self._rx_last_kf_req.get(track_id, 0.0) < KEYFRAME_REQ_COOLDOWN:
            return
        self._rx_last_kf_req[track_id] = now
        await self.request_keyframe(track_id)

    async def _video_to_page(self, ev: dict) -> None:
        self.rx_video_frames += 1
        ws = self.active_ws
        if ws is None or ws.closed:
            return
        payload = ev.get("payload")
        if not isinstance(payload, (bytes, bytearray)) or not payload:
            return
        track_id = int(ev.get("trackId") or 0)
        if not self.watches_track(track_id):
            self._rx_seen_kf.discard(track_id)
            self._rx_need_kf.discard(track_id)
            return
        kind = int(ev.get("kind") or WXCM_KIND_JPEG)
        flags = int(ev.get("flags") or 0)
        inter_coded = kind in (WXCM_KIND_H264, WXCM_KIND_H265)
        is_keyframe = bool(flags & 0x01)
        # Drop video frames early if the browser socket write buffer is backed up so audio stays crisp.
        transport = getattr(ws, "_req", None)
        tr = getattr(transport, "transport", None) if transport is not None else None
        if tr is not None and getattr(tr, "get_write_buffer_size", lambda: 0)() > VIDEO_WS_MAX_BUFFER:
            if inter_coded:
                self._rx_need_kf.add(track_id)
                await self._maybe_request_keyframe(track_id)
            return
        if inter_coded:
            if is_keyframe:
                self._rx_seen_kf.add(track_id)
                if kf_task := self._initial_kf_tasks.pop(track_id, None):
                    kf_task.cancel()
            elif track_id not in self._rx_seen_kf:
                self._rx_need_kf.add(track_id)
        if inter_coded and track_id in self._rx_need_kf:
            if not is_keyframe:
                await self._maybe_request_keyframe(track_id)
                return
            self._rx_need_kf.discard(track_id)
        try:
            frame = encode_wxv1_frame(
                track_id,
                kind,
                flags,
                int(ev.get("timestampMicros") or 0),
                bytes(payload),
            )
            await ws.send_bytes(frame)
        except (ConnectionError, RuntimeError, ValueError):
            pass

    async def _send_page_json(self, obj: dict) -> None:
        ws = self.active_ws
        if ws is not None and not ws.closed:
            try:
                await ws.send_json(obj)
            except (ConnectionError, RuntimeError):
                pass

    async def from_page(self, ws: web.WebSocketResponse, data: bytes) -> None:
        if (ws is not self.active_ws or self.muted or self.closed or self.entry["terminal"]
                or self.media is None or self.send_track is None or self.send_gen is None):
            return
        if len(data) & 1:
            data = data[:-1]
        if not data or len(data) > MAX_PCM_CHUNK:
            return
        self.tx_chunks += 1
        peak = 0
        if any(data):
            self.tx_nonzero_chunks += 1
            samples = array.array("h")
            samples.frombytes(data)
            if sys.byteorder != "little":
                samples.byteswap()
            lo, hi = min(samples), max(samples)
            peak = -lo if -lo > hi else hi
            if peak > self.tx_peak:
                self.tx_peak = peak
        if self._trim_tx_backlog(len(data) // 2, peak):
            return
        try:
            self._tx_seq += 1
            ts = self._tx_samples * 1_000_000 // max(1, self.rate)
            if ts <= self._tx_last_ts:
                ts = self._tx_last_ts + 1
            self._tx_last_ts = ts
            self._tx_samples += len(data) // 2
            frame = encode_wxcm_frame(
                self.send_track, self.send_gen, data,
                kind=WXCM_KIND_PCM_S16LE, sequence=self._tx_seq, timestamp_micros=ts,
            )
            await self.media.send_bytes(frame)
        except (OSError, WeChatError):
            pass

    def _trim_tx_backlog(self, n: int, peak: int) -> bool:
        """Track agent-wechat's uplink queue; True means drop this chunk to keep WeChat's delay bounded."""
        now = time.monotonic()
        rate = max(1, self.rate)
        if self._tx_backlog_at:
            self._tx_backlog = max(0.0, self._tx_backlog - (now - self._tx_backlog_at) * rate)
        self._tx_backlog_at = now
        after_ms = (self._tx_backlog + n) * 1000 / rate
        if after_ms > TX_BACKLOG_HARD_MS or (after_ms > TX_BACKLOG_SOFT_MS and peak < TX_QUIET_PEAK):
            self.tx_trimmed_samples += n
            return True
        self._tx_backlog += n
        return False

    async def _maybe_recover_tx_video(self, *, inter_coded: bool) -> None:
        sock = self.web.bridge._calls_sock
        can_clear = sock is not None and not sock.closed and getattr(sock, "protocol_version", 3) >= 4
        if not (inter_coded or can_clear):
            return
        now = time.monotonic()
        if now - self._tx_last_kf_req < KEYFRAME_REQ_COOLDOWN:
            return
        self._tx_last_kf_req = now
        if inter_coded:
            await self._send_page_json({
                "type": "keyframe_requested",
                "trackId": self.video_send_track,
                "generation": self.video_send_gen,
            })
        if can_clear:
            self.web._spawn(self.web.clear_video(self))

    async def from_page_video(self, ws: web.WebSocketResponse, data: bytes) -> None:
        if (ws is not self.active_ws or not self.camera_enabled or not self.video_send_active
                or self.closed or self.entry["terminal"]
                or self.media is None or self.video_send_track is None or self.video_send_gen is None):
            return
        parsed = decode_wxv1_frame(data)
        if parsed is None:
            return
        if parsed["id"] and parsed["id"] != self.video_send_gen:
            return  # drop frame encoded for an older generation
        inter_coded = parsed["kind"] in (WXCM_KIND_H264, WXCM_KIND_H265)
        is_keyframe = bool(parsed["flags"] & 0x01)
        if getattr(self.media, "write_buffer_size", lambda: 0)() > VIDEO_WS_MAX_BUFFER * 2:
            if inter_coded:
                self._tx_need_kf = True
            await self._maybe_recover_tx_video(inter_coded=inter_coded)
            return
        if inter_coded and self._tx_need_kf:
            if not is_keyframe:
                await self._maybe_recover_tx_video(inter_coded=True)
                return
            self._tx_need_kf = False
        self._vtx_seq += 1
        self.tx_video_frames += 1
        try:
            frame = encode_wxcm_frame(
                self.video_send_track,
                self.video_send_gen,
                parsed["payload"],
                kind=parsed["kind"],
                flags=parsed["flags"],
                sequence=self._vtx_seq,
                timestamp_micros=parsed["timestampMicros"],
            )
            await self.media.send_bytes(frame)
        except (OSError, WeChatError, ValueError):
            pass

    async def request_keyframe(self, track_id: int) -> None:
        if self.media is None or track_id <= 0 or not self.watches_track(track_id):
            return
        try:
            await self.media.send_json({"type": "video.request_keyframe", "trackId": int(track_id)})
        except (OSError, WeChatError):
            pass

    def attach(self, ws: web.WebSocketResponse) -> None:
        self.active_ws = ws
        if self.grace_task and not self.grace_task.done():
            self.grace_task.cancel()
        self.grace_task = None

    def detach(self, ws: web.WebSocketResponse) -> None:
        if self.active_ws is not ws:
            return
        self.active_ws = None
        if self.closed or self.entry["terminal"]:
            return
        self.grace_task = asyncio.create_task(self._grace())

    async def _grace(self) -> None:
        await asyncio.sleep(DETACH_GRACE_SECONDS)
        if self.active_ws is None and not self.closed and not self.entry["terminal"]:
            await self.web.hangup(self.entry, quiet=True, status="📴 通话界面已关闭，已自动挂断")

    def schedule_ending_close(self) -> None:
        if self.closed or (self.ending_task is not None and not self.ending_task.done()):
            return
        self.ending_task = asyncio.create_task(self._ending_close())

    async def _ending_close(self) -> None:
        await asyncio.sleep(ENDING_MEDIA_GRACE_SECONDS)
        if not self.closed:
            await self.close()

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.changed.set()
        if self.watch_task and not self.watch_task.done():
            self.watch_task.cancel()
        for kf_task in list(self._initial_kf_tasks.values()):
            if not kf_task.done():
                kf_task.cancel()
        self._initial_kf_tasks.clear()
        if self.ending_task and not self.ending_task.done() and self.ending_task is not asyncio.current_task():
            self.ending_task.cancel()
        if self.media is not None:
            diag_str = _format_page_diag(self.page_diag)
            tx_silent = bool(self.tx_chunks and (not self.tx_nonzero_chunks or self.tx_peak < SILENT_MIC_PEAK_THRESHOLD))
            tx_detail = f" (nonzero {self.tx_nonzero_chunks}, peak {self.tx_peak})" if self.tx_chunks else ""
            if self.tx_trimmed_samples:
                # Mic audio dropped because the page sent it faster than WeChat plays it out.
                tx_detail += f", {self.tx_trimmed_samples * 1000 // max(1, self.rate)} ms trimmed to keep WeChat in sync"
            extra = (f" ({diag_str})"
                     if diag_str and (not self.tx_chunks or tx_silent or not self.rx_to_page or self.page_diag.get("err"))
                     else "")
            under = self.page_diag.get("rxUnder")
            # Each underrun is a gap the user heard in WeChat's audio; the page reports the total every few seconds.
            play_detail = (f", page playback underruns {under} (jitter buffer {self.page_diag.get('rxBufMs', '?')} ms)"
                           if isinstance(under, int) and not isinstance(under, bool) and self.rx_to_page and not extra
                           else "")
            log.info("Call %s audio: %d chunks from WeChat (%d relayed to the page)%s, %d mic chunks from the page%s%s",
                     self.call_id, self.rx_chunks, self.rx_to_page, play_detail, self.tx_chunks, tx_detail, extra)
            if self.rx_video_frames or self.tx_video_frames or self.video_rx_tracks or self.video_send_track is not None:
                log.info("Call %s video: %d frames from WeChat, %d frames from the page (rx tracks: %d%s, send track: %s)",
                         self.call_id, self.rx_video_frames, self.tx_video_frames,
                         len(self.video_rx_tracks),
                         f" [{self._rx_tracks_desc()}]" if self.video_rx_tracks else "", self.video_send_track)
        if self.grace_task and not self.grace_task.done() and self.grace_task is not asyncio.current_task():
            self.grace_task.cancel()
        if self.media is not None:
            await self.media.close()
        if self.task and not self.task.done() and self.task is not asyncio.current_task():
            self.task.cancel()
        if self.readied:
            await self.web.withdraw_readiness()
        if self.web.sessions.get(self.call_id) is self:
            self.web.sessions.pop(self.call_id, None)
        await self.web.push_state(self.entry)
        await self.web.bridge._sync_call_msg(self.entry)


class CallWeb:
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

    # ------------------------------------------------------------------ links / tokens
    def link(self, token: str) -> str:
        if self.app_name and getattr(self.bridge, "bot_me", None) and self.bridge.bot_me.username:
            return f"https://t.me/{self.bridge.bot_me.username}/{quote(self.app_name)}?startapp={token}"
        return f"{self.base_url}/call/{token}"

    def history_link(self, hid: str) -> str:
        """Mini App link (`?startapp=h_<hid>`) or signed browser URL for a combined chat-history record."""
        me = getattr(self.bridge, "bot_me", None)
        if self.app_name and me and me.username:
            return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={HISTORY_PREFIX}{hid}"
        sig = make_history_sig(hid, self.bridge.cfg.telegram.bot_token)
        return f"{self.base_url}/history/{quote(hid)}?sig={sig}"

    def moments_link(self, *, author: str = "", moment_id: str = "") -> str:
        """Mini App link (`?startapp=m_<eid>`) or signed browser URL for WeChat Moments browsing."""
        mid_s = str(moment_id or "").strip()
        auth_s = str(author or "").strip()
        if mid_s and _MOMENT_ID_RE.fullmatch(mid_s):
            eid = f"p_{mid_s}"
        elif auth_s:
            if _MOMENT_AUTHOR_SAFE_RE.fullmatch(auth_s):
                eid = f"a_{auth_s}"
            else:
                eid = f"x_{secrets.token_hex(8)}"
                while len(self._moments_entries) >= 500:
                    self._moments_entries.popitem(last=False)
                self._moments_entries[eid] = (auth_s, "")
        else:
            eid = "feed"
        me = getattr(self.bridge, "bot_me", None)
        if self.app_name and me and me.username:
            return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={MOMENTS_PREFIX}{eid}"
        sig = make_moments_sig(eid, self.bridge.cfg.telegram.bot_token)
        return f"{self.base_url}/moments/{quote(eid)}?sig={sig}"

    def favorites_link(self, *, fav_id: int | None = None, tag: int | None = None, fav_type: str = "") -> str:
        """Mini App link (`?startapp=f_<eid>`) or signed browser URL for WeChat Favorites."""
        if fav_id is not None:
            eid = f"i_{int(fav_id)}"
        elif tag is not None:
            eid = f"t_{int(tag)}"
        elif fav_type and _FAV_TYPE_RE.fullmatch(fav_type):
            eid = f"k_{fav_type}"
        else:
            eid = "list"
        me = getattr(self.bridge, "bot_me", None)
        if self.app_name and me and me.username:
            return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={FAVORITES_PREFIX}{eid}"
        sig = make_favorites_sig(eid, self.bridge.cfg.telegram.bot_token)
        return f"{self.base_url}/favorites/{quote(eid)}?sig={sig}"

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

    def article_link(self, url: str | None) -> str | None:
        """t.me Mini App link for a link card's button (None = keep the plain URL)."""
        kind = self.reader_kind(url) if self.app_name else None
        me = getattr(self.bridge, "bot_me", None)
        if kind is None or not (me and me.username):
            return None
        # other pages keep their exact URL (scheme, fragment); readers use the canonical https form
        key = url.strip() if kind == "link" else articles.normalize_url(url)
        aid = self.bridge.store.article_id(key)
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

    def _new_token(self, kind: str, ref: str) -> str:
        self._prune_tokens()
        token = secrets.token_urlsafe(18)
        while token.startswith((READER_PREFIX, HISTORY_PREFIX, MOMENTS_PREFIX, FAVORITES_PREFIX)):  # reserved for Mini App start parameters
            token = secrets.token_urlsafe(18)
        self.tokens[token] = (kind, ref)
        return token

    def _prune_tokens(self) -> None:
        if len(self.tokens) < 300:
            return
        for token, (kind, ref) in list(self.tokens.items()):
            live = (self.bridge._active_calls.get(ref) if kind == "call" else
                    self.bridge._dial_requests.get(ref) if kind in ("dial", "vdial")
                    else self.bridge._conf_invites.get(ref))
            if live is None and token not in self.clients:
                self.tokens.pop(token, None)
                self.page_diags.pop(token, None)

    def token_for_call(self, entry: dict) -> str:
        if not entry.get("web_token"):
            entry["web_token"] = self._new_token("call", entry["call_id"])
        return entry["web_token"]

    def token_for_invite(self, inv: dict) -> str:
        if not inv.get("web_token"):
            inv["web_token"] = self._new_token("invite", inv["invitation_id"])
        return inv["web_token"]

    def token_for_dial(self, req: dict, *, video: bool = False) -> str:
        if video:
            if not req.get("video_web_token"):
                req["video_web_token"] = self._new_token("vdial", req["dial_id"])
            return req["video_web_token"]
        if not req.get("web_token"):
            req["web_token"] = self._new_token("dial", req["dial_id"])
        return req["web_token"]

    def can_video(self, conference: bool = False) -> bool:
        caps = self.bridge._calls_caps
        return bool(caps.get("conferenceVideo") if conference else caps.get("directVideo"))

    def is_ws_visible(self, ws: web.WebSocketResponse | None) -> bool:
        return bool(ws is not None and not ws.closed and self._ws_visible.get(ws, True))

    async def can_watch_video(self) -> bool:
        """True when the connected agent-wechat daemon supports call.watch (>= 3.6.0)."""
        sock = self.bridge._calls_sock
        if sock is None or sock.closed:
            return False
        if self.bridge._calls_version_sock is not sock:
            self.bridge._calls_daemon_version = await self.bridge.wx.daemon_version()
            self.bridge._calls_version_sock = sock
        ver = self.bridge._calls_daemon_version
        return ver is not None and ver >= CALL_WATCH_MIN_VERSION

    def can_dial(self, conference: bool = False, *, video: bool = False) -> bool:
        caps = self.bridge._calls_caps
        if conference:
            ok = bool(caps.get("conferenceCreate") and caps.get("conferenceAudio"))
            return ok and (not video or self.can_video(True))
        ok = bool(caps.get("directAudio"))
        return ok and (not video or self.can_video(False))

    def can_invite(self, entry: dict) -> bool:
        """More people can be invited into a connected group call this bridge started and still owns."""
        return (entry["kind"] == "conference" and entry.get("direction") == "outgoing"
                and entry["stage"] == "connected" and not entry["terminal"]
                and self.has_session(entry["call_id"])
                and bool(self.bridge._calls_caps.get("conferenceInvite")))

    async def invite(self, entry: dict, contact_ids: list[str], names: dict[str, str]) -> None:
        if not self.can_invite(entry):
            raise CallActionError("群通话已结束，或当前 agent-wechat 不支持追加邀请")
        if not contact_ids:
            raise CallActionError("还没有选择要邀请的群成员")
        if len(contact_ids) > MAX_INVITEES:
            raise CallActionError(f"一次最多邀请 {MAX_INVITEES} 人")
        res = await self._command({"type": "call.invite", "callId": entry["call_id"], "contactIds": contact_ids})
        if res.get("status") not in ("accepted", "replayed"):
            raise CallActionError(_err_text(res.get("code"), "agent-wechat 拒绝了邀请"))
        invitees = entry.setdefault("invitees", {})
        failed = entry.setdefault("invite_failed", {})
        for cid in contact_ids:
            invitees[cid] = names.get(cid) or invitees.get(cid) or cid
            failed.pop(cid, None)  # a new attempt: wait for its own result
        await self.bridge._sync_call_msg(entry)

    def can_answer(self, entry: dict) -> bool:
        caps = self.bridge._calls_caps
        if entry["kind"] != "direct" or not caps.get("directAudio"):
            return False
        if entry.get("call_type", "voice") == "video":
            return self.can_video(False)
        return True

    def can_join(self, *, video: bool = False) -> bool:
        caps = self.bridge._calls_caps
        ok = bool(caps.get("conferenceJoin") and caps.get("conferenceAudio"))
        return ok and (not video or self.can_video(True))

    def has_session(self, call_id: str) -> bool:
        sess = self.sessions.get(call_id)
        return sess is not None and not sess.closed

    # ------------------------------------------------------------------ bridge hooks
    async def on_entry_changed(self, entry: dict) -> None:
        sess = self.sessions.get(entry["call_id"])
        if sess is not None:
            sess.changed.set()
            if entry["terminal"] and not sess.closed:
                if entry.get("stage") == "ending":
                    sess.schedule_ending_close()
                    await self.push_state(entry)
                    return
                await sess.close()
                return  # close() pushes the final state
            if not sess.closed and sess.video_rx_tracks:
                await sess.refresh_participant_names()
        await self.push_state(entry)

    async def on_track_event(self, event: dict) -> None:
        sess = self.sessions.get(event.get("callId") or "")
        if sess is not None and not sess.closed:
            await sess.on_track_event(event)

    async def on_track_updated(self, event: dict) -> None:
        await self.on_track_event(event)

    async def on_invite_changed(self, inv: dict) -> None:
        if inv.get("web_token"):
            await self._push_token(inv["web_token"])

    async def on_dial_changed(self, req: dict) -> None:
        if req.get("call_id"):
            return
        for key in ("web_token", "video_web_token"):
            if tok := req.get(key):
                await self._push_token(tok)

    async def report(self, entry: dict, text: str) -> None:
        token = entry.get("web_token")
        for ws in list(self.clients.get(token, ())) if token else ():
            await _safe_send(ws, {"type": "error", "message": text})
        if entry.get("chat_id"):
            await self.bridge._report(entry["chat_id"], entry.get("msg_id"), text)

    # ------------------------------------------------------------------ call control
    async def _command(self, payload: dict) -> dict:
        sock = self.bridge._calls_sock
        if sock is None or sock.closed:
            raise CallActionError("通话信令未连接，请稍后重试")
        try:
            return await sock.command(payload)
        except (OSError, WeChatError, asyncio.TimeoutError) as e:
            raise CallActionError(f"通话指令发送失败：{e}") from None

    async def _ready(self, scope: dict, *, video: dict | None = None) -> dict:
        cmd: dict = {"type": "call.ready", "ready": True,
                     "format": self.bridge._calls_audio_format, "scope": scope}
        if video is not None:
            cmd["video"] = video
        return await self._command(cmd)

    async def withdraw_readiness(self) -> None:
        if self._ready_holds > 0 or getattr(self.bridge, "_reject_ready_holds", 0) > 0:
            return
        if any(s.readied and not s.closed for s in self.sessions.values()):
            return  # another live call still needs it
        sock = self.bridge._calls_sock
        if sock is None or sock.closed:
            return
        try:
            await sock.command({"type": "call.ready", "ready": False, "format": self.bridge._calls_audio_format})
        except Exception:
            pass

    async def answer(self, entry: dict, ws: web.WebSocketResponse | None, *,
                     video_caps: dict | None = None, camera_enabled: bool | None = None) -> None:
        if entry.get("answering") or entry.get("rejecting") or self.has_session(entry["call_id"]):
            raise CallPending("正在处理中…")
        if entry["terminal"] or entry["stage"] not in ("pending", "offered"):
            raise CallActionError("来电已结束或已在其他设备处理")
        if not self.can_answer(entry):
            raise CallActionError("当前 agent-wechat 不支持接听该通话")
        is_video = entry.get("call_type") == "video"
        want_cam = bool(is_video if camera_enabled is None else camera_enabled) if is_video else False
        ready_video = _sanitize_video_caps(video_caps) if (is_video and self.can_video(False)) else None
        entry["answering"] = True
        self._ready_holds += 1
        readied = False
        claimed = False
        try:
            call_id = entry["call_id"]
            if entry["stage"] == "pending":
                entry["offered_event"].clear()
                res = await self._ready(
                    {"kind": "offer", "callId": call_id, "expectedRevision": entry["revision"]},
                    video=ready_video,
                )
                if res.get("status") != "error":
                    readied = True
                else:
                    code = res.get("code")
                    if code == "offer_expired" and entry["stage"] == "pending" and not entry["terminal"]:
                        try:
                            await asyncio.wait_for(entry["offered_event"].wait(), timeout=2.0)
                        except asyncio.TimeoutError:
                            pass
                    if not (entry["stage"] == "offered" or entry["terminal"]):
                        raise CallActionError(_err_text(code, "接听失败"))
                if entry["stage"] == "pending" and not entry["terminal"]:
                    try:
                        await asyncio.wait_for(entry["offered_event"].wait(), timeout=10.0)
                    except asyncio.TimeoutError:
                        raise CallActionError("等待来电就绪超时") from None
                if not readied and ready_video is not None and entry["stage"] == "offered" and not entry["terminal"]:
                    res = await self._ready({"kind": "all"}, video=ready_video)
                    if res.get("status") != "error":
                        readied = True
            elif ready_video is not None:
                res = await self._ready({"kind": "all"}, video=ready_video)
                if res.get("status") != "error":
                    readied = True
            if entry["terminal"] or entry["stage"] != "offered":
                raise CallActionError("来电已结束或已在其他设备处理")

            def _answer_cmd() -> dict:
                cmd: dict = {"type": "call.answer", "callId": call_id, "expectedRevision": entry["revision"]}
                if is_video:
                    cmd["cameraEnabled"] = want_cam
                return cmd

            res = await self._command(_answer_cmd())
            if res.get("status") == "error" and res.get("code") == "media_not_ready" and not readied:
                await self._ready({"kind": "all"}, video=ready_video)
                readied = True
                res = await self._command(_answer_cmd())
            if res.get("status") == "error" and res.get("code") == "stale" and entry["stage"] == "offered":
                res = await self._command(_answer_cmd())
            if res.get("status") not in ("accepted", "replayed"):
                code = res.get("code")
                if code in ("offer_expired", "already_claimed", "not_owner") and not entry["terminal"]:
                    entry["terminal"] = True
                    entry["stage"] = "ended"
                    entry["status_text"] = f"⚪ {_err_text(code, '接听失败')}"
                    await self.bridge._sync_call_msg(entry)
                raise CallActionError(_err_text(code, "接听失败"))
            owner_token = res.get("ownerToken")
            if not owner_token:
                raise CallActionError("agent-wechat 未返回通话凭证，无法接管音频")
            claimed = True
            entry["answered_by_tg"] = True
            entry["status_text"] = "🟡 正在接通…"
            if entry["stage"] == "offered":
                entry["stage"] = "connecting"
            self._start_session(entry, owner_token, readied, ws, camera_enabled=want_cam,
                                video_receive=ready_video is not None)
        finally:
            entry["answering"] = False
            self._ready_holds = max(0, self._ready_holds - 1)
            if readied and not claimed:
                await self.withdraw_readiness()
        await self.bridge._sync_call_msg(entry)

    async def join(self, inv: dict, ws: web.WebSocketResponse | None, *,
                   video_caps: dict | None = None, camera_enabled: bool | None = None) -> None:
        if inv.get("joining") or inv.get("joined_call"):
            raise CallPending("正在加入中…")
        if not self.can_join():
            raise CallActionError("当前 agent-wechat 不支持加入群语音通话")
        want_video = self.can_video(True)
        want_cam = bool(camera_enabled) if want_video else False
        ready_video = _sanitize_video_caps(video_caps) if want_video else None
        inv["joining"] = True
        self._ready_holds += 1
        readied = False
        claimed = False
        try:
            res = await self._ready({"kind": "outgoing"}, video=ready_video)
            if res.get("status") == "error":
                raise CallActionError(_err_text(res.get("code"), "加入失败"))
            readied = True
            join_cmd: dict = {"type": "call.join", "invitationId": inv["invitation_id"],
                              "invitationRevision": inv.get("revision", 0)}
            if camera_enabled is not None:
                join_cmd["cameraEnabled"] = want_cam
            res = await self._command(join_cmd)
            if res.get("status") not in ("accepted", "replayed") or not res.get("callId"):
                raise CallActionError(_err_text(res.get("code"), "加入失败"))
            owner_token = res.get("ownerToken")
            if not owner_token:
                raise CallActionError("agent-wechat 未返回通话凭证，无法接管音频")
            claimed = True
            call_id = res["callId"]
            entry = self.bridge._new_call_entry(
                call_id, kind="conference", call_type="video" if want_cam else "voice",
                caller_id=inv.get("caller_id") or "",
                caller_name=inv.get("caller_name") or "", thread_id=inv.get("group_id") or "",
                stage="connecting", revision=0,
            )
            entry.update(chat_id=inv.get("chat_id"), msg_id=inv.get("msg_id"), answered_by_tg=True,
                         status_text="🟡 正在加入…")
            token = self.token_for_invite(inv)
            entry["web_token"] = token
            self.tokens[token] = ("call", call_id)
            inv["joined_call"] = call_id
            self._start_session(entry, owner_token, readied, ws, camera_enabled=want_cam,
                                video_receive=ready_video is not None)
            await self.bridge._replay_orphan_call_state(call_id)
        finally:
            inv["joining"] = False
            self._ready_holds = max(0, self._ready_holds - 1)
            if readied and not claimed:
                await self.withdraw_readiness()
        await self.bridge._sync_call_msg(entry)

    async def dial(self, req: dict, ws: web.WebSocketResponse | None, *,
                   call_type: str | None = None, video_caps: dict | None = None,
                   camera_enabled: bool | None = None) -> None:
        """Place the call a /call request asked for (one contact, or a group call)."""
        if req.get("dialing") or req.get("call_id"):
            raise CallPending("正在呼叫…")
        if not req.get("live"):
            raise CallActionError("呼叫已取消或已过期，请重新发送 /call")
        conf = req.get("kind") == "conference"
        ctype = "video" if (call_type or req.get("call_type")) == "video" else "voice"
        is_video = ctype == "video"
        if not self.can_dial(conf, video=is_video):
            raise CallActionError(
                ("当前 agent-wechat 不支持发起微信群视频通话" if conf else "当前 agent-wechat 不支持发起微信视频通话")
                if is_video else
                ("当前 agent-wechat 不支持发起微信群语音通话" if conf else "当前 agent-wechat 不支持发起微信语音通话")
            )
        invitees = list(req.get("selected") or ()) if conf else []
        if conf and not invitees:
            raise CallActionError("还没有选择要邀请的群成员")
        if conf and len(invitees) > MAX_INVITEES:
            raise CallActionError(f"一次最多邀请 {MAX_INVITEES} 人")
        if conf:
            target = {"kind": "conference", "groupId": req["thread_id"], "invitees": invitees}
        else:
            target = {"kind": "direct", "contactId": req["contact_id"]}
        want_cam = bool(True if camera_enabled is None else camera_enabled) if is_video else False
        ready_video = _sanitize_video_caps(video_caps) if (is_video or (conf and self.can_video(True))) else None
        req["dialing"] = True
        self._ready_holds += 1
        readied = False
        claimed = False
        entry = None
        try:
            res = await self._ready({"kind": "outgoing"}, video=ready_video)
            if res.get("status") == "error":
                raise CallActionError(_err_text(res.get("code"), "呼叫失败"))
            readied = True
            dial_cmd: dict = {"type": "call.dial", "callType": ctype, "target": target}
            if is_video:
                dial_cmd["cameraEnabled"] = want_cam
            res = await self._command(dial_cmd)
            if res.get("status") not in ("accepted", "replayed") or not res.get("callId"):
                raise CallActionError(_err_text(res.get("code"), "呼叫失败"))
            owner_token = res.get("ownerToken")
            if not owner_token:
                raise CallActionError("agent-wechat 未返回通话凭证，无法接管音频")
            claimed = True
            call_id = res["callId"]
            entry = self.bridge._new_call_entry(
                call_id, kind="conference" if conf else "direct", call_type=ctype,
                caller_id=req["contact_id"], caller_name=req.get("name") or req["contact_id"],
                thread_id=req["thread_id"], stage="dialing", revision=0,
            )
            entry.update(direction="outgoing", chat_id=req.get("chat_id"), msg_id=req.get("msg_id"),
                         cmd_msg_id=req.get("cmd_msg_id"), bot_cmd_msg_id=req.get("bot_cmd_msg_id"),
                         answered_by_tg=True, status_text="📞 正在发起群通话…" if conf else "📞 正在呼叫…")
            if conf:
                names = req.get("names") or {}
                entry["invitees"] = {cid: names.get(cid) or cid for cid in invitees}
                entry["dial_request_id"] = res.get("requestId") or ""
            active_token = self.token_for_dial(req, video=is_video)
            entry["web_token"] = active_token
            self.tokens[active_token] = ("call", call_id)
            for other_key in ("web_token", "video_web_token"):
                if other := req.get(other_key):
                    self.tokens[other] = ("call", call_id)
            req["call_id"] = call_id
            self.bridge._finish_dial_request(req)
            self._start_session(entry, owner_token, readied, ws, camera_enabled=want_cam,
                                video_receive=ready_video is not None)
            await self.bridge._replay_orphan_call_state(call_id)
        finally:
            req["dialing"] = False
            self._ready_holds = max(0, self._ready_holds - 1)
            if readied and not claimed:
                await self.withdraw_readiness()
        await self.bridge._sync_call_msg(entry)

    def _start_session(self, entry: dict, owner_token: str, readied: bool, ws, *,
                       camera_enabled: bool = False, video_receive: bool = False) -> CallSession:
        sess = CallSession(self, entry, owner_token, readied,
                           camera_enabled=camera_enabled, video_receive=video_receive)
        if tok := entry.get("web_token"):
            if cached_diag := self.page_diags.get(tok):
                sess.page_diag.update(cached_diag)
        if ws is not None:
            sess.attach(ws)
        self.sessions[entry["call_id"]] = sess
        sess.task = asyncio.create_task(sess.run())
        return sess

    @staticmethod
    def _ringing_out(entry: dict) -> bool:
        """An outgoing call the other side has not picked up yet: it is cancelled, not hung up."""
        return entry.get("direction") == "outgoing" and entry["stage"] in ("dialing", "ringing")

    async def _end_call(self, entry: dict) -> dict:
        cmd = "call.cancel" if self._ringing_out(entry) else "call.hangup"
        return await self._command({"type": cmd, "callId": entry["call_id"], "expectedRevision": entry["revision"]})

    async def hangup(self, entry: dict, *, quiet: bool = False, status: str | None = None) -> None:
        if entry["terminal"]:
            return
        if status is None:
            status = "📴 已在 Telegram 取消呼叫" if self._ringing_out(entry) else "📴 已在 Telegram 挂断"
        try:
            res = await self._end_call(entry)
            if res.get("status") == "error" and res.get("code") == "stale" and not entry["terminal"]:
                res = await self._end_call(entry)
        except CallActionError:
            if quiet:
                return
            raise
        if res.get("status") in ("accepted", "replayed"):
            if not entry["terminal"]:
                entry["hungup_by_tg"] = True
                entry["status_text"] = status
            await self.bridge._sync_call_msg(entry)
            return
        if quiet:
            log.info("Hangup of %s failed: %s", entry["call_id"], res.get("code"))
            return
        raise CallActionError(_err_text(res.get("code"), "挂断失败"))

    async def set_mute(self, sess: CallSession, muted: bool) -> None:
        res = await self._command({"type": "call.mute", "callId": sess.call_id, "muted": bool(muted)})
        if res.get("status") not in ("accepted", "replayed"):
            raise CallActionError(_err_text(res.get("code"), "静音切换失败"))
        sess.muted = bool(muted)
        await self.push_state(sess.entry)

    async def set_camera(self, sess: CallSession, enabled: bool) -> None:
        res = await self._command({"type": "call.camera", "callId": sess.call_id, "enabled": bool(enabled)})
        if res.get("status") not in ("accepted", "replayed"):
            raise CallActionError(_err_text(res.get("code"), "摄像头切换失败"))
        sess.camera_enabled = bool(enabled)
        if enabled and sess.video_send_track is not None and sess.video_send_gen is not None and sess.video_send_active:
            try:
                await sess._start_video_send()
            except (OSError, WeChatError):
                pass
        await self.push_state(sess.entry)

    async def clear_video(self, sess: CallSession) -> bool:
        """Discard queued outgoing video in agent-wechat (Calls Protocol v4+) without toggling the camera."""
        sock = self.bridge._calls_sock
        if (sock is None or sock.closed or getattr(sock, "protocol_version", 3) < 4
                or sess.closed or sess.entry["terminal"] or sess.entry.get("stage") != "connected"
                or not sess.attached or not sess.camera_enabled
                or sess.video_send_track is None or not sess.video_send_active):
            return False
        try:
            res = await sock.command({"type": "call.clear_video", "callId": sess.call_id})
        except (OSError, WeChatError, asyncio.TimeoutError) as e:
            log.debug("call.clear_video failed for %s: %s", sess.call_id, e)
            return False
        if res.get("status") in ("accepted", "replayed"):
            return True
        log.debug("call.clear_video rejected for %s: %s", sess.call_id, res.get("code"))
        return False

    async def _watch_command(self, sess: CallSession, enabled: bool, *, track_id: int | None = None) -> dict | None:
        sock = self.bridge._calls_sock
        if sock is None or sock.closed or sess.closed or sess.entry["terminal"]:
            return None
        payload: dict = {"type": "call.watch", "callId": sess.call_id, "enabled": bool(enabled)}
        if track_id is not None:
            payload["trackId"] = int(track_id)
        try:
            res = await sock.command(payload)
        except (OSError, WeChatError, asyncio.TimeoutError) as e:
            log.debug("call.watch failed for %s: %s", sess.call_id, e)
            return None
        if res.get("status") in ("accepted", "replayed"):
            return res
        code = res.get("code")
        if code == "unsupported" and track_id is None:
            sess.video_receive = False
        elif code not in ("stale", "invalid_request", "not_owner"):
            log.debug("call.watch rejected for %s: %s", sess.call_id, code)
        return None

    async def sync_watch(self, sess: CallSession) -> None:
        """Sync desired incoming-video watching state with agent-wechat (>= 3.6.0), or nudge keyframes on older builds."""
        async with sess._watch_lock:
            if sess.closed or sess.entry["terminal"] or sess.entry.get("stage") != "connected" or not sess.attached:
                return
            want_global = sess.effective_watching()
            prev_local = sess._local_watching
            sess._local_watching = want_global
            if not want_global:
                for tid in list(sess._initial_kf_tasks):
                    if kf_task := sess._initial_kf_tasks.pop(tid, None):
                        kf_task.cancel()
                sess._rx_seen_kf.clear()
                sess._rx_need_kf.clear()
            else:
                for tid in list(sess.unwatched_tracks):
                    if kf_task := sess._initial_kf_tasks.pop(tid, None):
                        kf_task.cancel()
                    sess._rx_seen_kf.discard(tid)
                    sess._rx_need_kf.discard(tid)

            if not sess.video_receive:
                return
            if not await self.can_watch_video():
                if want_global and not prev_local:
                    now = time.monotonic()
                    for tid, meta in list(sess.video_rx_tracks.items()):
                        if meta.get("active", True) and meta.get("codec") in ("h264", "h265") and sess.watches_track(tid):
                            sess._rx_last_kf_req[tid] = now
                            await sess.request_keyframe(tid)
                return

            if not want_global:
                sess._ever_unwatched = True
            want_unwatched = (
                {tid for tid in sess.unwatched_tracks if tid in sess.video_rx_tracks}
                if want_global else set()
            )
            if want_global != sess._daemon_watching:
                if await self._watch_command(sess, want_global) is None:
                    return
                sess._daemon_watching = want_global
                sess._daemon_unwatched_tracks.clear()
            if want_global:
                for tid in sorted(sess._daemon_unwatched_tracks - want_unwatched):
                    if tid in sess.video_rx_tracks:
                        if await self._watch_command(sess, True, track_id=tid) is None:
                            return
                    sess._daemon_unwatched_tracks.discard(tid)
                for tid in sorted(want_unwatched - sess._daemon_unwatched_tracks):
                    if await self._watch_command(sess, False, track_id=tid) is None:
                        return
                    sess._daemon_unwatched_tracks.add(tid)

    async def set_watching(self, sess: CallSession, enabled: bool, *, track_id: int | None = None) -> None:
        was_unwatched = track_id in sess.unwatched_tracks if track_id is not None else False
        if track_id is not None:
            if enabled:
                sess.unwatched_tracks.discard(track_id)
            else:
                sess.unwatched_tracks.add(track_id)
        else:
            sess.watching = bool(enabled)
            sess.unwatched_tracks.clear()
        await self.sync_watch(sess)
        if (track_id is not None and enabled and was_unwatched and sess.watches_track(track_id)
                and sess.video_rx_tracks.get(track_id, {}).get("codec") in ("h264", "h265")
                and not await self.can_watch_video()):
            sess._rx_last_kf_req[track_id] = time.monotonic()
            await sess.request_keyframe(track_id)
        await self.push_state(sess.entry)

    # ------------------------------------------------------------------ page state
    def _sync_participant_name(self, entry: dict, p: dict) -> str:
        cid = str(p.get("contactId") or "").strip()
        pid = str(p.get("participantId") or "").strip()
        key = cid or pid
        for mapping in (entry.get("invitees"), entry.get("participant_names")):
            if isinstance(mapping, dict) and key in mapping and mapping[key]:
                return str(mapping[key])
        if cid and (remark := self.bridge._known_remark(cid)):
            return remark
        thread_id = entry.get("thread_id") or ""
        if cid and (cached := self.bridge.names.get((thread_id, cid))):
            return cached
        for field in ("displayName", "nickname"):
            if val := str(p.get(field) or "").strip():
                return val
        if cid and cid == entry.get("caller_id") and entry.get("caller_name"):
            return str(entry["caller_name"])
        return key

    def _state(self, token: str, ws: web.WebSocketResponse | None) -> dict:
        kind, ref = self.tokens.get(token, ("", ""))
        st: dict = {
            "type": "state", "phase": "ended", "title": "微信通话", "name": "", "status": "通话已结束或链接已失效",
            "mine": False, "muted": False, "camera": False, "watching": False, "elapsed": None, "rate": 16000, "frame": 320,
            "answerable": False, "joinable": False, "dialable": False, "group": False,
            "videoCall": False, "videoEnabled": False, "videoSend": None, "videoTracks": [],
            "remoteCamera": None, "remoteMuted": None, "participants": [],
        }
        if kind in ("dial", "vdial"):
            req = self.bridge._dial_requests.get(ref)
            if req is not None:
                conf = req.get("kind") == "conference"
                is_video = kind == "vdial" or req.get("call_type") == "video"
                title = (
                    ("微信群视频通话" if is_video else "微信群语音通话") if conf
                    else ("微信视频通话" if is_video else "微信语音通话")
                )
                st.update(title=title, name=req.get("name") or "", status=req.get("status_text") or "",
                          group=conf, videoCall=is_video, videoEnabled=self.can_video(conf))
                if req.get("live"):
                    # The request's own status is the Telegram card's instruction; the page says it its own way.
                    st["phase"] = "dial"
                    if conf:
                        n = len(req.get("selected") or ())
                        st["status"] = f"将邀请 {n} 人" if n else "尚未选择成员"
                        st["dialable"] = self.can_dial(True, video=is_video) and 0 < n <= MAX_INVITEES
                        st["note"] = (
                            f"当前 agent-wechat 不支持发起群{'视频' if is_video else '语音'}通话"
                            if not self.can_dial(True, video=is_video)
                            else (f"点击「呼叫」并允许使用{'摄像头与' if is_video else ''}麦克风后发起群通话"
                                  if st["dialable"] else "请回到 Telegram 消息里勾选要邀请的成员")
                        )
                    else:
                        st["status"] = "准备就绪"
                        st["dialable"] = self.can_dial(False, video=is_video)
                        st["note"] = (
                            f"点击「呼叫」并允许使用{'摄像头与' if is_video else ''}麦克风后才会拨出"
                            if st["dialable"]
                            else f"当前 agent-wechat 不支持发起微信{'视频' if is_video else '语音'}通话"
                        )
            return st
        if kind == "invite":
            inv = self.bridge._conf_invites.get(ref)
            if inv is not None:
                st.update(phase="invite", title="微信群通话邀请" if self.can_video(True) else "微信群语音通话邀请",
                          name=inv.get("group_name") or "", caller=inv.get("caller_name") or "",
                          status=inv.get("status_text") or "🔔 邀请中…",
                          joinable=self.can_join(), videoEnabled=self.can_video(True), group=True)
            return st
        entry = self.bridge._active_calls.get(ref) if kind == "call" else None
        if entry is None:
            return st
        conf = entry["kind"] == "conference"
        is_video = entry.get("call_type") == "video"
        if conf:
            title = "微信群视频通话" if is_video else "微信群语音通话"
        elif entry.get("direction") == "outgoing":
            title = "微信视频通话" if is_video else "微信语音通话"
        else:
            title = "微信视频来电" if is_video else "微信语音来电"
        st.update(
            title=title, name=entry.get("caller_name") or "", status=entry.get("status_text") or "",
            group=conf, videoCall=is_video, videoEnabled=self.can_video(conf),
            remoteCamera=entry.get("remote_camera"), remoteMuted=entry.get("remote_muted"),
        )
        if conf and entry.get("participants"):
            self_wxid = getattr(self.bridge, "_self_wxid", "") or ""
            st["participants"] = [
                {
                    "id": p.get("participantId") or p.get("contactId") or "",
                    "contactId": p.get("contactId") or "",
                    "name": self._sync_participant_name(entry, p),
                    "joined": p.get("membership") == "joined",
                    "muted": (not p["microphoneEnabled"]) if "microphoneEnabled" in p else None,
                    "camera": p.get("cameraEnabled"),
                    "self": bool(self_wxid and p.get("contactId") == self_wxid),
                }
                for p in entry["participants"] if isinstance(p, dict)
            ]
        if entry.get("connected_at"):
            st["elapsed"] = max(0, int(time.time() - entry["connected_at"]))
        sess = self.sessions.get(entry["call_id"])
        if entry["terminal"]:
            st["phase"] = "ended"
        elif sess is not None and not sess.closed:
            phase = "calling" if self._ringing_out(entry) else ("active" if sess.attached else "connecting")
            st.update(
                phase=phase, mine=ws is not None and sess.active_ws is ws,
                muted=sess.muted, camera=sess.camera_enabled, watching=sess.effective_watching(),
                rate=sess.rate, frame=sess.frame,
                videoSend=sess.video_send_state(), videoTracks=sess.video_tracks_state(),
                videoCall=bool(is_video or sess.camera_enabled or sess.video_send_track is not None or sess.video_rx_tracks),
            )
        elif entry["stage"] in ("pending", "offered"):
            st.update(phase="ringing", answerable=self.can_answer(entry))
        else:
            st["phase"] = "elsewhere"
        return st

    async def push_state(self, entry: dict) -> None:
        if token := entry.get("web_token"):
            await self._push_token(token)

    async def _push_token(self, token: str) -> None:
        for ws in list(self.clients.get(token, ())):
            await _safe_send(ws, self._state(token, ws))

    # ------------------------------------------------------------------ HTTP / WebSocket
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
        log.info("Call answering page listening on %s:%s (public URL %s)", self.host, self.port, self.base_url)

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

    async def _worklet(self, request: web.Request) -> web.Response:
        return web.Response(
            text=WORKLET_JS,
            content_type="application/javascript",
            charset="utf-8",
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
            },
        )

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
        nonce = secrets.token_urlsafe(12)
        cfg = json.dumps({"base": self.prefix}, ensure_ascii=False)
        html_body = (
            PAGE_HTML.replace("__NONCE__", nonce)
            .replace("__CFG__", cfg)
            .replace("__WORKLET__", json.dumps(WORKLET_JS))
        )
        return web.Response(
            text=html_body,
            content_type="text/html", charset="utf-8",
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Permissions-Policy": "microphone=(self), camera=(self), speaker-selection=(self)",
                "Content-Security-Policy": (
                    "default-src 'none'; "
                    f"script-src 'nonce-{nonce}' blob: 'self'; "
                    "style-src 'unsafe-inline'; "
                    "connect-src 'self' ws: wss:; "
                    "img-src 'self' blob: data:; "
                    "media-src 'self' blob: mediastream:; "
                    "worker-src 'self' blob:; "
                    "base-uri 'none'; "
                    "form-action 'none'"
                ),
            },
        )

    async def _read(self, request: web.Request) -> web.Response:
        retry = request.query.get("retry", "") in ("1", "true", "yes")
        return await self._reader_response(request.match_info["aid"], force_refresh=retry)

    def _history_shell(self, hid: str, *, sig: str = "") -> web.Response:
        nonce = secrets.token_urlsafe(12)
        safe_hid = hid if _ARTICLE_ID_RE.fullmatch(hid) else ""
        cfg = json.dumps({"base": self.prefix, "hid": safe_hid, "sig": sig}, ensure_ascii=False).replace(
            "<", "\\u003c"
        ).replace(">", "\\u003e")
        body = HISTORY_HTML.replace("__NONCE__", nonce).replace("__CFG__", cfg)
        return web.Response(
            text=body,
            content_type="text/html",
            charset="utf-8",
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": (
                    "default-src 'none'; "
                    f"script-src 'nonce-{nonce}' 'self'; "
                    "style-src 'unsafe-inline'; "
                    "connect-src 'self'; "
                    "img-src 'self' data: blob:; "
                    "media-src 'self' blob:; "
                    "base-uri 'none'; "
                    "form-action 'none'"
                ),
            },
        )

    async def _history_page(self, request: web.Request) -> web.Response:
        return self._history_shell(request.match_info["hid"], sig=request.query.get("sig", ""))

    # ------------------------------------------------------------------ Moments Mini App
    def _resolve_moments_entry(self, eid: str) -> tuple[str, str] | None:
        if not eid or not _MOMENT_ENTRY_RE.fullmatch(eid):
            return None
        if eid == "feed":
            return "", ""
        if eid.startswith("p_") and _MOMENT_ID_RE.fullmatch(eid[2:]):
            return "", eid[2:]
        if eid.startswith("a_") and _MOMENT_AUTHOR_SAFE_RE.fullmatch(eid[2:]):
            return eid[2:], ""
        if eid in self._moments_entries:
            self._moments_entries.move_to_end(eid)
            return self._moments_entries[eid]
        return None

    def _moments_shell(self, eid: str, *, sig: str = "") -> web.Response:
        nonce = secrets.token_urlsafe(12)
        resolved = self._resolve_moments_entry(eid)
        safe_eid = eid if resolved is not None else ""
        init_author, init_mid = resolved if resolved is not None else ("", "")
        cfg = json.dumps(
            {
                "base": self.prefix,
                "eid": safe_eid,
                "sig": sig,
                "initialAuthor": init_author,
                "initialMomentId": init_mid,
            },
            ensure_ascii=False,
        ).replace("<", "\\u003c").replace(">", "\\u003e")
        body = MOMENTS_HTML.replace("__NONCE__", nonce).replace("__CFG__", cfg)
        return web.Response(
            text=body,
            content_type="text/html",
            charset="utf-8",
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": (
                    "default-src 'none'; "
                    f"script-src 'nonce-{nonce}' 'self'; "
                    "style-src 'unsafe-inline'; "
                    "connect-src 'self'; "
                    "img-src 'self' data: blob:; "
                    "media-src 'self' blob:; "
                    "base-uri 'none'; "
                    "form-action 'none'"
                ),
            },
        )

    async def _moments_page(self, request: web.Request) -> web.Response:
        return self._moments_shell(request.match_info["eid"], sig=request.query.get("sig", ""))

    def _authorize_moments(
        self, eid: str, *, init_data: str = "", ticket: str = "", sig: str = "",
    ) -> str:
        if self._resolve_moments_entry(eid) is None:
            return "朋友圈链接无效或已过期"
        bot_token = self.bridge.cfg.telegram.bot_token
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is None:
                return "Telegram 身份校验失败，请从机器人消息重新打开"
            if self.bridge.owner_id and uid != self.bridge.owner_id:
                return "只有桥接账号本人可以浏览朋友圈"
            return ""
        if ticket and verify_handoff_ticket(ticket, f"m:{eid}", bot_token):
            return ""
        if not self.app_name and sig and verify_moments_sig(sig, eid, bot_token):
            return ""
        return "请从 Telegram 机器人消息中的按钮打开朋友圈"

    def _note_moments_allowed(self, eid: str, uids: set[str], pids: set[str]) -> None:
        av = self._moments_allowed_avatars.get(eid)
        if av is None:
            while len(self._moments_allowed_avatars) >= 80:
                self._moments_allowed_avatars.popitem(last=False)
            av = set()
            self._moments_allowed_avatars[eid] = av
        else:
            self._moments_allowed_avatars.move_to_end(eid)
        av.update(u for u in uids if u)
        if len(av) > 2000:
            self._moments_allowed_avatars[eid] = set(list(av)[-1000:])

        ps = self._moments_allowed_posts.get(eid)
        if ps is None:
            while len(self._moments_allowed_posts) >= 80:
                self._moments_allowed_posts.popitem(last=False)
            ps = set()
            self._moments_allowed_posts[eid] = ps
        else:
            self._moments_allowed_posts.move_to_end(eid)
        ps.update(p for p in pids if p)
        if len(ps) > 2000:
            self._moments_allowed_posts[eid] = set(list(ps)[-1000:])

    async def _enrich_moment_for_web(
        self, post: dict, eid: str, ticket: str, seen_uids: set[str], seen_pids: set[str],
    ) -> dict:
        pid = str(post.get("id") or "")
        if pid:
            seen_pids.add(pid)
        author_id = str(post.get("author") or "").strip()
        if author_id:
            seen_uids.add(author_id)

        async def _name(uid: str | None, fallback: str | None = None) -> str:
            return await self.bridge._moment_person_name(uid, fallback)

        author_name = await _name(author_id, post.get("authorName"))
        avatar_url = (
            f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(author_id, safe='')}?ticket={quote(ticket, safe='')}"
            if author_id else ""
        )

        media_out: list[dict] = []
        for pos, item in enumerate(post.get("media") or []):
            if not isinstance(item, dict):
                continue
            idx = int(item.get("index", pos))
            mkind = str(item.get("kind") or "image")
            base_m = f"{self.prefix}/moments/{quote(eid)}/media/{quote(pid, safe='')}/{idx}"
            t_q = quote(ticket, safe="")
            media_out.append({
                "index": idx,
                "kind": mkind,
                "width": item.get("width"),
                "height": item.get("height"),
                "durationSeconds": item.get("durationSeconds"),
                "thumbUrl": f"{base_m}?variant=thumb&ticket={t_q}",
                "fullUrl": f"{base_m}?variant=full&ticket={t_q}",
            })

        share_out = None
        if isinstance(post.get("share"), dict):
            sh = post["share"]
            _, _, safe_url = _moment_share_meta(sh)
            share_out = {
                "kind": str(sh.get("kind") or "link"),
                "title": replace_wx_emojis(str(sh.get("title") or "").strip()),
                "source": str(sh.get("source") or "").strip(),
                "url": safe_url,
            }

        loc_label = _format_moment_location(post.get("location"))
        loc_out = {"label": loc_label} if loc_label else None

        likes_out: list[dict] = []
        for lk in post.get("likes") or []:
            if not isinstance(lk, dict):
                continue
            lu = str(lk.get("user") or "").strip()
            if lu:
                seen_uids.add(lu)
            likes_out.append({"user": lu, "name": await _name(lu, lk.get("name"))})

        comments_out: list[dict] = []
        for cm in post.get("comments") or []:
            if not isinstance(cm, dict):
                continue
            cu = str(cm.get("user") or "").strip()
            if cu:
                seen_uids.add(cu)
            rt = cm.get("replyTo") if isinstance(cm.get("replyTo"), dict) else None
            rt_user = str(rt.get("user") or "").strip() if rt else ""
            if rt_user:
                seen_uids.add(rt_user)
            rt_name = await _name(rt_user) if rt_user else ""
            comments_out.append({
                "id": str(cm.get("id") or ""),
                "user": cu,
                "name": await _name(cu, cm.get("name")),
                "replyToUser": rt_user,
                "replyToName": rt_name,
                "text": replace_wx_emojis(str(cm.get("text") or "").strip()),
                "imageCount": int(cm.get("imageCount") or 0),
                "stickerCount": len(cm.get("stickers") or []),
            })

        return {
            "id": pid,
            "author": author_id,
            "authorName": author_name,
            "authorAvatarUrl": avatar_url,
            "createdAt": post.get("createdAt"),
            "timeText": _format_wx_moment_rel_time(post.get("createdAt")),
            "text": replace_wx_emojis(str(post.get("text") or "")),
            "kind": str(post.get("kind") or "text"),
            "media": media_out,
            "share": share_out,
            "location": loc_out,
            "likes": likes_out,
            "comments": comments_out,
            "likedByMe": bool(post.get("likedByMe")),
        }

    async def _moments_data(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        err = self._authorize_moments(
            eid,
            init_data=str(payload.get("initData") or ""),
            ticket=str(payload.get("ticket") or ""),
            sig=str(payload.get("sig") or ""),
        )
        if err:
            return web.json_response(
                {"error": err},
                status=404 if "无效" in err or "过期" in err else 403,
                headers={"Cache-Control": "no-store"},
            )
        if not self.bridge.wx_ready:
            return web.json_response(
                {"error": "微信尚未登录，请先在 Telegram 发送 /wxlogin 登录后重试"},
                status=503,
                headers={"Cache-Control": "no-store"},
            )

        ticket = make_handoff_ticket(f"m:{eid}", self.bridge.cfg.telegram.bot_token)
        seen_uids: set[str] = set()
        seen_pids: set[str] = set()
        self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
        if self_id:
            seen_uids.add(self_id)

        author = str(payload.get("author") or "").strip()
        moment_id = str(payload.get("momentId") or "").strip()
        before = str(payload.get("before") or "").strip() or None
        refresh = bool(payload.get("refresh"))
        try:
            limit = max(1, min(30, int(payload.get("limit") or 12)))
        except (TypeError, ValueError):
            limit = 12

        async def _build_profile(uid: str, fallback_name: str = "朋友圈") -> dict:
            uid_s = (uid or "").strip()
            if uid_s:
                seen_uids.add(uid_s)
                if uid_s == self_id:
                    remark, nick = await self.bridge._contact_names(uid_s)
                    pname = remark or nick or "我"
                else:
                    pname = await self.bridge._moment_person_name(uid_s)
                av_url = f"{self.prefix}/moments/{quote(eid)}/avatar/{quote(uid_s, safe='')}?ticket={quote(ticket, safe='')}"
                return {"id": uid_s, "name": pname, "avatarUrl": av_url}
            return {"id": "", "name": fallback_name, "avatarUrl": ""}

        try:
            if moment_id:
                if not _MOMENT_ID_RE.fullmatch(moment_id):
                    return web.json_response({"error": "朋友圈动态 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                raw_post = await self.bridge.wx.moment(moment_id, refresh=refresh)
                enriched = await self._enrich_moment_for_web(raw_post, eid, ticket, seen_uids, seen_pids)
                profile = await _build_profile(str(raw_post.get("author") or self_id), "动态详情")
                self._note_moments_allowed(eid, seen_uids, seen_pids)
                return web.json_response(
                    {"ticket": ticket, "mode": "single", "profile": profile, "post": enriched},
                    headers={"Cache-Control": "no-store"},
                )

            page = await self.bridge.wx.moments(
                author=author or None, before=before, limit=limit, refresh=refresh,
            )
            items = [
                await self._enrich_moment_for_web(p, eid, ticket, seen_uids, seen_pids)
                for p in (page.get("items") or [])
            ]
            profile = await _build_profile(author or self_id, "朋友圈")
            self._note_moments_allowed(eid, seen_uids, seen_pids)
            return web.json_response(
                {
                    "ticket": ticket,
                    "mode": "album" if author else "feed",
                    "profile": profile,
                    "items": items,
                    "next": page.get("next"),
                    "notice": page.get("notice") or "",
                },
                headers={"Cache-Control": "no-store"},
            )
        except WeChatError as e:
            return web.json_response(
                {"error": _moment_api_error(e)},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )

    async def _moments_avatar(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        uid = request.match_info["uid"]
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        if not verify_handoff_ticket(ticket, f"m:{eid}", bot_token):
            return web.Response(status=403, text="forbidden")
        allowed = self._moments_allowed_avatars.get(eid)
        self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
        if (allowed is None or uid not in allowed) and (not self_id or uid != self_id):
            return web.Response(status=403, text="forbidden")
        got = await self._get_history_avatar(uid)
        if got is None:
            return web.Response(status=404, text="not found")
        raw, content_type = got
        return web.Response(
            body=raw,
            content_type=content_type,
            headers={
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def _moments_media(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        pid = request.match_info["pid"]
        idx_s = request.match_info["index"]
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        if not verify_handoff_ticket(ticket, f"m:{eid}", bot_token):
            return web.Response(status=403, text="forbidden")
        if not _MOMENT_ID_RE.fullmatch(pid) or not idx_s.isdigit():
            return web.Response(status=404, text="not found")
        allowed_posts = self._moments_allowed_posts.get(eid)
        if allowed_posts is None or pid not in allowed_posts:
            return web.Response(status=403, text="forbidden")
        variant = request.query.get("variant", "full")
        if variant not in ("thumb", "full"):
            variant = "full"
        idx = int(idx_s)
        try:
            raw, mime = await self.bridge.wx.moment_media(pid, idx, variant=variant)
        except WeChatError as e:
            if variant == "thumb":
                try:
                    raw, mime = await self.bridge.wx.moment_media(pid, idx, variant="full")
                except WeChatError as e2:
                    return web.json_response(
                        {"error": _moment_api_error(e2)},
                        status=e2.status if 400 <= e2.status < 600 else 502,
                        headers={"Cache-Control": "no-store"},
                    )
            else:
                return web.json_response(
                    {"error": _moment_api_error(e)},
                    status=e.status if 400 <= e.status < 600 else 502,
                    headers={"Cache-Control": "no-store"},
                )

        if mime == "image/x-wxgf":
            ffmpeg = stickers.find_ffmpeg()
            if ffmpeg:
                try:
                    im = await stickers.run_in_media_executor(stickers.wxgf_to_image, raw, ffmpeg)
                    import io as _io
                    buf = _io.BytesIO()
                    stickers.on_white(im).save(buf, "JPEG", quality=90)
                    raw = buf.getvalue()
                    mime = "image/jpeg"
                except Exception:
                    pass
        elif not mime.startswith("video/"):
            mime = _sniff_web_image_mime(raw, mime)

        total = len(raw)
        rng = _parse_single_range(request.headers.get("Range"), total)
        if rng == "invalid":
            return web.Response(
                status=416,
                headers={"Content-Range": f"bytes */{total}", "Cache-Control": "no-store"},
            )
        headers = {
            "Cache-Control": "private, max-age=300",
            "X-Content-Type-Options": "nosniff",
            "Accept-Ranges": "bytes",
        }
        if rng is not None:
            start, end = rng
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"
            return web.Response(status=206, body=raw[start:end + 1], content_type=mime, headers=headers)
        return web.Response(status=200, body=raw, content_type=mime, headers=headers)

    # ------------------------------------------------------------------ Favorites Mini App
    @staticmethod
    def _resolve_favorites_entry(eid: str) -> tuple[int | None, int | None, str] | None:
        if not eid or not _FAV_ENTRY_RE.fullmatch(eid):
            return None
        if eid == "list":
            return None, None, ""
        if eid.startswith("i_") and eid[2:].isdigit():
            return int(eid[2:]), None, ""
        if eid.startswith("t_") and eid[2:].isdigit():
            return None, int(eid[2:]), ""
        if eid.startswith("k_") and _FAV_TYPE_RE.fullmatch(eid[2:]):
            return None, None, eid[2:]
        return None

    def _favorites_shell(self, eid: str, *, sig: str = "") -> web.Response:
        nonce = secrets.token_urlsafe(12)
        resolved = self._resolve_favorites_entry(eid)
        safe_eid = eid if resolved is not None else ""
        init_fid, init_tag, init_type = resolved if resolved is not None else (None, None, "")
        cfg = json.dumps(
            {
                "base": self.prefix,
                "eid": safe_eid,
                "sig": sig,
                "initialFavId": init_fid,
                "initialTag": init_tag,
                "initialType": init_type,
            },
            ensure_ascii=False,
        ).replace("<", "\\u003c").replace(">", "\\u003e")
        body = FAVORITES_HTML.replace("__NONCE__", nonce).replace("__CFG__", cfg)
        return web.Response(
            text=body,
            content_type="text/html",
            charset="utf-8",
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": (
                    "default-src 'none'; "
                    f"script-src 'nonce-{nonce}' 'self'; "
                    "style-src 'unsafe-inline'; "
                    "connect-src 'self'; "
                    "img-src 'self' data: blob:; "
                    "base-uri 'none'; "
                    "form-action 'none'"
                ),
            },
        )

    async def _favorites_page(self, request: web.Request) -> web.Response:
        return self._favorites_shell(request.match_info["eid"], sig=request.query.get("sig", ""))

    def _authorize_favorites(
        self, eid: str, *, init_data: str = "", ticket: str = "", sig: str = "",
    ) -> str:
        if self._resolve_favorites_entry(eid) is None:
            return "收藏夹链接无效或已过期"
        bot_token = self.bridge.cfg.telegram.bot_token
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is None:
                return "Telegram 身份校验失败，请从机器人消息重新打开"
            if self.bridge.owner_id and uid != self.bridge.owner_id:
                return "只有桥接账号本人可以浏览收藏夹"
            return ""
        if ticket and verify_handoff_ticket(ticket, f"f:{eid}", bot_token):
            return ""
        if not self.app_name and sig and verify_favorites_sig(sig, eid, bot_token):
            return ""
        return "请从 Telegram 机器人消息中的按钮打开收藏夹"

    async def _enrich_fav_item(self, item: dict, *, detail: bool = False) -> dict:
        ftype = str(item.get("type") or "other")
        _, type_label = _fav_type_meta(ftype)
        raw_title = str(item.get("title") or "").strip()
        raw_desc = str(item.get("description") or "").strip()
        title = replace_wx_emojis(raw_title)
        desc = replace_wx_emojis(raw_desc)
        preview_title = replace_wx_emojis(_fav_preview_title(item))
        preview_sub = desc if (title and desc and desc != title) else ""
        src_name = await self.bridge._resolve_fav_source(item.get("source"))
        ts = item.get("updatedAt") or item.get("createdAt")
        tags = [
            {"id": int(t["id"]), "name": str(t.get("name") or f"#{t['id']}")}
            for t in (item.get("tags") or [])
            if isinstance(t, dict) and t.get("id") is not None
        ]
        file_ext = ""
        if ftype == "file" and "." in raw_title:
            file_ext = raw_title.rsplit(".", 1)[-1].strip()[:6]
        out: dict = {
            "id": int(item.get("id") or 0),
            "type": ftype,
            "typeLabel": type_label,
            "title": title,
            "description": desc,
            "previewTitle": preview_title,
            "previewSub": preview_sub,
            "sourceName": src_name,
            "dateText": _format_fav_cn_date(ts),
            "fullDateText": _format_fav_cn_date(item.get("createdAt") or ts, include_time=True),
            "tags": tags,
            "status": str(item.get("status") or "complete"),
            "fileExt": file_ext,
        }
        if not detail:
            return out

        link = item.get("link") if isinstance(item.get("link"), dict) else None
        if link:
            raw_url = str(link.get("url") or "").strip()
            safe_url = raw_url if raw_url.startswith(("http://", "https://")) else ""
            out["link"] = {
                "url": safe_url,
                "title": replace_wx_emojis(str(link.get("title") or "").strip()),
                "description": replace_wx_emojis(str(link.get("description") or "").strip()),
            }
        else:
            out["link"] = None

        loc = item.get("location") if isinstance(item.get("location"), dict) else None
        out["location"] = {
            "poiName": str(loc.get("poiName") or "").strip(),
            "label": str(loc.get("label") or "").strip(),
            "latitude": loc.get("latitude"),
            "longitude": loc.get("longitude"),
        } if loc else None

        data_items_out: list[dict] = []
        for d in item.get("dataItems") or []:
            if not isinstance(d, dict):
                continue
            dt = str(d.get("type") or "other")
            _, dlabel = _fav_type_meta(dt)
            data_items_out.append({
                "type": dt,
                "typeLabel": dlabel,
                "title": replace_wx_emojis(str(d.get("title") or "").strip()),
                "description": replace_wx_emojis(str(d.get("description") or "").strip()),
                "format": str(d.get("format") or "").strip(),
                "sizeText": _fmt_fav_bytes(d.get("size")) if d.get("size") is not None else "",
            })
        out["dataItems"] = data_items_out

        ch_out: list[dict] = []
        for m in item.get("chatHistory") or []:
            if not isinstance(m, dict):
                continue
            mt = str(m.get("type") or "other")
            _, mlabel = _fav_type_meta(mt)
            ch_out.append({
                "type": mt,
                "typeLabel": mlabel,
                "senderName": str(m.get("senderName") or "").strip(),
                "timeText": str(m.get("time") or "").strip() or _format_fav_cn_date(m.get("sentAt"), include_time=True),
                "description": replace_wx_emojis(str(m.get("description") or "").strip()),
            })
        out["chatHistory"] = ch_out
        return out

    async def _favorites_data(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        err = self._authorize_favorites(
            eid,
            init_data=str(payload.get("initData") or ""),
            ticket=str(payload.get("ticket") or ""),
            sig=str(payload.get("sig") or ""),
        )
        if err:
            return web.json_response(
                {"error": err},
                status=404 if "无效" in err or "过期" in err else 403,
                headers={"Cache-Control": "no-store"},
            )
        if not self.bridge.wx_ready:
            return web.json_response(
                {"error": "微信尚未登录，请先在 Telegram 发送 /wxlogin 登录后重试"},
                status=503,
                headers={"Cache-Control": "no-store"},
            )

        ticket = make_handoff_ticket(f"f:{eid}", self.bridge.cfg.telegram.bot_token)
        action = str(payload.get("action") or "list").strip()

        async def _safe_tags() -> list[dict]:
            try:
                return await self.bridge.wx.favorite_tags()
            except WeChatError:
                return []

        try:
            if action == "tags":
                tags = await self.bridge.wx.favorite_tags()
                return web.json_response({"ticket": ticket, "tags": tags}, headers={"Cache-Control": "no-store"})

            if action == "detail":
                try:
                    fid = int(payload.get("favId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "收藏 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                fav = await self.bridge.wx.favorite(fid)
                tags = await _safe_tags()
                enriched = await self._enrich_fav_item(fav, detail=True)
                return web.json_response(
                    {"ticket": ticket, "item": enriched, "tags": tags},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "search":
                kw = str(payload.get("query") or "").strip().lower()
                page = await self.bridge.wx.favorites(limit=200)
                enriched_all = [await self._enrich_fav_item(it, detail=False) for it in (page.get("items") or [])]
                if kw:
                    hits = []
                    for it in enriched_all:
                        t_txt = " ".join(t["name"] for t in it.get("tags") or [])
                        hay = " ".join((
                            it["title"], it["description"], it["sourceName"], it["typeLabel"], t_txt, str(it["id"]),
                        )).lower()
                        if kw in hay:
                            hits.append(it)
                else:
                    hits = enriched_all
                return web.json_response(
                    {"ticket": ticket, "items": hits[:80]},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "edit_tags":
                try:
                    fid = int(payload.get("favId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "收藏 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                add_raw = payload.get("addTags") or []
                rem_raw = payload.get("removeTags") or []
                add_tags: list[int | str] = []
                for x in add_raw:
                    if isinstance(x, int) and not isinstance(x, bool):
                        add_tags.append(x)
                    elif isinstance(x, str):
                        name, v_err = validate_fav_tag_name(x)
                        if v_err:
                            return web.json_response({"error": v_err}, status=400, headers={"Cache-Control": "no-store"})
                        add_tags.append(name)
                remove_tags: list[int | str] = [
                    x for x in rem_raw if (isinstance(x, int) and not isinstance(x, bool)) or (isinstance(x, str) and x.strip())
                ]
                res = await self.bridge.wx.update_favorite_tags(
                    fid, add_tags=add_tags or None, remove_tags=remove_tags or None,
                )
                edits = res.get("tags") or []
                unconfirmed = any(isinstance(e, dict) and e.get("outcome") == "unconfirmed" for e in edits)
                msg = "标签修改已提交，下次同步后更新" if unconfirmed else "已保存收藏标签"
                fav = await self.bridge.wx.favorite(fid)
                tags = await _safe_tags()
                enriched = await self._enrich_fav_item(fav, detail=True)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "item": enriched, "tags": tags, "message": msg},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "delete_fav":
                try:
                    fid = int(payload.get("favId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "收藏 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                res = await self.bridge.wx.delete_favorite(fid)
                ok, desc_msg = _describe_fav_change(res, "删除收藏")
                if not ok:
                    return web.json_response({"error": desc_msg}, status=400, headers={"Cache-Control": "no-store"})
                tags = await _safe_tags()
                plain = "已删除收藏" if res.get("outcome") == "applied" else "已提交删除，下次同步后生效"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": plain, "tags": tags},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "rename_tag":
                try:
                    tid = int(payload.get("tagId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "标签 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                new_name, v_err = validate_fav_tag_name(str(payload.get("name") or ""))
                if v_err:
                    return web.json_response({"error": v_err}, status=400, headers={"Cache-Control": "no-store"})
                res = await self.bridge.wx.rename_favorite_tag(tid, new_name)
                ok, desc_msg = _describe_fav_change(res, "重命名标签")
                if not ok:
                    return web.json_response({"error": desc_msg}, status=400, headers={"Cache-Control": "no-store"})
                tags = await _safe_tags()
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": f"已重命名为「{new_name}」", "tags": tags},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "delete_tag":
                try:
                    tid = int(payload.get("tagId"))
                except (TypeError, ValueError):
                    return web.json_response({"error": "标签 ID 无效"}, status=400, headers={"Cache-Control": "no-store"})
                res = await self.bridge.wx.delete_favorite_tag(tid)
                ok, desc_msg = _describe_fav_change(res, "删除标签")
                if not ok:
                    return web.json_response({"error": desc_msg}, status=400, headers={"Cache-Control": "no-store"})
                tags = await _safe_tags()
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": "已删除收藏标签", "tags": tags},
                    headers={"Cache-Control": "no-store"},
                )

            # Default: "list"
            cursor = str(payload.get("cursor") or "").strip() or None
            tag_val = payload.get("tag")
            tag_int = int(tag_val) if isinstance(tag_val, int) and not isinstance(tag_val, bool) else None
            ftype = str(payload.get("type") or "").strip()
            try:
                limit = max(1, min(100, int(payload.get("limit") or 20)))
            except (TypeError, ValueError):
                limit = 20

            if ftype == "media":
                page = await self.bridge.wx.favorites(limit=100, cursor=cursor, tag=tag_int)
                raw_items = [it for it in (page.get("items") or []) if it.get("type") in ("image", "video", "sight")]
            else:
                page = await self.bridge.wx.favorites(
                    limit=limit, cursor=cursor, tag=tag_int, fav_type=ftype or None,
                )
                raw_items = page.get("items") or []

            items = [await self._enrich_fav_item(it, detail=False) for it in raw_items]
            usage_raw = page.get("usage")
            usage = None
            if isinstance(usage_raw, dict) and usage_raw.get("totalBytes"):
                used_s = _fmt_fav_bytes(int(usage_raw.get("usedBytes") or 0))
                tot_s = _fmt_fav_bytes(int(usage_raw.get("totalBytes") or 0))
                usage = {"text": f"{used_s} / {tot_s}"}
            tags = await _safe_tags() if cursor is None else None
            resp_body: dict = {
                "ticket": ticket,
                "items": items,
                "nextCursor": page.get("nextCursor"),
                "usage": usage,
            }
            if tags is not None:
                resp_body["tags"] = tags
            return web.json_response(resp_body, headers={"Cache-Control": "no-store"})
        except WeChatError as e:
            return web.json_response(
                {"error": _fav_api_error(e)},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )

    def _authorize_history(
        self, hid: str, *, init_data: str = "", ticket: str = "", sig: str = "",
    ) -> tuple[dict | None, str]:
        if not _ARTICLE_ID_RE.fullmatch(hid):
            return None, "聊天记录链接无效"
        row = self.bridge.store.get_history(hid)
        if row is None:
            return None, "该聊天记录不存在或已过期"
        bot_token = self.bridge.cfg.telegram.bot_token
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is None:
                return None, "Telegram 身份校验失败，请从机器人消息重新打开"
            if self.bridge.owner_id and uid != self.bridge.owner_id:
                return None, "只有桥接账号本人可以查看聊天记录"
            return row, ""
        if ticket and verify_handoff_ticket(ticket, f"h:{hid}", bot_token):
            return row, ""
        if not self.app_name and sig and verify_history_sig(sig, hid, bot_token):
            return row, ""
        return None, "请从 Telegram 机器人消息中的按钮打开聊天记录"

    def _remember_history_assets(
        self,
        hid: str,
        avatars: set[str],
        item_media: dict[str, tuple[str, str, str]],
        avatar_rooms: dict[str, list[str]] | None = None,
        avatar_source_mids: dict[str, list[str]] | None = None,
    ) -> None:
        prev = self._history_allowed.get(hid)
        rooms: dict[str, list[str]] = {}
        src_mids: dict[str, list[str]] = {}
        merged_media: dict[str, tuple[str, str, str]] = {}
        if prev is not None:
            avatars = set(avatars) | prev[0]
            merged_media.update(prev[1])
            for uid, rlist in prev[2].items():
                rooms[uid] = list(rlist)
            for uid, mlist in prev[3].items():
                src_mids[uid] = list(mlist)
        merged_media.update(item_media)
        for uid, rlist in (avatar_rooms or {}).items():
            dst = rooms.setdefault(uid, [])
            for r in rlist:
                if r and is_group_id(r) and r not in dst:
                    dst.append(r)
        for uid, mlist in (avatar_source_mids or {}).items():
            dst = src_mids.setdefault(uid, [])
            for mid in mlist:
                if mid and mid not in dst:
                    dst.append(mid)
        self._history_allowed[hid] = (avatars, merged_media, rooms, src_mids)
        self._history_allowed.move_to_end(hid)
        while len(self._history_allowed) > 256:
            self._history_allowed.popitem(last=False)

    def _remember_openim_room(self, uid: str, room_id: str) -> None:
        if not uid or not uid.endswith("@openim") or not is_group_id(room_id):
            return
        cur = [r for r in self._openim_rooms.get(uid, ()) if r != room_id]
        cur.insert(0, room_id)
        self._openim_rooms[uid] = cur[:4]
        self._openim_rooms.move_to_end(uid)
        while len(self._openim_rooms) > 256:
            self._openim_rooms.popitem(last=False)

    def _strip_direct_title_affix(self, title: str) -> str:
        s = (title or "").strip()
        if not s:
            return ""
        tpl = str(getattr(getattr(getattr(self.bridge, "cfg", None), "bridge", None), "title_direct", "{name}") or "{name}")
        if "{name}" in tpl:
            pfx, sfx = tpl.split("{name}", 1)
            if pfx and s.startswith(pfx):
                s = s[len(pfx):]
            if sfx and s.endswith(sfx):
                s = s[:-len(sfx)]
        return s.strip()

    async def _resolve_history_senders(
        self,
        wx_thread: str,
        names: set[str],
        *,
        msg_sender: str = "",
        msg_outgoing: bool = False,
        sources: list[dict] | None = None,
    ) -> tuple[dict[str, str], dict[str, str], str, dict[str, list[str]], set[str] | None]:
        """Best-effort mapping of sender display names in a `49/19` record to WeChat contact IDs, remarks, self ID, and group contexts."""
        self_id = getattr(self.bridge, "_self_wxid", "") or (
            msg_sender if (msg_outgoing and msg_sender and not is_group_id(msg_sender)) else ""
        )
        sender_rooms: dict[str, list[str]] = {}
        wx_thread_members: set[str] | None = None

        def note_room(uid: str, room_id: str) -> None:
            if not uid or is_group_id(uid) or not is_group_id(room_id):
                return
            dst = sender_rooms.setdefault(uid, [])
            if room_id not in dst:
                dst.append(room_id)

        for src in sources or ():
            if isinstance(src, dict):
                note_room(str(src.get("senderId") or "").strip(), str(src.get("threadId") or "").strip())

        wanted = {n.strip() for n in names if n and n.strip()}
        has_source_ids = any(
            isinstance(s, dict) and str(s.get("senderId") or "").strip() for s in (sources or ())
        )
        if (not wanted and not has_source_ids) or not getattr(self.bridge, "wx_ready", True):
            return {}, {}, self_id, sender_rooms, wx_thread_members
        resolved: dict[str, str] = {}
        remarks: dict[str, str] = {}
        by_alias: dict[str, str] = {}
        openim_by_alias: dict[str, str] = {}

        def note_remark(uid: str, remark: object) -> None:
            if not uid or is_group_id(uid) or not isinstance(remark, str):
                return
            clean = replace_wx_emojis(remark).strip()
            if clean and clean != uid:
                remarks.setdefault(uid, clean)

        def register_alias(uid: str, *candidates: object, wordings: list[str] | tuple[str, ...] = ()) -> bool:
            if not uid or is_group_id(uid):
                return False
            vals: list[str] = []
            for c in candidates:
                if not isinstance(c, str):
                    continue
                for variant in (c.strip(), replace_wx_emojis(c).strip()):
                    if variant and variant != uid and variant not in vals:
                        vals.append(variant)
            if not vals:
                return False
            is_oi = _is_openim(uid)
            for v in vals:
                by_alias.setdefault(v, uid)
                if is_oi:
                    openim_by_alias.setdefault(v, uid)
            if len(vals) >= 2:
                for a in vals:
                    for b in vals:
                        if a != b:
                            by_alias.setdefault(f"{a}（{b}）", uid)
                            by_alias.setdefault(f"{a} ({b})", uid)
                            if is_oi:
                                openim_by_alias.setdefault(f"{a}（{b}）", uid)
                                openim_by_alias.setdefault(f"{a} ({b})", uid)
            if wordings:
                for v in vals:
                    for w in wordings:
                        for suffix in (f"@{w}", f" @{w}", f"＠{w}"):
                            by_alias.setdefault(f"{v}{suffix}", uid)
                            if is_oi:
                                openim_by_alias.setdefault(f"{v}{suffix}", uid)
            return True

        def match_name(name: str) -> str | None:
            if hit := by_alias.get(name):
                return hit
            stems, prefer_openim = _sender_name_stems(name)
            for stem in stems:
                if prefer_openim and (hit := openim_by_alias.get(stem)):
                    return hit
                if hit := by_alias.get(stem):
                    return hit
            return None

        for src in sources or ():
            if isinstance(src, dict):
                sid = str(src.get("senderId") or "").strip()
                if sid and not is_group_id(sid):
                    register_alias(sid, src.get("senderName"))

        for cached_uid, cached_pair in list(getattr(self.bridge, "_contact_name_cache", {}).items()):
            if isinstance(cached_pair, tuple) and len(cached_pair) >= 2:
                note_remark(cached_uid, cached_pair[0])
                register_alias(cached_uid, cached_pair[0], cached_pair[1])

        if not self_id:
            try:
                acc_info = await self.bridge.wx.account_info()
                if isinstance(acc_info, dict):
                    cand_self = str(
                        acc_info.get("wxid")
                        or acc_info.get("username")
                        or acc_info.get("contactId")
                        or (acc_info.get("profile") or {}).get("wxid")
                        or (acc_info.get("profile") or {}).get("username")
                        or ""
                    ).strip()
                    if cand_self and not is_group_id(cand_self):
                        self_id = cand_self
            except Exception:
                pass
        if wanted and self_id:
            by_alias.setdefault("我", self_id)
            try:
                me_ct = await self.bridge.wx.contact(self_id)
                if isinstance(me_ct, dict):
                    register_alias(self_id, me_ct.get("nickname"), me_ct.get("displayName"), me_ct.get("remark"))
            except Exception:
                pass

        if wanted and msg_sender and not is_group_id(msg_sender) and msg_sender not in (self_id, wx_thread):
            try:
                ms_ct = await self.bridge.wx.contact(msg_sender)
                if isinstance(ms_ct, dict):
                    note_remark(msg_sender, ms_ct.get("remark"))
                    register_alias(
                        msg_sender,
                        ms_ct.get("remark"),
                        ms_ct.get("displayName"),
                        ms_ct.get("nickname"),
                        wordings=_openim_wordings(ms_ct),
                    )
            except Exception:
                pass

        if wanted and wx_thread:
            if is_group_id(wx_thread):
                for (tid, uid), cached_name in list(getattr(self.bridge, "names", {}).items()):
                    if tid == wx_thread:
                        note_room(uid, wx_thread)
                        register_alias(uid, cached_name)
                if any(match_name(w) is None for w in wanted):
                    try:
                        members = await self.bridge.wx.group_members(wx_thread)
                        wx_thread_members = set()
                        for m in members:
                            uid = str(m.get("id") or m.get("username") or "").strip()
                            if uid:
                                wx_thread_members.add(uid)
                            note_room(uid, wx_thread)
                            note_remark(uid, m.get("remark"))
                            register_alias(
                                uid,
                                m.get("roomDisplayName"),
                                m.get("displayName"),
                                m.get("mentionName"),
                                m.get("remark"),
                                m.get("nickname"),
                                wordings=_openim_wordings(m),
                            )
                    except Exception:
                        pass
            else:
                ct_had_alias = False
                try:
                    ct = await self.bridge.wx.contact(wx_thread)
                    if isinstance(ct, dict):
                        note_remark(wx_thread, ct.get("remark"))
                        ct_had_alias = register_alias(
                            wx_thread,
                            ct.get("remark"),
                            ct.get("displayName"),
                            ct.get("nickname"),
                            wordings=_openim_wordings(ct),
                        )
                except Exception:
                    pass
                if wx_thread != "filehelper":
                    try:
                        link_title = self._strip_direct_title_affix(self.bridge._link_title(wx_thread))
                    except Exception:
                        link_title = ""
                    if link_title and register_alias(wx_thread, link_title):
                        ct_had_alias = True
                    if not ct_had_alias:
                        try:
                            th = await self.bridge.wx.thread(wx_thread)
                            if isinstance(th, dict):
                                register_alias(
                                    wx_thread, th.get("displayName"), wordings=_openim_wordings(th),
                                )
                        except Exception:
                            pass

        # Also consult cached group member names from other bridged groups (lower priority than `wx_thread`),
        # which captures both room display names and OpenIM group membership for cross-chat forwards.
        for (tid, uid), cached_name in list(getattr(self.bridge, "names", {}).items()):
            if tid == wx_thread:
                continue
            note_room(uid, tid)
            register_alias(uid, cached_name)

        missing: list[str] = []
        for n in wanted:
            if uid := match_name(n):
                resolved[n] = uid
            else:
                missing.append(n)

        for n in missing[:8]:
            if uid := match_name(n):
                resolved[n] = uid
                continue
            stems, prefer_openim = _sender_name_stems(n)
            q = stems[0] if stems else n
            cands: list[dict] = []
            try:
                cands = await self.bridge.wx.search_contacts(q, limit=10, relation="all")
            except Exception:
                cands = []
            if not cands:
                wx_q = unicode_to_wx_emojis(q)
                if wx_q != q:
                    try:
                        cands = await self.bridge.wx.search_contacts(wx_q, limit=10, relation="all")
                    except Exception:
                        cands = []
            for c in cands:
                cid = str(c.get("id") or "").strip()
                note_remark(cid, c.get("remark"))
                register_alias(
                    cid,
                    c.get("remark"),
                    c.get("displayName"),
                    c.get("nickname"),
                    wordings=_openim_wordings(c),
                )
            if uid := match_name(n):
                resolved[n] = uid
                continue
            # `GET /contacts` list items often expose `displayName` (= remark) without `nickname`.
            # Hydrate full contact records so a friend matched by WeChat nickname resolves reliably.
            for c in cands[:6]:
                cid = str(c.get("id") or "").strip()
                if not cid or is_group_id(cid) or (
                    c.get("nickname") is not None
                    and c.get("remark") is not None
                    and not (prefer_openim and _is_openim(cid))
                ):
                    continue
                try:
                    detail = await self.bridge.wx.contact(cid)
                except Exception:
                    continue
                if not isinstance(detail, dict):
                    continue
                note_remark(cid, detail.get("remark"))
                register_alias(
                    cid,
                    detail.get("remark"),
                    detail.get("displayName"),
                    detail.get("nickname"),
                    wordings=_openim_wordings(detail),
                )
                if uid := match_name(n):
                    resolved[n] = uid
                    break
            else:
                if prefer_openim and len(q) >= 2:
                    oi_ids = [
                        str(c.get("id") or "").strip()
                        for c in cands
                        if _is_openim(str(c.get("id") or "").strip()) and not is_group_id(str(c.get("id") or "").strip())
                    ]
                    if len(oi_ids) == 1:
                        resolved[n] = oi_ids[0]
                if n not in resolved and len(cands) == 1 and len(q) >= 2:
                    only_id = str(cands[0].get("id") or "").strip()
                    if only_id and not is_group_id(only_id):
                        resolved[n] = only_id

        still_missing = [n for n in missing[:8] if n not in resolved]
        if still_missing:
            # Direct chats (especially OpenIM contacts absent from `contact.db`) may still be known via links or threads.
            linked_groups: list[str] = []
            try:
                for tid, title, _ in self.bridge._link_rows():
                    if is_group_id(tid):
                        linked_groups.append(tid)
                    elif tid and tid != "filehelper":
                        register_alias(tid, self._strip_direct_title_affix(title))
            except Exception:
                pass
            for n in list(still_missing):
                if uid := match_name(n):
                    resolved[n] = uid
                    still_missing.remove(n)

            recent_threads: list[dict] = []
            if still_missing:
                try:
                    recent_threads = await self.bridge.wx.list_threads(limit=100)
                except Exception:
                    recent_threads = []
                for th in recent_threads:
                    if not isinstance(th, dict):
                        continue
                    tid = str(th.get("id") or "").strip()
                    if tid and not is_group_id(tid) and tid != "filehelper":
                        register_alias(tid, th.get("displayName"), wordings=_openim_wordings(th))
                for n in list(still_missing):
                    if uid := match_name(n):
                        resolved[n] = uid
                        still_missing.remove(n)

            if still_missing:
                # Cross-chat group forwards may use a member's `roomDisplayName` or an OpenIM member only present in a group roster.
                cand_src: list[str] = []
                cand_im: list[str] = []
                cand_std: list[str] = []
                seen_rooms: set[str] = set()
                if wx_thread and wx_thread_members is not None:
                    seen_rooms.add(wx_thread)

                def add_cand_room(room: str, *, priority: bool = False) -> None:
                    if not room or not is_group_id(room) or room in seen_rooms:
                        return
                    seen_rooms.add(room)
                    if priority:
                        cand_src.append(room)
                    elif is_wecom_group_id(room):
                        cand_im.append(room)
                    else:
                        cand_std.append(room)

                for src in sources or ():
                    if isinstance(src, dict):
                        add_cand_room(str(src.get("threadId") or "").strip(), priority=True)
                for th in recent_threads:
                    if isinstance(th, dict):
                        add_cand_room(str(th.get("id") or "").strip())
                for rid in linked_groups:
                    add_cand_room(rid)
                if len(cand_src) + len(cand_im) + len(cand_std) < 10:
                    try:
                        for grp in await self.bridge.wx.search_groups("", limit=30):
                            if isinstance(grp, dict):
                                add_cand_room(str(grp.get("id") or grp.get("roomId") or "").strip())
                    except Exception:
                        pass

                queries_left = 16
                for room in (cand_src + cand_im + cand_std)[:10]:
                    if not still_missing or queries_left <= 0:
                        break
                    for n in list(still_missing)[:3]:
                        if queries_left <= 0:
                            break
                        stems, _ = _sender_name_stems(n)
                        q = stems[0] if stems else n
                        queries_left -= 1
                        try:
                            found_members = await self.bridge.wx.group_members(room, search=q)
                        except Exception:
                            found_members = []
                        if not found_members and queries_left > 0:
                            wx_q = unicode_to_wx_emojis(q)
                            if wx_q != q:
                                queries_left -= 1
                                try:
                                    found_members = await self.bridge.wx.group_members(room, search=wx_q)
                                except Exception:
                                    found_members = []
                        for m in found_members:
                            uid = str(m.get("id") or m.get("username") or "").strip()
                            note_room(uid, room)
                            note_remark(uid, m.get("remark"))
                            register_alias(
                                uid,
                                m.get("roomDisplayName"),
                                m.get("displayName"),
                                m.get("mentionName"),
                                m.get("remark"),
                                m.get("nickname"),
                                wordings=_openim_wordings(m),
                            )
                        if uid := match_name(n):
                            resolved[n] = uid
                            still_missing.remove(n)

        # Ensure resolved non-self contacts (including those coming from saved `sources`) have remarks hydrated when available locally.
        hydrate_uids = list(dict.fromkeys([
            *resolved.values(),
            *(str(s.get("senderId") or "").strip() for s in (sources or ()) if isinstance(s, dict)),
        ]))
        for uid in hydrate_uids[:8]:
            if not uid or uid == self_id or is_group_id(uid) or uid in remarks:
                continue
            try:
                detail = await self.bridge.wx.contact(uid)
            except Exception:
                continue
            if isinstance(detail, dict):
                note_remark(uid, detail.get("remark"))

        return resolved, remarks, self_id, sender_rooms, wx_thread_members

    async def _discover_openim_rooms(self, uid: str, *, exclude: set[str] | None = None) -> list[str]:
        """Find group chats (`@im.chatroom` / `@chatroom`) that contain OpenIM member `uid`."""
        skip = set(exclude or ())
        found: list[str] = []

        def add_found(room: str) -> None:
            if room and is_group_id(room) and room not in skip and room not in found:
                found.append(room)

        for tid, cached_uid in list(getattr(self.bridge, "names", {}).keys()):
            if cached_uid == uid and is_group_id(tid):
                add_found(tid)
        if found:
            return found

        cand_im: list[str] = []
        cand_std: list[str] = []
        seen_cands: set[str] = set(skip)

        def add_cand(room: str) -> None:
            if not room or not is_group_id(room) or room in seen_cands:
                return
            seen_cands.add(room)
            if is_wecom_group_id(room):
                cand_im.append(room)
            else:
                cand_std.append(room)

        try:
            for tid, _, _ in self.bridge._link_rows():
                add_cand(tid)
        except Exception:
            pass
        try:
            for th in await self.bridge.wx.list_threads(limit=100):
                if isinstance(th, dict):
                    add_cand(str(th.get("id") or "").strip())
        except Exception:
            pass
        if len(cand_im) + len(cand_std) < 25:
            try:
                for grp in await self.bridge.wx.search_groups("", limit=50):
                    if isinstance(grp, dict):
                        add_cand(str(grp.get("id") or grp.get("roomId") or "").strip())
            except Exception:
                pass

        for room in (cand_im + cand_std)[:30]:
            try:
                member = await self.bridge.wx.group_member(room, uid)
            except Exception:
                member = None
            if isinstance(member, dict):
                mid = str(member.get("id") or member.get("username") or "").strip()
                if not mid or mid == uid:
                    add_found(room)
                    if len(found) >= 2:
                        break
        return found

    async def _get_history_avatar(
        self,
        uid: str,
        *,
        room_ids: tuple[str, ...] = (),
        source_msg_ids: tuple[str, ...] = (),
    ) -> tuple[bytes, str] | None:
        """Return `(image_bytes, content_type)` for `uid`, refreshing via `agent-wechat` on cache miss."""
        now = time.monotonic()
        cached = self._avatar_cache.get(uid)
        if cached is not None:
            if now < cached[2]:
                self._avatar_cache.move_to_end(uid)
                return cached[0], cached[1]
            self._avatar_cache.pop(uid, None)

        task = self._avatar_fetches.get(uid)
        if task is None:
            task = asyncio.create_task(
                self._fetch_and_decode_avatar(uid, room_ids=room_ids, source_msg_ids=source_msg_ids)
            )
            self._avatar_fetches[uid] = task
            task.add_done_callback(lambda _t, k=uid: self._avatar_fetches.pop(k, None))
        return await asyncio.shield(task)

    async def _fetch_and_decode_avatar(
        self,
        uid: str,
        *,
        room_ids: tuple[str, ...] = (),
        source_msg_ids: tuple[str, ...] = (),
    ) -> tuple[bytes, str] | None:
        raw = await self.bridge.wx.avatar(uid)
        last_why = ""
        if not raw and getattr(self.bridge, "wx_ready", True):
            if uid.endswith("@openim"):
                candidates: list[str] = []

                def add_room(rid: str) -> None:
                    if rid and is_group_id(rid) and rid not in candidates:
                        candidates.append(rid)

                for rid in room_ids:
                    add_room(rid)
                for rid in self._openim_rooms.get(uid, ()):
                    add_room(rid)
                for tid, cached_uid in list(getattr(self.bridge, "names", {}).keys()):
                    if cached_uid == uid and is_group_id(tid):
                        add_room(tid)
                if not candidates and source_msg_ids:
                    for mid in source_msg_ids[:2]:
                        try:
                            src_msg = await self.bridge.wx.message(mid)
                        except Exception:
                            continue
                        if isinstance(src_msg, dict):
                            add_room(str(src_msg.get("threadId") or "").strip())
                            if candidates:
                                break

                tried_rooms: set[str] = set()
                if candidates:
                    for rid in candidates[:2]:
                        tried_rooms.add(rid)
                        raw, last_why = await self.bridge.wx.fetch_avatar(
                            uid, wait=15.0, retry_delays=(0.4, 0.8, 1.5), room_id=rid,
                        )
                        if raw:
                            self._remember_openim_room(uid, rid)
                            break
                    if not raw:
                        raw, last_why = await self.bridge.wx.fetch_avatar(
                            uid, wait=15.0, retry_delays=(0.4, 0.8, 1.5),
                        )
                else:
                    raw, last_why = await self.bridge.wx.fetch_avatar(
                        uid, wait=15.0, retry_delays=(0.4, 0.8, 1.5),
                    )

                if not raw:
                    for rid in (await self._discover_openim_rooms(uid, exclude=tried_rooms))[:2]:
                        tried_rooms.add(rid)
                        raw, last_why = await self.bridge.wx.fetch_avatar(
                            uid, wait=15.0, retry_delays=(0.4, 0.8, 1.5), room_id=rid,
                        )
                        if raw:
                            self._remember_openim_room(uid, rid)
                            break
            else:
                raw, last_why = await self.bridge.wx.fetch_avatar(
                    uid, wait=15.0, retry_delays=(0.4, 0.8, 1.5),
                )
        if not raw:
            if last_why:
                log.info("History avatar unavailable for %s: %s", uid, last_why)
            return None
        if raw.startswith(b"wxgf"):
            try:
                raw = await asyncio.to_thread(_avatar_photo, raw, 160)
                content_type = "image/jpeg"
            except Exception:
                return None
        elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
            content_type = "image/png"
        elif raw.startswith(b"GIF8"):
            content_type = "image/gif"
        elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            content_type = "image/webp"
        else:
            content_type = "image/jpeg"
        self._avatar_cache[uid] = (raw, content_type, time.monotonic() + 600.0)
        self._avatar_cache.move_to_end(uid)
        while len(self._avatar_cache) > 128:
            self._avatar_cache.popitem(last=False)
        return raw, content_type

    def _get_cached_sticker(self, key: str) -> tuple[bytes, str] | None:
        if not key:
            return None
        entry = self._history_sticker_cache.get(key)
        if entry is None:
            return None
        raw, mime, exp = entry
        if time.monotonic() >= exp:
            self._history_sticker_cache.pop(key, None)
            self._history_sticker_cache_bytes = max(0, self._history_sticker_cache_bytes - len(raw))
            return None
        self._history_sticker_cache.move_to_end(key)
        return raw, mime

    def _put_cached_sticker(self, key: str, raw: bytes, mime: str) -> None:
        if not key or not raw or len(raw) > _HISTORY_STICKER_CACHE_ITEM_MAX_BYTES:
            return
        if prev := self._history_sticker_cache.pop(key, None):
            self._history_sticker_cache_bytes = max(0, self._history_sticker_cache_bytes - len(prev[0]))
        self._history_sticker_cache[key] = (raw, mime, time.monotonic() + 600.0)
        self._history_sticker_cache_bytes += len(raw)
        self._history_sticker_cache.move_to_end(key)
        while (
            len(self._history_sticker_cache) > _HISTORY_STICKER_CACHE_MAX_ITEMS
            or self._history_sticker_cache_bytes > _HISTORY_STICKER_CACHE_MAX_BYTES
        ):
            _, evicted = self._history_sticker_cache.popitem(last=False)
            self._history_sticker_cache_bytes = max(0, self._history_sticker_cache_bytes - len(evicted[0]))

    async def _recover_history_source_messages(
        self,
        items: list[ChatHistoryItem],
        *,
        ts_list: list[int],
        sender_ids: list[str],
        direct_source_mids: list[str],
        self_id: str,
        wx_thread: str,
        sender_rooms: dict[str, list[str]],
        sources: list[dict],
        thread_cache: dict[str, list[dict]],
    ) -> dict[str, dict]:
        """Best-effort recovery of original local WeChat messages for `sticker` / `channels` items in a `49/19` history.

        `agent-wechat` v4.0.0's `/items/{itemId}/media` only lists `image`, `video`, and `file` attachments.
        When a `49/19` history was forwarded from phone WeChat (without bridge `sources`) or nested inside
        another history, matching `(kind, sender, timestamp)` against recent messages in the source chat lets
        the Telegram Mini App display the real sticker image/animation and Video Channels cover/player.
        """
        unresolved: list[int] = [
            idx for idx, it in enumerate(items)
            if it.kind in ("sticker", "channels")
            and _HISTORY_ITEM_ID_RE.fullmatch(it.item_id)
            and not direct_source_mids[idx]
            and idx < len(ts_list) and ts_list[idx] > 0
        ]
        if not unresolved or not getattr(self.bridge, "wx_ready", True):
            return {}

        peers = list(dict.fromkeys(
            uid for uid in sender_ids
            if uid and uid != self_id and not is_group_id(uid)
        ))
        cand_threads: list[str] = []

        def add_cand(tid: str) -> None:
            if tid and tid != "filehelper" and tid not in cand_threads:
                cand_threads.append(tid)

        if len(peers) == 1:
            add_cand(peers[0])
        for src in sources:
            if isinstance(src, dict):
                add_cand(str(src.get("threadId") or "").strip())
        if wx_thread:
            add_cand(wx_thread)
        if len(peers) != 1:
            room_scores: dict[str, int] = {}
            for uid in peers:
                for rid in sender_rooms.get(uid, ()):
                    if is_group_id(rid):
                        room_scores[rid] = room_scores.get(rid, 0) + 1
            for rid, _ in sorted(room_scores.items(), key=lambda kv: (-kv[1], kv[0])):
                add_cand(rid)
                if len(cand_threads) >= 3:
                    break

        recovered: dict[str, dict] = {}
        remaining = list(unresolved)
        for tid in cand_threads[:3]:
            if not remaining:
                break
            if tid not in thread_cache:
                try:
                    thread_cache[tid] = await self.bridge.wx.thread_messages_recent(tid, limit=200, max_pages=1)
                except Exception:
                    thread_cache[tid] = []
            msgs = thread_cache[tid]
            if not msgs:
                continue

            typed_msgs: list[tuple[str, int, str, bool, dict]] = []
            for m in msgs:
                if not isinstance(m, dict) or not str(m.get("id") or "").strip():
                    continue
                if is_sticker_message(m):
                    mkind = "sticker"
                elif m.get("type") == APP and m.get("appMessageType") == APP_CHANNELS:
                    mkind = "channels"
                else:
                    continue
                mts = _parse_ts(
                    m.get("createdAt") or m.get("sentAt") or m.get("timestamp") or m.get("createTime")
                )
                if mts <= 0:
                    continue
                msender = str(m.get("senderId") or "").strip()
                mout = m.get("direction") == "outgoing" or (bool(self_id) and msender == self_id)
                typed_msgs.append((mkind, mts, msender, mout, m))
            if not typed_msgs:
                continue

            still_remaining: list[int] = []
            for idx in remaining:
                it = items[idx]
                item_ts = ts_list[idx]
                want_sender = sender_ids[idx]
                minute_only = _is_minute_only_sent_at(it.sent_at, it.sent_at_text)
                matches: list[tuple[int, dict]] = []
                for mkind, mts, msender, mout, m in typed_msgs:
                    if mkind != it.kind:
                        continue
                    if want_sender:
                        if self_id and want_sender == self_id:
                            if not mout:
                                continue
                        else:
                            if mout:
                                continue
                            if msender != want_sender and not (not is_group_id(tid) and tid == want_sender):
                                continue
                    if minute_only:
                        delta = mts - item_ts
                        if 0 <= delta < 60:
                            matches.append((delta, m))
                    else:
                        delta = abs(mts - item_ts)
                        if delta <= 2:
                            matches.append((delta, m))
                if not matches:
                    still_remaining.append(idx)
                    continue
                if minute_only:
                    if len(matches) == 1:
                        recovered[it.item_id] = matches[0][1]
                    else:
                        still_remaining.append(idx)
                else:
                    min_delta = min(d for d, _ in matches)
                    best = [m for d, m in matches if d == min_delta]
                    if len(best) == 1:
                        recovered[it.item_id] = best[0]
                    else:
                        still_remaining.append(idx)
            remaining = still_remaining
        return recovered

    async def _build_history_payload(self, row: dict, ticket: str) -> dict:
        hid = row["id"]
        wx_msg = row.get("wx_msg") or ""
        wx_thread = row.get("wx_thread") or ""
        sources = row.get("sources") if isinstance(row.get("sources"), list) else []

        msg: dict | None = None
        if wx_msg:
            try:
                msg = await self.bridge.wx.message(wx_msg)
            except Exception:
                msg = None

        has_daemon_history = bool(wx_msg and isinstance(msg, dict) and isinstance(msg.get("chatHistory"), dict))
        if msg is not None:
            parsed = parse_chat_history(msg)
            if not parsed.items and sources:
                parsed.unavailable = False
                parsed.items = history_items_from_sources(sources)
            elif parsed.items and sources:
                enrich_history_items_from_sources(parsed.items, sources)
        elif sources:
            parsed = ParsedChatHistory(
                title="聊天记录", items=history_items_from_sources(sources), unavailable=False,
            )
        else:
            parsed = ParsedChatHistory(title="聊天记录", unavailable=True)

        unresolved_names: set[str] = set()
        known_sender_ids: list[str] = []

        def collect_senders(items: list[ChatHistoryItem]) -> None:
            for it in items:
                if it.sender_id:
                    if it.sender_id not in known_sender_ids:
                        known_sender_ids.append(it.sender_id)
                else:
                    clean_s = replace_wx_emojis(it.sender).strip()
                    if clean_s:
                        unresolved_names.add(clean_s)
                if it.nested_items:
                    collect_senders(it.nested_items)

        collect_senders(parsed.items)
        sender_hints: list[dict] = list(sources)
        for uid in known_sender_ids:
            sender_hints.append({"senderId": uid})
        msg_sender = str(msg.get("senderId") or "").strip() if isinstance(msg, dict) else ""
        msg_outgoing = bool(isinstance(msg, dict) and msg.get("direction") == "outgoing")
        sender_map, remark_map, self_id, sender_rooms, wx_thread_members = await self._resolve_history_senders(
            wx_thread, unresolved_names, msg_sender=msg_sender, msg_outgoing=msg_outgoing, sources=sender_hints,
        )

        date_text, multi_day, cross_year, top_ts = _compute_history_dates(parsed.items)

        allowed_avatars: set[str] = set()
        allowed_item_media: dict[str, tuple[str, str, str]] = {}
        avatar_rooms: dict[str, list[str]] = {}
        avatar_src_mids: dict[str, list[str]] = {}
        q_ticket = quote(ticket, safe="")
        thread_cache: dict[str, list[dict]] = {}
        orig_msg_cache: dict[str, dict | None] = {}
        orig_media_cache: dict[str, list[dict] | None] = {}

        async def fetch_orig_msg(mid: str) -> dict | None:
            if not mid:
                return None
            if mid not in orig_msg_cache:
                try:
                    fetched = await self.bridge.wx.message(mid)
                    orig_msg_cache[mid] = fetched if isinstance(fetched, dict) else None
                except Exception:
                    orig_msg_cache[mid] = None
            return orig_msg_cache[mid]

        async def fetch_orig_media(mid: str) -> list[dict] | None:
            if not mid:
                return None
            if mid not in orig_media_cache:
                try:
                    orig_media_cache[mid] = await self.bridge.wx.message_media(mid)
                except Exception:
                    orig_media_cache[mid] = None
            return orig_media_cache[mid]

        def note_avatar_room(uid: str, room_id: str) -> None:
            if not uid or is_group_id(uid) or not is_group_id(room_id):
                return
            dst = avatar_rooms.setdefault(uid, [])
            if room_id not in dst:
                dst.append(room_id)

        def format_sender_display(sender_raw: str, sender_id: str) -> str:
            if not sender_raw or not sender_id or sender_id == self_id or is_group_id(sender_id):
                return sender_raw
            rem = remark_map.get(sender_id, "")
            if rem and rem != sender_raw and rem not in sender_raw:
                return f"{sender_raw} ({rem})"
            return sender_raw

        async def serialize_items(
            items: list[ChatHistoryItem],
            *,
            ts_list: list[int],
            is_multi_day: bool,
            is_cross_year: bool,
            top_level: bool = False,
        ) -> list[dict]:
            out: list[dict] = []
            use_sources = top_level and len(sources) == len(items)
            sender_raws: list[str] = []
            sender_ids: list[str] = []
            direct_source_mids: list[str] = []
            for idx, it in enumerate(items):
                src = sources[idx] if use_sources else {}
                s_raw = replace_wx_emojis(it.sender).strip()
                s_id = it.sender_id or str(src.get("senderId") or "").strip() or sender_map.get(s_raw, "")
                sender_raws.append(s_raw)
                sender_ids.append(s_id)
                direct_source_mids.append(
                    str(src.get("id") or "").strip() if _source_msg_matches_kind(src, it.kind) else ""
                )

            recovered_msgs = await self._recover_history_source_messages(
                items,
                ts_list=ts_list,
                sender_ids=sender_ids,
                direct_source_mids=direct_source_mids,
                self_id=self_id,
                wx_thread=wx_thread,
                sender_rooms=sender_rooms,
                sources=sources if top_level else [],
                thread_cache=thread_cache,
            )

            for idx, it in enumerate(items):
                src = sources[idx] if use_sources else {}
                sender_raw = sender_raws[idx]
                sender_id = sender_ids[idx]
                sender_display = format_sender_display(sender_raw, sender_id)
                avatar_url = ""
                src_mid = str(src.get("id") or "").strip()
                if sender_id and not is_group_id(sender_id):
                    allowed_avatars.add(sender_id)
                    avatar_url = f"{self.prefix}/history/{quote(hid)}/avatar/{quote(sender_id, safe='')}?ticket={q_ticket}"
                    note_avatar_room(sender_id, str(src.get("threadId") or "").strip())
                    for rid in sender_rooms.get(sender_id, ()):
                        note_avatar_room(sender_id, rid)
                    if is_group_id(wx_thread) and (wx_thread_members is None or sender_id in wx_thread_members):
                        note_avatar_room(sender_id, wx_thread)
                    if src_mid:
                        mlist = avatar_src_mids.setdefault(sender_id, [])
                        if src_mid not in mlist:
                            mlist.append(src_mid)

                item_ts = ts_list[idx] if idx < len(ts_list) else 0
                if item_ts > 0:
                    time_text = (
                        _fmt_history_md_hm(item_ts, with_year=is_cross_year)
                        if is_multi_day else _fmt_history_hm(item_ts)
                    )
                else:
                    time_text = it.sent_at_text

                matched_src_mid = direct_source_mids[idx]
                recovered_orig = recovered_msgs.get(it.item_id)
                if not matched_src_mid and isinstance(recovered_orig, dict):
                    matched_src_mid = str(recovered_orig.get("id") or "").strip()

                thumb_url = ""
                media_url = ""
                file_url = ""
                media_label = ""
                channels_author = ""
                channels_desc = ""
                eff_duration = it.duration_seconds
                valid_item_id = bool(_HISTORY_ITEM_ID_RE.fullmatch(it.item_id))
                base_item_url = (
                    f"{self.prefix}/history/{quote(hid)}/item/{quote(it.item_id, safe='')}/media"
                    f"?ticket={q_ticket}"
                    if valid_item_id else ""
                )

                if (has_daemon_history or matched_src_mid) and it.has_media and valid_item_id:
                    allowed_item_media[it.item_id] = (it.kind, it.title, matched_src_mid)
                    if it.kind == "image":
                        thumb_url = f"{base_item_url}&variant=thumb"
                        media_url = f"{base_item_url}&variant=full"
                        media_label = "图片"
                    elif it.kind == "video":
                        thumb_url = f"{base_item_url}&variant=thumb"
                        media_url = f"{base_item_url}&variant=full"
                        media_label = "视频"
                    elif it.kind == "file":
                        file_url = f"{base_item_url}&variant=full&dl=1"
                        media_label = it.title or "文件"
                elif it.kind == "sticker":
                    media_label = "动画表情"
                    if matched_src_mid and valid_item_id:
                        allowed_item_media[it.item_id] = ("sticker", "动画表情", matched_src_mid)
                        media_url = f"{base_item_url}&variant=full"
                elif it.kind == "channels":
                    media_label = "视频号"
                    ch_author = it.source_name.strip()
                    ch_title = it.title.strip()
                    if ch_title and _is_channels_placeholder(ch_title):
                        ch_title = ""
                    ch_desc = it.text.strip()
                    if ch_desc and _is_channels_placeholder(ch_desc):
                        ch_desc = ""
                    orig_ch = recovered_orig if isinstance(recovered_orig, dict) else (
                        await fetch_orig_msg(matched_src_mid) if matched_src_mid else None
                    )
                    if (
                        isinstance(orig_ch, dict)
                        and orig_ch.get("type") == APP
                        and orig_ch.get("appMessageType") == APP_CHANNELS
                    ):
                        orig_meta = extract_channels_meta(orig_ch)
                        ch_author = orig_meta.get("author") or ch_author
                        ch_desc = orig_meta.get("description") or orig_meta.get("title") or ch_desc or ch_title
                        if orig_dur := orig_meta.get("durationSeconds"):
                            eff_duration = orig_dur
                        if valid_item_id:
                            orig_assets = await fetch_orig_media(matched_src_mid)
                            if orig_assets is None:
                                has_cover = True
                                has_video = bool(eff_duration)
                            else:
                                has_video = any(
                                    a.get("kind") == "video" and _eligible_asset(a, VIDEO) for a in orig_assets
                                )
                                has_cover = any(
                                    a.get("kind") == "image"
                                    or (
                                        a.get("kind") is None
                                        and (a.get("actualVariant") or a.get("variant")) in ("thumbnail", None)
                                    )
                                    for a in orig_assets
                                )
                            if has_cover or has_video:
                                allowed_item_media[it.item_id] = (
                                    "channels",
                                    ch_author or ch_desc or "视频号",
                                    matched_src_mid,
                                )
                                if has_cover:
                                    thumb_url = f"{base_item_url}&variant=thumb"
                                if has_video:
                                    media_url = f"{base_item_url}&variant=full"
                    else:
                        ch_desc = ch_desc or ch_title
                    channels_author = ch_author
                    channels_desc = ch_desc
                    if ch_author and not it.source_name:
                        it.source_name = ch_author
                    if ch_desc and (not it.text or _is_channels_placeholder(it.text)):
                        it.text = ch_desc
                elif it.kind == "image":
                    media_label = "图片"
                elif it.kind == "video":
                    media_label = "视频"
                elif it.kind == "file":
                    media_label = it.title or "文件"

                display_body = it.display_body()
                entry: dict = {
                    "id": it.item_id,
                    "kind": it.kind,
                    "sender": sender_display,
                    "senderId": sender_id,
                    "avatarUrl": avatar_url,
                    "timeText": time_text,
                    "body": replace_wx_emojis(display_body) if display_body else "",
                    "title": replace_wx_emojis(it.title) if it.title else "",
                    "text": replace_wx_emojis(it.text) if it.text else "",
                    "url": it.url if it.url.startswith(("http://", "https://")) else "",
                    "fileExt": it.file_ext,
                    "fileSize": it.advertised_size,
                    "durationSeconds": eff_duration,
                    "isMedia": it.kind in ("image", "video", "file", "sticker") or (
                        it.kind == "channels" and bool(thumb_url or media_url)
                    ),
                    "thumbUrl": thumb_url,
                    "mediaUrl": media_url,
                    "fileUrl": file_url,
                    "mediaLabel": media_label,
                }
                if channels_author:
                    entry["channelsAuthor"] = replace_wx_emojis(channels_author)
                if channels_desc:
                    entry["channelsDesc"] = replace_wx_emojis(channels_desc)
                if it.is_nested:
                    n_date, n_multi, n_cross, n_ts = _compute_history_dates(it.nested_items)
                    entry["nestedTitle"] = replace_wx_emojis(it.nested_title)
                    entry["nestedDateText"] = n_date
                    entry["nestedItems"] = await serialize_items(
                        it.nested_items,
                        ts_list=n_ts,
                        is_multi_day=n_multi,
                        is_cross_year=n_cross,
                        top_level=False,
                    )
                    if it.nested_note:
                        entry["nestedNote"] = it.nested_note
                out.append(entry)
            return out

        items_json = await serialize_items(
            parsed.items,
            ts_list=top_ts,
            is_multi_day=multi_day,
            is_cross_year=cross_year,
            top_level=True,
        )
        self._remember_history_assets(
            hid,
            allowed_avatars,
            allowed_item_media,
            avatar_rooms=avatar_rooms,
            avatar_source_mids=avatar_src_mids,
        )

        return {
            "title": replace_wx_emojis(parsed.title) or "聊天记录",
            "dateText": date_text,
            "multiDay": multi_day,
            "items": items_json,
            "description": replace_wx_emojis(parsed.description) if parsed.description else "",
            "unavailable": bool(parsed.unavailable),
            "truncated": bool(parsed.truncated),
            "ticket": ticket,
        }

    async def _history_data(self, request: web.Request) -> web.Response:
        hid = request.match_info["hid"]
        try:
            body = await request.json()
        except ValueError:
            body = {}
        payload = body if isinstance(body, dict) else {}
        row, err = self._authorize_history(
            hid,
            init_data=str(payload.get("initData") or ""),
            ticket=str(payload.get("ticket") or ""),
            sig=str(payload.get("sig") or ""),
        )
        if row is None:
            return web.json_response(
                {"error": err},
                status=404 if "不存在" in err or "无效" in err else 403,
                headers={"Cache-Control": "no-store"},
            )
        ticket = make_handoff_ticket(f"h:{hid}", self.bridge.cfg.telegram.bot_token)
        data = await self._build_history_payload(row, ticket)
        return web.json_response(data, headers={"Cache-Control": "no-store"})

    async def _history_avatar(self, request: web.Request) -> web.Response:
        hid = request.match_info["hid"]
        uid = request.match_info["uid"]
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        if not verify_handoff_ticket(ticket, f"h:{hid}", bot_token):
            return web.Response(status=403, text="forbidden")
        allowed = self._history_allowed.get(hid)
        if allowed is None or uid not in allowed[0]:
            return web.Response(status=403, text="forbidden")
        room_ids = tuple(allowed[2].get(uid, ()))
        source_msg_ids = tuple(allowed[3].get(uid, ()))
        got = await self._get_history_avatar(uid, room_ids=room_ids, source_msg_ids=source_msg_ids)
        if got is None:
            return web.Response(status=404, text="not found")
        raw, content_type = got
        return web.Response(
            body=raw,
            content_type=content_type,
            headers={
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def _history_item_media(self, request: web.Request) -> web.StreamResponse:
        """Stream an embedded image, video, thumbnail, file, sticker, or Channels media from a chat-history item."""
        hid = request.match_info["hid"]
        item_id = request.match_info["item_id"]
        if not _ARTICLE_ID_RE.fullmatch(hid) or not _HISTORY_ITEM_ID_RE.fullmatch(item_id):
            return web.json_response({"error": "无效的附件请求"}, status=404, headers={"Cache-Control": "no-store"})
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        if not verify_handoff_ticket(ticket, f"h:{hid}", bot_token):
            return web.json_response({"error": "凭证无效或已过期"}, status=403, headers={"Cache-Control": "no-store"})

        row = self.bridge.store.get_history(hid)
        if not isinstance(row, dict):
            return web.json_response({"error": "聊天记录不存在"}, status=404, headers={"Cache-Control": "no-store"})
        wx_msg = str(row.get("wx_msg") or "").strip()
        sources = row.get("sources") if isinstance(row.get("sources"), list) else []

        allowed = self._history_allowed.get(hid)
        meta: tuple[str, str, str] | None = None
        if allowed is not None:
            meta = allowed[1].get(item_id)
        else:
            if wx_msg:
                try:
                    msg = await self.bridge.wx.message(wx_msg)
                except Exception:
                    msg = None
                if isinstance(msg, dict):
                    parsed = parse_chat_history(msg)
                    found = _find_history_item(parsed.items, item_id)
                    if found is not None and found.has_media:
                        src_mid = ""
                        if item_id.isdigit() and len(sources) == len(parsed.items):
                            s_idx = int(item_id)
                            if 0 <= s_idx < len(sources) and _source_msg_matches_kind(sources[s_idx], found.kind):
                                src_mid = str(sources[s_idx].get("id") or "").strip()
                        meta = (found.kind, found.title, src_mid)
            if meta is None:
                await self._build_history_payload(row, ticket)
                rehydrated = self._history_allowed.get(hid)
                if rehydrated is not None:
                    meta = rehydrated[1].get(item_id)
        if meta is None:
            return web.json_response({"error": "无权访问该附件"}, status=403, headers={"Cache-Control": "no-store"})

        item_kind, fallback_name, source_mid = meta
        if not wx_msg and not source_mid:
            return web.json_response({"error": "聊天记录不存在"}, status=404, headers={"Cache-Control": "no-store"})
        want_thumb = request.query.get("variant") == "thumb"
        as_download = request.query.get("dl") == "1"
        if want_thumb and item_kind not in ("image", "video", "channels"):
            return web.json_response({"error": "该附件无缩略图"}, status=404, headers={"Cache-Control": "no-store"})

        if want_thumb:
            max_bytes = 8 * 1024 * 1024
        elif item_kind in ("image", "sticker"):
            max_bytes = 25 * 1024 * 1024
        else:
            max_bytes = max(50 * 1024 * 1024, self.bridge.cfg.bridge.max_media_mb * 1024 * 1024)

        if item_kind == "sticker" and source_mid:
            if cached := self._get_cached_sticker(source_mid):
                raw_c, mime_c = cached
                return web.Response(
                    body=raw_c,
                    content_type=mime_c,
                    headers={
                        "Cache-Control": "private, max-age=300",
                        "X-Content-Type-Options": "nosniff",
                        "Accept-Ranges": "bytes",
                    },
                )

        lock_key = (wx_msg or hid, item_id, want_thumb)
        lock = self._history_item_locks.get(lock_key)
        if lock is None:
            lock = asyncio.Lock()
            self._history_item_locks[lock_key] = lock

        sticker_ready: tuple[bytes, str] | None = None
        media: Media | str | None = None
        try:
            async with lock:
                if item_kind == "sticker":
                    if not source_mid:
                        media = "unsupported_sticker_source"
                    elif cached := self._get_cached_sticker(source_mid):
                        sticker_ready = cached
                    else:
                        try:
                            orig_msg = await self.bridge.wx.message(source_mid)
                        except WeChatError as e:
                            orig_msg = None
                            media = e.code
                        except Exception as e:
                            log.info("History sticker source fetch failed (%s/%s): %s", source_mid, item_id, e)
                            orig_msg = None
                            media = "下载失败"
                        if isinstance(orig_msg, dict):
                            if not is_sticker_message(orig_msg):
                                media = "unsupported_sticker_source"
                            else:
                                ffmpeg = stickers.find_ffmpeg()
                                try:
                                    async with self.bridge._media_dl_sem:
                                        media = await self.bridge.wx.download_media(
                                            orig_msg,
                                            max_bytes,
                                            raw_wxgf=bool(ffmpeg),
                                            preview_only=not ffmpeg,
                                        )
                                except WeChatError as e:
                                    media = e.code
                                except Exception as e:
                                    log.info("History sticker download failed (%s/%s): %s", source_mid, item_id, e)
                                    media = "下载失败"
                                if isinstance(media, Media):
                                    try:
                                        raw_s = media.read()
                                        mime_s = media.mime
                                    finally:
                                        media.close()
                                    media = None
                                    if mime_s == "image/x-wxgf" or raw_s.startswith(b"wxgf"):
                                        wxgf_err = "wxgf_decoder_unavailable"
                                        if ffmpeg:
                                            try:
                                                raw_s, mime_s = await stickers.run_in_media_executor(
                                                    stickers.wxgf_to_web_image, raw_s, ffmpeg,
                                                )
                                            except stickers.WxgfUnsupportedError:
                                                log.info("History sticker unsupported wxgf layout (%s)", source_mid)
                                                wxgf_err = "wxgf_unsupported"
                                                raw_s = b""
                                            except Exception as e:
                                                log.info("History sticker wxgf decode failed (%s): %s", source_mid, e)
                                                raw_s = b""
                                        else:
                                            raw_s = b""
                                        if not raw_s:
                                            try:
                                                async with self.bridge._media_dl_sem:
                                                    fb = await self.bridge.wx.download_media(
                                                        orig_msg, max_bytes, raw_wxgf=False, preview_only=True,
                                                    )
                                            except Exception:
                                                fb = wxgf_err
                                            if isinstance(fb, Media):
                                                try:
                                                    raw_s = fb.read()
                                                    mime_s = _sniff_web_image_mime(raw_s, fb.mime)
                                                finally:
                                                    fb.close()
                                            else:
                                                media = (
                                                    wxgf_err
                                                    if fb == "wxgf_decoder_unavailable"
                                                    else (fb if isinstance(fb, str) else wxgf_err)
                                                )
                                    else:
                                        mime_s = _sniff_web_image_mime(raw_s, mime_s)
                                    if raw_s:
                                        self._put_cached_sticker(source_mid, raw_s, mime_s)
                                        sticker_ready = (raw_s, mime_s)
                elif item_kind == "channels":
                    if not source_mid:
                        media = "channels_post_unavailable"
                    else:
                        try:
                            orig_msg = await self.bridge.wx.message(source_mid)
                        except WeChatError as e:
                            orig_msg = None
                            media = e.code
                        except Exception as e:
                            log.info("History Channels source fetch failed (%s/%s): %s", source_mid, item_id, e)
                            orig_msg = None
                            media = "下载失败"
                        if isinstance(orig_msg, dict):
                            if not (orig_msg.get("type") == APP and orig_msg.get("appMessageType") == APP_CHANNELS):
                                media = "channels_unsupported_media"
                            elif want_thumb:
                                try:
                                    async with self.bridge._media_dl_sem:
                                        cover = await self.bridge.wx.download_link_thumbnail(
                                            orig_msg, max_bytes=max_bytes,
                                        )
                                except WeChatError as e:
                                    cover = None
                                    media = e.code
                                except Exception as e:
                                    log.info("History Channels cover download failed (%s): %s", source_mid, e)
                                    cover = None
                                    media = "下载失败"
                                if cover:
                                    cov_mime = "image/x-wxgf" if cover.startswith(b"wxgf") else _sniff_web_image_mime(cover)
                                    media = Media(cover, cov_mime, "channels-cover.jpg")
                                elif media is None:
                                    media = "channels_cover_unavailable"
                            else:
                                try:
                                    async with self.bridge._media_dl_sem:
                                        media = await self.bridge.wx.download_channels_video(orig_msg, max_bytes)
                                except WeChatError as e:
                                    media = e.code
                                except Exception as e:
                                    log.info("History Channels video download failed (%s): %s", source_mid, e)
                                    media = "下载失败"
                                if media is None:
                                    media = "channels_unsupported_media"
                else:
                    if wx_msg:
                        try:
                            async with self.bridge._media_dl_sem:
                                media = await self.bridge.wx.download_chat_history_item_media(
                                    wx_msg,
                                    item_id,
                                    item_kind,
                                    max_bytes,
                                    thumbnail=want_thumb,
                                    fallback_filename=fallback_name,
                                )
                        except WeChatError as e:
                            media = e.code
                        except Exception as e:
                            log.info("History item media download failed (%s/%s): %s", wx_msg, item_id, e)
                            media = "下载失败"
                    if not isinstance(media, Media) and source_mid and (
                        not wx_msg or media in ("chat_history_item_not_found", "unsupported_media", "not_found")
                    ):
                        try:
                            orig_msg = await self.bridge.wx.message(source_mid)
                            if isinstance(orig_msg, dict):
                                async with self.bridge._media_dl_sem:
                                    if want_thumb and item_kind == "video":
                                        thumb_b = await self.bridge.wx.download_link_thumbnail(
                                            orig_msg, max_bytes=max_bytes,
                                        )
                                        if thumb_b:
                                            t_mime = (
                                                "image/x-wxgf"
                                                if thumb_b.startswith(b"wxgf")
                                                else _sniff_web_image_mime(thumb_b)
                                            )
                                            media = Media(thumb_b, t_mime, "video-thumbnail.jpg")
                                    else:
                                        media = await self.bridge.wx.download_media(orig_msg, max_bytes)
                        except WeChatError as e:
                            media = e.code
                        except Exception as e:
                            log.info("History source media fallback failed (%s/%s): %s", source_mid, item_id, e)
                            media = media or "下载失败"
        finally:
            if not lock.locked() and self._history_item_locks.get(lock_key) is lock:
                self._history_item_locks.pop(lock_key, None)

        if sticker_ready is not None:
            raw_s, mime_s = sticker_ready
            return web.Response(
                body=raw_s,
                content_type=mime_s,
                headers={
                    "Cache-Control": "private, max-age=300",
                    "X-Content-Type-Options": "nosniff",
                    "Accept-Ranges": "bytes",
                },
            )

        if not isinstance(media, Media):
            code = str(media or "下载失败")
            friendly = MEDIA_REASONS.get(code, code)
            status = 410 if code in ("media_expired", "已过期") else (413 if code == "文件太大" else 404)
            return web.json_response(
                {"error": friendly, "code": code},
                status=status,
                headers={"Cache-Control": "no-store"},
            )

        try:
            is_image_resp = want_thumb or item_kind == "image"
            if is_image_resp:
                raw = media.read()
                mime = media.mime
                if mime == "image/x-wxgf" or raw.startswith(b"wxgf"):
                    ffmpeg = stickers.find_ffmpeg()
                    if not ffmpeg:
                        return web.json_response(
                            {"error": MEDIA_REASONS["wxgf_decoder_unavailable"], "code": "wxgf_decoder_unavailable"},
                            status=404,
                            headers={"Cache-Control": "no-store"},
                        )

                    def _decode_wxgf(data: bytes = raw, ff: str = ffmpeg) -> bytes:
                        import io
                        im = stickers.wxgf_to_image(data, ff)
                        buf = io.BytesIO()
                        stickers.on_white(im).save(buf, "JPEG", quality=90)
                        return buf.getvalue()

                    try:
                        raw = await stickers.run_in_media_executor(_decode_wxgf)
                        mime = "image/jpeg"
                    except stickers.WxgfUnsupportedError:
                        return web.json_response(
                            {"error": MEDIA_REASONS["wxgf_unsupported"], "code": "wxgf_unsupported"},
                            status=404,
                            headers={"Cache-Control": "no-store"},
                        )
                    except Exception:
                        return web.json_response(
                            {"error": MEDIA_REASONS["wxgf_decode_failed"], "code": "wxgf_decode_failed"},
                            status=404,
                            headers={"Cache-Control": "no-store"},
                        )
                else:
                    mime = _sniff_web_image_mime(raw, mime)
                headers = {
                    "Cache-Control": "private, max-age=300",
                    "X-Content-Type-Options": "nosniff",
                    "Accept-Ranges": "bytes",
                }
                if as_download:
                    headers["Content-Disposition"] = _content_disposition_attachment(media.filename)
                return web.Response(
                    body=raw,
                    content_type=mime,
                    headers=headers,
                )

            if item_kind in ("video", "channels"):
                content_type = media.mime if media.mime.startswith("video/") else "video/mp4"
            else:
                content_type = media.mime or "application/octet-stream"

            total = media.size
            rng = _parse_single_range(request.headers.get("Range"), total)
            if rng == "invalid":
                return web.Response(
                    status=416,
                    headers={"Content-Range": f"bytes */{total}", "Cache-Control": "no-store"},
                )

            headers = {
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
                "Accept-Ranges": "bytes",
            }
            if as_download or item_kind == "file":
                headers["Content-Disposition"] = _content_disposition_attachment(media.filename)

            if rng is not None:
                start, end = rng
                status = 206
                headers["Content-Range"] = f"bytes {start}-{end}/{total}"
            else:
                start, end = 0, max(0, total - 1)
                status = 200

            length = (end - start + 1) if total > 0 else 0
            if media.path is None:
                body_slice = media.data[start:end + 1] if length > 0 else b""
                return web.Response(status=status, body=body_slice, content_type=content_type, headers=headers)

            resp = web.StreamResponse(status=status, headers={**headers, "Content-Type": content_type})
            resp.content_length = length
            await resp.prepare(request)
            remaining = length
            with open(media.path, "rb") as fp:
                if start > 0:
                    fp.seek(start)
                while remaining > 0:
                    chunk = fp.read(min(65536, remaining))
                    if not chunk:
                        break
                    await resp.write(chunk)
                    remaining -= len(chunk)
            await resp.write_eof()
            return resp
        finally:
            media.close()

    async def _reader_response(self, aid: str, *, force_refresh: bool = False) -> web.Response:
        url = self.bridge.store.article_url(aid) if _ARTICLE_ID_RE.fullmatch(aid) else None
        nonce = secrets.token_urlsafe(12)
        status = 200
        if url is None:
            page = articles.render_page(None, error="文章链接已失效", nonce=nonce)
            status = 404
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

    def _authorize(self, msg: dict) -> tuple[str | None, str]:
        token = str(msg.get("token") or "")
        if not token or token not in self.tokens:
            return None, "链接已失效或通话已结束"
        bot_token = self.bridge.cfg.telegram.bot_token
        init_data = str(msg.get("initData") or "")
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is None:
                return None, "Telegram 身份校验失败，请从机器人消息重新打开"
            if uid != self.bridge.owner_id:
                return None, "只有桥接账号本人可以接听"
            return token, ""
        if self.app_name:
            handoff = str(msg.get("handoff") or msg.get("ticket") or "")
            if handoff:
                if verify_handoff_ticket(handoff, token, bot_token):
                    return token, ""
                return None, "浏览器跳转凭证无效或已过期，请从 Telegram Mini App 重新打开"
            return None, "请从 Telegram Mini App 打开通话页面"
        return token, ""

    async def _ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20.0, max_msg_size=MAX_VIDEO_FRAME)
        await ws.prepare(request)
        token = None
        client_video_caps: dict | None = None
        try:
            try:
                first = await ws.receive(timeout=10.0)
            except asyncio.TimeoutError:
                await ws.close(code=4408, message=b"auth timeout")
                return ws
            if first.type != WSMsgType.TEXT:
                await ws.close(code=4400, message=b"auth required")
                return ws
            try:
                hello = json.loads(first.data)
            except ValueError:
                hello = {}
            hello_dict = hello if isinstance(hello, dict) else {}
            if isinstance(hello_dict.get("videoCaps"), dict):
                client_video_caps = hello_dict["videoCaps"]
            if "visible" in hello_dict:
                self._ws_visible[ws] = bool(hello_dict["visible"])
            token, why = self._authorize(hello_dict)
            if token is None:
                await _safe_send(ws, {"type": "fatal", "message": why})
                await ws.close(code=4403, message=b"forbidden")
                return ws
            self.clients.setdefault(token, set()).add(ws)
            init_state = self._state(token, ws)
            if self.app_name:
                init_state["handoff"] = make_handoff_ticket(token, self.bridge.cfg.telegram.bot_token)
            await _safe_send(ws, init_state)
            async for msg in ws:
                if msg.type == WSMsgType.BINARY:
                    sess = self._session_for(token)
                    if sess is not None:
                        if msg.data.startswith(WXV1_MAGIC):
                            await sess.from_page_video(ws, msg.data)
                        else:
                            await sess.from_page(ws, msg.data)
                elif msg.type == WSMsgType.TEXT:
                    try:
                        cmd = json.loads(msg.data)
                    except ValueError:
                        continue
                    if isinstance(cmd, dict):
                        if isinstance(cmd.get("videoCaps"), dict):
                            client_video_caps = cmd["videoCaps"]
                        self._spawn(self._action(token, ws, cmd, client_video_caps))
                elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
        finally:
            self._ws_visible.pop(ws, None)
            if token is not None:
                conns = self.clients.get(token)
                if conns is not None:
                    conns.discard(ws)
                    if not conns:
                        self.clients.pop(token, None)
                sess = self._session_for(token)
                if sess is not None:
                    was_active = sess.active_ws is ws
                    sess.detach(ws)
                    if was_active:
                        await self.sync_watch(sess)
        return ws

    def _session_for(self, token: str) -> CallSession | None:
        kind, ref = self.tokens.get(token, ("", ""))
        sess = self.sessions.get(ref) if kind == "call" else None
        return sess if sess is not None and not sess.closed else None

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _action(self, token: str, ws: web.WebSocketResponse, cmd: dict,
                      client_video_caps: dict | None = None) -> None:
        action = cmd.get("type")
        if "visible" in cmd:
            self._ws_visible[ws] = bool(cmd["visible"])
        if action == "diag":
            clean_diag = _sanitize_page_diag(cmd)
            if clean_diag:
                self.page_diags.setdefault(token, {}).update(clean_diag)
                sess = self._session_for(token)
                if sess is not None and (sess.active_ws is ws or sess.active_ws is None):
                    sess.page_diag.update(clean_diag)
                if clean_diag.get("err"):
                    log.warning("Call page (%s) reported audio issue: %s", token[:8], _format_page_diag(clean_diag))
            return
        if action == "watch" and cmd.get("visibility"):
            self._ws_visible[ws] = bool(cmd.get("enabled", True))
            sess = self._session_for(token)
            if sess is not None and sess.active_ws is ws:
                await self.sync_watch(sess)
                await self.push_state(sess.entry)
            return
        kind, ref = self.tokens.get(token, ("", ""))
        vcaps = cmd.get("videoCaps") if isinstance(cmd.get("videoCaps"), dict) else client_video_caps
        cam_opt = bool(cmd["cameraEnabled"]) if "cameraEnabled" in cmd else None
        try:
            if kind == "invite":
                inv = self.bridge._conf_invites.get(ref)
                if inv is None:
                    raise CallActionError("邀请已结束或已过期")
                if action == "join":
                    await self.join(inv, ws, video_caps=vcaps, camera_enabled=cam_opt)
                return
            if kind in ("dial", "vdial"):
                req = self.bridge._dial_requests.get(ref)
                if req is None:
                    raise CallActionError("呼叫已取消或已过期，请重新发送 /call")
                if action == "dial":
                    ctype = "video" if (kind == "vdial" or cmd.get("callType") == "video") else None
                    await self.dial(req, ws, call_type=ctype, video_caps=vcaps, camera_enabled=cam_opt)
                return
            entry = self.bridge._active_calls.get(ref) if kind == "call" else None
            if entry is None:
                raise CallActionError("通话已结束")
            sess = self._session_for(token)
            if action == "answer":
                await self.answer(entry, ws, video_caps=vcaps, camera_enabled=cam_opt)
            elif action == "reject":
                if entry.get("rejecting") or entry.get("answering"):
                    raise CallPending("正在处理中…")
                if entry["terminal"] or entry["stage"] not in ("pending", "offered"):
                    raise CallActionError("来电已结束或已处理")
                await self.bridge._reject_call(entry)
            elif action == "attach":
                if sess is None:
                    raise CallActionError("通话未由 Telegram 接管或已结束")
                prev = sess.active_ws
                was_daemon_watching = sess._daemon_watching
                sess.attach(ws)
                await self.sync_watch(sess)
                if prev is not None and prev is not ws:
                    await _safe_send(prev, self._state(token, prev))
                if prev is not ws and sess.effective_watching() and was_daemon_watching:
                    now = time.monotonic()
                    for tid, meta in list(sess.video_rx_tracks.items()):
                        if meta.get("active", True) and meta.get("codec") in ("h264", "h265") and sess.watches_track(tid):
                            sess._rx_last_kf_req[tid] = now
                            await sess.request_keyframe(tid)
                if (cam_opt is not None and cam_opt != sess.camera_enabled
                        and (entry.get("call_type") == "video" or sess.video_send_track is not None)):
                    try:
                        await self.set_camera(sess, cam_opt)
                        return  # set_camera already pushes state
                    except CallActionError:
                        pass
                await self.push_state(entry)
            elif action == "hangup":
                if entry.get("hanging_up"):
                    raise CallPending("正在挂断…")
                entry["hanging_up"] = True
                try:
                    await self.hangup(entry)
                finally:
                    entry["hanging_up"] = False
            elif action == "mute":
                if sess is None:
                    raise CallActionError("通话未由 Telegram 接管或已结束")
                await self.set_mute(sess, bool(cmd.get("muted")))
            elif action == "camera":
                if sess is None:
                    raise CallActionError("通话未由 Telegram 接管或已结束")
                await self.set_camera(sess, bool(cmd.get("enabled")))
            elif action == "clear_video":
                if sess is None or sess.active_ws is not ws:
                    return
                if not await self.clear_video(sess):
                    if (not sess.closed and not sess.entry["terminal"]
                            and sess.video_send_track is not None and sess.video_send_gen is not None):
                        await sess._send_page_json({
                            "type": "keyframe_requested",
                            "trackId": sess.video_send_track,
                            "generation": sess.video_send_gen,
                        })
            elif action == "watch":
                if sess is None or sess.active_ws is not ws:
                    return
                raw_tid = cmd.get("trackId")
                tid = raw_tid if isinstance(raw_tid, int) and not isinstance(raw_tid, bool) else None
                await self.set_watching(sess, bool(cmd.get("enabled", True)), track_id=tid)
            elif action == "request_keyframe":
                if sess is not None and isinstance(cmd.get("trackId"), int):
                    await sess.request_keyframe(cmd["trackId"])
        except CallPending:
            await _safe_send(ws, self._state(token, ws))
        except CallActionError as e:
            await _safe_send(ws, {"type": "error", "message": str(e)})
            await _safe_send(ws, self._state(token, ws))
        except Exception:
            log.exception("Call page action %s failed", action)
            await _safe_send(ws, {"type": "error", "message": "操作失败，请查看桥接日志"})


async def _safe_send(ws: web.WebSocketResponse, obj: dict) -> None:
    if ws.closed:
        return
    try:
        await ws.send_json(obj)
    except (ConnectionError, RuntimeError):
        pass


# ---------------------------------------------------------------------- browser side
# AudioWorklet: captures the microphone, downsamples it to the call rate in 20 ms PCM16 frames, and plays every
# receive track from its own jitter buffer (resampled to the device rate and mixed).
WORKLET_JS = load_text("worklet.js")
PAGE_HTML = load_text("call.html")
HISTORY_HTML = load_text("history.html")
MOMENTS_HTML = load_text("moments.html")
FAVORITES_HTML = load_text("favorites.html")
