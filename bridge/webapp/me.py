"""WeChat Personal Profile (Me / 我) Mini App routes, inline editing, avatar/cover upload, and QR code."""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
from urllib.parse import quote

import httpx
from aiohttp import web

from ..emojis import replace_wx_emojis
from ..regions import format_region_zh
from ..web import load_bytes
from ..wechat import WeChatError, is_group_id
from .auth import (
    ME_PREFIX,
    make_me_sig,
    make_stable_handoff_ticket,
    read_json_payload,
    render_miniapp_shell,
    should_sign_inapp_nav,
    verify_handoff_ticket,
    verify_init_data,
    verify_me_sig,
)
from .media import (
    _sniff_upload_image_mime,
    cached_binary_response,
    parse_cover_offset,
    read_bounded_upload,
)

log = logging.getLogger(__name__)

_ME_EID = "self"
_ME_TICKET_BUCKET_SECS = 600
_ME_TICKET_MIN_REMAIN = 600.0
_ME_IMAGE_MAX_BYTES = 10 * 1024 * 1024
_MAX_NICKNAME_BYTES = 64
_MAX_REGION_PART_BYTES = 64
_MAX_SIGNATURE_UNITS = 60
_MAX_PAT_SUFFIX_BYTES = 16
_MAX_STATUS_TEXT_UNITS = 2000
_MAX_STATUS_ICON_ID_BYTES = 64
_MAX_STATUS_ICON_LABEL_UNITS = 32
_MAX_STATUS_AUDIENCE = 300

OWN_PROFILE_ERRORS: dict[str, str] = {
    "forbidden": "daemon 令牌缺少个人资料管理所需的 read / media / admin 权限",
    "insufficient_scope": "daemon 令牌缺少个人资料管理所需的 read / media / admin 权限",
    "auth_required": "微信尚未登录，请先完成登录再试",
    "gender_cannot_be_cleared": "微信不支持将已设置的性别清空，只能切换为男或女",
    "invalid_own_profile_field": "个人资料字段内容无效或超出长度限制",
    "invalid_own_profile_image": "图片格式无效或已损坏（支持 JPG/PNG/WebP/GIF）",
    "image_size_limit": "图片超过 10 MiB 大小限制",
    "no_own_profile_change": "资料内容没有变化",
    "own_avatar_not_set": "当前未设置个人头像",
    "own_avatar_upload_failed": "更换个人头像失败，请稍后重试",
    "own_cover_not_set": "当前未设置朋友圈封面",
    "own_cover_upload_failed": "更换朋友圈封面失败，请稍后重试",
    "own_profile_unavailable": "暂时无法读取个人资料，请稍后再试",
    "own_profile_update_rejected": "微信拒绝了此次个人资料修改，请检查内容后重试",
    "own_qr_code_unavailable": "暂时无法获取个人二维码，请稍后重试",
    "profile_busy": "微信资料正在同步写入，请稍后重试",
    "profile_unavailable": "微信资料暂时不可读，请稍后再试",
    "invalid_text_status": "微信状态内容或可见范围参数无效",
    "invalid_text_status_icon": "所选状态图标无效或需要填写自定义名称",
    "text_status_icons_unavailable": "暂时无法获取微信状态图标列表，请稍后重试",
    "text_status_unavailable": "暂时无法读取微信个人状态，请稍后再试",
    "text_status_update_rejected": "微信拒绝了此次状态发布，请检查内容后重试",
    "text_status_clear_failed": "结束当前微信状态失败，请稍后重试",
}


def own_profile_api_error(e: WeChatError) -> str:
    if e.code in OWN_PROFILE_ERRORS:
        return OWN_PROFILE_ERRORS[e.code]
    if e.status == 403:
        return OWN_PROFILE_ERRORS["forbidden"]
    return e.message or e.code or f"操作失败（HTTP {e.status}）"


def _halfwidth_units(text: str) -> int:
    """Count half-width display units (ASCII=1, non-ASCII=2) matching WeChat signature limits."""
    return sum(1 if ord(ch) < 128 else 2 for ch in text)


_sniff_profile_image_mime = _sniff_upload_image_mime

# Official WeChat 8.0+ text status group & label localization (English daemon locale -> zh-CN)
_STATUS_GROUP_ZH: dict[str, str] = {
    "feelings": "心情想法",
    "mood": "心情想法",
    "mood & thoughts": "心情想法",
    "moods": "心情想法",
    "work & study": "工作学习",
    "work and study": "工作学习",
    "work": "工作学习",
    "study": "工作学习",
    "activities": "活动",
    "activity": "活动",
    "breaks": "休息",
    "break": "休息",
    "rest": "休息",
    "more": "更多",
    "others": "更多",
    "other": "更多",
}

# Maps normalized English / Chinese status labels -> (official zh-CN label, semantic iconKey)
_STATUS_LABEL_SPEC: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    # 心情想法 (Feelings)
    ("美滋滋", "happy", ("美滋滋", "开心", "happy", "joyful", "delighted", "cheerful")),
    ("裂开", "broken", ("裂开", "broken", "cracked", "shattered", "heartbroken")),
    ("求锦鲤", "koi", ("求锦鲤", "锦鲤附体", "好运", "luck come to me", "lucky", "good luck", "koi")),
    ("等天晴", "sunny", ("等天晴", "we got this", "waiting for sunshine", "sunshine", "sunny", "stay strong")),
    ("疲惫", "exhausted", ("疲惫", "累了", "exhausted", "tired", "worn out", "drained", "fatigued")),
    ("发呆", "zoning", ("发呆", "zoning out", "spacing out", "daydreaming", "dazing", "blank")),
    ("冲", "charge", ("冲", "冲鸭", "加油", "fighting", "go for it", "let's go", "lets go", "charge", "pumped")),
    ("emo", "emo", ("emo", "郁闷", "难过", "low mood", "down", "blue", "sad", "gloomy")),
    ("胡思乱想", "thinking", ("胡思乱想", "沉思", "思考", "thinking", "overthinking", "pondering", "wondering")),
    ("元气满满", "energetic", ("元气满满", "充满活力", "energetic", "full of energy", "energized", "vitality")),
    ("bot", "bot", ("bot", "机器人", "robot")),
    # 工作学习 (Work & Study)
    ("搬砖", "brick", (
        "搬砖", "打工", "working", "at work", "grinding", "working hard", "hard at work",
        "hardworking", "hardworker", "hard work", "hustling",
    )),
    ("沉迷学习", "study", ("沉迷学习", "学习中", "学习", "studying", "study", "in study", "hit the books", "learning")),
    ("忙", "busy", ("忙", "忙碌", "busy", "swamped", "hectic")),
    ("摸鱼", "slack", (
        "摸鱼", "划水", "slacking", "slacking off", "slackin'", "slackin",
        "goofing off", "chilling at work", "idling",
    )),
    ("出差", "trip", ("出差", "旅行", "business trip", "work trip", "on a trip", "traveling", "travelling", "flight")),
    ("飞奔回家", "home", ("飞奔回家", "下班", "回家", "heading home", "rushing home", "going home", "on the way home", "off work")),
    ("勿扰模式", "dnd", ("勿扰模式", "勿扰", "do not disturb", "dnd", "don't disturb", "dont disturb")),
    # 活动 (Activities)
    ("浪", "party", ("浪", "出去玩", "hanging out", "having fun", "out & about", "out and about", "party", "partying", "play")),
    ("打卡", "checkin", ("打卡", "check-in", "check in", "checking in", "checking-in", "checking out", "checked in")),
    ("运动", "workout", ("运动", "健身", "跑步", "working out", "workout", "exercising", "exercise", "fitness", "sports", "running")),
    ("喝咖啡", "coffee", ("喝咖啡", "咖啡", "coffee", "having coffee", "drinking coffee", "coffee time")),
    ("喝奶茶", "milktea", ("喝奶茶", "奶茶", "milk tea", "bubble tea", "boba", "boba tea")),
    ("干饭", "eat", ("干饭", "吃饭", "美食", "eating", "dining", "meal", "feasting", "foodie", "lunch", "dinner")),
    ("带娃", "kids", (
        "带娃", "遛娃", "parenting", "super parent", "super parents", "super mom", "super dad",
        "with kids", "childcare", "babysitting", "taking care of kids",
    )),
    ("拯救世界", "hero", ("拯救世界", "saving the world", "save the world", "superhero", "hero")),
    ("自拍", "selfie", ("自拍", "拍照", "selfie", "selfies", "taking selfie", "taking selfies", "taking a selfie", "take a selfie")),
    # 休息 (Breaks)
    ("闭关", "meditate", ("闭关", "冥想", "静心", "meditating", "meditation", "retreat", "zen", "offline", "secluded")),
    ("宅", "stayhome", (
        "宅", "躺平", "在家", "staying home", "stay home", "staying at home", "at home",
        "chillin' at home", "chillin at home", "chilling at home", "homebody", "couch potato", "chilling",
    )),
    ("睡觉", "sleep", ("睡觉", "睡了", "午休", "sleeping", "sleep", "asleep", "nap", "napping", "bedtime")),
    ("吸猫", "cat", (
        "吸猫", "撸猫", "petting cat", "with cat", "cat time", "cat", "cuddling cat",
        "playing with cat", "playing with cats", "playing with a cat", "playing with my cat", "playing with the cat",
    )),
    ("遛狗", "dog", (
        "遛狗", "撸狗", "walking dog", "walking the dog", "walkin' the dog", "walking my dog",
        "walk the dog", "with dog", "dog", "playing with dog", "playing with dogs", "playing with my dog",
    )),
    ("玩游戏", "game", ("玩游戏", "打游戏", "开黑", "gaming", "playing game", "playing games", "play games", "games", "video games")),
    ("听歌", "music", ("听歌", "听音乐", "listening to music", "listenin' to music", "listen to music", "music", "jamming")),
    # 更多 (More)
    ("(未知)", "unknown", ("(未知)", "未知", "(unknown)", "unknown")),
    ("自定义", "custom", ("自定义", "custom", "userdefine", "other")),
)


def _normalize_status_lookup_key(raw: str) -> str:
    s = (raw or "").strip().lower()
    if not s:
        return ""
    s = s.replace("\u2019", "'").replace("\u2018", "'").replace("`", "'")
    s = re.sub(r"[-–—]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .!。！？")
    return s


_STATUS_LABEL_LOOKUP: dict[str, tuple[str, str]] = {}
for _zh_lbl, _ico_key, _aliases in _STATUS_LABEL_SPEC:
    for _al in _aliases:
        _k = _normalize_status_lookup_key(_al)
        if _k:
            _STATUS_LABEL_LOOKUP[_k] = (_zh_lbl, _ico_key)

_STATUS_EN_FALLBACK_PATTERNS: tuple[tuple[re.Pattern[str], tuple[str, str]], ...] = (
    (re.compile(r"\bhardwork\w*\b"), ("搬砖", "brick")),
    (re.compile(r"\bslackin'?g?\b"), ("摸鱼", "slack")),
    (re.compile(r"\b(work|business)\s+trip\b"), ("出差", "trip")),
    (re.compile(r"\bcheck(?:ing|ed)?\s+(?:in|out)\b"), ("打卡", "checkin")),
    (re.compile(r"\b(?:super\s+)?parent\w*\b"), ("带娃", "kids")),
    (re.compile(r"\bselfie\w*\b"), ("自拍", "selfie")),
    (re.compile(r"\bchillin'?g?\s+at\s+home\b"), ("宅", "stayhome")),
    (re.compile(r"\b(?:cat|cats|kitty)\b"), ("吸猫", "cat")),
    (re.compile(r"\b(?:dog|dogs|puppy)\b"), ("遛狗", "dog")),
    (re.compile(r"\bgam(?:e|es|ing)\b"), ("玩游戏", "game")),
    (re.compile(r"\bmusic\b"), ("听歌", "music")),
)


def _localize_status_group_name(name: str, gid: str = "") -> str:
    raw = (name or "").strip()
    if raw:
        hit = _STATUS_GROUP_ZH.get(raw.lower())
        if hit:
            return hit
        return raw
    if gid:
        return _STATUS_GROUP_ZH.get(gid.strip().lower(), gid.strip())
    return "状态"


def _resolve_status_icon_display(
    icon_id: str,
    raw_label: str,
    *,
    is_custom_value: bool = False,
) -> tuple[str, str]:
    """Return `(display_label, icon_key)` aligned with official WeChat Simplified Chinese labels.

    When `is_custom_value=True` (an active `userdefine` status holding user-typed text), the user's
    custom label is preserved verbatim while `icon_key` is `"custom"`.
    """
    iid = (icon_id or "").strip()
    lbl = (raw_label or "").strip()
    if is_custom_value and iid == "userdefine":
        return lbl, "custom"
    if lbl:
        norm = _normalize_status_lookup_key(lbl)
        hit = _STATUS_LABEL_LOOKUP.get(norm)
        if not hit and norm and iid != "userdefine":
            for pat, target in _STATUS_EN_FALLBACK_PATTERNS:
                if pat.search(norm):
                    hit = target
                    break
        if hit:
            zh_lbl, ico_key = hit
            # Preserve existing Chinese text verbatim (e.g. "开心" stays "开心" with iconKey="happy")
            has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in lbl)
            return (lbl if has_cjk else zh_lbl), ico_key
    if iid == "userdefine":
        return (lbl or "自定义"), "custom"
    return (lbl or iid), "unknown"


def _serialize_own_status(raw: object) -> dict | None:
    """Normalize an `OwnTextStatus` payload from `GET/PUT /profile/status` for the Me Mini App."""
    if not isinstance(raw, dict):
        return None
    status_id = str(raw.get("statusId") or "").strip()
    icon_id = str(raw.get("iconId") or "").strip()
    if not status_id and not icon_id:
        return None
    raw_icon_label = str(raw.get("iconLabel") or "").strip()
    icon_label, icon_key = _resolve_status_icon_display(
        icon_id, raw_icon_label, is_custom_value=(icon_id == "userdefine"),
    )
    text = str(raw.get("text") or "").replace("\r\n", "\n").replace("\r", "\n")
    raw_vis = raw.get("visibility") if isinstance(raw.get("visibility"), dict) else {}
    v_kind = str(raw_vis.get("kind") or "everyone").strip()
    if v_kind not in ("everyone", "only_me", "visible_to", "hidden_from"):
        v_kind = "everyone"
    vis_out: dict = {"kind": v_kind}
    if v_kind in ("visible_to", "hidden_from"):
        users_out = [
            str(u).strip()
            for u in (raw_vis.get("users") or [])
            if str(u or "").strip()
        ]
        labels_out: list[int] = []
        for lid in (raw_vis.get("labelIds") or []):
            try:
                iv = int(lid)
                if iv > 0 and iv not in labels_out:
                    labels_out.append(iv)
            except (TypeError, ValueError):
                continue
        vis_out["users"] = users_out
        vis_out["labelIds"] = labels_out
    return {
        "statusId": status_id,
        "iconId": icon_id,
        "iconKey": icon_key,
        "iconLabel": icon_label,
        "iconLabelRendered": replace_wx_emojis(icon_label) if icon_label else "",
        "text": text,
        "textRendered": replace_wx_emojis(text) if text else "",
        "visibility": vis_out,
        "createdAt": str(raw.get("createdAt") or "").strip(),
        "expiresAt": str(raw.get("expiresAt") or "").strip(),
    }


def _validate_status_payload(payload: dict) -> tuple[dict, str]:
    """Validate and normalize a `PUT /profile/status` request from the Me Mini App."""
    icon_id = str(payload.get("iconId") or "").strip()
    if not icon_id:
        return {}, "请先选择一个状态图标"
    if len(icon_id.encode("utf-8")) > _MAX_STATUS_ICON_ID_BYTES:
        return {}, "状态图标 ID 无效"

    raw_label = payload.get("iconLabel")
    icon_label = str(raw_label).strip() if raw_label is not None else ""
    if icon_id == "userdefine" and not icon_label:
        return {}, "选择「自定义」状态时请填写状态词"
    if icon_label and _halfwidth_units(icon_label) > _MAX_STATUS_ICON_LABEL_UNITS:
        return {}, "自定义状态词最多 16 个汉字（32 个字符）"

    raw_text = payload.get("text")
    text = str(raw_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if _halfwidth_units(text) > _MAX_STATUS_TEXT_UNITS:
        return {}, "状态想法最多 1000 个汉字（2000 个字符）"

    raw_vis = payload.get("visibility")
    if not isinstance(raw_vis, dict):
        return {}, "请选择状态的可见范围"
    v_kind = str(raw_vis.get("kind") or "").strip()
    if v_kind == "everyone":
        vis_out: dict = {"kind": "everyone"}
    elif v_kind == "only_me":
        vis_out = {"kind": "only_me"}
    elif v_kind in ("visible_to", "hidden_from"):
        users_out: list[str] = []
        for u in (raw_vis.get("users") or []):
            us = str(u or "").strip()
            if not us:
                continue
            if is_group_id(us) or us.startswith("gh_") or "@openim" in us:
                return {}, "状态可见范围仅支持普通微信好友"
            if us not in users_out:
                users_out.append(us)
        labels_out: list[int] = []
        for lid in (raw_vis.get("labelIds") or []):
            try:
                iv = int(lid)
            except (TypeError, ValueError):
                return {}, "状态可见范围标签 ID 无效"
            if iv <= 0:
                return {}, "状态可见范围标签 ID 无效"
            if iv not in labels_out:
                labels_out.append(iv)
        if len(users_out) > _MAX_STATUS_AUDIENCE or len(labels_out) > _MAX_STATUS_AUDIENCE:
            return {}, f"可见范围最多支持选择 {_MAX_STATUS_AUDIENCE} 项"
        if not users_out and not labels_out:
            return {}, "部分可见或不给谁看时，请至少选择 1 个标签或好友"
        vis_out = {"kind": v_kind, "users": users_out, "labelIds": labels_out}
    else:
        return {}, "可见范围类型无效"

    return {
        "icon_id": icon_id,
        "icon_label": icon_label or None,
        "text": text,
        "visibility": vis_out,
    }, ""


def _validate_profile_patch(payload: dict) -> tuple[dict, str]:
    """Validate and normalize a `PATCH /profile` body from the Me Mini App."""
    out: dict = {}
    if "nickname" in payload and payload["nickname"] is not None:
        nick = str(payload["nickname"]).strip()
        if not nick:
            return {}, "昵称不能为空"
        if len(nick.encode("utf-8")) > _MAX_NICKNAME_BYTES:
            return {}, f"昵称长度不能超过 {_MAX_NICKNAME_BYTES} 字节"
        out["nickname"] = nick

    if "gender" in payload and payload["gender"] is not None:
        gender = str(payload["gender"]).strip().lower()
        if gender not in ("male", "female", "unspecified"):
            return {}, "性别参数无效"
        out["gender"] = gender

    if "region" in payload and payload["region"] is not None:
        reg = payload["region"]
        if not isinstance(reg, dict):
            return {}, "地区参数格式无效"
        cleaned: dict[str, str] = {}
        for k in ("country", "province", "city"):
            val = str(reg.get(k) or "").strip()
            if len(val.encode("utf-8")) > _MAX_REGION_PART_BYTES:
                return {}, "地区名称超出长度限制"
            cleaned[k] = val
        out["region"] = cleaned

    if "signature" in payload and payload["signature"] is not None:
        sig = str(payload["signature"]).strip()
        if _halfwidth_units(sig) > _MAX_SIGNATURE_UNITS:
            return {}, "个性签名最多 30 个汉字（60 个英文字符）"
        out["signature"] = sig

    if "patSuffix" in payload and payload["patSuffix"] is not None:
        pat = str(payload["patSuffix"]).strip()
        if len(pat.encode("utf-8")) > _MAX_PAT_SUFFIX_BYTES:
            return {}, "拍一拍后缀不能超过 16 字节（约 5 个汉字）"
        out["pat_suffix"] = pat

    if not out:
        return {}, "没有需要修改的资料字段"
    return out, ""


class MeWebMixin:
    """Personal Profile (Me / 我) Mini App routes & helpers mixed into `WebApp`."""

    def me_link(self, *, signed: bool = False) -> str:
        me = getattr(self.bridge, "bot_me", None)
        if not signed and self.app_name and me and me.username:
            return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={ME_PREFIX}{_ME_EID}"
        sig = make_me_sig(_ME_EID, self.bridge.cfg.telegram.bot_token)
        return f"{self.base_url}/me/{_ME_EID}?sig={sig}"

    def _stable_me_ticket(self, eid: str, incoming: str = "") -> str:
        return make_stable_handoff_ticket(
            f"u:{eid}",
            self.bridge.cfg.telegram.bot_token,
            incoming,
            bucket_secs=_ME_TICKET_BUCKET_SECS,
            min_remain=_ME_TICKET_MIN_REMAIN,
        )

    def _authorize_me(
        self, eid: str, *, init_data: str = "", ticket: str = "", sig: str = "",
    ) -> str:
        if eid != _ME_EID:
            return "个人资料链接无效或已过期"
        bot_token = self.bridge.cfg.telegram.bot_token
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is not None:
                if not self.bridge.owner_id or uid != self.bridge.owner_id:
                    return "只有桥接账号本人可以查看或编辑个人资料"
                return ""
        if ticket and verify_handoff_ticket(ticket, f"u:{eid}", bot_token):
            return ""
        if sig and verify_me_sig(sig, eid, bot_token):
            return ""
        return "请在 Telegram 客户端内通过机器人按钮打开个人资料"

    def _serialize_own_profile(
        self,
        eid: str,
        ticket: str,
        prof: dict,
        *,
        signed_nav: bool = False,
    ) -> dict:
        username = str(prof.get("username") or getattr(self.bridge, "_self_wxid", "") or "").strip()
        if username:
            self.bridge._set_self_wxid(username)
        alias = str(prof.get("alias") or "").strip()
        nickname = str(prof.get("nickname") or "").strip()
        gender = str(prof.get("gender") or "unspecified").strip().lower()
        if gender not in ("male", "female", "unspecified"):
            gender = "unspecified"
        raw_reg = prof.get("region") if isinstance(prof.get("region"), dict) else {}
        region = {
            "country": str(raw_reg.get("country") or "").strip(),
            "province": str(raw_reg.get("province") or "").strip(),
            "city": str(raw_reg.get("city") or "").strip(),
        }
        signature = str(prof.get("signature") or "").strip()
        pat_suffix = str(prof.get("patSuffix") or "").strip()
        try:
            pat_ver = int(prof.get("patSuffixVersion") or 0)
        except (TypeError, ValueError):
            pat_ver = 0
        av_avail = bool(prof.get("avatarAvailable", True))
        av_rev = str(prof.get("avatarRevision") or "").strip()
        av_url = ""
        if av_avail:
            av_url = self._append_avatar_ver(
                f"{self.prefix}/me/{quote(eid)}/avatar?ticket={quote(ticket, safe='')}",
                username or _ME_EID,
                explicit_ver=av_rev,
            )
        cov = prof.get("cover") if isinstance(prof.get("cover"), dict) else {}
        cov_avail = bool(cov.get("available"))
        cov_rev = str(cov.get("revision") or "").strip()
        try:
            cov_offset = max(-10000, min(10000, int(cov.get("offset") or 0)))
        except (TypeError, ValueError):
            cov_offset = 0
        cov_url = ""
        if cov_avail:
            cov_url = f"{self.prefix}/me/{quote(eid)}/cover?ticket={quote(ticket, safe='')}"
            if cov_rev:
                cov_url += f"&v={quote(cov_rev, safe='')}"
        moments_url = ""
        if username:
            moments_url = self.moments_link(author=username, signed=signed_nav)
            if signed_nav:
                sep = "&" if "?" in moments_url else "?"
                moments_url = f"{moments_url}{sep}back=1"
        return {
            "username": username,
            "alias": alias,
            "nickname": nickname,
            "nicknameRendered": replace_wx_emojis(nickname),
            "gender": gender,
            "region": region,
            "regionDisplay": format_region_zh(region, sep=" · ", omit_cn=False),
            "signature": signature,
            "signatureRendered": replace_wx_emojis(signature),
            "patSuffix": pat_suffix,
            "patSuffixRendered": replace_wx_emojis(pat_suffix),
            "patSuffixVersion": pat_ver,
            "avatarAvailable": av_avail,
            "avatarRevision": av_rev,
            "avatarUrl": av_url,
            "coverAvailable": cov_avail,
            "coverOffset": cov_offset,
            "coverRevision": cov_rev,
            "coverUrl": cov_url,
            "momentsUrl": moments_url,
            "syncedAt": str(prof.get("syncedAt") or "").strip(),
        }

    def _me_shell(self, eid: str, *, sig: str = "") -> web.Response:
        safe_eid = eid if eid == _ME_EID else ""
        if safe_eid:
            self._prewarm_own_hero()
        return render_miniapp_shell(
            "me.html",
            {"base": self.prefix, "eid": safe_eid, "sig": sig},
        )

    async def _me_page(self, request: web.Request) -> web.Response:
        return self._me_shell(request.match_info["eid"], sig=request.query.get("sig", ""))

    async def _me_regions(self, request: web.Request) -> web.Response:
        raw = load_bytes("regions.json")
        return cached_binary_response(
            request,
            raw,
            "application/json",
            cache_control="public, max-age=86400",
        )

    async def _fetch_own_status_safe(self) -> tuple[bool, dict | None]:
        """Best-effort `GET /profile/status` returning `(supported, serialized_status)`."""
        wx = self.bridge.wx
        if not hasattr(wx, "own_status"):
            return False, None
        try:
            res = await wx.own_status()
        except WeChatError as e:
            if e.status in (400, 404, 405, 501):
                return False, None
            return True, None
        except httpx.HTTPError:
            return True, None
        raw_st = res.get("status") if isinstance(res, dict) else None
        return True, _serialize_own_status(raw_st)

    async def _me_data(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        payload, err_resp = await read_json_payload(request)
        if err_resp is not None:
            return err_resp
        init_data = str(payload.get("initData") or "")
        sig = str(payload.get("sig") or "")
        err = self._authorize_me(
            eid,
            init_data=init_data,
            ticket=str(payload.get("ticket") or ""),
            sig=sig,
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

        ticket = self._stable_me_ticket(eid, str(payload.get("ticket") or ""))
        signed_nav = should_sign_inapp_nav(init_data, sig, self.bridge.cfg.telegram.bot_token)
        action = str(payload.get("action") or "").strip().lower()
        refresh = bool(payload.get("refresh")) or action == "refresh"

        try:
            if action == "patch":
                fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
                patch_kw, verr = _validate_profile_patch(fields)
                if verr:
                    return web.json_response(
                        {"error": verr}, status=400, headers={"Cache-Control": "no-store"},
                    )
                updated = await self.bridge.wx.update_own_profile(**patch_kw)
                self_id = str(updated.get("username") or getattr(self.bridge, "_self_wxid", "") or "").strip()
                if self_id:
                    self.bridge._forget_names(self_id)
                    self.invalidate_contact(self_id)
                return web.json_response(
                    {
                        "ok": True,
                        "ticket": ticket,
                        "profile": self._serialize_own_profile(eid, ticket, updated, signed_nav=signed_nav),
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "status_icons":
                async def _safe_contact_labels() -> list[dict]:
                    if not hasattr(self, "_fetch_all_contact_labels"):
                        return []
                    try:
                        lbs, _, _ = await self._fetch_all_contact_labels(force=False)
                        return [
                            {"id": int(lb["id"]), "name": str(lb.get("name") or f"#{lb['id']}")}
                            for lb in lbs
                            if isinstance(lb, dict) and lb.get("id")
                        ]
                    except Exception:
                        return []

                icons_res, labels_out = await asyncio.gather(
                    self.bridge.wx.own_status_icons(),
                    _safe_contact_labels(),
                )
                groups_out: list[dict] = []
                for grp in (icons_res.get("groups") or []) if isinstance(icons_res, dict) else ():
                    if not isinstance(grp, dict):
                        continue
                    gid = str(grp.get("id") or "").strip()
                    gname = _localize_status_group_name(str(grp.get("name") or ""), gid)
                    icons_list: list[dict] = []
                    for ic in grp.get("icons") or ():
                        if not isinstance(ic, dict):
                            continue
                        iid = str(ic.get("id") or "").strip()
                        if not iid:
                            continue
                        raw_ilabel = str(ic.get("label") or iid).strip()
                        ilabel, ikey = _resolve_status_icon_display(iid, raw_ilabel)
                        icons_list.append({
                            "id": iid,
                            "iconKey": ikey,
                            "label": ilabel,
                            "groupId": str(ic.get("groupId") or gid).strip(),
                            "groupName": _localize_status_group_name(str(ic.get("groupName") or gname), gid),
                            "customLabelAllowed": bool(ic.get("customLabelAllowed")) or iid == "userdefine",
                        })
                    if icons_list:
                        groups_out.append({"id": gid, "name": gname, "icons": icons_list})
                return web.json_response(
                    {
                        "ok": True,
                        "ticket": ticket,
                        "groups": groups_out,
                        "labels": labels_out,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_status":
                status_kw, serr = _validate_status_payload(payload)
                if serr:
                    return web.json_response(
                        {"error": serr}, status=400, headers={"Cache-Control": "no-store"},
                    )
                idem = str(payload.get("idempotencyKey") or "").strip()[:200] or f"me-status-{secrets.token_hex(8)}"
                saved = await self.bridge.wx.set_own_status(**status_kw, key=idem)
                st_raw = saved.get("status") if isinstance(saved, dict) and isinstance(saved.get("status"), dict) else saved
                return web.json_response(
                    {
                        "ok": True,
                        "ticket": ticket,
                        "statusSupported": True,
                        "status": _serialize_own_status(st_raw),
                    },
                    headers={"Cache-Control": "no-store"},
                )

            if action == "clear_status":
                cleared_res = await self.bridge.wx.clear_own_status()
                return web.json_response(
                    {
                        "ok": True,
                        "ticket": ticket,
                        "cleared": bool(cleared_res.get("cleared", True)) if isinstance(cleared_res, dict) else True,
                        "clearedStatusId": cleared_res.get("clearedStatusId") if isinstance(cleared_res, dict) else None,
                        "statusSupported": True,
                        "status": None,
                    },
                    headers={"Cache-Control": "no-store"},
                )

            prof, (status_supported, status_out) = await asyncio.gather(
                self.bridge.wx.own_profile(refresh=refresh),
                self._fetch_own_status_safe(),
            )
            profile_out = self._serialize_own_profile(eid, ticket, prof, signed_nav=signed_nav)
            self._prewarm_own_hero(
                avatar_rev=profile_out["avatarRevision"],
                avatar_available=profile_out["avatarAvailable"],
                cover_rev=profile_out["coverRevision"],
                cover_available=profile_out["coverAvailable"],
            )
            return web.json_response(
                {
                    "ok": True,
                    "ticket": ticket,
                    "profile": profile_out,
                    "statusSupported": status_supported,
                    "status": status_out,
                },
                headers={"Cache-Control": "no-store"},
            )
        except WeChatError as e:
            return web.json_response(
                {"error": own_profile_api_error(e), "code": e.code},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )
        except httpx.HTTPError as e:
            return web.json_response(
                {"error": f"个人资料请求失败：{e}"},
                status=502,
                headers={"Cache-Control": "no-store"},
            )

    async def _me_avatar(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        if eid != _ME_EID:
            return web.Response(status=404, text="not found")
        ticket = request.query.get("ticket", "")
        if not verify_handoff_ticket(ticket, f"u:{eid}", self.bridge.cfg.telegram.bot_token):
            return web.Response(status=403, text="forbidden")
        ver = str(request.query.get("v") or "").strip()
        got = await self._get_own_avatar(ver=ver)
        if got is None:
            return web.Response(status=404, text="not found")
        raw, mime = got
        cache_ctl = "private, max-age=3600, immutable" if ver else "private, max-age=300"
        return cached_binary_response(request, raw, mime, cache_control=cache_ctl)

    async def _me_set_avatar(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        init_data = str(request.headers.get("X-Me-Init-Data") or "")
        sig = str(request.headers.get("X-Me-Sig") or request.query.get("sig") or "")
        err = self._authorize_me(
            eid,
            init_data=init_data,
            ticket=str(request.headers.get("X-Me-Ticket") or request.query.get("ticket") or ""),
            sig=sig,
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

        async with self._upload_sem:
            raw, read_err = await read_bounded_upload(
                request,
                max_bytes=_ME_IMAGE_MAX_BYTES,
                too_large_error=OWN_PROFILE_ERRORS["image_size_limit"],
                empty_error="上传的头像图片为空",
            )
            if read_err is not None:
                return read_err
            if raw is None:
                raise RuntimeError("Uploaded avatar payload unexpectedly missing")
            mime = _sniff_upload_image_mime(raw)
            if mime is None:
                return web.json_response(
                    {"error": OWN_PROFILE_ERRORS["invalid_own_profile_image"]},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )

            try:
                updated = await self.bridge.wx.upload_own_avatar(raw, content_type=mime)
            except WeChatError as e:
                return web.json_response(
                    {"error": own_profile_api_error(e), "code": e.code},
                    status=e.status if 400 <= e.status < 600 else 502,
                    headers={"Cache-Control": "no-store"},
                )
            except httpx.HTTPError as e:
                return web.json_response(
                    {"error": f"更换头像失败：{e}"}, status=502, headers={"Cache-Control": "no-store"},
                )

        self_id = str(updated.get("username") or getattr(self.bridge, "_self_wxid", "") or "").strip()
        self._own_avatar_cache = None
        if self_id:
            self.invalidate_contact(self_id)
        ticket = self._stable_me_ticket(
            eid, str(request.headers.get("X-Me-Ticket") or request.query.get("ticket") or ""),
        )
        signed_nav = should_sign_inapp_nav(init_data, sig, self.bridge.cfg.telegram.bot_token)
        return web.json_response(
            {
                "ok": True,
                "ticket": ticket,
                "profile": self._serialize_own_profile(eid, ticket, updated, signed_nav=signed_nav),
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _me_cover(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        if eid != _ME_EID:
            return web.Response(status=404, text="not found")
        ticket = request.query.get("ticket", "")
        if not verify_handoff_ticket(ticket, f"u:{eid}", self.bridge.cfg.telegram.bot_token):
            return web.Response(status=403, text="forbidden")
        ver = str(request.query.get("v") or "").strip()
        got = await self._get_own_cover(ver=ver)
        if got is None:
            return web.Response(status=404, text="not found")
        raw, mime = got
        cache_ctl = "private, max-age=3600, immutable" if ver else "private, max-age=300"
        return cached_binary_response(request, raw, mime, cache_control=cache_ctl)

    async def _me_set_cover(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        init_data = str(request.headers.get("X-Me-Init-Data") or "")
        sig = str(request.headers.get("X-Me-Sig") or request.query.get("sig") or "")
        err = self._authorize_me(
            eid,
            init_data=init_data,
            ticket=str(request.headers.get("X-Me-Ticket") or request.query.get("ticket") or ""),
            sig=sig,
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

        offset, offset_err = parse_cover_offset(str(request.query.get("offset") or ""))
        if offset_err:
            return web.json_response(
                {"error": offset_err}, status=400, headers={"Cache-Control": "no-store"},
            )

        async with self._upload_sem:
            raw, read_err = await read_bounded_upload(
                request,
                max_bytes=_ME_IMAGE_MAX_BYTES,
                too_large_error=OWN_PROFILE_ERRORS["image_size_limit"],
                empty_error="上传的封面图片为空",
            )
            if read_err is not None:
                return read_err
            if raw is None:
                raise RuntimeError("Uploaded cover payload unexpectedly missing")
            mime = _sniff_upload_image_mime(raw)
            if mime is None:
                return web.json_response(
                    {"error": OWN_PROFILE_ERRORS["invalid_own_profile_image"]},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )

            try:
                updated = await self.bridge.wx.upload_own_cover(raw, content_type=mime, offset=offset)
            except WeChatError as e:
                return web.json_response(
                    {"error": own_profile_api_error(e), "code": e.code},
                    status=e.status if 400 <= e.status < 600 else 502,
                    headers={"Cache-Control": "no-store"},
                )
            except httpx.HTTPError as e:
                return web.json_response(
                    {"error": f"更换封面失败：{e}"}, status=502, headers={"Cache-Control": "no-store"},
                )

        self._own_cover_cache = None
        ticket = self._stable_me_ticket(
            eid, str(request.headers.get("X-Me-Ticket") or request.query.get("ticket") or ""),
        )
        signed_nav = should_sign_inapp_nav(init_data, sig, self.bridge.cfg.telegram.bot_token)
        return web.json_response(
            {
                "ok": True,
                "ticket": ticket,
                "profile": self._serialize_own_profile(eid, ticket, updated, signed_nav=signed_nav),
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _me_qr_response(self, request: web.Request, *, reset: bool) -> web.Response:
        eid = request.match_info["eid"]
        err = self._authorize_me(
            eid,
            init_data=str(request.headers.get("X-Me-Init-Data") or ""),
            ticket=str(request.headers.get("X-Me-Ticket") or request.query.get("ticket") or ""),
            sig=str(request.headers.get("X-Me-Sig") or request.query.get("sig") or ""),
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
        style = str(request.query.get("style") or "classic").strip().lower()
        if style not in ("classic", "colorful"):
            return web.json_response(
                {"error": "二维码样式无效（仅支持 classic / colorful）"},
                status=400,
                headers={"Cache-Control": "no-store"},
            )
        try:
            if reset:
                raw, mime, qr_url, qr_footer = await self.bridge.wx.reset_own_qr_code(style=style)
            else:
                raw, mime, qr_url, qr_footer = await self.bridge.wx.own_qr_code(style=style)
        except WeChatError as e:
            return web.json_response(
                {"error": own_profile_api_error(e), "code": e.code},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )
        except httpx.HTTPError as e:
            return web.json_response(
                {"error": f"获取个人二维码失败：{e}"}, status=502, headers={"Cache-Control": "no-store"},
            )
        headers = {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        }
        if qr_url:
            headers["X-Qr-Code-Url"] = qr_url
        if qr_footer:
            headers["X-Qr-Code-Footer"] = quote(qr_footer, safe="")
        return web.Response(body=raw, content_type=mime, headers=headers)

    async def _me_qr(self, request: web.Request) -> web.Response:
        return await self._me_qr_response(request, reset=False)

    async def _me_qr_reset(self, request: web.Request) -> web.Response:
        return await self._me_qr_response(request, reset=True)
