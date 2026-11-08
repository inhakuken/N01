# call — 电话链路

```
wav/麦克风 ──8k PCM──▶ 阿里 flash-8k-realtime ──句子事件──▶ 轮次装配
                                                              │
                                                              ▼
                                                    DeepSeek ──▶ Qwen3-TTS ──▶ wav/扬声器
```

端点判定**不在本地做**，交给服务端 VAD（`max_sentence_silence`）。
本地只做「句 → 轮」的防抖合并。

## 结构

```
call/
├── audio.py      PCM16 ↔ float、重采样、wav 读写、分块
├── events.py     ASREvent（识别层往上）/ Turn（装配层往上）
├── config.py     从 N01/config.json 读，环境变量可覆盖
├── asr/
│   ├── base.py   ASRStream 协议（唯一契约）
│   ├── aliyun.py fun-asr-flash-8k-realtime 的 WS 客户端
│   ├── mock.py   不需要账号的假识别器
│   └── __init__.py  make_asr 工厂
├── turns.py      句级事件 → 轮级文本（防抖）
├── llm.py        LLM 协议 + DeepSeek + 按句切分 + 打点
├── tts.py        TTS 协议 + 本机 Qwen3
├── pipeline.py   编排：推流 → 装配 → 回复
└── cli.py        文件驱动冒烟测试
```

每层只依赖下一层的**协议**，不依赖实现：

| 层   | 协议             | 现有实现             | 换掉要改  |
| --- | -------------- | ---------------- | ----- |
| ASR | `ASRStream`    | aliyun / mock    | 加一个文件 |
| 装配  | —              | `turns.assemble` | 一般不动  |
| LLM | `LLM.stream()` | DeepSeek         | 传参注入  |
| TTS | `TTS.speak()`  | Qwen3            | 传参注入  |

## 跑

```powershell
cd N01

# 不用账号，先把链路跑通
python -m call.cli --wav ..\qwen3_test.wav --asr mock --fast --out ..\out.wav

# 真识别
python -m call.cli --wav ..\qwen3_test.wav --asr aliyun --out ..\out.wav

# 只检查配置，不连
python -m call.cli --wav ..\qwen3_test.wav --asr aliyun --check
```

`--fast` 关掉实时节奏（默认按 1x 推，和真实通话一致）。

## 配置

`N01/config.json`：

```json
{
  "call_api_key": "sk-...",          // 缺省回落 omni_api_key
  "call_workspace_id": "ws-...",     // 百炼业务空间 ID
  "call_max_sentence_silence": 1300, // 服务端 VAD 断句
  "call_debounce_ms": 600            // 轮尾防抖
}
```

环境变量覆盖：`ALIYUN_API_KEY` / `ALIYUN_WORKSPACE` /
`CALL_SENTENCE_SILENCE` / `CALL_DEBOUNCE` / `CALL_TTS_URL`。

## 两个旋钮，别搞混

| 旋钮                     | 在哪  | 管什么        | 调大的后果       |
| ---------------------- | --- | ---------- | ----------- |
| `max_sentence_silence` | 服务端 | 一句话什么时候算说完 | 出字慢，但不会把话切断 |
| `debounce_ms`          | 本地  | 哪几句合成一轮    | 更愿意等对方接着说   |

客服：`800 / 300`。陪伴：`1300 / 600`，甚至 `1500 / 800`。

## 打点

| 字段               | 含义                      |
| ---------------- | ----------------------- |
| `llm_ttft`       | DeepSeek 首 token        |
| `first_sentence` | 第一句可送 TTS               |
| `tts_first`      | 第一段音频合成完                |
| `done`           | 全部合成完                   |
| `x_real`         | 产出音频秒数 / 墙钟秒数，>1 才算快于实时 |

实测（4070，TTS 在跑）：首声 1.3–1.8s，瓶颈是 **TTS 首句**，不是 ASR 也不是 LLM。

## 两种模式（页面右上角切换）

| 模式 | 链路 | 特点 |
|---|---|---|
| **级联** | VAD → 阿里 ASR → DeepSeek → Qwen3-TTS | 四段可控，提示词和主界面一致，音色是本地复刻 |
| **端到端** | qwen3.8-omni-flash-realtime | 一个模型吃音频吐音频，自带 VAD/打断/语气 |

切换会重连 WebSocket——服务端是建连时按 `hello.mode` 选路的。选择记在
`localStorage`，下次打开还是同一个模式。

端到端模式下 `call_voice` 决定音色：可以是预置名（`Tina` / `Cici` …），
也可以是自己复刻的 `qwen-voice-xxxx`。

### 复刻自己的音色

```powershell
cd N01
python -m call.clone_voice data/voice/_ref/orig_19s.wav xiaokong --write
```

录音要求：10–20 秒、≥24kHz、单声道、干净无背景音。成功会返回
`qwen-voice-xxxx` 并写进 `config.json` 的 `call_voice`。

**注意**：复刻时的 `target_model` 必须和通话用的模型一致，否则音色不生效。

## TTS 解耦（默认关）

```powershell
python -m call.cli --wav ..\qwen3_test.wav --asr mock --fast --decouple
# 或
$env:CALL_TTS_DECOUPLE="1"
```

两种模式：

| | serial（默认） | decoupled |
|---|---|---|
| LLM 读取 | 合成期间阻塞 | 一直读，投递即返回 |
| 音频交付 | 全部合成完才给 | 一句合成完就给一句 |
| 首声 | 取决于最后一句 | 取决于第一句 |

同一段四句回复的实测：

```
serial     first_audio=3063ms  total=3063ms  audio=5.20s
decoupled  first_audio=1500ms  total=3156ms  audio=5.44s
```

**首声提前 1.5s，总耗时基本不变。**

单句回复看不出差别（首声 = 总耗时），这是正常的——解耦只在多句时兑现。

播放侧接法：`respond(text, on_audio=...)`，每合成完一句就回调一次，直接往
RTP / 扬声器写。不给 `on_audio` 就把整段收在 `TurnResult.audio` 里（文件测试用）。

**注意**：TTS 服务是串行的（`qwen3_server.py` 里有锁），所以解耦不会让两句同时
合成，它只是让「合成第 N+1 句」和「播放第 N 句」重叠。真要让两句并行，得换一个
能并发的 TTS 服务端。

## 打电话界面

**不另起服务**，挂在 N01 自己的网页服务上（`app/server.py`，8765）：

```
GET  /call       页面
WS   /api/call   音频通道
```

重启 `python run.py` 之后打开 <http://127.0.0.1:8765/call> 。

- 浏览器负责麦克风和扬声器，**不用装 PyAudio / sounddevice**
- 浏览器发 float32 原始帧，服务端重采样到 8k 喂 ASR
- 服务端回 24k PCM16，浏览器直接排进播放队列
- 底部输入框可以**跳过 ASR 直接打字**，没有阿里账号也能测完整链路

WebSocket 是手写的（`call/wsbridge.py`），因为 `server.py` 用的
`BaseHTTPRequestHandler` 没有原生升级能力——沿用 archive 里那版 bridge 的做法。

**戴耳机**：外放时麦克风会收到她的声音，`echoCancellation` 只能压一部分，
压不住就会自己跟自己聊起来。

## 已知限制

1. **没有打断**。说话中途插话不会停 TTS——这是下一层状态机的事。
2. **TTS 合成与播放**：默认串行；开 `CALL_TTS_DECOUPLE=1` 才重叠（见上一节）。
3. **每轮不复用 WS**。现在是一条连接跑到 `task-finished`；要长通话得改成
   `task-finished` 后重建 `run-task`，省掉握手。
4. **8k 模型只认中文 + 8000Hz**。换 `fun-asr-realtime` 要改 `sample_rate` 和重采样。

## 上真电话要改哪里

只改输入源：把 wav 换成 RTP/SIP 解出来的 8k PCM，按 100ms 块喂给
`asr.push()` 即可。`pipeline.py` 和以下所有层都不用动——这是分层的意义。

输出侧同理：`TurnResult.audio` 是 24k float32，重采样到 8k、G.711 编码后回推 RTP。

## 通话打分

挂断后自动给这通电话的每一轮打分（和聊天同一套提示词、同一个队列）。

- 分数写进 `data/scores.jsonl`，`kind` 是 `call`，`id` 是 `{call_id}-{序号}`
- 补打：`python -m call.score`（只补没打过的），`--all` 全部重打

时间线里怎么用（`config.json`）：

| 键 | 默认 | 作用 |
|---|---|---|
| `call_score_keep` | 0 | 只留分数最高的 N 轮；0 = 全留 |
| `call_score_min` | 0 | 低于这个分数的不带；0 = 不筛 |
| `call_score_tag` | 0 | 0 = 自动取前 20% 标注「这句她记得住」；>0 = 固定阈值 |

**排序永远是时间正序**，分数只用来筛选和标注，不会打乱顺序。

## 通话的「想起」

挂断后对每句她说的话跑一次想起判断（`独立想起/想起.md`），和聊天共用
`engine.recollect` 和 `data/recall.jsonl`。

- 候选来源：聊天记录里这句之前的旧话 + 电话里对方说过的旧话
- 写入 `recall.jsonl` 时 `from` 是通话轮次的 mid（形如 `c97da966-005`）
- 补跑：`python -m call.recall`（已判断过的不重复）

想起判断是**独立请求**，不占通话上下文，也不会拖慢挂断。

## 语音记忆桶（call/voicemem/）

端到端模型不再吃 8 万字平铺时间线，改用单独一个桶：

```
store.py    文件读写、从 chatlog/calls 取原始行、文本清洗
build.py    每天几条要点（唯一调模型的地方），缓存在 data/voice/daily.jsonl
render.py   拼「记得的事」：要点 → 旧事快照 → 最近两天明细
inject.py   听到"前天/大前天"就把那天要点插进会话
```

配置（config.json）：

| 键 | 默认 | 作用 |
|---|---|---|
| `memory_detail_days` | 2 | 最近几天保留原话；更早只给要点 |
| `memory_day_chars` | 6000 | 每天明细最多多少字 |
| `memory_snapshot_chars` | 3000 | 旧事快照最多多少字 |

生成/更新要点：

```powershell
python -m call.voicemem          # 只补缺的
python -m call.voicemem --force  # 全部重做
```

### 为什么还要 inject

实测：单独问「前天我跟你说过什么」她能答；但先答完「昨天」再接「那前天呢」，
她一定说"记不清"——提示词改了七八版都没用。

所以改成运行时补：转写里一出现日期词，就在她开口前把那天要点作为一条消息
插进会话，并写明"问的是另一天，不是刚才那件事"。实测这样她才答得出来。
