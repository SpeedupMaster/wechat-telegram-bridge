"""WeChat contact label display, per-contact editing, and `/labels` management (agent-wechat >= 4.1.0)."""
from __future__ import annotations

import logging
import secrets

from telethon import Button

from .contacts import _CONTACT_OPEN_PROMPT, _esc, friendly, op_error
from .formatting import _is_openim, _short
from .wechat import OP_OK, WeChatError, is_group_id

log = logging.getLogger("labels")

LABEL_NAME_MAX_UTF16 = 36
LABEL_FORBIDDEN_CHARS = "、，；,;"
LABELS_PAGE_SIZE = 10


def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def validate_label_name(raw: str) -> tuple[str, str | None]:
    """Normalize and validate a WeChat contact label name. Returns `(name, error_or_none)`."""
    name = (raw or "").strip()
    if not name:
        return "", "标签名称不能为空。"
    if any(ch in name for ch in LABEL_FORBIDDEN_CHARS):
        return "", "标签名称不能包含顿号、逗号或分号（、，；,;）。"
    if _utf16_len(name) > LABEL_NAME_MAX_UTF16:
        return "", f"标签名称太长了（最多 {LABEL_NAME_MAX_UTF16} 个字符）。"
    return name, None


def _sort_labels(items: list[dict]) -> list[dict]:
    def _key(item: dict) -> tuple[int, int]:
        try:
            order = int(item.get("sortOrder", 0))
        except (TypeError, ValueError):
            order = 0
        try:
            lid = int(item.get("id", 0))
        except (TypeError, ValueError):
            lid = 0
        return (order, lid)

    return sorted((it for it in items if isinstance(it, dict) and it.get("id") is not None), key=_key)


def _match_label(items: list[dict], target: str) -> dict | None:
    """Resolve a label by exact numeric ID or exact name."""
    t = (target or "").strip()
    if not t:
        return None
    if t.isdigit():
        want_id = int(t)
        for lb in items:
            try:
                if int(lb.get("id")) == want_id:
                    return lb
            except (TypeError, ValueError):
                continue
    for lb in items:
        if str(lb.get("name") or "").strip() == t:
            return lb
    return None


def _parse_rename_args(rest: str) -> tuple[str, str]:
    """Parse `<old_name_or_id> <new_name>` or `<old_name_or_id> | <new_name>`."""
    s = (rest or "").strip()
    for sep in ("|", "｜"):
        if sep in s:
            left, _, right = s.partition(sep)
            return left.strip(), right.strip()
    parts = s.split(None, 1)
    if len(parts) < 2:
        return s, ""
    return parts[0].strip(), parts[1].strip()


class LabelsMixin:
    """WeChat contact labels editing and `/labels` management. Mixed into Bridge."""

    def _new_label_pick(self, state: dict) -> str:
        while len(self._label_picks) >= 40:
            self._label_picks.pop(next(iter(self._label_picks)))
        pid = secrets.token_hex(6)
        self._label_picks[pid] = state
        return pid

    async def _build_contact_label_picker(
        self, wx_id: str, *, from_card: bool = True, note: str = "",
        chat_id: int | None = None, cmd_msg: int | None = None,
    ) -> tuple[str, list | None]:
        if is_group_id(wx_id):
            return "👥 微信群不支持联系人标签。", None
        if _is_openim(wx_id) or wx_id.endswith("@weclaw"):
            buttons = (
                [[Button.inline("↩️ 返回资料卡", self._make_ui_token({"action": "ct_refresh", "wx_id": wx_id}))]]
                if from_card else None
            )
            msg_txt = "ClawBot 联系人不支持设置标签" if wx_id.endswith("@weclaw") else friendly("wecom_labels_unsupported")
            return f"⚠️ {_esc(msg_txt)}。", buttons
        contact = await self.wx.contact(wx_id)
        name = contact.get("displayName") or contact.get("remark") or contact.get("nickname") or wx_id
        relation = contact.get("relation")
        version = str(contact.get("privacyVersion") or "")
        if relation == "non_contact" or not version:
            why = friendly(contact.get("privacyUnavailable")) if contact.get("privacyUnavailable") else "暂不支持修改该联系人的标签"
            buttons = (
                [[Button.inline("↩️ 返回资料卡", self._make_ui_token({"action": "ct_refresh", "wx_id": wx_id}))]]
                if from_card else None
            )
            return f"⚠️ 无法编辑 <b>{_esc(name)}</b> 的标签：{_esc(why)}。", buttons

        lbl_data = await self.wx.contact_labels()
        all_labels = _sort_labels(lbl_data.get("items") or [])
        current_ids: set[int] = set()
        for lb in contact.get("labels") or []:
            if isinstance(lb, dict) and lb.get("id") is not None:
                try:
                    current_ids.add(int(lb["id"]))
                except (TypeError, ValueError):
                    pass
        pid = self._new_label_pick({
            "wx_id": wx_id,
            "name": name,
            "version": version,
            "labels": all_labels,
            "selected": set(current_ids),
            "initial": set(current_ids),
            "page": 0,
            "refresh_pending": bool(lbl_data.get("refreshPending")),
            "from_card": from_card,
            "chat_id": chat_id,
            "cmd_msg": cmd_msg,
        })
        return self._render_label_picker(pid, note=note)

    def _render_label_picker(self, pid: str, *, note: str = "") -> tuple[str, list | None]:
        st = self._label_picks.get(pid)
        if not st:
            return "编辑界面已过期，请重新发送 <code>/contact</code> 或 <code>/labels</code>。", None
        wx_id = st["wx_id"]
        name = st["name"]
        all_labels: list[dict] = st["labels"]
        selected: set[int] = st["selected"]
        from_card: bool = bool(st.get("from_card"))

        def tok(action: str, **kw) -> bytes:
            return self._make_ui_token({"action": action, "pid": pid, **kw})

        cancel_payload: dict = {"action": "cancel"}
        if st.get("chat_id") is not None:
            cancel_payload["chat_id"] = st["chat_id"]
            cancel_payload["in_group"] = True
        if st.get("cmd_msg") is not None:
            cancel_payload["cmd_msg"] = st["cmd_msg"]
        back_btn = (
            Button.inline("↩️ 返回资料卡", self._make_ui_token({"action": "ct_refresh", "wx_id": wx_id}))
            if from_card
            else Button.inline("❌ 取消", self._make_ui_token(cancel_payload))
        )

        if not all_labels:
            lines = [f"🏷 <b>编辑好友标签 · {_esc(name)}</b>", ""]
            if st.get("refresh_pending"):
                lines.append("⏳ 微信正在同步联系人标签，请稍后点「🔄 刷新标签」重试。")
            else:
                lines.append("当前还没有任何微信联系人标签。")
                lines.append("💡 私聊机器人发 <code>/labels add 标签名</code> 可新建标签，或先点下方按钮从微信刷新。")
            if note:
                lines += ["", note]
            return "\n".join(lines), [[Button.inline("🔄 刷新标签", tok("lb_pick_refresh")), back_btn]]

        selected_names = [str(lb.get("name") or "") for lb in all_labels if int(lb["id"]) in selected and lb.get("name")]
        lines = [f"🏷 <b>编辑好友标签 · {_esc(name)}</b>", ""]
        if selected_names:
            lines.append(f"已选（{len(selected_names)}）：{_esc('、'.join(selected_names))}")
        else:
            lines.append("已选：无（保存后将清空该好友的全部标签）")
        if st.get("refresh_pending"):
            lines.append("<i>标签列表正在后台同步中…</i>")
        if note:
            lines += ["", note]
        lines += ["", "点按下方标签切换勾选，选完后点「💾 保存标签」："]

        pages = max(1, (len(all_labels) + LABELS_PAGE_SIZE - 1) // LABELS_PAGE_SIZE)
        page = max(0, min(int(st.get("page") or 0), pages - 1))
        st["page"] = page
        chunk = all_labels[page * LABELS_PAGE_SIZE:(page + 1) * LABELS_PAGE_SIZE]

        buttons: list = []
        row: list = []
        for lb in chunk:
            lid = int(lb["id"])
            lname = str(lb.get("name") or f"#{lid}")
            mark = "✅" if lid in selected else "⬜"
            row.append(Button.inline(f"{mark} {_short(lname, 14)}", tok("lb_pick_toggle", lid=lid)))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)

        if pages > 1:
            nav = []
            if page > 0:
                nav.append(Button.inline("⬅️ 上一页", tok("lb_pick_page", page=page - 1)))
            nav.append(Button.inline(f"{page + 1}/{pages}", tok("lb_pick_page", page=page)))
            if page + 1 < pages:
                nav.append(Button.inline("下一页 ➡️", tok("lb_pick_page", page=page + 1)))
            buttons.append(nav)

        save_row = [Button.inline("💾 保存标签", tok("lb_pick_save"))]
        if selected:
            save_row.append(Button.inline("🧹 清空已选", tok("lb_pick_clear")))
        buttons.append(save_row)
        buttons.append([Button.inline("🔄 刷新标签", tok("lb_pick_refresh")), back_btn])
        return "\n".join(lines), buttons

    # --- /labels list & management ------------------------------------------------
    async def _build_labels_list(self, *, page: int = 0, note: str = "") -> tuple[str, list | None]:
        lbl_data = await self.wx.contact_labels()
        all_labels = _sort_labels(lbl_data.get("items") or [])
        refresh_pending = bool(lbl_data.get("refreshPending"))

        def list_tok(p: int = 0) -> bytes:
            return self._make_ui_token({"action": "lb_list", "page": p})

        if not all_labels:
            lines = ["🏷 <b>微信联系人标签</b>", ""]
            if refresh_pending:
                lines.append("⏳ 正在从微信同步联系人标签，请稍后点「🔄 从微信刷新」。")
            else:
                lines.append("当前没有已保存的联系人标签。")
            if note:
                lines += ["", note]
            lines += [
                "",
                "💡 <code>/labels add 标签名</code> 新建标签 · <code>/labels refresh</code> 从微信同步",
            ]
            return "\n".join(lines), [[Button.inline("🔄 从微信刷新", self._make_ui_token({"action": "lb_sync"}))]]

        pages = max(1, (len(all_labels) + LABELS_PAGE_SIZE - 1) // LABELS_PAGE_SIZE)
        page = max(0, min(page, pages - 1))
        start = page * LABELS_PAGE_SIZE
        chunk = all_labels[start:start + LABELS_PAGE_SIZE]

        lines = [f"🏷 <b>微信联系人标签</b>（共 {len(all_labels)} 个）", ""]
        buttons: list = []
        row: list = []
        for lb in chunk:
            lid = int(lb["id"])
            lname = str(lb.get("name") or f"#{lid}")
            lines.append(f"• <b>{_esc(lname)}</b> — ID <code>{lid}</code>")
            row.append(Button.inline(f"🏷 {_short(lname, 14)}", self._make_ui_token({
                "action": "lb_detail", "lid": lid, "name": lname, "page": page,
            })))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)

        if pages > 1:
            nav = []
            if page > 0:
                nav.append(Button.inline("⬅️ 上一页", list_tok(page - 1)))
            nav.append(Button.inline(f"{page + 1}/{pages}", list_tok(page)))
            if page + 1 < pages:
                nav.append(Button.inline("下一页 ➡️", list_tok(page + 1)))
            buttons.append(nav)

        if refresh_pending:
            lines += ["", "<i>标签列表正在后台同步中…</i>"]
        if note:
            lines += ["", note]
        lines += [
            "",
            "💡 <code>/labels add 标签名</code> 新建 · <code>/labels rename ID或旧名 新名</code> 重命名 · "
            "<code>/labels del ID或标签名</code> 删除",
            "点下方标签可查看该标签下的好友或删除标签。",
        ]
        buttons.append([Button.inline("🔄 从微信刷新", self._make_ui_token({"action": "lb_sync"}))])
        return "\n".join(lines), buttons

    async def _build_label_detail(self, lid: int, lname: str, *, page: int = 0) -> tuple[str, list]:
        members: list[dict] = []
        try:
            cands = await self.wx.search_contacts(lname, limit=50, relation="friend")
            for c in cands:
                if not isinstance(c, dict):
                    continue
                if any(isinstance(lb, dict) and lb.get("id") == lid for lb in (c.get("labels") or [])):
                    members.append(c)
        except WeChatError:
            pass

        lines = [f"🏷 <b>联系人标签：{_esc(lname)}</b>（ID：<code>{lid}</code>）", ""]
        if members:
            lines.append(f"<b>该标签下的好友（{len(members)} 人）</b>")
            for c in members[:20]:
                cid = str(c.get("id") or "")
                cname = c.get("displayName") or c.get("remark") or c.get("nickname") or cid
                lines.append(f"• <b>{_esc(cname)}</b> — <code>{_esc(cid)}</code>")
            if len(members) > 20:
                lines.append(f"（仅显示前 20 人，共 {len(members)} 人）")
        else:
            lines.append("暂未在已缓存好友中找到带有该标签的联系人（可发 <code>/syncnames</code> 同步全部好友资料）。")
        lines += [
            "",
            f"💡 重命名：<code>/labels rename {lid} 新标签名</code>",
        ]
        buttons = [
            [
                Button.inline("🗑 删除标签", self._make_ui_token({
                    "action": "lb_del_ask", "lid": lid, "name": lname, "page": page,
                })),
                Button.inline("⬅️ 返回标签列表", self._make_ui_token({"action": "lb_list", "page": page})),
            ],
        ]
        return "\n".join(lines), buttons

    def _label_delete_confirm_card(self, lid: int, lname: str, *, page: int = 0, from_list: bool = True) -> tuple[str, list]:
        cancel_tok = (
            self._make_ui_token({"action": "lb_detail", "lid": lid, "name": lname, "page": page})
            if from_list else self._make_ui_token({"action": "cancel"})
        )
        buttons = [[
            Button.inline("⚠️ 确认删除", self._make_ui_token({
                "action": "lb_del", "lid": lid, "name": lname, "page": page, "from_list": from_list,
            })),
            Button.inline("↩️ 取消", cancel_tok),
        ]]
        text = (
            f"确定要删除联系人标签「<b>{_esc(lname)}</b>」（ID：<code>{lid}</code>）吗？\n\n"
            "删除后该标签会从所有微信好友身上移除，好友关系和聊天记录不受影响。"
        )
        return text, buttons

    # --- commands -----------------------------------------------------------------
    async def cmd_labels(self, event, arg: str = "") -> None:
        """Private `/labels [add|rename|del|refresh ...]` command."""
        raw = (arg or "").strip()
        if not raw:
            if (wa := getattr(self, "web_app", None)) is not None:
                wa.maybe_prewarm_directory()
                await event.reply(
                    _CONTACT_OPEN_PROMPT,
                    parse_mode="html",
                    buttons=[[Button.url("联系人标签", wa.directory_link(tab="labels"))]],
                    link_preview=False,
                )
                return
            try:
                text, buttons = await self._build_labels_list()
            except WeChatError as e:
                await event.reply(f"⚠️ 获取联系人标签失败：{_esc(friendly(e.code))}", parse_mode="html")
                return
            await event.reply(text, parse_mode="html", buttons=buttons, link_preview=False)
            return

        sub, _, rest = raw.partition(" ")
        sub_l = sub.lower()
        rest = rest.strip()

        if sub_l in ("refresh", "sync", "刷新"):
            try:
                op = await self.wx.refresh_contact_labels()
                note = "✅ 已从微信刷新标签列表" if op.get("state") in OP_OK else f"⚠️ 刷新未完成：{_esc(op_error(op))}"
                text, buttons = await self._build_labels_list(note=note)
            except WeChatError as e:
                await event.reply(f"⚠️ 刷新联系人标签失败：{_esc(friendly(e.code))}", parse_mode="html")
                return
            await event.reply(text, parse_mode="html", buttons=buttons, link_preview=False)
            return

        if sub_l in ("add", "new", "create", "新建"):
            name, err = validate_label_name(rest)
            if err:
                await event.reply(f"⚠️ {err}\n\n用法：<code>/labels add 标签名</code>", parse_mode="html")
                return
            try:
                op = await self.wx.create_contact_label(name)
            except WeChatError as e:
                await event.reply(f"⚠️ 新建标签失败：{_esc(friendly(e.code))}", parse_mode="html")
                return
            if op.get("state") not in OP_OK:
                await event.reply(f"⚠️ 新建标签失败：{_esc(op_error(op))}", parse_mode="html")
                return
            res = op.get("result") if isinstance(op.get("result"), dict) else {}
            lid = res.get("id")
            lname = str(res.get("name") or name)
            id_part = f"（ID：<code>{lid}</code>）" if lid is not None else ""
            if res.get("reused"):
                await event.reply(f"ℹ️ 标签「<b>{_esc(lname)}</b>」已存在{id_part}。", parse_mode="html")
            else:
                await event.reply(f"✅ 已新建联系人标签「<b>{_esc(lname)}</b>」{id_part}。", parse_mode="html")
            return

        if sub_l in ("rename", "ren", "mv", "改名", "重命名"):
            target, new_raw = _parse_rename_args(rest)
            if not target or not new_raw:
                await event.reply(
                    "✏️ <b>重命名联系人标签</b>\n\n"
                    "用法：<code>/labels rename 原标签名或ID 新标签名</code>\n"
                    "标签名含空格时可用 <code>|</code> 分隔，例如：<code>/labels rename 老同事 | 前同事</code>",
                    parse_mode="html",
                )
                return
            new_name, err = validate_label_name(new_raw)
            if err:
                await event.reply(f"⚠️ {err}", parse_mode="html")
                return
            try:
                items = _sort_labels((await self.wx.contact_labels()).get("items") or [])
            except WeChatError as e:
                await event.reply(f"⚠️ 读取联系人标签失败：{_esc(friendly(e.code))}", parse_mode="html")
                return
            hit = _match_label(items, target)
            if hit is None:
                await event.reply(
                    f"⚠️ 找不到标签「{_esc(target)}」，请先发送 <code>/labels</code> 查看现有标签名称或 ID。",
                    parse_mode="html",
                )
                return
            lid = int(hit["id"])
            old_name = str(hit.get("name") or target)
            if new_name == old_name:
                await event.reply(f"ℹ️ 标签名称没有变化，仍为「<b>{_esc(old_name)}</b>」。", parse_mode="html")
                return
            try:
                op = await self.wx.rename_contact_label(lid, new_name)
            except WeChatError as e:
                await event.reply(f"⚠️ 重命名标签失败：{_esc(friendly(e.code))}", parse_mode="html")
                return
            if op.get("state") not in OP_OK:
                await event.reply(f"⚠️ 重命名标签失败：{_esc(op_error(op))}", parse_mode="html")
                return
            await event.reply(
                f"✅ 已将标签「<b>{_esc(old_name)}</b>」重命名为「<b>{_esc(new_name)}</b>」（ID：<code>{lid}</code>）。",
                parse_mode="html",
            )
            return

        if sub_l in ("del", "delete", "rm", "remove", "删除"):
            if not rest:
                await event.reply("用法：<code>/labels del 标签名或ID</code>", parse_mode="html")
                return
            try:
                items = _sort_labels((await self.wx.contact_labels()).get("items") or [])
            except WeChatError as e:
                await event.reply(f"⚠️ 读取联系人标签失败：{_esc(friendly(e.code))}", parse_mode="html")
                return
            hit = _match_label(items, rest)
            if hit is None:
                await event.reply(
                    f"⚠️ 找不到标签「{_esc(rest)}」，请先发送 <code>/labels</code> 查看现有标签名称或 ID。",
                    parse_mode="html",
                )
                return
            text, buttons = self._label_delete_confirm_card(int(hit["id"]), str(hit.get("name") or rest), from_list=False)
            await event.reply(text, parse_mode="html", buttons=buttons)
            return

        await event.reply(
            "🏷 <b>微信联系人标签管理</b>\n\n"
            "• <code>/labels</code> — 查看全部标签与标签下好友\n"
            "• <code>/labels add 标签名</code> — 新建标签\n"
            "• <code>/labels rename 原名或ID 新名</code> — 重命名标签（含空格可用 <code>|</code> 分隔）\n"
            "• <code>/labels del 标签名或ID</code> — 删除标签\n"
            "• <code>/labels refresh</code> — 从微信同步标签列表",
            parse_mode="html",
        )

    async def cmd_chat_labels(
        self, chat_id: int, reply_to: int | None, wx_id: str, *, cmd_msg_id: int | None = None,
    ) -> None:
        """`/labels` inside a bridged chat: open the contact's label editor directly."""
        async def say(text: str, buttons=None) -> None:
            await self.bot.send_message(
                chat_id, text, parse_mode="html", buttons=buttons, reply_to=reply_to, link_preview=False,
            )

        if not self.wx_ready:
            await say("🔐 微信尚未登录，登录后再管理好友标签。")
            return
        if is_group_id(wx_id):
            await say("👥 微信群不支持联系人标签。请私聊机器人发送 <code>/labels</code> 管理全部标签，或在好友单聊里使用。")
            return
        if _is_openim(wx_id):
            await say(f"🏢 {_esc(friendly('wecom_labels_unsupported'))}。")
            return
        if wx_id.endswith("@weclaw"):
            await say("🤖 ClawBot 联系人不支持设置标签。")
            return
        if (wa := getattr(self, "web_app", None)) is not None:
            wa.maybe_prewarm_contact(wx_id)
            await self._reply_and_cleanup_cmd(
                chat_id, wx_id, cmd_msg_id, _CONTACT_OPEN_PROMPT,
                parse_mode="html", buttons=[[Button.url("编辑标签", wa.contact_link(wx_id, tab="labels"))]],
                link_preview=False, delay=self._panel_notice_ttl, label="/labels miniapp",
            )
            return
        try:
            text, buttons = await self._build_contact_label_picker(
                wx_id, from_card=False, chat_id=chat_id, cmd_msg=cmd_msg_id,
            )
        except WeChatError as e:
            await say(f"⚠️ 读取联系人标签失败：{_esc(friendly(e.code))}")
            return
        await say(text, buttons)

    # --- UI callbacks (`lb_*`) ----------------------------------------------------
    async def on_label_ui(self, event, payload: dict) -> None:
        if not self.wx_ready:
            await event.answer("微信还没有登录，请先 /wxlogin", alert=True)
            return
        action = str(payload.get("action") or "")
        handler = {
            "lb_open": self._ui_lb_open,
            "lb_pick_toggle": self._ui_lb_pick_toggle,
            "lb_pick_page": self._ui_lb_pick_page,
            "lb_pick_clear": self._ui_lb_pick_clear,
            "lb_pick_refresh": self._ui_lb_pick_refresh,
            "lb_pick_save": self._ui_lb_pick_save,
            "lb_list": self._ui_lb_list,
            "lb_sync": self._ui_lb_sync,
            "lb_detail": self._ui_lb_detail,
            "lb_del_ask": self._ui_lb_del_ask,
            "lb_del": self._ui_lb_del,
        }.get(action)
        if handler is None:
            await event.answer()
            return
        try:
            await handler(event, payload)
        except WeChatError as e:
            await self._edit_ui_msg(event, f"⚠️ 标签操作失败：{_esc(friendly(e.code))}")
            await event.answer("操作失败")
        except Exception as e:
            log.exception("Label action %s failed", action)
            await self._edit_ui_msg(event, f"⚠️ 标签操作失败：{_esc(type(e).__name__)}")
            await event.answer("操作失败")

    async def _ui_lb_open(self, event, p: dict) -> None:
        await event.answer()
        text, buttons = await self._build_contact_label_picker(p["wx_id"], from_card=True)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_lb_pick_toggle(self, event, p: dict) -> None:
        await event.answer()
        pid = p.get("pid") or ""
        st = self._label_picks.get(pid)
        if not st:
            await self._edit_ui_msg(event, "编辑界面已过期，请重新发送 <code>/contact</code> 或 <code>/labels</code>。")
            return
        lid = int(p["lid"])
        sel: set[int] = st["selected"]
        if lid in sel:
            sel.discard(lid)
        else:
            sel.add(lid)
        text, buttons = self._render_label_picker(pid)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_lb_pick_page(self, event, p: dict) -> None:
        await event.answer()
        pid = p.get("pid") or ""
        st = self._label_picks.get(pid)
        if not st:
            await self._edit_ui_msg(event, "编辑界面已过期，请重新发送 <code>/contact</code> 或 <code>/labels</code>。")
            return
        st["page"] = int(p.get("page") or 0)
        text, buttons = self._render_label_picker(pid)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_lb_pick_clear(self, event, p: dict) -> None:
        await event.answer("已清空勾选")
        pid = p.get("pid") or ""
        st = self._label_picks.get(pid)
        if not st:
            await self._edit_ui_msg(event, "编辑界面已过期，请重新发送 <code>/contact</code> 或 <code>/labels</code>。")
            return
        st["selected"].clear()
        text, buttons = self._render_label_picker(pid)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_lb_pick_refresh(self, event, p: dict) -> None:
        await event.answer("正在从微信刷新标签…")
        pid = p.get("pid") or ""
        st = self._label_picks.get(pid)
        if not st:
            await self._edit_ui_msg(event, "编辑界面已过期，请重新发送 <code>/contact</code> 或 <code>/labels</code>。")
            return
        note = ""
        try:
            op = await self.wx.refresh_contact_labels()
            if op.get("state") not in OP_OK:
                note = f"<i>刷新未完成：{_esc(op_error(op))}</i>"
            else:
                note = "✅ 已从微信刷新标签列表"
        except WeChatError as e:
            note = f"<i>刷新失败：{_esc(friendly(e.code))}</i>"
        lbl_data = await self.wx.contact_labels()
        all_labels = _sort_labels(lbl_data.get("items") or [])
        valid_ids = {int(lb["id"]) for lb in all_labels}
        st["labels"] = all_labels
        st["selected"] = {lid for lid in st["selected"] if lid in valid_ids}
        st["refresh_pending"] = bool(lbl_data.get("refreshPending"))
        text, buttons = self._render_label_picker(pid, note=note)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_lb_pick_save(self, event, p: dict) -> None:
        pid = p.get("pid") or ""
        st = self._label_picks.get(pid)
        if not st:
            await event.answer("按钮已过期", alert=True)
            await self._edit_ui_msg(event, "编辑界面已过期，请重新发送 <code>/contact</code> 或 <code>/labels</code>。")
            return
        wx_id = st["wx_id"]
        selected: set[int] = st["selected"]
        initial: set[int] = st["initial"]
        all_labels: list[dict] = st["labels"]
        if selected == initial:
            self._label_picks.pop(pid, None)
            await event.answer("标签没有变化")
            if not st.get("from_card"):
                cb_chat = st.get("chat_id") or getattr(event, "chat_id", None)
                cb_mid = (
                    getattr(event, "message_id", None)
                    or getattr(event, "msg_id", None)
                    or getattr(getattr(event, "original_update", None), "msg_id", None)
                )
                if st.get("cmd_msg") is not None and isinstance(cb_chat, int):
                    await self._delete_cmd_msg(cb_chat, st["cmd_msg"])
                await self._edit_ui_msg(event, "ℹ️ 好友标签没有变化")
                if isinstance(cb_chat, int) and isinstance(cb_mid, int):
                    self._schedule_delete_notice(cb_chat, cb_mid, self._cmd_notice_ttl, label="/labels reply")
                return
            text, buttons = await self.contact_card(wx_id, note="ℹ️ 好友标签没有变化")
            await self._edit_ui_msg(event, text, buttons)
            return

        await event.answer("正在保存标签…")
        ordered = [lb for lb in all_labels if int(lb["id"]) in selected]
        label_ids = [int(lb["id"]) for lb in ordered]
        extra_ids = sorted(selected - set(label_ids))
        label_ids.extend(extra_ids)
        key = f"ct-labels-{secrets.token_hex(8)}"
        try:
            op = await self.wx.set_contact_labels(wx_id, label_ids, st["version"], key)
        except WeChatError as e:
            if e.code == "stale_contact_privacy":
                try:
                    fresh = await self.wx.contact(wx_id)
                    if ver := str(fresh.get("privacyVersion") or ""):
                        st["version"] = ver
                except WeChatError:
                    pass
                text, buttons = self._render_label_picker(
                    pid, note="⚠️ 资料刚在别处改过，已自动刷新版本，请重新点击「💾 保存标签」。",
                )
            else:
                text, buttons = self._render_label_picker(pid, note=f"⚠️ 保存标签失败：{_esc(friendly(e.code))}")
            await self._edit_ui_msg(event, text, buttons)
            return

        if op.get("state") not in OP_OK:
            res = op.get("result") if isinstance(op.get("result"), dict) else {}
            if res.get("code") == "stale_contact_privacy":
                try:
                    fresh = await self.wx.contact(wx_id)
                    if ver := str(fresh.get("privacyVersion") or ""):
                        st["version"] = ver
                except WeChatError:
                    pass
                text, buttons = self._render_label_picker(
                    pid, note="⚠️ 资料刚在别处改过，已自动刷新版本，请重新点击「💾 保存标签」。",
                )
            else:
                text, buttons = self._render_label_picker(pid, note=f"⚠️ 保存标签失败：{_esc(op_error(op))}")
            await self._edit_ui_msg(event, text, buttons)
            return

        self._label_picks.pop(pid, None)
        saved_labels = [{"id": int(lb["id"]), "name": str(lb.get("name") or "")} for lb in ordered]
        if saved_labels:
            names = "、".join(_esc(lb["name"]) for lb in saved_labels if lb["name"])
            note = f"✅ 已更新好友标签：{names}"
        else:
            note = "✅ 已清空好友标签"
        if not st.get("from_card"):
            cb_chat = st.get("chat_id") or getattr(event, "chat_id", None)
            cb_mid = (
                getattr(event, "message_id", None)
                or getattr(event, "msg_id", None)
                or getattr(getattr(event, "original_update", None), "msg_id", None)
            )
            if st.get("cmd_msg") is not None and isinstance(cb_chat, int):
                await self._delete_cmd_msg(cb_chat, st["cmd_msg"])
            await self._edit_ui_msg(event, note)
            if isinstance(cb_chat, int) and isinstance(cb_mid, int):
                self._schedule_delete_notice(cb_chat, cb_mid, self._cmd_notice_ttl, label="/labels reply")
            return
        text, buttons = await self.contact_card(wx_id, note=note, labels_override=saved_labels)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_lb_list(self, event, p: dict) -> None:
        await event.answer()
        text, buttons = await self._build_labels_list(page=int(p.get("page") or 0))
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_lb_sync(self, event, p: dict) -> None:
        await event.answer("正在从微信刷新…")
        op = await self.wx.refresh_contact_labels()
        note = "✅ 已从微信刷新标签列表" if op.get("state") in OP_OK else f"⚠️ 刷新未完成：{_esc(op_error(op))}"
        text, buttons = await self._build_labels_list(note=note)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_lb_detail(self, event, p: dict) -> None:
        await event.answer()
        text, buttons = await self._build_label_detail(
            int(p["lid"]), str(p.get("name") or ""), page=int(p.get("page") or 0),
        )
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_lb_del_ask(self, event, p: dict) -> None:
        await event.answer()
        text, buttons = self._label_delete_confirm_card(
            int(p["lid"]), str(p.get("name") or ""), page=int(p.get("page") or 0), from_list=True,
        )
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_lb_del(self, event, p: dict) -> None:
        lid = int(p["lid"])
        lname = str(p.get("name") or f"#{lid}")
        page = int(p.get("page") or 0)
        from_list = bool(p.get("from_list"))
        await event.answer("正在删除…")
        op = await self.wx.delete_contact_label(lid)
        if op.get("state") not in OP_OK:
            err = f"⚠️ 删除标签「{_esc(lname)}」失败：{_esc(op_error(op))}"
            if from_list:
                text, buttons = await self._build_labels_list(page=page, note=err)
                await self._edit_ui_msg(event, text, buttons)
            else:
                await self._edit_ui_msg(event, err)
            return
        done = f"🗑 已删除联系人标签「<b>{_esc(lname)}</b>」。"
        if from_list:
            text, buttons = await self._build_labels_list(page=page, note=done)
            await self._edit_ui_msg(event, text, buttons)
        else:
            await self._edit_ui_msg(event, done)
