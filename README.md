# AI 伴侣

本地优先的个人 AI 陪伴系统：QQ 单聊 ↔ 大模型 ↔ 长期记忆 ↔ 语音，带 Web 控制台和网页电话。

> 第一次使用请先看：[新手使用教程](docs/新手使用教程.md)。

## 运行

```powershell
cd N01
# 如果你本地文件夹叫 ai-companion，就 cd ai-companion
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
python run.py
```

第一次建议先用演示模式（不连 QQ、不花钱）：

```powershell
python run.py --demo
```

- 控制台地址以终端输出为准（会自动打开浏览器），令牌会打印在启动信息里；
- 电话页：`http://127.0.0.1:<端口>/call`；
- 依赖统一用 `pip install -r requirements.txt` 安装。

## Windows 便携包

如果不想让对方装 Python，可以构建内置运行时的免安装包：

```powershell
.\.venv\Scripts\python.exe tools\build_portable.py
```

产物：`dist/N01-win64-<版本>.zip`，解压后双击 `启动.bat` 即可。
构建脚本会内置 Python 3.12 embeddable 和 `requirements.txt` 里的依赖，不包含 `.venv`、`data/`、记忆库或 API Key。

## 架构

```
QQ ──WS── app/qq/gateway（每角色一个 bot）──→ app/chat/pipeline ──→ app/chat/llm_router ──→ 百炼
                                  │                       ↑
                    app/chat/context（拼 prompt）   memory/memory.py
                                  │                       ↓
                        app/qq/{tts,media} ──→ QQ   SQLite + 向量
浏览器 ──REST/SSE── app/api/routes ← static/（控制台 SPA）
浏览器 ──WS─────── call/server（/call、/api/call/ws）──→ 百炼 realtime
```

一角色一 bot：`qq.bots.<角色id>` 保存该角色的 AppID/AppSecret，启动/保存后按角色
逐个建网关；哪个 bot 收到消息就用哪个角色回，`users.json` 的联系人也按
`character_id + qq_openid` 归属（QQ 的 openid 是 bot 维度的，同一个人在不同 bot
下 openid 不同）。没配 bot 的角色走离线 Mock 发送器。

### 一次回合

1. 入站消息去抖（`limits.input_debounce_ms`）
2. 拼上下文：system（`prompts/char_<id>.md`）+ 今日历史 + 尾部（时间 / 距上次聊天 / 正在回复 / 用户原话）+ 召回块
3. 模型流式输出，解析 `<voice>`、条数预算、表情
4. 发送：文字气泡；`<voice>` 走 MiniMax TTS → WAV
5. 落盘 `data/store/`，事件推 SSE 到控制台

## 目录

```
ai-companion/
├─ run.py              # 单实例 PID 锁 + 固定端口 + 开浏览器
├─ app/
│  ├─ main.py          # lifespan：网关 / 心跳 / 04:00 结算
│  ├─ config.py        # Fernet 加密配置
│  ├─ storage.py       # 逻辑日 04:00、YYYY/MM 落盘、原子替换
│  ├─ memory_bridge.py # 记忆读写、嵌入、重排、召回块
│  ├─ settler.py       # 每日结算：打分 → 入库 → 快照
│  ├─ chat/            # context / pipeline / llm_router / budget / heartbeat
│  ├─ qq/              # gateway / media / silk / tts / faces
│  └─ api/routes.py    # REST + SSE + 媒体 Range + 备份
├─ memory/             # 记忆包（可整个拷走）：memory.py + data/<id>.db
├─ call/               # 网页电话：prompt.py + 路由 + 前端
├─ prompts/            # char_<id>.md（聊天人设）、call_<id>.md（电话人设）
├─ static/             # 控制台（index.html / style.css / app.js）
├─ tools/              # 导出、导入、召回评测
└─ data/               # 运行时数据（配置、日志、媒体）
```

## 记忆

库：`memory/data/<角色id>.db`，随 `memory/` 目录走。

| 表 | 一行是什么 |
| --- | --- |
| `dialogs` | 一轮问答（`user_text / reply_text / importance / happened_at`） |
| `attachments` | 一个附件（`msg_id / kind / b64 / width / height / duration_ms`） |
| `vectors` | 一条向量（`kind / owner_id / vec`，1024 维 float32） |
| `l1_profile` | L1 核心画像（只有 1 条，常驻系统提示词） |
| `daily_summaries` | 每日日记（`day` 主键） |
| `promises` | 未兑现承诺 / 待办 |
| `l2_memories` | L2 事实 / 偏好（无向量，纯重排召回） |

```
写入：04:00 结算 → 打分(0.1~0.9) → dialogs + vectors
     → 精炼(qwen4-max) → L1 画像 + 每日日记 + 承诺 + L2
读取：改写检索式 → 并行向量 + 关键词 → RRF → 重排 → 阈值 / 预算 → 召回块
     L2：当天最近 2 轮对话 + 当前句 → rerank → 阈值 → 最多 2 条
```

命中的图片会连原图一起给模型；视频不喂。

### 多用户隔离（v3.3）

一角色一库不变（`memory/data/<角色id>.db`），但库内所有业务表都有 `user_id` 分区：

- `user_id = ''` 是该角色的**公共层**；读取个人记忆统一 `WHERE user_id IN ('', ?)`。
- 写入用户交互数据（对话、附件、L2、承诺、L1、日记）必须带真实 `user_id`。
- `vectors.owner_id` 仍然指向 `dialogs.id` / `attachments.msg_id`，**不是**租户字段；
  租户字段是同表的 `user_id`。
- 注意 `users_meta` 表记录角色认识的人（昵称、首末见日），控制台记忆页可切换查看。
- 每日精炼按 `user_id` 分组各跑一次，不再把当天多个人揉成一份 L1/日记。
- 上下文第 2 层只读当前用户当天的流水；长期记忆快照按人存
  `data/store/char_<id>/memory_prompt/user_<uid>/<day>.md`。

存量库升级：

```powershell
.\.venv\Scripts\python.exe tools\migrate_user_partition.py --dry-run   # 预演
.\.venv\Scripts\python.exe tools\migrate_user_partition.py             # 执行（自动备份到 memory/data/backup_<时间>/）
```

多用户隔离验收：

```powershell
.\.venv\Scripts\python.exe tools\_test_multiuser_isolation.py
```

### 主观刻板印象（夜间增量）

角色会在每天 04:00 结算时，按用户复盘最近对话，提炼一份“主观刻板印象与相处直觉”，
写进该用户的静态记忆快照最顶部，白天聊天零额外查库、不破坏 Prompt Cache。

- 表：`user_stereotypes(user_id PRIMARY KEY, stereotype_text, last_analyzed_dialog_id, updated_at)`，
  建表幂等，老库打开即自动创建，不需要迁移脚本。
- 增量：`last_analyzed_dialog_id` 之后攒够 `memory.stereotype_min_turns`（默认 10）轮才调用模型；
  不够就跳过且不推进游标，聊得少的用户会跨天累计。
- 注入顺序：`prompts/char_<id>.md` → 主观刻板印象 → L1 核心画像 → 最近日记 / 关系誓言 / 旧桶。
- 分工：L1 只写客观背景、长期事件、稳定偏好与雷区；性格标签和“怎么接他的话”归刻板印象，避免重复。
- 开关：`memory.stereotype_enabled`（默认 true）、`memory.stereotype_min_turns`（默认 10）。
- 控制台「记忆」页选中联系人后可查看/编辑，或点「立即更新」跳过阈值手动触发。

```powershell
.\.venv\Scripts\python.exe tools\_test_stereotype.py
```

### 心跳（主动消息）

- **固定周期**：按 `heartbeat_interval_minutes`（默认 30，最小 5）在作息窗口内唤醒，
  模型沉默不会拉长间隔；只有 QQ 返回 `40034100` 时推迟 1 小时。
- **不再有每日条数上限**：只保留两道防骚扰闸门——距上次互动不满主动冷却（默认 20 分钟，
  角色字段 `heartbeat_cooldown_minutes`，最小 1）不打扰、
  主动消息发出后对方未回复不连续自说自话。
- **选人**：过滤后只剩 1 人时直接进入该用户的私密上下文生成（0 额外 Token）；
  ≥2 人时先调用一次轻量选人回合，只使用 `app/chat/pipeline.py::select_heartbeat_target`
  的公开摘要（昵称、关系、距上次聊天/主动、今日待办），
  不加载任何聊天流水、L1 或刻板印象；选人 Prompt 在 `prompts/heartbeat_pick.md`。
- **手动触发**：控制台可指定某个联系人（`user_id`），也可留空走完整选人流程。
- `users.json` 的读-改-写统一走 `Store.update_users()` 进程级锁，避免并发覆盖。

```powershell
.\.venv\Scripts\python.exe tools\_test_heartbeat_multiuser.py
```

## 模型

| 用途 | 模型 |
| --- | --- |
| 对话 | `qwen3.8-max`（关思考） |
| 记忆打分 / 检索式改写 | `deepseek-flash` |
| **每日记忆精炼** | **`qwen4-max`（开思考，thinking 8192 / 输出 16384）** |
| 向量嵌入 | `qwen3-vl-embedding`（1024 维，图文同空间） |
| 重排 | `qwen3-vl-rerank` |
| 语音合成 | MiniMax `speech-2.8-hd` |
| 电话 | `qwen3.5-omni-plus-realtime`（克隆音色） |

记忆精炼的模型和预算在 `data/config.enc` 的 `memory.consolidate` 段，
默认 `qwen4-max` / `max_output_tokens=16384` / `thinking_budget=8192`。

单个角色可以单独换模型：`llm.characters.<角色id>` 覆盖 `provider / base_url / model /
api_key / reasoning_effort / max_output_tokens / extra_body`，没写的字段沿用全局。
控制台「人设工坊 → 角色设定 → 模型」保存后下一轮生效。记忆打分 / 每日精炼仍走
`memory` 和 `memory.consolidate` 那两套全局配置，不跟角色走。

Key 一律 Fernet 加密存进 `data/config.enc`。

## 数据位置

```
data/config.enc / .secret.key     # 配置与密钥（含每个角色的 QQ bot 凭据）
data/users.json                   # 联系人（character_id 标记属于哪个角色）
data/store/char_<id>/             # 聊天流水、媒体、心跳、日记
data/logs/app.log                 # 日志
memory/data/<id>.db               # 记忆库
```

## 电话（call/）

- 与聊天完全独立的提示词链路：人设读 `prompts/call_<id>.md`
- 人设模板：复制 `prompts/call_example.md` 为 `prompts/call_<id>.md`（如 `call_1.md`）再改
- 全双工：服务端 VAD 自动断句，可插话打断
- 浏览器采 16k PCM、播 24k PCM，中间由本服务转发到百炼 realtime
- 参数在 `data/config.enc` 的 `call` 段（`session` / `response` 原样下发给协议）

## 配置

`data/config.enc` 是 Fernet 加密的 JSON，字段见 `app/config.py` 的 `DEFAULT_CONFIG`。
多数项改完热生效；改代码里的默认值需要重启。

QQ bot 按角色分开：`qq.enabled` 是总开关，`qq.bots.<角色id>` 是各角色的
`{enabled, app_id, app_secret, sandbox}`。控制台「人设工坊 → 角色设定 → QQ 机器人」
保存后自动重连，不用重启。老配置里只有一份全局 `qq.app_id/app_secret` 的，启动时
自动归给第一个角色。

## 开发说明

本项目由 [@inhakuken](https://github.com/inhakuken) 独立设计、驱动与维护。

系统的功能边界、模块分层、多租户记忆隔离、召回链路（改写 → 向量 + 关键词 → RRF → 重排）、
心跳节奏，以及人设中的情绪与行为规则，均由作者以规格与提示词的形式定义；具体代码由 AI
编程助手生成。作者通过真实环境运行、验收与迭代，确认行为符合预期。代码尚未逐行审查。

尚未在真实环境验证的部分：`call/` 的实时音频链路、`app/qq/silk.py` 的 SILK 编解码、
Windows 便携包在他人机器上的表现、多人并发与长时间运行的稳定性。

代码主链路：`run.py` → `app/api/routes.py` → `app/chat/pipeline.py`。

## 关于

本项目由 [@inhakuken](https://github.com/inhakuken) 独立设计与维护；代码主要由 AI 编程助手生成，具体分工见上一节。

- 仓库：<https://github.com/inhakuken/N01>
- 问题反馈：<https://github.com/inhakuken/N01/issues>
- 许可证：MIT，见 [LICENSE](LICENSE)

