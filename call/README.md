# call · 打电话模块

和角色通电话：浏览器麦克风 ⇄ 主服务 ⇄ 百炼 realtime（`qwen3.5-omni-plus-realtime`）。

**一个服务，不是两个**：路由挂在主服务的 `/call` 上（`app/main.py` 里 `include_router`）。
但**上下文/提示词完全独立**——本模块只用 `call/prompt.py` 拼电话用的 instructions，
不 import `app/chat/*` 的任何函数，也不读 `prompts/char_<id>.md`（改电话人格只改 `prompts/call_<id>.md`）。

## 结构

```
call/
├─ prompt.py            # 电话专用：人设加载、instructions 拼装、session/response 组装
├─ server.py            # 路由：/call 页面、/api/call/config、/api/call/ws
└─ static/{index.html,app.js}
```

## 用

打开 `http://127.0.0.1:<主服务端口>/call` → 开始通话 → 直接说话（免提全双工）。

## 人设放哪

和聊天人设同一个目录，按角色编号一一对应：

```
prompts/
├─ char_1.md        # 打字聊天用的人设
├─ call_1.md        # 电话用的人设（同一个人，语气更口语、更短）
├─ char_2.md
└─ call_2.md
```

调用靠 `call.character_id`（默认 "1"）→ 读 `prompts/call_<id>.md`；
页面也能用 `?character_id=2` 临时指定。人设只有一个来源：`prompts/call_<id>.md`。

## 配置

在 `data/config.enc` 的 `call` 段（和主配置放一起，不用第二份文件）：

```jsonc
"call": {
  "model": "qwen3.5-omni-plus-realtime",
  "voice": "Tina",
  "mode": "vad",                 // vad=免提 / ptt=按住说话
  "session": { ... },            // 原样下发给 session.update
  "response": { ... }            // 原样下发给 response.create
}
```

**热生效**：每次打电话现读配置，改完不用重启。
`sessions` 里可调的关键项：`turn_detection.threshold`（打断灵敏度）、
`silence_duration_ms`（断句等待）、`audio.*.format.sample_rate`、
`input_audio_transcription.model`、`temperature` / `top_p`（随机性）、
`max_response_output_tokens`（单轮上限）。

## 注意

- 只能从 `127.0.0.1` / `localhost` 打开（浏览器要安全上下文才给麦克风）
- 免提模式建议戴耳机，否则回声会被 VAD 当成插话
- 音频不落盘；realtime 按音频 token 计费
