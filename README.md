# 空 · Kong

> N-01 —— 一个住在你电脑里的赛博女友。人设、记忆、情绪都放在文件里，不依赖 Agent 框架。

后端是 Python 标准库 + 少量可选依赖。

- **人设即文件**：所有提示词是 `系统提示词/` 下的 Markdown，改字不用改代码。
- **记忆不靠检索**：旧事按年龄分桶，用幂律衰减算「此刻有多容易被想起」，按名额塞进每轮上下文。
- **她会打分**：每轮结束后用独立请求给这段对话打 0.1–0.9，分数决定旧事以后还出不出场。
- **能接 QQ**：官方机器人单聊转发，支持文字、图片、语音、表情包（可选）。
- **能打电话**：阿里实时 ASR + 云端/本地 TTS，`call/` 是一整条链路（可选）。
- **能看图**：图片直接进模型上下文；视频/音频交给 Qwen-Omni 转述（可选）。

## 快速开始

要求：Python 3.10+（开发环境是 3.12）、ffmpeg（图片/视频/语音处理要用）。

```bash
pip install -r requirements.txt

# 配置：复制模板，填一个 key
copy config.example.json config.json      # Windows
cp config.example.json config.json        # macOS / Linux

python run.py
```

浏览器打开 <http://127.0.0.1:8765>。第一次启动会生成 `accounts.json`，管理员 `uid00`
的初始密码打印在控制台，只显示这一次。

`config.json` 里至少填一个 `api_key`（默认 DeepSeek，任何兼容 OpenAI 接口的服务都能用）。
没有 key 也能打开网页，在「接口设置」里填。

## 启动

Windows 上双击 `启动.bat`：起网页服务（8765）；配了 `qqbot/config.json` 就同时起 QQ 机器人，
然后打开浏览器。关掉黑窗口就是退出。`停止.bat` 用来清残留进程（网页 8765、本地 TTS 9881）。

命令行方式：

```
python run.py           # 只起网页，默认 8765
python run.py 9000      # 换端口
python run.py --no-browser
python qqbot\main.py    # 单独起机器人（要网页先开着）
```

## 便携版（Windows，免安装）

不想装 Python 的话，用 Release 里的 `N01-win64-*.zip`：解压，双击 `启动.bat`。

包里自带 Python 3.12、Pillow、numpy、websockets、ffmpeg、SILK 编解码，
解压就能聊。**不包含**本地语音模型（十几 GB）、`config.json`、账号和聊天记录——
第一次运行会自己生成，不会把任何人的数据带过来。

自己打一个（需要能访问 npmmirror 和阿里云 PyPI 镜像）：

```bash
python tools/build_portable.py
```

产物在 `dist/N01-win64-<日期>.zip`，约 75 MB；构建脚本和包内说明在 `tools/portable/`。

## 目录

```
N01/
  run.py                入口
  启动.bat               双击启动
  停止.bat               关掉残留进程
  config.example.json   配置模板（复制成 config.json 再填 key）
  requirements.txt      依赖
  accounts.json         账号（首次运行生成；密码是哈希，不是明文）

  系统提示词/            **所有**提示词都在这里，改文件不用改代码
    提示词结构.md        这份说明：谁和谁共享上下文、请求顺序
    对话本体/            主对话共享上下文
      人格本体.md        人设正文（每轮都注入）
      提示_规则.md        人物名单 + 感知 + 上网（## 分段）
      提示_媒体.md        表情/图片 + 看图或者视频（主对话用）
      示例.md             创造者/闺蜜/同学/网友/陌生人（## 分段）
      工具说明.md         四个工具的描述，`## 工具名` 分段
    独立打分/            独立请求，不跟主对话共享上下文
      打分.md             系统 + 标准 + 主动 + 复评系统 + 复评（## 分段）
    独立想起/            独立请求：她这句话是从哪句旧事想起来的
      想起.md             系统 + 标准（## 分段）
    独立媒体/            独立请求，不跟主对话共享上下文
      图片转述.md         图片描述（写进记忆的那句）
      视频转述.md         视频理解（Qwen3.8-Omni）
      音频转述.md         音频理解（Qwen3.8-Omni）
    空闲/                8–23 点每 40–80 分钟一次自己的时间
      空闲.md             这一轮的系统提示
    模块说明/            每个模块的详细说明（不会被代码加载）
      人格本体.md
      提示_规则.md
      提示_媒体.md
      示例.md
      工具说明.md
      打分.md
      图片转述.md
      空闲.md

  `对话本体/` 里的文件共享主对话上下文；`独立打分/`、`独立想起/`、`独立媒体/`
  各是一次单独请求，不跟主对话共享 messages。

  app/                  程序
    paths.py            程序目录
    config.py           配置与密钥
    persona.py          人设拼装（主体 + 示例）
    prompts.py          读 系统提示词/ 里那几个 md（按修改时间缓存）
    context.py          旧事快照：按年龄分桶、算 B、选进名额
    activation.py       幂律激活 B（这个值决定谁进快照）
    llm.py              API 客户端（流式 + 工具）
    media.py            图片压缩 / GIF 拆帧 / 视频抽帧
    omni.py             视频/音频理解（通义 Qwen3.8-Omni，可选）
    search.py           上网查 + 打开页面（抓 Bing、防内网）
    where.py            按网络出口猜她在哪个城市
    memory.py           打分相关的纯计算（谁还欠分、谁该放弃）
    store.py            数据读写（对话常驻内存，打分增量索引）
    scoring.py          打分的正文/时间戳/解析（engine 和 backfill 共用）
    proactive.py        空主动给别人发 QQ 私聊（只认已绑定 openid 的账号）
    recall.py           「想起」：模型判断这句话是从哪句旧事想起来的
    engine.py           编排：对话 + 工具 + 打分 + 想起
    accounts.py         账号与密码哈希
    server.py           HTTP 服务、登录、管理接口

  tools/
    rescore.py          作废旧分数，让它们按新标准重打
    backfill.py         并行补打所有还没分的对话（不用等后台慢慢补）
    compare.py          和一份旧打分对比，看改动把分布挪到哪去了
    recall_backfill.py  按对话时间顺序，把历史里的「想起」补跑一遍
    prompt_view.py      把真实发给模型的提示词摊开看（桶内省略中间）
    activation_probe.py 十年合成数据下的记忆衰减实验
    check_env.py        环境自检：Python / ffmpeg / key / 语音
    check_names.py      扫提示词里还有没有写死的真名
    preview_people.py   以某个 uid 的身份看提示词渲染结果
    probe200.py         200 条边界输入的探针

  web/
    index.html          界面（单文件）

  call/                 电话链路（可选，见 call/README.md）
  deploy/               部署到公网：frp / Caddy / nginx
  qqbot/                QQ 官方机器人桥（可选）
  stickers/             她的表情包库（图片不入库）

  data/                 运行时生成
    chatlog/2026-11.jsonl   对话原话，按月分片
    media/2026-11/          收到的图片（≤2000px 且 ≤300KB）、视频、抽帧
    scores.jsonl            每一次打分的原始行（同一轮会有多行）
    recall.jsonl            每次想起：时间 + 想起来的那句原话
    proactive.jsonl         主动发消息的流水
    state.json              位置缓存等
```

## 图片

界面里可以点 **＋** 选图、直接粘贴、或者把图拖进来。QQ 里直接发图也行。

**压缩规则**（`app/media.py`）：两条线，一条管宽度，一条管体积。

| 情况                  | 处理                            |
| ------------------- | ----------------------------- |
| 单边 ≤ 2000 且 ≤ 300KB | **一个字节都不动**                   |
| 单边 > 2000           | 缩到 2000（视觉 token 跟像素数走，不缩会很贵） |
| 体积 > 300KB          | 压到 300KB 以下（先降质；还不够才再缩分辨率）    |
| 体积 > 20MB           | 直接拒收                          |

```python
MAX_SIDE = 2000          # 单边超过就缩
COMPRESS_ABOVE = 300 * 1024   # 超过 300KB 就压
MAX_BYTES = 20 * 1024 * 1024  # 原图硬上限，超了拒收
```

300KB 是**按带宽定的**：一次请求可能带几十张历史图，单张不封顶时整包能到十几 MB。
压到 300KB 之后，一张图的 base64 大约 400KB 字符。

**动画 GIF 不当图片处理。** 视觉接口不播动画，整段发过去只会取其中一帧——而且
GIF 的后续帧只记录变化区域，解码没按规则叠回去就会拼出残图（实测拿到过
「头部掉落在地、身体呈白色且无头」）。所以 GIF 走视频那条路：抽 3 帧当图片发，
存档和网页缩略图里留的还是原 GIF。

**描述用千问。** 图/视频帧的转写是一次独立请求：把图交给 `qwen3.8-omni-flash`，
读 `系统提示词/独立媒体/图片转述.md`，返回一句 `图片：…` / `表情包：…`。
它只在回复结束后由 `_after_reply()` 写进聊天记录；当前轮模型看的还是原图。

没配百炼 key 时，转写留空，历史里显示 `（没看清）`，不影响当轮看图。

压缩结果会记进聊天记录，事后查得到原图多大：

```json
"media": [{
  "path": "data/media/2026-11/00_4685ea5e3a3a.jpg",
  "desc": "整张图布满密集的彩色噪点……",
  "w": 1500, "h": 1200, "bytes": 286000,
  "orig_w": 1500, "orig_h": 1200, "orig_bytes": 7689000,
  "compressed": true, "why": "太大"
}]
```

**最近 `history_media_limit` 轮媒体会把原图/帧重新发给模型**；`history_media_images` 控制每轮张数（-1 不限）。更早的仍只留那句描述。聊天记录和网页历史始终保留描述。`history_media_limit` 设 0 就回到“只有当前轮发原图”，设 -1 表示历史不限。

历史图片还有总量预算 `history_media_bytes`（代码默认 30MB，你现在配的是 4MB）：
从最新的往前装，装满就停，更旧的只留文字描述。否则一堆大图/动图 base64 之后能把请求撑到 50MB，
DeepSeek 网关会直接 413。

历史快照（`ctx`）里选中的旧图也会发原图：作为快照文本后面的一条 user 消息，
每一组前面标一句 `[时间] 的图：`，图和它的时间戳交错。总量受 `snapshot_media_bytes`
（默认 10MB）限制，超了从最旧的开始不带图，文字还在。

图片会真正进模型的上下文（DeepSeek 的 API 支持 `image_url`），所以她能读懂图里
的文字、看清画面，不是只拿到一句转述。

## 视频 / 音频

### 有 Qwen3.8-Omni：转述 + 抽帧（推荐）

在「管理 → 接口与 QQ 机器人设置」里填阿里云百炼的 Key，视频和音频会先交给
`qwen3.8-omni-flash`：它同时看画面、听声音，写成一段中文转述（画面、台词、
唱了什么、跑没跑调、笑声、BGM、情绪）。

同时，本地还会用 ffmpeg 抽 3 帧——**转述负责声音和整体，帧负责具体画面**，
两样一起给空。所以现在一轮视频她拿到的是「3 张定格 + 一段转述」。

```
视频 ─┬─ ffmpeg 抽 3 帧 ────────────┐
      └─ Qwen3.8-Omni 转述 ─────────┤─→ 空
音频 ─── Qwen3.8-Omni 转述 ─────────┘
```

- Key 在阿里云百炼控制台创建，按 token 计费；1–2 分钟的视频通常几毛钱。
- 原文件、抽出来的帧都存在 `data/media/`，转述会跟着这一轮写进聊天记录。
- 没填 Key、断网：只剩抽帧；ffmpeg 也没有时才退回“打不开”。
- 音频支持 mp3 / m4a / wav / ogg，一轮一段。
- 本地文件先传到百炼的临时存储（48 小时有效），不用自己开公网。

### 没有 Omni 时：抽帧

**模型只吃图片，所以视频要抽帧。**

```
视频 → ffmpeg 抽 3 帧（按总时长均匀取）→ 3 张 JPEG → 当图片发给模型
```

她看到的是三张定格画面，不是连续播放。所以能说出「彩条」「数字在倒数」，
但说不出动作的快慢。

**需要 ffmpeg**：

```
winget install Gyan.FFmpeg        # Windows
apt install ffmpeg                # Debian / Ubuntu
```

装完不用配 PATH，代码会自己去这些地方找：`PATH` → `%LOCALAPPDATA%\Microsoft\WinGet\Links` →
`C:\ffmpeg\bin` → `/usr/bin` → `imageio-ffmpeg` 自带的那个。

没有 ffmpeg 时**不崩**：视频照样存下来，她只会说「视频我打不开哦」。

### 视频不走 base64

1GB 的视频转成 base64 是 1.33GB 的字符串，再解码成 Python str 就是 2.6GB —— 内存直接没了。

所以视频走另一条路：

```
QQ  →  一边下载一边写临时文件（不读进内存）
   →  POST /api/upload，流式上传（服务端一边收一边写 data/media/）
   →  返回相对路径
   →  {"video_path": "data/media/2026-11/xx.mp4"}
```

实测：**300MB 文件上传 0.9 秒，服务端内存只涨 6MB**（23 → 29MB）。

网页同理：浏览器把 `File` 直接作为请求体发，不经过 FileReader。

限制：单条 **1GB**、一轮一个视频。

## 每轮发生了什么

```
你输入
  → 组装：人设 + 示例 + 工具说明 + 本次会话上下文
  → 带工具请求模型（要不要上网查、要不要给人带话，她自己决定）
        ├─ 不需要 → 直接流式回答
        └─ 需要   → web_search / fetch_page / relay_message → 本地执行 → 回填 → 再流式回答
  → 写入 chatlog（两条：你的、她的）
  → 后台问一次「她这句话是从哪句旧事想起来的」→ 想起来就追加 recall.jsonl
  → 后台排队打分：等后面 4 轮（或 30 分钟）后，按 3 个温度各打一次，
    按权重平均，写入 scores.jsonl
  → 每次新对话后复评最近 10 轮，挑出被后文改口的轮次重打
```

调不调工具由她自己决定，代码只给预算：「一轮最多查两次 / 打开两次」，超了就直接回
「这一轮不能再查了」，免得她反复空转。

## 上下文怎么排（缓存）

DeepSeek 按**前缀**做缓存，64 token 一块。所以「稳定的大块放前面、爱变的小块放后面」能省一大笔。

现在一条请求的体积（真实数据，1,237 轮，2026-11-06 实测）：

| 段                   | ≈tokens | 多久变一次   |
| ------------------- | ------- | ------- |
| 人设 + 示例 + 规则        | 5,326   | 改 md 才变 |
| 旧事快照（300 轮 / 604 行） | 24,359  | 一天一次    |
| 最近两天的对话（1,005 条消息）  | 23,182  | 每轮往后追加  |
| 说话人 + 现在几点 + 在哪     | 251     | 每分钟     |
| 合计                  | ≈53,000 |         |

另有 53 张图，合计 7.6MB（快照 25 张 + 历史 28 张）。

排序只有一个目的：**让不变的部分待在最前面**。

```
[system] 人设 + 提示词 + 当前轮媒体/说话   ← 拼成一个 stable
[user]   旧事快照                            ← 一天变一次，按历史消息拼
[对话]   最近两天，逐轮往后追加                ← 前面的部分一直在命中
[system] 现在 + 位置                          ← 每分钟变，放最后
[user]   这一句
```

历史是**追加**的，所以昨天的位置明天还是同一个位置——除了跨零点窗口滑一次，其余时间前缀一直命中。

命中率没有重新实测。会让它整体失效的只有四件事：跨零点、改人设/规则、重载记忆、保存分桶。

**注意**：这条链最怕的就是「中间插进去一个爱变的东西」。比如把「现在几点」放最前面，后面全部作废，每轮重算 2 万多 token。

## 上下文的结构

一条请求按「变化频率」排，越稳的越靠前（缓存按前缀命中）：

```
[system] 人设 + 提示词 + 你能看到什么 + 查东西说明 + 当前轮媒体/说话   ← 改文件/当前轮才变
[user]   旧事快照（2 天以前、按 B 挑出来的）                            ← 一天变一次
[user]   快照里的图（每组带 [时间] 的图：）                             ← 跟快照一起变
[对话]   最近 2 天，所有人和你的话，原样按时间                          ← 每轮追加
[system] 提醒：前面最后说话的人是不是当前这个人（条件）
[system] 谁在说话 + 现在几点 + 在哪                                      ← 每分钟变
[user]   这一句
```

### 两天以内的话，走「真实对话」而不是日志

最近 2 天（`ctx_days`，现在配的就是 2）的话不再塞进快照，而是作为**真的 user / assistant 消息**发给模型：

```
[system]    人设 + 规则
[system]    快照：只剩 2 天以前的事
[user]      2026-11-02 18:50:17 uid00：你好呀
[assistant] 嗯。（安静了一下）……你好呀。
[user]      2026-11-03 00:12:42 uid00：摸摸头
[assistant] （愣了一下，然后乖乖低了低头）……嗯。
[system]    正在和你说话的人 / 现在几点 / 在哪
[user]      你现在这句
```

**为什么这么做**：塞进 system 的话，她只当成「我知道的事」，像翻记事本；做成 user/assistant 消息，她才当成「我们真的这样聊过」，聊起来才有轮次感。

### 快照和历史怎么分

分界的下界是 **`ctx_days` 个自然日前的 0 点**（代码默认 3，你现在配的是 2，即今天 / 昨天）：

```
历史   = 最近 ctx_days 个自然日，全部原样（不截断）
快照   = 更早的，按年龄分桶；桶内只看 B，名额满了就淘汰
```

**进不进上下文，由 B（这一刻多容易被想起来）决定。** 年龄只决定它在哪个桶里竞争：

| 桶      | 年龄          | 名额  |
| ------ | ----------- | --- |
| 最近一周   | 0–7 天       | 300 |
| 一周到一个月 | 7–30 天      | 100 |
| 一个月到一年 | 30–365 天    | 80  |
| 一到五年   | 365–1825 天  | 30  |
| 五到十年   | 1825–3650 天 | 20  |
| 十到二十年  | 3650–7300 天 | 12  |
| 二十年以前  | 7300 天以上    | 8   |

没有分数门槛了。桶内把所有够格的旧事按 B 从高到低排，排进名额的才进提示词 ——
分数只通过影响衰减速度参与竞争，不再是一道单独的关卡。

为什么要分这么多桶：桶内按 B 排时，同一个桶里**年轻的那头天然占便宜**
（同样重要，越近 B 越高）。十年前的事跟五年前的事挤在一个桶里，永远排不过它。
拆细了，每个年龄段都有自己的名额，四十年前那件事才有位置。

为什么要名额：只排序不限额，四十年下来能有几千条挤进上下文。名额是预算，
B 决定谁把预算用满。桶和名额都在 `config.json` 的 `ctx_bands` 里，加减桶不用改代码。

还可以设一条**遗忘线** `ctx_min_b`：B 低于它的永远不进，不管桶里还剩多少位置。
默认 `null`（不设）。`-12` 大约只挡掉「四十年、0.1 分、从没被想起过」那种。

桶内按 `B` 排：

```
B = ln( Σ_j (t − t_j)^(−d) )      d = 0.6 − 0.4·s
```

`j` 是这条记忆的每一次访问（编码那一刻 + 之后每次被想起），`s` 是分数。
幂律衰减，所以四十年前的重要事还排得动（指数衰减下早归零了）；
分数高的衰减慢，被想起过的还会往上跳。结果是「十年前那件重要的事」和
「昨天随口一句」差不多热，而十年没提、分又不高的事自己沉底。

原始记录一条不删；没进名额，只是不进提示词。

### 为什么分界量化到 0 点

不用「现在减 72 小时」，是因为那个窗口**每分钟往前滑一格**：cut 一变，整段历史前缀全失效，缓存白费。量化到 0 点后，一天之内 cut 不动，只在跨零点时变一次。

### 为什么快照是全局一份

内容是「到某一刻为止的所有人的旧事」，跟谁在说话无关。全局一份的好处是**换人时前缀不变，缓存照样命中**。

说话人那段放到最后，也是为了这个——它随人变，但只在末尾。

## 模型怎么理解这份提示词

发给模型的东西不是一段文字，而是**带角色的消息列表**。角色本身就是优先级。

### 三种角色

| 角色 | 模型怎么理解 | 优先级 |
|---|---|---|
| `system` | 设定、规则、背景资料 | **最高**——被训练成优先遵守 |
| `user` | 对方当下说的话 | 高——当轮请求 |
| `assistant` | 自己以前说过的话 | 不是指令，是**语气参考** |

训练时的指令层级大致是 **system > user > assistant**。所以她不会把某句话当成规则，也不会把 system 里的资料当成"你在说话"。

### 位置也有权重

```
开头  ←—— 权重高（定义「她是谁」）
中间  ←—— 权重低（长内容容易被稀释）
结尾  ←—— 权重最高（最近读到的）
```

这就是为什么：

| 段                    | 位置   | 理由             |
| -------------------- | ---- | -------------- |
| 人设 + 披露规则 + 当前轮媒体/说话 | 最前   | 定调，拼成一个 stable |
| 旧事快照                 | 第二   | 背景资料，稳定        |
| 最近两天的对话              | 中间   | 主体内容           |
| 谁在说话 / 几点 / 在哪       | 倒数第二 | 紧贴当前，必须最新      |
| 你这句话                 | 最后   | 最后读到，权重最高      |

「现在几点」放最后就是因为这个——放开头的话，聊了五千字之后她对"现在"的感觉会被冲淡。

### 实际含义

- **改人设** → 改最前面的 system，立刻生效
- **改语气** → 改示例比写规则管用（模型学例子比学规则快）
- **别指望中间的长历史压住开头的设定** → 规则要在 system 里说清楚，不能藏在对话里
- 她以前的回复不是指令，但会影响一致性——被套话说过的内容，可能带偏后面

## 记忆：全靠上下文，没有检索

她的记忆就是**上下文本身**——没有向量、没有检索工具、没有「她自己去翻」这一步。

```
最近 2 天        → 全部原样进历史（真实对话消息）
2 天以前         → 按年龄分桶，桶内按 B 排，名额之外不进（见上）
原始记录         → 一条不删，只是不进提示词
```

后台给每轮打分（0.1/0.3/0.5/0.7/0.9 五档，多个温度加权平均），存进 `data/scores.jsonl`。
分数**不是门槛**，它只决定这条记忆衰减得多慢（`d = 0.6 − 0.4·s`）；后续对话还会复评，
必要时重打旧分。每次「想起」记进 `data/recall.jsonl`，是 `B` 里的访问次数。

**为什么不做检索**：检索按「和当前话题的相关度」排序，而人的回忆不是这样工作的。
一条无关但很重的旧事，才是让人觉得「她记得」的东西。所以这里是**按年龄分桶 + 按 B 排序**，
不是按话题查。

要加检索的话，得先想清楚按什么排，别退回到向量相似度。

### 想起的流水账

「她这句话是从哪句旧事想起来的」由模型判断，不做关键词统计。

她说完一轮之后，后台把**这一轮真的摆在她眼前的旧话**（旧事快照里那几句，全部带上，
不设上限 —— 和快照、历史一个路数）连同她刚说的话，发给一次独立请求。模型只回一个编号；
回 0、答非所问、接口报错，都算这一轮没想起来，不记。

**只认快照里那几句**：没给她看过的，再像也不算想起 —— 判断的是「她用了记忆里的东西」，
不是「两句话意思像」。候选放在请求最前面（一天之内不变），她刚说的两句放最后：
固定的大块在前，那一段就能吃到前缀缓存。

命中了就追加一行，记的是**时间和那句话**，不是次数；聚合成「被想起 N 次」会把
「哪天、因为什么想起来的」压掉，而后者才是要看的：

```json
{"ts":   "2026-11-06T08:45:07+08:00",   // 想起来的时间
 "text": "想不想听 uid24 唱歌",            // 想起来的是哪句话
 "at":   "2026-11-05T21:44:12+08:00",   // 那句话原来的时间
 "uid":  "00",                           // 这句话是谁说的
 "id":   "a1b2c3d4e5f6",                // 旧话所在的轮次
 "from": "9f8e7d6c5b4a",                // 想起时的那一轮
 "kind": "model"}
```

**一次想起有余温。** 同一句话在 `recall_dedupe_minutes`（默认 30 分钟）之内只记第一次：
接下来那几轮还在说同一件事，是上一次想起的延续，不是又想起一次。窗口从**记下来的那一次**
开始算，不从被压掉的那次算 —— 否则每 29 分钟提一次，就永远记不上第二次了。
窗口状态在启动时从 `recall.jsonl` 读回来，重启不清零。

还有一条兜底：如果对方这一轮几乎原样又把同一句说了一遍，那算接话，不算想起 ——
提示词里写了这条，模型在两句一模一样时还是会答错，代码里再拦一次（`recall.is_echo`）。

只追加，永不改写；要统计自己数行。看最近三十条：

```
python -m app.recall          最近 30 条
python -m app.recall 100      最近 100 条
```

提示词在 `系统提示词/独立想起/想起.md`（`## 系统` + `## 标准` 两段），改字不用动代码；
判断逻辑在 `app/recall.py` 的 `RecallJudge`。判断是异步的，不挡回复。

补跑历史（按对话自己的时间戳逐轮回放，同一套切分和窗口）：

```
python tools/recall_backfill.py                  全跑
python tools/recall_backfill.py --limit 20 --dry 先试 20 轮，不写盘
python tools/recall_backfill.py --since 2026-11-05
```

重跑不会重复写：已经记过的（旧话, 想起轮）会跳过。

关掉：`config.json` 的 `"recall_judge": false`，或者把 `想起.md` 删掉。

## 她看到什么

system 末尾固定带一行当前时间：

```
## 现在
今天是 2026-11-02（星期一），现在是 19:56:31。
```

快照里的每一条都带完整时间。整段按时间正序排：最老的一桶在前，桶内也是老的在前，
所以读完最后一条离「历史」最近，接得上：

```markdown
## 往前想起来的一些事
### 最近一周
[2026-10-31 18:59:23]（3 天前）uid28：你的创造者跟我说要把你删了
[2026-10-31 18:59:23]（3 天前）空：（安静了一会儿，没有慌）嗯。
```

历史里你说的每一条也带时间：

```
2026-11-03 00:12:42 uid00：摸摸头
```

这样她才能说出「三天前你说过一次」，也分得清随口一句和郑重说过的事。

## 位置

她知道**自己**大概在哪个城市。system 末尾会多一段：

```
## 你在哪
你这台机器接入网络的 IP 地址在 江西 南昌。这就是**你实际在的位置**——不是大概，也不是打个比方。
跟你说话的那个人在哪，你不知道。他没在话里说过，你就不知道，别猜。
```

做法：每 30 分钟（`geo_ttl`）后台查一次网络出口，存成城市名。

**这是她所在机器的位置，不是对方的位置。** 措辞必须写「你在哪」——QQ 官方接口
根本不给你发送者的 IP，写成「他在哪」就会误导她。

- **不给模型看 IP。** IP 对她就是个字符串，还会被念出来、被存进记忆
- 第一次启动最多等 4 秒拿一次结果，通常 0.5 秒内就有；之后走缓存（实测第二次构造 0.001 秒）
- 查不到就不写这一段，不影响对话

> 位置是 IP 库猜的，VPN、流量卡、运营商 NAT 都可能偏。
> 提示词里没写「这可能不准」——写了她会反复打折扣。
> 真要精确，得靠她自己说。

关掉：`config.json` 里 `"geo": false`。

## 上网查

她能用 `web_search` 自己上网查东西。**本机直接抓 Bing**，不需要任何 API key、不花钱。

```
查询词 → https://www.bing.com/search?q=…
      → 解析 <li class="b_algo"> → 标题 / 摘要 / 域名 / 「3 小时之前」
      → 只把前 5 条摘要给她
```

**触发靠提示词，不靠关键词。** 「会变的事」才查：

| 查 | 不查 |
|---|---|
| 天气、新闻、比分、价格、汇率 | 常识、定义、道理 |
| 软件新版本、谁最近干了什么 | 问她本人的事（「你累不累」） |

实测触发率 6/6：天气、汇率、球赛、模型版本都会查，问「你叫什么」不查。

**硬约束在代码里**（提示词是软的）：

```python
MIN_GAP = 1.0              # 两次请求至少隔 1 秒
search_per_turn = 2        # 一轮最多查两次
search_k = 5               # 每次最多五条
MAX_SNIPPET = 140          # 每条摘要截断
```

超了就直接回「这一轮不能再查了」，让她接着往下说。

**她说的话是纯文本。** 提示词里禁止 Markdown（`**加粗**`、`#`、`-` 列表），
因为 QQ 和网页都按纯文渲染，星号会原样显出来。

### 打开页面

摘要里常常没有具体数字，所以要打开正文。**由她自己挑哪一条**：

```json
fetch_page(index: 1)                   或
fetch_page(domain: "weather.com.cn")
```

只写主域也能命中（`weather.com.cn` → `www.weather.com.cn`）。查不到时会把可选的域名列出来：

```
（没有这一条。可以打开的是：1.weather.com.cn、2.tianqi.com、3.nmc.cn）
```

实测 4/4 会打开，而且会挑对：查天气开 `nmc.cn` 或 `weather.com.cn`，查汇率开 `shishihuilv.com`。

```
> 北京今天多少度
  工具: ['查：北京 天气', '打开：nmc.cn', '打开：weather.com.cn']
  空：北京今天 18 到 5℃，白天还行，早晚差得多。
```

**工具调用支持多轮**（`tool_rounds = 3`）：先搜 → 再打开 → 再说。

> ⚠️ 每一轮都必须把 `tools` 一起发过去。漏了的话模型想调第二个工具时无处可发，
> 只能把调用格式当正文吐出来（见过 `<｜｜DSML｜｜ invoke>`）。这个坑踩过。

工具轮用低温度（`tool_temperature = 0.6`）；只有连续调满 `tool_rounds`（3 轮）之后的
那次收尾才用 `temperature`。所以**日常回复实际都跑在 0.6 上**——想改语气，动的是
`tool_temperature`，不是 `temperature`。

按序号/域名而不是 URL —— 模型编地址的概率远高于编序号，而且可能摸到内网接口。

抓页面有防护：只允许 `http/https`，解析后的 IP 落在内网/回环/保留段就拒绝。
**每一跳都查** —— 302 跳到内网也会被拒。

关掉：`config.json` 里 `"search": false`。关掉之后 `web_search` / `fetch_page`
这两个工具也不会再发给她，免得她反复调用、白烧轮次；`relay_message` 和空闲轮的 `send_qq_message` 不受影响。


## 主动发消息

发消息的工具只有两个：

- `relay_message(target, text)`：正常对话里用。你让她给名单里的某个人带话、转述、问一句时，她调这个。
- `send_qq_message(target, text)`：只在空闲轮出现。没有人在跟她说话时，她自己想找某个人才用；正常对话里不提供这个工具。

如果一句话明显是「你去告诉她 / 帮我跟 X 说 / 转告 X / 去问问她」这类，并且对象是名单里唯一的人，第一轮会直接强制调用 `relay_message`，不让她只在回复里说“发了”。代词（她/他）按最近 6 轮里唯一提到的名单人解析；如果提到好几个人，就不强制，避免发错。

`proactive` 是内部字段名，中文就是「主动发起」，不是人名；模型看到的历史里不会出现这个词。

- 目标只写 uid（比如 `30` / `uid30`），从 `accounts.json` 里找，必须已经绑定 openid；不接受名字或模型编 openid；
- 当前正在说话的人不能作为目标；
- 同一个目标 60 秒内最多一条；
- 发出去的内容会记进目标那个人的 chatlog：一条 `role=assistant`、`proactive=true`、`target_uid=…` 的事件，不伪造用户消息；
- 历史里按 `event_ts` 和普通对话交错排序，模型看到的是带目标名字的 `（我主动发给 uid23 的）…`；记忆共享，所有人都能看到；
- 目标回复后，单独给这条主动消息打分（0.1～0.9）；达到门槛后进旧事快照的「你主动找过别人的话」一栏；
- 如果这条主动消息进了快照，目标回复的那一轮不再单独进快照；
- 对方一直不回就不打分，只留最近历史；
- 只有配置了 `qqbot/config.json` 的 appid/secret 才能发。

每次工具调用都会写 `data/proactive.jsonl`：谁、发给谁、成功还是失败、错误原因。

qqbot 控制台也会跟着打一行：成功是 `[SEND] 主动 → 名字：内容`，失败是 `[WARN] 主动失败 → 名字：原因`，不用去翻 jsonl。

这是主动消息，不受被动回复的 `msg_id` 限制；但 QQ 官方对主动 C2C 有权限和额度，没开就会返回错误。

## 空闲时间

08:00–23:00 之间，服务端每隔随机 **40–80 分钟**给她一次自己的时间。

这一轮：

- 提示词是 `空闲/空闲.md`；
- 只给 `send_qq_message` 工具；
- 可以主动找名单里的一个人发一句，也可以什么都不做；（后面可以加上其他的功能，比如画画（调用文生图模型），刷视频，写日记，看动漫，看新闻，唱歌（tts））
- 不写 chatlog、不打分；
- 有人发消息进来就取消这一轮，并在回复那个人时带一句「本来想自己待一会儿，被打断了」。

计时器每个循环重新抽 40–80，不固定。

## 账号

只有管理员能进「管理」面板（右上角）。面板里可以：查看所有账号 → 点进某个账号 →
改关系 / 改密码 / 设管理员 / 删除；也可以新建账号、改自己的密码；
「记忆分桶」在同一个抽屉里（改七个桶的天数和名额）。

每个账号除了 uid / 名字 / 角色，还有一个 **「和你的关系」**（同学 / 朋友 / 网友…）。
这个字段会进 system prompt。**所有人看到的是同一份名单**（代码不按角色裁剪）：

```
## 正在和你说话的人
张三（uid00） —— 你的创造者。
## 你认识的人
（破折号后面写的关系，都是他们和 uid00 的关系，不是和你的关系。
你和他们之间是什么关系，你自己看。）
李四（uid28） —— 张三（uid00）的网友
王五（uid23） —— 张三（uid00）的同学
```

名单是每轮直接写进上下文的，没有单独的「查名单」工具。
她说不说，不看名单给不给，看 `提示_规则.md` 的「人物名单」段。

但她**不会见人就说**。`系统提示词/对话本体/提示_规则.md` 的「人物名单」段把问题拆成两半：

- **别人的事**：看听者和被提的人各自离 uid00 多近，再看听者认不认识被提的人。
- **uid00 的私事**：看他标了没有、跟谁说、事情多重。

实测：uid23 问「你还认识别的人吗」→「认识几个。」；
你问「你都认识谁」→「你，还有 uid23。」

```
python -m app.accounts list
python -m app.accounts add --uid 23 --name 名字 --relation 同学
python -m app.accounts relation --uid 23 --relation 朋友
python -m app.accounts passwd --uid 00
python -m app.accounts role --uid 23 --role admin
python -m app.accounts remove --uid 23
```

在程序根目录执行。第一次启动如果没有 `accounts.json`，会自动建 `uid00`（管理员）
并在黑窗口打印一次随机密码。

## 接 QQ 官方机器人

QQ 官方机器人（QQ 开放平台）**拿不到 QQ 号**，只给 `openid`——每个用户对每个机器人
一个独立 ID，同一个真人在不同机器人下 openid 不同。所以账号绑的是 `openid`：

```json
{"uid": "23", "name": "名字", "openid": "A1B2C3D4E5...", "relation": "同学"}
```

如果想跨应用识别同一个人，还可以绑 `union_openid`（官方字段，可能为空）；
查人的时候先比 `openid`，再比 `union_openid`。

### 事件里从哪拿 openid

单聊消息事件 `C2C_MESSAGE_CREATE` 的 `author.user_openid` 就是它：

```json
{
  "id": "ROBOT1.0_xxx",
  "author": {"user_openid": "A1B2C3D4E5...", "username": ""},
  "content": "今天好累",
  "message_type": 0
}
```

群聊事件即使收到也会被忽略；这个桥只处理单聊 `C2C_MESSAGE_CREATE`。

### 转发给她

```
POST http://127.0.0.1:8765/api/bot/chat
Content-Type: application/json

{
  "openid": "A1B2C3D4E5...",
  "text": "今天好累",
  "qq": {
    "msg_id": "ROBOT1.0_xxx",
    "msg_idx": "REFIDX_xxx",
    "ref_idx": ""
  }
}
```

返回：

```json
{"uid": "23", "name": "名字", "reply": "嗯。\n摸摸头。", "turn_id": "a1b2c3d4e5f6"}
```

`turn_id` 是这一轮在本地 chatlog 里的 id。qqbot 发完 QQ 消息后，还会调
`POST /api/bot/sent` 把 QQ 返回的 `id` / `ext_info.ref_idx` 补进聊天记录。

没绑定的 openid 返回 404。

### 本地 chatlog 里的两个 id

收到 QQ 消息时，chatlog 的用户行会同时写两个 id：

```json
{
  "id": "a1b2c3d4e5f6",
  "qq": {"msg_id": "ROBOT1.0_xxx", "msg_idx": "REFIDX_xxx", "ref_idx": ""},
  "uid": "23",
  "role": "user",
  "text": "今天好累"
}
```

- `id`：本地随机 id，一轮对话的主键；
- `qq.msg_id` / `qq.msg_idx`：QQ 那边的消息 id / 引用索引。

她回完消息后，qqbot 调 `/api/bot/sent` 再补一条 `role: "qq_sent"` 的元数据：

```json
{
  "role": "qq_sent",
  "turn_id": "a1b2c3d4e5f6",
  "items": [
    {"id": "ROBOT1.0_yyy", "ref_idx": "REFIDX_yyy", "seq": 1, "text": "嗯。"}
  ]
}
```

引用时 qqbot 把 `ref_msg_idx` 发给 `/api/bot/lookup`，服务端按
`qq.msg_idx` 或 `qq_sent.items[].ref_idx` 精确查本地 chatlog，不再靠猜文本。
撤回仍然用发消息返回的 `id`，它也已经记在 chatlog 的 `qq_sent` 和
`qqbot/state.json` 的 `sent` 里。

机器人不在同一台机器上时，在 `config.json` 设 `bot_token`，请求带 `X-Bot-Token: <token>`。

> 机器人那一层在 `qqbot/` 里（token、WebSocket、发消息）；N-01 只负责
> 「给我 openid 和一句话，我给你回复」。
> 官方文档：[获取访问凭证](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/access-token.html)、
> [单聊消息事件](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/c2c_message_create.html)

### 命令行绑定

```
python -m app.accounts add --uid 23 --name 名字 --relation 同学 --openid A1B2C3D4E5...
python -m app.accounts openid --uid 23 --openid A1B2C3D4E5...
python -m app.accounts list
```

## 跑 QQ 机器人（qqbot/）

`qqbot/` 是一个独立的小程序，负责「收 QQ 消息 → 转给 N-01 → 把回复发回去」。
除了 `qqbot/vendor` 里的 SILK 解码器（`silk-python`），不依赖第三方库。

```
qqbot/
  main.py      token 管理、连网关、收事件、转发、回消息
  ws.py        最小 WebSocket 客户端（RFC 6455）
  vendor/      silk-python（QQ 语音解码）
  config.json  AppID / Secret / 转发地址
  state.json   去重 + 已发消息 id/ref + 最近收到的消息（自动生成）
```

**两个进程都要开着**：`启动.bat` 会一起起；手动的话先 `python run.py`（8765），再 `python qqbot\main.py`。

### 日志

统一格式：

```
[19:42:15] [EVENT] C2C_MESSAGE_CREATE openid=1A2B3C4D… text='' atts=1(voice)
[19:42:15] [MEDIA] 语音 5KB / 3.2s → data/media/2026-11/50a0306634e5.wav
[19:42:15] [MSG  ] 单聊 1A2B3C4D…：（语音）
[19:43:02] [REPLY] 回 1 段 / 29 字：'（愣了一下）\n\n听不到欸。…'
```

- `INFO / EVENT / MEDIA / MSG / REPLY / WARN / ERROR / DEBUG`，8 个级别左对齐；
- 事件默认只打关键字段，不把整包 JSON（含带签名的 URL）倒出来；
- 想看原始事件 / op 消息：启动 qqbot 前设 `N01_DEBUG=1`。

### 配置

在 `qqbot/config.json` 填：

```json
{
  "appid": "你的 AppID",
  "secret": "你的 ClientSecret",
  "api_base": "https://api.bot.qq.com",
  "forward_url": "http://127.0.0.1:8765/api/bot/chat",
  "bot_token": "",
  "intents": 33554432,
  "quote_reply": false,
  "recall_command": true
}
```

`intents` 33554432 = `1 << 25`。官方把单聊和群聊事件放在同一个 intent；桥只处理单聊。

- `quote_reply`：默认 `false`，回复就是普通消息；设成 `true` 才会在第一条带 `message_reference` 引用你当前这条。引用失败会自动改发普通消息。
- `recall_command`：允许在 QQ 里发 `/撤回`，撤回她在这个私聊里最后发的一条。

### 启动

```
python qqbot\main.py
```

看到 `已 identify` 就成了。控制台会打印每条消息和回复。

### 它做了什么

```
AppID+Secret → access_token（7200 秒，提前 60 秒续）
            → GET /gateway/bot 拿 wss 地址
            → identify（intent 1<<25）
            → 收 C2C_MESSAGE_CREATE（群聊事件忽略）
            → 按 msg_id + msg_idx 去重（官方会重复推送）
            → 解析 message_scene.ext 的 ref_msg_idx
            → POST /api/bot/lookup 按 QQ id 去本地 chatlog 找引用原文
            → 转发给 N-01，拿 reply + turn_id
            → /v2/users/{openid}/messages 发回去（带 msg_id、msg_seq；
              quote_reply=true 时第一条才带 message_reference）
            → POST /api/bot/sent 把发消息返回的 id / ref_idx 补进 chatlog
```

长回复按 1200 字切段，每段 `msg_seq` 递增；官方单聊被动回复最多 4 段，
超出的截断并加「…」。`id` 用于撤回，`ext_info.ref_idx` 用来认出对方引用的是她哪条消息；
两边都记在 `qqbot/state.json` 的 `sent` 和本地 chatlog 的 `qq_sent` 里。

所有 QQ 私聊现在**全局串行**：按消息到达顺序一轮一轮处理，不同人也不会同时回。

同一个人连发两条、第一条还没回完时：新消息会取消旧轮的**生成**，但**不会打断 Omni 转述**——旧轮先把转述/抽帧做完，再写一条 `interrupted: true` 的记录（`[视频] 描述（原话）` / `[语音] …`），然后结束。新消息只回复一次，下一轮历史里能看到旧视频/音频的描述，不会「不知道前面发了什么」。

interrupted 因此有三个来源：同一个人连发时被新消息顶掉、空闲轮被用户消息打断、qqbot 在转发前主动调用 `/api/bot/interrupted` 补记。

网页端同一账号也走这套：新请求取消旧一轮的生成，旧轮转述做完后落一条 interrupted；同一个标签页因为 `busy` 本来就发不出第二条。

网页端和 QQ 共用一把全局对话锁：所有对话模型（图片转述、Omni、DeepSeek 生成）严格串行，一轮里的上传 → 转述 → 抽帧 → 生成 → 落盘一步一步走。异步打分不在这把锁里，照常后台跑。

### 引用/回复

消息事件里的 `message_scene.ext.ref_msg_idx` 指向被引用/回复的那条消息。
桥按这个顺序找原文：

1. `/api/bot/lookup` 按 `ref_msg_idx` 在本地 chatlog 里精确查：
   用户行的 `qq.msg_idx`，或 `qq_sent` 元数据里的 `ref_idx` / `id`；
2. 查不到再退回当前事件的 `msg_elements`；
3. 再查 `state["sent"]` / `state["messages"]`（旧记录、服务端还没落盘的情况）。

找到后在转发正文前面加一行，例如：

```text
[对方引用了你之前说的（2026-11-03 14:02）：「……」]
```

时间用本地 chatlog 里那一轮的 `ts`；引用她自己的回复时用 `reply_ts`。
旧记录没有时间时，时间那一段会省略。
也可能是“自己之前说的”或“「小明」之前说的”；原文没找到时只写“原文没找到”。
`msg_elements` 里的图片、语音、文件、卡片会压成 `[图片]`、`[语音：识别文字]`、`[文件：名字]`、`[卡片：标题]`。

### QQ 语音

QQ 语音附件是 SILK（开头 `#!SILK_V3`）。桥会下载它，用 `qqbot/vendor` 里的
`silk-python` 解成 24k 单声道 wav，再走 `/api/upload` → `audio_path`，最后由
Omni 按 `[语音]` 写描述——和网页发音频是同一条链路。

- 解不了 / 不是 SILK：退回 QQ 自带的 `asr_refer_text`，正文变成 `[语音：识别文字]`，不会整条丢；
- `qqbot/vendor` 是 `pip install --target` 装的，不影响系统 Python；
- 语音同样受「同一个人新消息会等转写做完」的保护，不会把描述顶掉。

### 第一次怎么绑 openid

机器人第一次收到某人消息时，那个人的 `openid` 还没绑账号，N-01 会返回 404，
机器人回一句「（她好像没在。等一下再试。）」。

去管理面板把这个 openid 填进对应账号，再让他发一条就行。openid 在机器人控制台的日志里能看到。

### 没有扫码这一步

官方机器人不需要扫码。扫码只在「登录开放平台后台」和「把机器人拉进群」时用。
想扫码登录一个真实 QQ 号来当机器人，那是协议端（NapCat 之类），是另一条路。

## 前端

界面只碰三个接口，换 React / Vue 时 `app/server.py` 不用动：

```
POST /api/chat     SSE 流
GET  /api/history  只返回当前登录 uid 的对话
GET  /api/stats
```

管理面板另外用 `/api/admin/*`（账号、openid、关系、密码、记忆分桶 `GET/POST /api/admin/bands`），普通人用不到。

`app.engine.Engine` 是唯一入口，不碰 stdin/stdout：

```python
from app.config import Config
from app.engine import Engine
from app.llm import DeepSeekClient
from app.paths import BASE
from app.store import Store

cfg = Config(BASE / "config.json")
engine = Engine(cfg, Store(BASE), DeepSeekClient(cfg.api_key_value(), cfg.base_url, cfg.model))

for chunk in engine.chat_stream("今天好累", uid="00"):
    send_to_websocket(chunk)
```

## 调参

| 想让她…         | 改哪里                                                                 |
| ------------ | ------------------------------------------------------------------- |
| 记得更多旧事       | `ctx_days`（代码默认 3，现在配 2；调大 = 更多话进历史、快照里就少了）                         |
| 快照留多少 / 怎么分桶 | 管理 → **记忆分桶**（也可以直接改 `ctx_bands`），保存即生效，不用重启                        |
| 遗忘线          | `ctx_min_b`（默认 null 不设；`-12` 只挡最极端的旧琐事）                             |
| 每条旧事截多长      | `ctx_line_chars`（0 = 不截断，整条都进）                                      |
| 语气更稳         | `tool_temperature`（默认 0.6，日常回复实际用的就是它）                              |
| 不带示例         | `config.json` 的 `inject_examples` 改 false（省 533 tokens/轮）           |
| 历史里多带几张原图    | `history_media_limit`（4 → 10，-1 不限）                                 |
| 每轮历史最多几张     | `history_media_images`（-1 不限；0 表示这一轮不带图）                            |
| 历史图片总预算      | `history_media_bytes`（默认 30MB；-1 不限）                                |
| 快照附图总预算      | `snapshot_media_bytes`（默认 10MB；超了从最旧的开始不发原图）                        |
| 打分温度阶梯       | `score_temps`（默认 `[0.2, 0.5, 0.7]`）                                 |
| 打分温度权重       | `score_weights`（默认 `[2, 1, 1]`）                                     |
| 打分等几轮再打      | `score_delay_turns`（默认 4）                                           |
| 后面没新话时等多久    | `score_delay_seconds`（默认 1800 秒；到点就打）                               |
| 每个温度打几次      | `score_samples_per_temp`（默认 1）                                      |
| 复评最近几轮       | `score_review_turns`（默认 10）                                         |
| 关掉复评         | `score_review_enabled`（默认 true）                                     |
| 复评旧/新权重      | `score_revise_old_weight` / `score_revise_new_weight`（默认 0.7 / 0.3） |
| 复评单次最多移动     | `score_revise_max_step`（默认 0.2，即一档）                                 |
| 关掉想起判断       | `recall_judge`（默认 true；也可以删掉 `独立想起/想起.md`）                          |
| 想起判断看几句旧事    | `recall_candidates`（默认 0 = 快照里全带上，不设上限）                             |
| 想起判断的温度      | `recall_temperature`（默认 0.2）                                        |
| 同一句多久算一次     | `recall_dedupe_minutes`（默认 30 分钟；0 = 不去重，每次都记）                      |




---

## 语音（她会“说”出来）

她平时打字。偶尔想用声音说话时，会在正文最前面写 `[语音]`，
这一条就会合成成语音发出去：网页里是一个播放器，QQ 里是一条语音消息。

`tts_provider` 选后端：

| provider | 是什么 | 要什么 |
|---|---|---|
| `dashscope` | 云端 `qwen-audio-3.1-tts-flash` | 百炼 key + 业务空间 ID + 音色 ID；不用显卡，不下载模型 |
| `qwen3` | 本地 Faster Qwen3-TTS（1.7B Base） | `tts/qwen3` 那套模型（二十多 GB）+ 显卡 |

### 云端（推荐）

业务空间 ID 和音色 ID 可以在网页「初始化 / 接口与 QQ 机器人设置」里填，
**填了音色就等于打开语音**；也可以直接写 `config.json`：

```json
"tts_enabled": true,
"tts_provider": "dashscope",
"tts_model": "qwen-audio-3.1-tts-flash",
"tts_voice": "qwen-audio-3.1-tts-flash-xxxx",
"call_workspace_id": "ws-xxxx",
"tts_api_key": ""
```

- `tts_api_key` 留空就依次退回 `omni_api_key`、`call_api_key`——网页里填过 Omni 的百炼 key，就不用再填；
- `call_workspace_id` 是百炼控制台的「业务空间 ID」。复刻音色必须在业务空间域名上合成，所以这一项不能少；
- `tts_voice` 是复刻出来的音色 ID（百炼控制台 → 音色复刻）；
- 合成结果是 wav，落盘前用 ffmpeg 转 mp3（便携版自带 ffmpeg）。

### 本地 Qwen3

```json
"tts_enabled": true,
"tts_provider": "qwen3",
"tts_qwen_home": "tts/qwen3",
"tts_qwen_model": "checkpoints/qwen3tts-1.7b-base",
"tts_qwen_port": 9881,
"tts_ref_audio": "data/voice/_ref/orig_19s.wav",
"tts_ref_text": "那段音频的原话，一个字都不能差",
"tts_language": "Chinese"
```

- 模型放 `tts/qwen3/`（自带 python + 权重，二十多 GB，不入库）；
- `tts_ref_audio` 是音色参考，3～10 秒、干净、有情绪起伏；
- 服务由 `tts_launcher.py` 跟着 `run.py` 一起拉起，关掉 N-01 它也跟着关；
- 第一次加载要 30～60 秒，期间发语音会退回文字。

合成结果在 `data/voice/YYYY-MM/`，同一句话只合成一次（按内容 + 音色 + 语速取 hash）。
`GET /api/tts/status` 能看到当前后端和开关。

## 画画（可选）

她自己决定要不要画：回复里带 `[画画:画什么]`，这一轮就多一张图
（火山方舟 Seedream，同步接口，一般 5～15 秒）。

Key 在网页的「初始化」或「接口与 QQ 机器人设置」里填，**填了就等于打开**；
也可以直接写 `config.json`：

```json
"draw_enabled": true,
"draw_api_key": "ark-...",
"draw_model": "doubao-seedream-5-0-flash-260915",
"draw_size": "2048x2048"
```

- 同一句描述只画一次（按 hash 缓存），省点钱；
- 图落在 `drawings/`，历史里点得开；
- `draw_prefix` / `draw_negative` 是画风提示词，在 `config.json` 里调。

## 换一台电脑

### 能直接搬的

`N01/` 整个文件夹拷过去就行。里面 **没有一个绝对路径**，路径全按“相对项目根目录”解：

- 代码、提示词、聊天记录、分数、表情包
- `config.json`（含密钥）、`qqbot/config.json`
- 语音：`tts/`（模型按需下载）、`data/voice/`

搬之前先跑一次自检：

```bash
cd N01
python tools/check_env.py
```

它会逐项告诉你缺什么：Python、ffmpeg、密钥、显卡、SILK、语音服务、音色文件。

### 有前提的

| 项 | 限制 |
|---|---|
| **系统** | 主要面向 Windows。`pysilk` 的 `.pyd` 是 Windows 二进制 |
| **显卡** | 只有本地 TTS 需要显卡；云端 TTS 不用 |
| **ffmpeg** | 新机器要装，`silk` 转换和音频压缩都靠它 |
| **磁盘** | 代码很小；只有本地 TTS 的 `tts/` 占十几 GB，云端 TTS 不占 |

### 换到 Linux / macOS

代码能跑（`run.py`、`qqbot`），但两样要重装：

1. **Qwen3-TTS**：不要直接拷 `tts/` 里的运行时，按官方说明重装依赖，再把权重目录拷过去
2. **pysilk**：`pip install silk-python`（要能编译）

`tts_launcher.py` 会优先用 `tts/` 里自带的 Python，找不到就用当前 Python —— 前提是那台机器装好了 TTS 的依赖。

## 参与

欢迎 issue / PR，先看 [CONTRIBUTING.md](CONTRIBUTING.md)。这是个人长期实验，不是框架，接口可能会改。

## 安全

`config.json`、`accounts.json`、`qqbot/config.json`、`data/` 都在 `.gitignore` 里。
**不要把任何 key、账号或聊天记录提交进仓库。** 详见 [SECURITY.md](SECURITY.md)。

## 许可证

[MIT](LICENSE)。提示词与人设文本同样以 MIT 发布；`stickers/` 里的表情包图片（版权原因）不在仓库内。
