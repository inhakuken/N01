# 多模态与记忆：现状 / 待办

> 最后更新：2026-11-24。这份文档记录**已经落地的决定**和**还没做的坑**，避免以后重新踩。

---

## 0. 一句话现状

图片、视频、语音都能**存进记忆库**（base64），图片和视频有**自己的向量**，和文本向量放在**同一张 `vectors` 表**里；召回时一个池子混排，重排用多模态模型。语音没有音频向量，但 QQ 官方附件里自带 `asr_refer_text`（腾讯 ASR 结果），直接当文字用：进正文、进 caption、算文本向量，所以语音**既能被读懂、也能被检索**。

---

## 1. 数据结构（先看懂这个）

```sql
dialogs(id, user_text, reply_text, user_name, assistant_name,
        happened_at, importance, times, day, created_at)

attachments(msg_id PK, day, happened_at, kind, mime, b64,
            width, height, duration_ms, caption, created_at)

vectors(id, kind, owner_id, day, happened_at, vec)      -- kind: text|image|voice|video
```

- **向量只有这一张表**，不分模态。`owner_id` 指回 `dialogs.id`（文本）或 `attachments.msg_id`（附件）。
- `dialogs.vec`、`attachments.vec` 两列已经删掉（`ALTER TABLE DROP COLUMN`）。
- `caption` 列留着但**还是空的**，见 P1。

---

## 1.5 对话模型能吃什么（2026-11-24 实测）

`MiniMax-M3.1-Flash` @ `api.minimaxi.com/v1`：

| 输入 | 是否生效 | 证据 |
| --- | --- | --- |
| 文本 | ✅ | — |
| **图片** | ✅ | 64×64 纯红图 → 答「红色」，`prompt_tokens` 205→229 |
| **视频** | ✅ | 公网 mp4 → 正确描述画面，`prompt_tokens` 1749 |
| **音频** | ❌ | 五种写法（data URL / 裸 base64 / audio_url / mp3 / type=audio）全部 HTTP 200，`prompt_tokens` **恒定 220**，模型答「没收到音频」 |

**音频没有报错，是静默丢弃**——所以那条"400 剥附件重试"的兜底永远触发不了，日志里一条痕迹都没有。各家聚合站对这个模型的标注互相矛盾（有的写支持音频输入），以这里为准。

结论：**对话模型感知不到音频本身**，我们也不再发送 `input_audio`（每条语音原本白传 283KB）。

**语音转文字用 QQ 官方给的**：语音附件带 `asr_refer_text`（腾讯自带 ASR，免费、即时、比自建准），还有 `voice_wav_url`（转好的 WAV 地址）。所以不需要再调 omni/paraformer —— 之前接的 `qwen3.5-omni-flash` 已拆除。代价是没有语气信息（QQ 只给纯文本）。

---

## 2. 写入链路

| 事件 | 落点 |
| --- | --- |
| 04:00 结算 | 打分 → `dialogs` 一行 + `vectors` 一行（kind=text） |
| 收到图片 | `attachments`（base64）+ 后台算图向量 → `vectors`（kind=image） |
| 收到视频 | `attachments`（base64）+ 后台算视频向量 → `vectors`（kind=video） |
| 收到语音 | `attachments`（WAV base64）——**没有向量**，且**不再作为 input_audio 发给模型** |

附件入库在 `pipeline._ingest_attachment()`，向量在 `memory_bridge.add_attachment() → _attach_vector()`。

---

## 3. 读取链路

```
query ─► 检索式改写(LLM) ─► 多条检索式各算向量 ─┐
                                    │           ├─► RRF(向量 + 关键词) ─► 多模态重排 ─► min_rel ─► 450 字预算 ─► 相关记忆块
dialogs / attachments / vectors ────┘                                                        └─► 命中的图片连原图塞进 prompt
```

- 重排模型 `qwen3-vl-rerank` 能直接吃图片（`{"image": data_url}`），所以附件不再只喂「（发来一张图）」。
- 每次重排最多带 `rerank_max_images=6` 张图（接口上限 40，多了只是烧 token）。
- 命中的图片会作为 `image_url` part 附在尾部 user 消息上，数量由 `limits.max_recalled_images` 控制（`0`=关，负数=不限，现在 `-1`）。
- 视频**不喂给对话模型**（大、贵、且 QQ 链接会过期），只在记忆块里留一行。

---

## 4. 实测数据（2026-11-24）

**召回评测**（`tools/eval_recall.py`，12 条人工标注：8 文本 + 4 图片，跑了 4 次取范围）

```
[text]  n=8   hit@1=4~7/8   hit@5=7/8      MRR=0.67~0.88
[image] n=4   hit@1=0/4     hit@5=0~3/4    MRR=0.00~0.24
[全部]  n=12  hit@5=7~10/12 MRR=0.48~0.63
```

**波动很大**：检索式改写是一次 LLM 调用（temperature 0.2），同一句话每次改写出的检索式不同，图片命中数能在 0~3 之间跳。**别拿单次结果下结论**，至少要跑 3 次看区间。

- 文本较稳：hit@5 四次都是 7/8；`晚安啦` 那条是标注有歧义（库里有 6 条"晚安"）。
- **图片能进候选但选不准**：38 张同画风表情包在向量空间里挤成一团。

**延迟**（单轮，含 1.2s 去抖前的值）

| 阶段 | 命中图片 | 纯文本 |
| --- | --- | --- |
| 检索式改写 | 1.88s | 1.63s |
| 向量（串行 2~3 条） | 0.73s | 0.77s |
| 多模态重排 | 1.00s | 0.47s |
| 模型 | 2.35s | 2.03s |
| **单轮合计** | **6.1s** | **5.0s** |

---

## 5. 待办

### [ ] P1 · 图片 caption（收益最大）

**问题**：命中图片后，记忆块里只有「他：（发来一张图）」，模型必须自己看图；关键词路也搜不到图。

**做法**：入库时调一次 VL 模型（百炼 `qwen3-vl-plus` 之类），把描述写进 `attachments.caption`。`_candidates()` 已经优先用 caption 当文本，所以**不用改检索逻辑**。

**验证**：跑 `tools/eval_recall.py`，看 image 的 hit@1 / MRR 有没有从 0/4、0.00~0.24 提升。

### [x] P2 · 语音转文字（已完成 2026-11-24）

用 QQ 官方 `asr_refer_text`：`（语音）<转写>` 写进正文 → 同时当 `attachments.caption` → 算文本向量（kind=voice）→ 可检索、可打分。没给转写就只留「（发来一段语音）」占位。

试过但没采用：`qwen3.5-omni-flash`（百炼原生接口，能同时给转写和语气，1 秒/条）。不用它的原因：QQ 已经免费给了转写，没必要再花一次调用；代价是丢掉语气信息。

### [ ] P3 · 引用消息里的媒体被丢掉

**问题**：用户引用一张图问"那这张呢"，`inbound.quote` 只取 `attachments` 的类型标记，**不下载那张图**。

**落点**：`pipeline._process_inbound()` 的 quote 分支 + `gateway._flatten_elements()`（`attachments[].url` 已经带出来了）。

### [ ] P4 · 图片选不准

同画风表情包太多，hit@1 = 0/4。P1 做完先看效果；还不够就考虑按 `kind` 分别设阈值，或给图片单独一路 RRF（**先评测再动**，别凭单条查询下结论）。

### [ ] P5 · 模型吐空 = 整轮失败

`plan` 为空时直接 `raise RuntimeError("模型没有产出可发送内容")`，用户消息被标记 failed、对方收不到任何东西（2026-11-24 12:26 发生过一次）。改成"当作静默不回"或发一句兜底。

---

## 6. 已踩过的坑（别再踩）

| 坑 | 症状 | 状态 |
| --- | --- | --- |
| `MAX_EDGE` 从未定义 | 所有图片静默降级成"（图片）" | 已修（=1024） |
| 400 重试判断错了对象 | 纯图片 400 不重试，整轮失败 | 已修（看有无非文本 part） |
| 音频向量"看起来支持" | SDK 里 `audio` 字段合法，服务端返回 `audio is not supported yet` | 已确认，语音不算向量 |
| 音频输入"看起来支持" | 聚合站标注支持音频输入；实测五种写法 `prompt_tokens` 恒定，模型答「没收到音频」 | 已确认，停止发送 input_audio |
| 自己搭语音转写 | 先接了 `qwen3.5-omni-flash`，1 秒/条、还行 | 后来发现 QQ 附件自带 `asr_refer_text`，白花的调用费，已拆 |
| 视频 data URL 被拒 | 报 `video size should be [24KB, 50700KB]`——**是下限 24KB**，不是不支持 | 已确认，小视频跳过向量但照样入库 |
| 关掉改写做召回实验 | 改写关了以后图片排到第 46 名，我据此加了"附件专道"——**假病灶**，线上开着改写时图片能进 top-20 | 专道已撤，实验必须开改写 |
| memos 重排看不了图 | 两张图在它眼里是同一句「（发来一张图）」，同分 0.256 | 已换 `qwen3-vl-rerank`（正确图 0.831 / 干扰图 0.668） |
| pip 装不了 dashscope | 本机网络/轮子问题 | 改为直接走 HTTP 接口，不再依赖 SDK |

---

## 7. 怎么验证

```powershell
# 召回质量（会打真实 embedding / 重排接口）
.\.venv\Scripts\python.exe tools\eval_recall.py
```

**离线检查上下文里有没有附件 part**：临时 `Store` 里塞几条 `media_type="image"` 的消息，然后

```python
built = await ContextBuilder(store, lambda: cfg, llm=None, memory=mb).build(
    char, user, "这张呢", [media_part(jpeg_bytes, "image/jpeg")], logical=DAY)
assert [p["type"] for p in built.contents[-1]["content"]] == ["text", "image_url"]
```

---

## 8. 两条硬约束

1. **QQ 的链接会过期**：任何"以后还要用"的媒体都必须当场落到 `data/store` 或记忆库，不能只留 URL。
2. **向量分数只在同一次请求内可比**：`qwen3-vl-embedding` 的余弦、`qwen3-vl-rerank` 的 relevance_score 都不能跨请求/跨模型比较，别拿它们做全局阈值。
