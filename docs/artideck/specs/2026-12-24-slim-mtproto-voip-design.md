# `wechat-telegram-bridge` 精简版设计规范（分支：`slim`）

- Approved: 2026-12-24

## 1. 背景与动机（Intent & Why）

当前上游 `main` 分支同时维护了双传输协议（Telethon MTProto 与纯 HTTP Bot API）、双会话组织模式（`groups` 群组模式与 `topics` 全局话题模式）、双实时通话实现（原生 Telegram P2P VoIP 与网页版 WebRTC 通话）以及 Cloudflare Workers AI 语音转文字等可选扩展。

在固定使用 **MTProto 协议 + 个人号静默建群 + 公众号专用话题群 + 原生 VoIP 话务小号** 的部署场景下，大量兼容分支、Telethon 桩代码与冗余环境变量不仅增加了维护体积，还会在未绑定公众号话题群或未登录 VoIP 时退化为非预期行为（如给每个公众号自动建独立普通群）。`slim` 分支对项目做深度物理裁剪，仅保留这一套高体验核心链路，并保持现有 `data/bridge.db` 与 Telegram 会话文件零迁移无缝兼容。

## 2. 目标、非目标与反目标（Goals / Non-goals / Anti-goals）

### 目标（Goals）
1. **纯 MTProto 协议传输**：强制要求 `TG_API_ID`、`TG_API_HASH`、`TG_BOT_TOKEN`；`self.user` 与 `self.bot` 始终使用 `TelegramClient`（MTProto），保留 `tgtransfer.py` 多连接并发与 `_slim_telethon.py` 构建期裁剪。
2. **固定群组模式 + 公众号/服务号专用话题群**：
   - 普通 1v1 私聊与微信群固定映射为独立 Telegram 群组（由 `self.user` 自动建群并同步头像/群名）。
   - 公众号/服务号（`_is_official_account(thread)`）仅允许进入专用话题超级群（通过 `TG_OA_FORUM_CHAT` / `official_accounts_forum_chat` 或群内 `/oaforum` 绑定，每个公众号自动生成独立话题）。
3. **移除语音转文字（STT）**：彻底删除 Cloudflare Workers AI 转写模块、语音消息「📝 转文字」按钮/回调及 `CF_ACCOUNT_ID`、`CF_API_TOKEN`、`VOICE_STT_*` 配置。
4. **音视频通话统一走原生 VoIP**：
   - 彻底移除网页版 / Mini App WebRTC 通话实现（`bridge/webapp/calls.py`、`bridge/web/call.html`、`bridge/web/worklet.js`、`/call/{token}`、`/ws`、`/worklet.js`）及 `CALL_WEB_URL`、`CALL_WEB_LISTEN`、`CALL_WEB_APP`、`CALL_HEVC_RECEIVE`。
   - 原生 VoIP（`/voip` 话务小号 + `ntgcalls`）作为唯一通话通道常驻启用（移除 `VOIP_CALLS` / `voip_calls` 总开关）；未绑定话务小号时仍保留来电通知卡与「📵 拒接」按钮。
5. **保留非通话 Mini App 能力并移除 `ARTICLE_PROXY`**：
   - 保留 `WEB_APP_URL`、`WEB_APP_LISTEN`、`WEB_APP_NAME`、8 个非通话 Mini App 页面（朋友圈、通讯录、好友资料/标签、群管理、收藏夹、合并聊天记录、拆红包、个人信息与链接阅读器）及 `compose.yaml` 中的 `cloudflared` profile。
   - 移除 `ARTICLE_PROXY` / `article_proxy`，小红书/抖音/B站抓取与朋友圈链接解析固定直连。
6. **独立 `:slim` 镜像发布与文档瘦身**：
   - GitHub Actions 在 `slim` 分支自动构建并推送 `ghcr.io/<owner>/wechat-telegram-bridge:slim`（与 `main` 的 `:latest` 互不覆盖），`compose.yaml` 默认指向 `:slim`。
   - 移除 GitHub Pages 宣传站点与工作流，仅保留精简后的 `README.md` 及其引用配图。

### 非目标（Non-goals）
- 不修改 `agent-wechat` 守护进程接口。
- 不破坏现有 `data/bridge.db` 表结构，不要求已部署环境重新登录或重新建群。
- 不改动裁剪范围外的功能（双向媒体组/相册、贴纸/动图转换、引用/部分引用、转账/红包、拍一拍、群接龙、群管理指令、自动重登与持久化待补发队列 Outbox）。

### 反目标（Anti-goals）
- **绝不把公众号退化建为普通群**：开启 `bridge_official_accounts` 但尚未绑定专用话题群时，绝不为公众号自动建独立普通群（仅做低频私聊提示引导发送 `/oaforum`）。
- **绝不保留隐藏兼容别名**：不再接受 `CALL_WEB_*`、`BRIDGE_MODE`、`TG_FORUM_CHAT`、`TG_BOT_API_URL`、`ARTICLE_PROXY`、`CF_ACCOUNT_ID`、`CF_API_TOKEN`、`VOICE_STT_*`、`VOIP_CALLS`、`CALL_HEVC_RECEIVE`；`config.toml` 出现已移除字段时直接校验报错。

## 3. 约束条件（Constraints）

1. **分支隔离**：所有代码与文档变更提交在新建分支 `slim` 上，`main` 保持 `8b4b967`。
2. **数据库兼容**：`bridge/store.py` 保留现有 SQLite `SCHEMA`（`chats` 存普通群绑定，`topics` 继续存 `oa_forum_chat` 公众号话题绑定，`msgmap` / `kv` / `outbox` 不变）。
3. **构建与测试**：`Dockerfile` 中 `python3 -m bridge._slim_telethon` 静态扫描与字节码预编译正常通过；`python -m ruff check bridge tests` 与 `python -m unittest discover -s tests -t . -v` 全绿且无 `ResourceWarning`。

## 4. 已拍板的全部设计决定（Settled Decisions）

1. 新建 `slim` 分支；保留 `bridge.db` 表结构向后兼容。
2. 仅支持 Telethon MTProto，`TG_API_ID` / `TG_API_HASH` / `TG_BOT_TOKEN` 必填；删除 `botapi.py`、`tgstub.py`、`TG_BOT_API_URL`。
3. 固定群组模式，删除 `BRIDGE_MODE`、`TG_FORUM_CHAT`、`/forum` 与无个人号选群逻辑；公众号强制只进专用话题群（保留 `BRIDGE_OFFICIAL_ACCOUNTS`、`TG_OA_FORUM_CHAT`、`/oaforum`）。
4. 删除 `stt.py`、`test_stt.py`、「📝 转文字」按钮与 `CF_ACCOUNT_ID` / `CF_API_TOKEN` / `VOICE_STT_*`。
5. 保留 `WEB_APP_*` 与 8 个非通话 Mini App 页面；物理删除网页版通话模块（`webapp/calls.py`、`call.html`、`worklet.js`）及 `CALL_WEB_*`。
6. 原生 VoIP 常驻启用（删除 `VOIP_CALLS` 总开关与 `CALL_HEVC_RECEIVE`）；保留 `VOIP_VIDEO_CODEC`、`VOIP_VIDEO_QUALITY`、`VOIP_DYNAMIC_NAME`、`VOIP_RESTORE_NAME`。
7. 保留小红书/抖音/B站抓取解析能力；删除 `ARTICLE_PROXY` / `article_proxy`，固定直连。
8. `.github/workflows/image.yml` 增加 `slim` 分支构建推送 `:slim`（`exclude-tags` 同时保留 `latest` 与 `slim`），`compose.yaml` 默认镜像改为 `:slim`。
9. 删除 `docs/index.html`、`docs/styles.css`、`docs/app.js`、`docs/.nojekyll`、`docs/assets/miniapp-call.png` 与 `.github/workflows/pages.yml`，仅保留 `README.md` 引用的配图。

## 5. 模块级实施方案与默认实现决策（Builder Calls）

1. **物理删除文件**：`bridge/botapi.py`、`bridge/tgstub.py`、`bridge/stt.py`、`bridge/webapp/calls.py`、`bridge/web/call.html`、`bridge/web/worklet.js`、`docs/index.html`、`docs/styles.css`、`docs/app.js`、`docs/.nojekyll`、`docs/assets/miniapp-call.png`、`.github/workflows/pages.yml`、`tests/test_botapi.py`、`tests/test_stt.py`、`tests/test_video_calls.py`。
2. **【Builder Call 1】保留 MTProto 惰性导入内存优化**：将 `tgstub.py` 中的 `suppress_telethon_optional_imports()` 迁入 `bridge/mem.py` 并在 `bridge/__main__.py` 调用。
3. **【Builder Call 2】内联测试相册辅助结构**：将原 `botapi.py` 的 `AlbumMediaItem` 数据类移入 `bridge/media_groups.py`，保持单元测试 `FakeBot` 相册元数据校验有效。
4. **【Builder Call 3】未绑定公众号话题群时的保护与 `/link` 边界**：`bridge_official_accounts=True` 且未设 `oa_forum_chat` 时，公众号消息与 `/open gh_*` 仅触发限频提醒去发 `/oaforum`，返回 `None` 绝不建普通群；`/link` 仅允许公众号绑入 `oa_forum_chat` 话题、普通会话绑入独立普通群。
5. **【Builder Call 4】`WebApp` 根路径无参数兜底**：`GET /` 无匹配的 `tgWebAppStartParam` 时返回 `404` 纯文本提示。
6. **【Builder Call 5】公众号话题测试迁移**：将 `tests/test_topics.py` 裁剪并重命名为 `tests/test_oa_topics.py`，保留并补充公众号专用话题群用例。

## 6. 实现结论

### 与规范的差异
- 无（全部目标、非目标、反目标与 5 项默认实现决策均按规范落地）。

### 规范未显式规定并已拍板的边界细节
1. **非 `gh_*` 服务号（`classification.category == "business"`）的严格校验与离线预绑定兼容**：在线状态下（`wx_ready=True`），`/open`、`/link`、`/find` 及 Mini App `open_chat` 统一结合 `wx.thread` 与 `wx.contact` 校验 `classification`；若两者均无法确认非 `gh_*` 会话类型则按 fail-closed 拒绝绑定或建群，防止 `newsapp` 等非 `gh_*` 服务号误入普通群；离线状态下（`wx_ready=False`）私聊 `/link <wx_id> <tg_chat>` 仍允许按显式 ID 预绑定普通会话（继续拦截 `gh_*` 与已绑定公众号话题）。
2. **防止 `slim` 分支 `v*` 标签覆盖 `:latest`**：在 `.github/workflows/image.yml` 的 `docker/metadata-action@v5` 中显式设置 `flavor: latest=false`，确保仅默认分支 `main` 发布 `:latest`，`slim` 分支固定发布 `:slim`。
3. **公众号专用话题群专属 `/help` 文案**：在 `oa_forum_chat` 内发送 `/help` 时返回专属的 `OA_TOPIC_HELP`（仅展示话题回复、`/wx`、`/fav`、`/recall`、`/rename`、`/link`、`/unlink`、`/oaforum off`），不再混入普通群的通话与群管指令。

### 实施过程中的坑与解决记录
1. **构建期 `_slim_telethon.py` 树摇误删话题请求类**：删除 `bridge/botapi.py` 与 `bridge/tgstub.py` 后，`bridge/core.py` 原先仅通过字符串字面量调用 `_forum_call("CreateForumTopicRequest" / "EditForumTopicRequest", ...)`，导致 AST 标识符收集器未扫描到这两个 `TLRequest` 并在裁剪 Telethon 时将其移除。已在 `_forum_call` 中改为直接属性引用 `functions.messages.CreateForumTopicRequest` 与 `functions.messages.EditForumTopicRequest`，并在 `tests/test_memory.py` 裁剪子进程测试中补充留存断言。
2. **原生 VoIP 残留 `WebApp.tokens` 写入**：删除 `CallsWebMixin` 后，`bridge/voip.py` 的 `_claim_wechat_for_voip_ctx` 仍残留对 `self.web_app.tokens` 的条件写入；已移除并补充回归测试。

### 上游版本同步变更记录
- **v1.22.0 同步（2026-12-25）**：同步上游 `v1.22.0` 的全部非裁剪特性与修复（原生 VoIP H.264 High-Profile / Lanczos 缩放优化、`agent-wechat v4.15.0` 撤回/已读兼容、Telegram 位置/地点发往微信、朋友圈置顶、收藏夹标星、联系人描述/备注图片、群管理员/入群确认/群置顶消息 `/pinmsg` & `/pins`），并经确认同步引入**零配置的微信原生语音转文字**（直接调用 `agent-wechat >= 4.15.0` 原生转写接口与「📝 转文字」按钮）；继续保持不引入 `bridge/stt.py` 与任何 Cloudflare STT 环境变量/配置兼容别名。
