"""Native Telegram Forward -> WeChat forwarding (`POST /v1/accounts/{a}/forwards` in agent-wechat >= 3.9.0).

Recognizes messages natively forwarded inside Telegram between bridged WeChat chats/topics:
- A single bridged message is forwarded natively via `POST /forwards` (`mode="separate"`), avoiding media re-upload
  and restoring the Mini App button when forwarding a `49/19` chat-history card.
- Multiple bridged messages selected and forwarded together are debounced into one batch and automatically
  combine-forwarded (`mode="combine"`, `49/19` chat-history card), replacing the scattered Telegram bubbles in the
  destination chat with the rendered WeChat-style summary card + Mini App viewer button.
- Unmatched (external Telegram) forwards, unforwardable WeChat types (e.g. voice notes), and pre-3.9.0 daemons
  seamlessly fall back to regular Telegram -> WeChat sending.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime
import hashlib
import logging
import time

from telethon import types, utils

from .contacts import CONTACT_ERRORS
from .emojis import replace_wx_emojis
from .formatting import MEDIA_REASONS, quote_msg_summary
from .groups import GROUP_ERRORS
from .store import Store
from .wechat import (
    APP,
    APP_BIG_XML,
    APP_FORWARDED,
    OP_OK,
    WeChatError,
    can_combine_message,
    can_forward_message,
    is_group_id,
)

log = logging.getLogger("forwards")

FWD_MAX_ITEMS = 100


def _digest(*parts: object) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


def _normalize_fwd_text_hash(text: str | None) -> str:
    s = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not s:
        return ""
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:32]


def _extract_tg_msg_date(obj: object) -> int:
    d = getattr(obj, "date", None)
    if isinstance(d, datetime):
        return int(d.timestamp())
    if isinstance(d, (int, float)) and not isinstance(d, bool):
        return int(d)
    return 0


def _extract_tg_media_uid(msg: object) -> str:
    """Stable cross-forward Telegram media identifier (`file_unique_id` for Bot API, `photo/doc` id for Telethon)."""
    if uid := getattr(msg, "_media_uid", ""):
        return str(uid)
    media = getattr(msg, "media", None)
    if media is None:
        return ""
    if isinstance(media, types.MessageMediaPhoto):
        photo = getattr(media, "photo", None)
        pid = getattr(photo, "id", None)
        if pid is not None:
            return f"photo:{pid}"
    if isinstance(media, types.MessageMediaDocument):
        doc = getattr(media, "document", None)
        did = getattr(doc, "id", None)
        if did is not None:
            return f"doc:{did}"
    if uid := getattr(media, "unique_id", None):
        return f"uid:{uid}"
    return ""


def _extract_tg_fwd_info(msg: object) -> dict | None:
    """Extract normalized Telegram native-forward metadata from Telethon `MessageFwdHeader` or Bot API `fwd_from`."""
    fwd = getattr(msg, "fwd_from", None)
    if fwd is None:
        return None
    fwd_date = _extract_tg_msg_date(fwd)
    origin_type = str(getattr(fwd, "origin_type", "") or "")
    from_user_id = getattr(fwd, "from_user_id", None)
    from_chat_id = getattr(fwd, "from_chat_id", None)
    direct_msg_id = getattr(fwd, "saved_from_msg_id", None) or getattr(fwd, "channel_post", None)
    from_name = getattr(fwd, "from_name", None)

    if from_user_id is None and from_chat_id is None:
        from_id = getattr(fwd, "from_id", None)
        if isinstance(from_id, types.PeerUser):
            from_user_id = int(from_id.user_id)
        elif isinstance(from_id, (types.PeerChannel, types.PeerChat)):
            from_chat_id = int(utils.get_peer_id(from_id))
        elif isinstance(from_id, int):
            from_user_id = from_id
    if from_chat_id is None:
        saved_peer = getattr(fwd, "saved_from_peer", None)
        if saved_peer is not None:
            try:
                from_chat_id = int(utils.get_peer_id(saved_peer))
            except Exception:
                from_chat_id = None

    if not origin_type:
        if from_user_id is not None:
            origin_type = "user"
        elif from_name:
            origin_type = "hidden_user"
        elif from_chat_id is not None:
            origin_type = "channel" if direct_msg_id else "chat"
        else:
            origin_type = "unknown"

    return {
        "date": fwd_date,
        "origin_type": origin_type,
        "from_user_id": int(from_user_id) if from_user_id is not None else None,
        "from_chat_id": int(from_chat_id) if from_chat_id is not None else None,
        "direct_msg_id": int(direct_msg_id) if direct_msg_id is not None else None,
        "from_name": str(from_name) if from_name else None,
    }


def _forward_err_text(code: str | None) -> str:
    c = str(code or "unknown").strip() or "unknown"
    zh = MEDIA_REASONS.get(c) or GROUP_ERRORS.get(c) or CONTACT_ERRORS.get(c)
    if zh and zh != c:
        return f"{zh}（{c}）"
    return zh or c


class ForwardsMixin:
    """Native Telegram Forward recognition & automatic WeChat combine/separate forwarding. Mixed into `Bridge`."""

    async def _self_display_name(self) -> str:
        if self._self_wxid:
            if cached := self._known_remark(self._self_wxid):
                return cached
            try:
                ct = await self.wx.contact(self._self_wxid)
                name = str(ct.get("nickname") or ct.get("displayName") or "").strip()
                if name:
                    return name
            except Exception:
                pass
        return "我"

    async def _fwd_sender_name(self, thread_id: str, thread_title: str, msg: dict, self_name: str) -> tuple[str, str]:
        """Return `(ui_label, card_sender_name)` for a stored WeChat message."""
        sender_id = str(msg.get("senderId") or "").strip()
        outgoing = msg.get("direction") == "outgoing" or (bool(self._self_wxid) and sender_id == self._self_wxid)
        if outgoing:
            return "我", (self_name or "我")
        if is_group_id(thread_id) and sender_id:
            name = self.names.get((thread_id, sender_id)) or self._known_remark(sender_id) or ""
            if not name:
                try:
                    for m in await self.wx.group_members(thread_id):
                        uid = str(m.get("id") or m.get("username") or "").strip()
                        if uid:
                            lbl = (
                                str(m.get("remark") or "").strip()
                                or str(m.get("roomDisplayName") or "").strip()
                                or str(m.get("displayName") or "").strip()
                                or str(m.get("nickname") or "").strip()
                            )
                            if lbl and lbl != uid:
                                self.names.setdefault((thread_id, uid), lbl)
                    name = self.names.get((thread_id, sender_id)) or ""
                except Exception:
                    name = ""
            resolved = name or sender_id
            return resolved, resolved
        name = self._known_remark(thread_id) or thread_title or sender_id or thread_id
        return name, name

    def _spawn_mark_read(self, thread_id: str) -> None:
        async def _go() -> None:
            try:
                await self.wx.mark_read(thread_id)
            except Exception:
                pass

        try:
            task = asyncio.create_task(_go())
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        except RuntimeError:
            pass

    async def _deliver_fwd_targets(self, dest_id: str, steps: list[dict]) -> int:
        """Deliver accepted forwarded messages directly to the destination Telegram chat (deduplicated with SSE)."""
        delivered = 0
        for step in steps:
            loc = Store._norm_id(step.get("localMessageId")) or ""
            if not loc:
                continue
            if self.store.seen_wx_msg(loc) or loc in self._delivering_wx_msgs:
                delivered += 1
                continue
            try:
                msg = await self.wx.message(loc)
            except WeChatError as e:
                log.debug("Forwarded message %s in %s not ready for direct fetch (%s); waiting for SSE", loc, dest_id, e.code)
                continue
            except Exception as e:
                log.debug("Could not fetch forwarded message %s in %s: %s", loc, dest_id, e)
                continue
            try:
                if await self._maybe_forward(msg, "local_send") or self.store.seen_wx_msg(loc):
                    delivered += 1
            except Exception as e:
                log.warning("Could not deliver forwarded message %s to target chat for %s: %s", loc, dest_id, e)
        return delivered

    def _index_tg_fwd_msg(
        self,
        chat_id: int,
        side: str,
        tg_msg_obj: object,
        wx_thread: str,
        wx_msg: str | None,
        wx_server: str | None,
        *,
        sender_kind: str,
    ) -> None:
        """Record fingerprint metadata for a bridged Telegram message so native Telegram Forwards resolve back to WeChat."""
        tg_msg_id = getattr(tg_msg_obj, "id", None)
        if tg_msg_id is None:
            return
        tg_date = _extract_tg_msg_date(tg_msg_obj)
        if tg_date <= 0:
            return
        media_uid = _extract_tg_media_uid(tg_msg_obj)
        text_hash = _normalize_fwd_text_hash(getattr(tg_msg_obj, "message", None))
        if not (media_uid or text_hash):
            return
        self.store.index_tg_forward(
            chat_id, side, int(tg_msg_id),
            tg_date=tg_date,
            sender_kind=sender_kind,
            media_uid=media_uid,
            text_hash=text_hash,
            wx_thread=wx_thread,
            wx_msg=wx_msg,
            wx_server=wx_server,
        )

    def _lookup_native_fwd_candidates(self, msg: object) -> list[tuple[int, int, str, str | None, str | None]]:
        """Resolve a natively-forwarded Telegram message to candidate `(src_chat, src_tg_msg, wx_thread, wx_msg, wx_server)`."""
        info = _extract_tg_fwd_info(msg)
        if not info:
            return []

        # Tier 0: direct source chat + message id (channel posts / Saved Messages forwards)
        if info["from_chat_id"] is not None and info["direct_msg_id"] is not None:
            for side in ("bot", "user"):
                entry = self.store.wx_entry_for_tg(info["from_chat_id"], info["direct_msg_id"], side=side)
                if entry:
                    return [(info["from_chat_id"], info["direct_msg_id"], entry[0], entry[1], entry[2])]

        if info["date"] <= 0:
            return []

        otype = info["origin_type"]
        bot_id = getattr(getattr(self, "bot_me", None), "id", None)
        owner_id = getattr(self, "owner_id", None)

        if otype == "user":
            uid = info["from_user_id"]
            if uid is None:
                return []
            if bot_id is not None and uid == bot_id:
                sender_kind = "bot"
            elif owner_id is not None and uid == owner_id:
                sender_kind = "user"
            else:
                # Forwarded from an unrelated Telegram user: never hijack as a WeChat forward.
                return []
        elif otype == "hidden_user":
            # Bots cannot enable forward-privacy hiding; only human user messages appear as hidden_user.
            sender_kind = "user"
        else:
            # External Telegram channel or non-bridged chat.
            return []

        return self.store.lookup_native_forward(
            tg_date=info["date"],
            sender_kind=sender_kind,
            media_uid=_extract_tg_media_uid(msg),
            text_hash=_normalize_fwd_text_hash(getattr(msg, "message", None)),
        )

    async def _delete_tg_msgs(self, chat_id: int, items: list[dict]) -> None:
        """Quietly delete temporary natively-forwarded Telegram messages once collapsed into a combined card."""
        if not items:
            return
        user_ids = [int(it["msg"].id) for it in items if getattr(it.get("msg"), "id", None) is not None]
        if not self.bot_only and user_ids:
            user_client = getattr(self, "user", None)
            if user_client is not None and hasattr(user_client, "delete_messages"):
                try:
                    await user_client.delete_messages(chat_id, user_ids)
                    return
                except Exception as e:
                    log.debug("Could not delete forwarded TG messages %s via user client in %s: %s", user_ids, chat_id, e)
        bot_ids: list[int] = []
        for it in items:
            bid = it.get("bot_msg_id")
            if bid is None and (self.bot_only or chat_id < -1000000000000):
                bid = getattr(it.get("msg"), "id", None)
            if bid is not None:
                bot_ids.append(int(bid))
        if bot_ids:
            try:
                await self.bot.delete_messages(chat_id, bot_ids)
            except Exception as e:
                log.info("Could not auto-delete forwarded TG messages %s in %s: %s", bot_ids, chat_id, e)

    async def _maybe_intercept_native_forward(
        self,
        event,
        chat_id: int,
        thread_id: str,
        msg,
        *,
        is_topic: bool,
        noun: str,
        tg_side: str,
    ) -> bool:
        """Intercept a natively-forwarded Telegram message when it matches a bridged WeChat message.

        Multiple bridged messages forwarded together are debounced into one batch and auto-combined (`49/19`).
        Unmatched (external Telegram) forwards return `False` immediately for normal Telegram -> WeChat sending.
        """
        if not self.wx_ready:
            return False
        candidates = self._lookup_native_fwd_candidates(msg)
        if not candidates:
            return False

        key = (chat_id, thread_id)
        bot_mid = await self._bot_reply_id(chat_id, msg.id, wait=False)
        item = {
            "event": event,
            "msg": msg,
            "bot_msg_id": bot_mid,
            "candidates": candidates,
            "is_topic": is_topic,
            "noun": noun,
            "tg_side": tg_side,
        }
        now = time.monotonic()
        batch = self._native_fwd_batches.get(key)
        if batch is None:
            batch = {"items": [], "started_at": now, "timer": None}
            self._native_fwd_batches[key] = batch
        batch["items"].append(item)

        old_timer = batch.get("timer")
        if old_timer is not None and not old_timer.done():
            old_timer.cancel()
        batch["timer"] = None

        if len(batch["items"]) >= FWD_MAX_ITEMS:
            self._spawn_native_fwd_flush(key, batch)
            return True

        debounce = max(0.0, float(getattr(self, "_native_fwd_debounce", 0.8)))
        max_wait = max(debounce, float(getattr(self, "_native_fwd_max_wait", 3.5)))
        remaining = max(0.0, max_wait - (now - batch["started_at"]))
        delay = min(debounce, remaining)

        async def _delayed(b: dict = batch, d: float = delay) -> None:
            try:
                if d > 0:
                    await asyncio.sleep(d)
                if self._native_fwd_batches.get(key) is b:
                    self._native_fwd_batches.pop(key, None)
                    b["timer"] = None
                    await self._run_native_fwd_batch_serialized(key, b)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Native Telegram forward batch failed for %s -> %s", chat_id, thread_id)

        timer = asyncio.create_task(_delayed())
        batch["timer"] = timer
        self._bg_tasks.add(timer)
        timer.add_done_callback(self._bg_tasks.discard)
        return True

    def _spawn_native_fwd_flush(self, key: tuple[int, str], batch: dict) -> asyncio.Task:
        if self._native_fwd_batches.get(key) is batch:
            self._native_fwd_batches.pop(key, None)
        old_timer = batch.get("timer")
        if old_timer is not None and not old_timer.done():
            old_timer.cancel()
        batch["timer"] = None
        return self._spawn_bg(self._run_native_fwd_batch_serialized(key, batch))

    async def _flush_pending_native_fwd(self, chat_id: int, thread_id: str) -> None:
        """Flush any buffered or in-flight native-forward batch for `(chat_id, thread_id)` before sending new messages."""
        key = (chat_id, thread_id)
        batch = self._native_fwd_batches.pop(key, None)
        if batch is not None:
            old_timer = batch.get("timer")
            if old_timer is not None and not old_timer.done():
                old_timer.cancel()
            batch["timer"] = None
            await self._run_native_fwd_batch_serialized(key, batch)
            return
        inflight = self._native_fwd_inflight.get(key)
        if inflight is not None and not inflight.done():
            await asyncio.shield(inflight)

    async def _run_native_fwd_batch_serialized(self, key: tuple[int, str], batch: dict) -> None:
        prev = self._native_fwd_inflight.get(key)
        task = asyncio.current_task()
        if task is not None:
            self._native_fwd_inflight[key] = task
        try:
            if prev is not None and prev is not task and not prev.done():
                try:
                    await prev
                except Exception:
                    pass
            await self._flush_native_fwd_batch(key[0], key[1], batch)
        finally:
            if self._native_fwd_inflight.get(key) is task:
                self._native_fwd_inflight.pop(key, None)

    async def _build_fwd_entry_meta(self, src_thread: str, wx_msg: dict, self_name: str) -> dict:
        src_title = self._link_title(src_thread) or src_thread
        ui_sender, card_sender = await self._fwd_sender_name(src_thread, src_title, wx_msg, self_name)
        summary_txt = replace_wx_emojis(quote_msg_summary(wx_msg)).strip()
        one_line = " ".join(summary_txt.split()) or "[消息]"
        return {
            "id": str(wx_msg["id"]),
            "serverId": Store._norm_id(wx_msg.get("serverId")) or "",
            "senderId": str(wx_msg.get("senderId") or (self._self_wxid if wx_msg.get("direction") == "outgoing" else "")),
            "uiSender": ui_sender,
            "senderName": card_sender,
            "preview": one_line,
            "combinable": can_combine_message(wx_msg),
            "type": wx_msg.get("type"),
            "appMessageType": wx_msg.get("appMessageType"),
            "createdAt": wx_msg.get("createdAt"),
        }

    async def _fallback_send_native_items(self, chat_id: int, thread_id: str, items: list[dict]) -> None:
        for it in items:
            await self._send_tg_to_wx(
                chat_id, thread_id, it["msg"],
                tg_side=it["tg_side"],
            )

    async def _flush_native_fwd_batch(self, chat_id: int, dest_thread_id: str, batch: dict) -> None:
        items: list[dict] = batch.get("items") or []
        if not items:
            return

        # 1) Disambiguate multi-candidate items using unambiguous siblings in the same forward batch.
        unambig_threads = Counter(
            it["candidates"][0][2] for it in items if len(it["candidates"]) == 1
        )
        dominant_thread = unambig_threads.most_common(1)[0][0] if unambig_threads else ""

        resolved_seq: list[tuple[str, object]] = []  # ("wx", {src_thread, wx_msg, tg_items}) | ("fallback", item)
        seen_wx_entries: dict[str, dict] = {}

        for it in items:
            cands = it["candidates"]
            chosen = None
            if len(cands) == 1:
                chosen = cands[0]
            elif dominant_thread:
                filtered = [c for c in cands if c[2] == dominant_thread]
                if len(filtered) == 1:
                    chosen = filtered[0]
            if chosen is None:
                resolved_seq.append(("fallback", it))
                continue

            src_chat, src_tg_msg, src_thread, r_wx_msg, r_server = chosen
            wx_mid = await self._resolve_wx_msg_id(src_chat, src_tg_msg, src_thread, r_wx_msg, r_server)
            wx_msg_obj = None
            if wx_mid:
                try:
                    wx_msg_obj = await self.wx.message(wx_mid)
                except WeChatError:
                    wx_msg_obj = None
            if not wx_msg_obj or not can_forward_message(wx_msg_obj):
                resolved_seq.append(("fallback", it))
                continue

            wid = str(wx_msg_obj["id"])
            if wid in seen_wx_entries:
                # Duplicate chunk of the same split WeChat message: track TG bubble for cleanup, don't duplicate on WeChat.
                seen_wx_entries[wid]["tg_items"].append(it)
                continue
            entry = {"src_thread": src_thread, "wx_msg": wx_msg_obj, "tg_items": [it]}
            seen_wx_entries[wid] = entry
            resolved_seq.append(("wx", entry))

        # 2) Group contiguous forwardable items from the same source thread while preserving exact relative order.
        segments: list[tuple[str, object]] = []
        for kind, obj in resolved_seq:
            if kind == "fallback":
                segments.append(("fallback", obj))
            else:
                entry = obj
                if segments and segments[-1][0] == "wx" and segments[-1][1]["src_thread"] == entry["src_thread"]:
                    segments[-1][1]["entries"].append(entry)
                else:
                    segments.append(("wx", {"src_thread": entry["src_thread"], "entries": [entry]}))

        for seg_kind, seg in segments:
            if seg_kind == "fallback":
                await self._fallback_send_native_items(chat_id, dest_thread_id, [seg])
            else:
                await self._execute_native_fwd_segment(
                    chat_id, dest_thread_id, seg["src_thread"], seg["entries"],
                )

    async def _execute_native_fwd_segment(
        self,
        chat_id: int,
        dest_id: str,
        src_thread: str,
        entries: list[dict],
    ) -> None:
        if not entries:
            return
        entries = entries[:FWD_MAX_ITEMS]
        tg_items = [it for e in entries for it in e["tg_items"]]
        msg_ids = [str(e["wx_msg"]["id"]) for e in entries]
        combinable = all(can_combine_message(e["wx_msg"]) for e in entries)
        mode = "combine" if (len(entries) >= 2 and combinable) else "separate"
        is_single_history_card = (
            mode == "separate"
            and len(entries) == 1
            and entries[0]["wx_msg"].get("type") == APP
            and entries[0]["wx_msg"].get("appMessageType") in (APP_FORWARDED, APP_BIG_XML)
            and self.call_web is not None
        )
        should_replace_tg = mode == "combine" or is_single_history_card

        ordered_meta: list[dict] = []
        if mode == "combine":
            self_name = await self._self_display_name()
            for e in entries:
                ordered_meta.append(await self._build_fwd_entry_meta(src_thread, e["wx_msg"], self_name))

        first_tg_id = tg_items[0]["msg"].id
        sig = _digest(dest_id, mode, ",".join(msg_ids), first_tg_id)
        key = f"tg-nfwd-{chat_id}-{first_tg_id}-{sig}"

        self.pending_sends[dest_id] += 1
        deliver_steps: list[dict] = []
        fallback_all = False
        err_report = ""
        settled_ok = False
        try:
            try:
                op = await self.wx.forward_messages(
                    dest_id, msg_ids, mode, key, source_thread_id=src_thread,
                )
            except WeChatError as e:
                if e.status in (404, 405) or (400 <= e.status < 500 and e.status not in (408, 429)):
                    log.info("Native Telegram forward %s -> %s fell back to regular send (%s)",
                             msg_ids, dest_id, e.code)
                    fallback_all = True
                else:
                    err_report = f"转发到微信失败：{_forward_err_text(e.code)}"
                op = None

            if isinstance(op, dict):
                state = str(op.get("state") or "unknown")
                res = op.get("result") if isinstance(op.get("result"), dict) else {}
                err = op.get("error") if isinstance(op.get("error"), dict) else {}
                partial = bool(res.get("partial"))
                items_out = [x for x in (res.get("items") or []) if isinstance(x, dict)]
                code = str(
                    res.get("code")
                    or op.get("reason")
                    or err.get("code")
                    or next((it.get("errorCode") for it in items_out if it.get("errorCode")), "")
                    or state
                )

                if state in OP_OK and not partial:
                    settled_ok = True
                    if should_replace_tg:
                        first_loc = ""
                        first_srv = ""
                        comb_hid = None
                        for step in items_out:
                            if step.get("state") not in (None, "", "accepted"):
                                continue
                            srv = Store._norm_id(step.get("serverId")) or ""
                            loc = Store._norm_id(step.get("localMessageId")) or ""
                            if not first_loc and loc:
                                first_loc = loc
                            if not first_srv and srv:
                                first_srv = srv
                            if loc or srv:
                                self._note_fwd_expected(dest_id, local_id=loc, server_id=srv)
                                deliver_steps.append({"localMessageId": loc, "serverId": srv, "kind": step.get("kind")})
                            if mode == "combine" and step.get("kind") == "combined_record" and (loc or srv):
                                comb_hid = self.store.save_history_sources(
                                    dest_id, wx_msg=loc, wx_server=srv, sources=ordered_meta,
                                )
                        if mode == "combine" and comb_hid is None and (first_loc or first_srv):
                            self.store.save_history_sources(
                                dest_id, wx_msg=first_loc, wx_server=first_srv, sources=ordered_meta,
                            )
                    else:
                        # Keep the user's natively-forwarded Telegram bubble(s): suppress echo & map for quote/recall.
                        accepted_steps = [s for s in items_out if s.get("state") in (None, "", "accepted")]
                        by_src: dict[str, dict] = {}
                        for step in accepted_steps:
                            for sid in (step.get("sourceMessageIds") or []):
                                by_src.setdefault(str(sid), step)
                        for idx, e in enumerate(entries):
                            step = by_src.get(str(e["wx_msg"]["id"])) or (
                                accepted_steps[idx] if idx < len(accepted_steps) else None
                            )
                            if not step:
                                continue
                            res_like = {
                                "serverId": step.get("serverId"),
                                "localMessageId": step.get("localMessageId"),
                            }
                            for it in e["tg_items"]:
                                self._record_send(
                                    chat_id, it["msg"].id, dest_id, res_like, tg_msg_obj=it["msg"],
                                )
                elif state in ("failed", "cancelled", "rejected", "expired") and not partial:
                    if code in ("message_not_found", "unsupported_message_type", "forward_unsupported_message_type", "not_found"):
                        fallback_all = True
                    else:
                        err_report = f"转发到微信失败：{_forward_err_text(code)}"
                else:
                    # Partial or needs_review: preserve accepted outputs and warn user.
                    for step in items_out:
                        if step.get("state") != "accepted":
                            continue
                        srv = Store._norm_id(step.get("serverId")) or ""
                        loc = Store._norm_id(step.get("localMessageId")) or ""
                        if should_replace_tg:
                            if loc or srv:
                                self._note_fwd_expected(dest_id, local_id=loc, server_id=srv)
                                deliver_steps.append({"localMessageId": loc, "serverId": srv, "kind": step.get("kind")})
                            if mode == "combine" and step.get("kind") == "combined_record" and (loc or srv):
                                self.store.save_history_sources(
                                    dest_id, wx_msg=loc, wx_server=srv, sources=ordered_meta,
                                )
                        elif srv:
                            self.store.add_sent(dest_id, srv)
                    err_report = (
                        f"转发到微信仅部分完成（{_forward_err_text(code)}），请在手机微信确认。"
                        if partial
                        else f"转发结果未确认（{_forward_err_text(code)}），请在手机微信确认，勿重复转发。"
                    )
        finally:
            self.pending_sends[dest_id] -= 1

        if fallback_all:
            await self._fallback_send_native_items(chat_id, dest_id, tg_items)
            return

        if deliver_steps:
            await self._deliver_fwd_targets(dest_id, deliver_steps)

        if settled_ok:
            if should_replace_tg:
                await self._delete_tg_msgs(chat_id, tg_items)
            if self.cfg.bridge.mark_read_on_reply:
                self._spawn_mark_read(dest_id)
            return

        if err_report:
            reply_id = await self._bot_reply_id(chat_id, first_tg_id)
            await self._report(chat_id, reply_id, err_report, topic=self._topic_for(chat_id, dest_id))
