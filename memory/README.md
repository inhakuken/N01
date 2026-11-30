# memory 模块

长期记忆库。SQLite 存对话，向量做语义召回，遗忘曲线做时间衰减；
每天离线精炼一次，向上沉淀成 L1 核心画像，向下拆成 L2 事实/偏好。
纯标准库实现，整个 `memory/` 目录拷走就能用。

## 目录

```text
memory/
├── __init__.py     对外导出
├── memory.py       主实现：SQLite、写入、召回、每日精炼落库
├── consolidate.py  精炼 Prompt、JSON 解析、校验与 L2 兜底打分
├── data/           默认库位置（只有不传 db_path 时才创建；宿主 app 不传这里）
└── README.md
```

运行时库一般放在程序数据目录。**宿主 app（ai-companion）实际用的是**：

```text
ai-companion/memory/data/1.db           # 由 app/memory_bridge.py 显式传绝对路径
```

所以项目里找不到 `角色A.db`：那是"独立使用本模块、且不传 db_path"时的默认命名
（`memory/data/<character>.db`）。宿主 app 传的是 `memory/data/<角色id>.db`，
比如角色 1 就是 `memory/data/1.db`——库跟着 memory/ 目录走，整个包拷走记忆也一起走。

## 快速开始

```python
from memory import Memory, format_block

mem = Memory(character="角色A")        # 独立用法：memory/data/角色A.db（宿主 app 传绝对路径，见上）

await mem.add(
    "晚上不知道吃啥", "要不整点炸鸡？",
    day="2026-11-16", importance=0.7,
    ts="2026-11-16T21:03:00+08:00",
    user_name="用户甲", assistant_name="角色A",
)

旧事 = await mem.recall_old()                    # 按年龄分桶，铺开
相关 = await mem.recall("上次那家店", context="…")  # 语义召回
print(format_block(旧事, "你心里记着的事："))
```

## 写入

### 一条一条写

```python
await mem.add(user_text, reply_text="", day="", importance=None,
              ts=None, user_name="", assistant_name="")
```

- `day` 省略时按逻辑日推算；
- `ts` 可以是 ISO 字符串或 epoch，省略用当前时间；
- 同一句 + 同一分钟重复写入会被唯一索引挡掉；
- `user_text` 少于 2 字直接丢弃。

### 一批消息写

```python
n = await mem.remember(day, messages, importance=0.6)
```

`messages` 是 `[{"role": "user"/"assistant", "content": str, "created_at": iso}]`，
内部按 user→assistant 配对。

### 打分与复评

打分由调用方完成，模块只提供提示词和解析：

```python
from memory import build_score_messages, parse_score

messages = build_score_messages(context=前文, target=这一轮, persona=人设, speaker=昵称)
score = parse_score(await llm(...))          # 0.1 / 0.3 / 0.5 / 0.7 / 0.9
```

后文改变意思时重新打分：

```python
from memory import build_rescore_messages, parse_rescore

raw = await llm(build_rescore_messages(turns=最近9轮, speaker=昵称))
for idx in parse_rescore(raw):               # "第3、7轮" → [3, 7]
    mem.set_score(轮次对应的 id, 新分数)
```

## 读取

### recall_old()：按年龄铺开

```python
rows = await mem.recall_old(max_chars=60, max_items=None, now=None)
```

7 个年龄桶，各取上限条数，按激活值排序。用于拼在系统提示词底部，按时间范围分节。

| 桶 | 天数范围 | 条数上限 |
| --- | --- | --- |
| 最近一周 | 0 ~ 7 | 20 |
| 一周到一个月 | 7 ~ 30 | 12 |
| 一个月到一年 | 30 ~ 365 | 28 |
| 一到五年 | 365 ~ 1825 | 20 |
| 五到十年 | 1825 ~ 3650 | 10 |
| 十到二十年 | 3650 ~ 7300 | 6 |
| 二十年以前 | 7300+ | 4 |

### recall()：按当前这句话召回

```python
rows = await mem.recall(query, context="", budget_tokens=None, max_items=None,
                        min_rel=None, max_chars=None, now=None)
```

完整流程：

```text
① 改写：chat_fn 把 query + 最近若干轮 → 1~3 条检索式 + 1~6 个关键词
② 向量路：每条检索式 embed 一次，各取 top 20（rrf_top）
③ 关键词路：关键词在 user_text 里做子串匹配，命中的进候选
④ RRF：Σ 1/(60 + 名次)，归一化成 sim
⑤ 重排（可选）：候选送 rerank_fn，按权重混进 sim
⑥ 排序：score = (1-β)·sim + β·sigmoid((B - 全库中位数)/τ)
⑦ 过滤：rel < min_rel 丢掉；与已选余弦 > 0.92 丢掉；超预算丢掉
⑧ 输出：最多 max_items 条，每条截到 max_chars
```

**激活值**（遗忘曲线）：

```text
d = D_MAX - (D_MAX - D_MIN) × importance
B = ln Σ (now - t + SMOOTH)^(-d)
```

`times` 记录每次“被想起”的时间，一次召回最多追加一次（1 小时内不重复）。

### 输出格式

```python
format_block(rows, header="你心里记着的事：", user_label="他", assistant_label="我")
```

```text
你心里记着的事：
- [2026-11-16 21:03] 用户甲：晚上不知道吃啥
  角色A：要不整点炸鸡？
```

多行内容会被压成一行，避免撑坏提示词结构。

## 每日离线精炼（L1 / L2）

每天结束后（比如凌晨）把当天全部对话交给旗舰模型，一次性整理成：

- **L1 核心画像**（`l1_profile`，常驻系统提示词，300–500 字，只有 1 条）；
  每一句话都不能省略主语（例如“他/角色A 会……”），不要出现“不要…”“可以…”这种无主语句。
- **每日日记**（`daily_summaries`，每天 50–100 字）；
- **待办型承诺**（`promises` 里 `kind='todo'`，有具体动作/期限，`pending / done / dropped`）；
- **关系型誓言**（`promises` 里 `kind='vow'`，长期有效、没有 due_date，`active / dropped`）；
- **L2 细分事实与偏好**（`l2_memories`，只存 `fact` / `preference`，不做向量）。

```python
from memory import build_consolidate_messages, parse_consolidate_result

async def llm_fn(system_prompt: str, user_prompt: str) -> str:
    return await 旗舰模型.complete(system_prompt, user_prompt)

stats = await mem.consolidate_day(
    "2026-11-27", llm_fn, user_name="用户甲", assistant_name="角色A")
# {"day": "2026-11-27", "added": 2, "updated": 1, "merged": 0,
#  "archived": 1, "auto_archived": 0, "promises_changed": 1,
#  "vows_changed": 0, "warnings": []}
```

当天没有任何对话时不会调用 LLM：

```python
{"skipped": True, "reason": "no_messages"}
```

流程：

```text
① 读当天 dialogs（按时间正序，带 ts / importance / user_text / reply_text）
② 读当前 L1 画像、pending 待办承诺、active 关系誓言、active L2 记忆
③ build_consolidate_messages() 拼 Prompt → llm_fn()
④ parse_consolidate_result() 剥 <think>、取 json 代码块 / 首尾 {} 解析
⑤ 一个 SQLite 事务落库：日记、L1、待办/誓言、L2 的 ADD/UPDATE/MERGE/ARCHIVE
⑥ 活跃 L2 超过 l2_max_active 时按 importance/热度从末尾自动归档
⑦ 带 due_date 的待办承诺过期后自动关成 done；关系誓言不会到期
```

解析失败会直接抛 `ValueError`（带原始输出），**一行都不会写库**。
模型给错 `target_id` / `source_ids`、缺字段等情况会跳过该条并记进
`warnings`，不会中断整个事务。

如果你要自己拼 Prompt，模块只提供原始数据和模板，不硬编码业务文案：

```python
mem.get_l1_profile()            # 当前 L1 文本，没有返回 ""
mem.get_pending_promises()      # 待办型承诺 [{id, content, due_date, created_day}, ...]
mem.get_relationship_vows()     # 关系型誓言 [{id, content, created_day}, ...]
mem.get_recent_summaries(5)     # 最近 5 天，按日期正序 [{day, content}]

messages = build_consolidate_messages(
    day="2026-11-27", dialogs=..., l1_profile=..., promises=..., vows=...,
    l2_memories=..., user_name="用户甲", assistant_name="角色A")
raw = await llm_fn(messages[0]["content"], messages[1]["content"])
data = parse_consolidate_result(raw)
```

### L2 纯重排召回

L2 不走向量、不调用 LLM 改写，只对最多 100 条 active 记忆做一次重排：

```python
rows = await mem.recall_l2("上海出差", max_items=2, min_rel=0.45)
print(format_l2_block(rows))
# 你想起的相关背景：
# - 2026-12-01 去上海出差

# 宿主已经有实时聊天上下文时，直接传进来（不传则自己查 dialogs）
rows = await mem.recall_l2(
    "几点的车",
    context="用户甲：我下周去上海出差\n角色A：好",
)
# context="" 表示明确不要上下文
```

- 配置了 `Memory(rerank=...)`（或直接赋 `mem._rerank`）时，会先把上下文拼到
  query 前面，再交给它拿归一化相关度；`context` 参数优先于 `l2_context_turns`，
  这样宿主可以用实时 `store.messages` 而不是等凌晨写入的 `dialogs`；
- 没配置时用字符 bigram Jaccard 兜底（按原句算），离线/单测也能跑；
- 过滤 `rel < min_rel` 后，再套用原 `recall()` 的加权公式排序：
  ```text
  score = (1 - β) · rel + β · sigmoid((B - 中位数) / τ)
  ```
  `rel` 是重排分（没配 rerank 时是 bigram Jaccard），`B` 是 L2 自己的激活值：
  创建日算一次、之后每次 `last_recalled_at` 按 `recall_count` 计入；
- 按 `score` 降序取前 `max_items` 条，分数相同时才比 `importance`；
- 命中后 `recall_count + 1`、`last_recalled_at = now`，1 小时内不重复累加。

重排器实际收到的 query 形如：

```text
最近对话：
用户甲：我下周去上海出差
角色A：好
用户甲：几点的车
角色A：早上八点
当前：几点的车
```

### 新增表

| 表 | 用途 |
| --- | --- |
| `l1_profile` | L1 核心画像，`CHECK(id = 1)`，永远只有 1 条 |
| `daily_summaries` | 每日日记，`day` 主键，重复整理当天幂等覆盖 |
| `promises` | `kind='todo'` 待办承诺（pending / done / dropped，有 due_date 会过期自动 done）或 `kind='vow'` 关系誓言（active / dropped，无 due_date） |
| `l2_memories` | L2 事实/偏好，`status` = active / archived，无 embedding |

全部用 `CREATE TABLE IF NOT EXISTS` 建在原来的同一个 `.db` 里，老库直接升级。

## 管理

```python
mem.list(limit=100)      # 最近写入的条目
mem.forget(id)           # 删一条
mem.count()              # 总条数
mem.stats()              # 条数、首末日期、库路径、版本
mem.close()
```

支持上下文管理器：

```python
with Memory(character="角色A") as mem:
    ...
```

## 构造参数

```python
Memory(
    db_path=None,        # None → memory/data/<角色>.db；相对路径按 memory/ 解析
    embed=None,          # async (text) -> list[float]；不传用字符 n-gram 兜底
    config=None,         # Config 实例
    character="char_1",  # 角色名，也用来生成库文件名
    chat=None,           # async (system, prompt) -> str，用于查询改写
    rerank=None,         # async (query, [text]) -> [score]，用于精排 / recall_l2
)
```

`rerank` 同时会赋给 `mem._rerank`；`recall_l2` 优先用它，没配就用 bigram 兜底。
运行时也可以直接替换 `mem._rerank`（改完不必重建 Memory）。

`embed` / `chat` / `rerank` 都不传时，模块仍然能跑：向量退化成字符哈希，
改写和重排直接跳过。这样单测和离线脚本不需要网络。

## 参数表（Config）

### 时间

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `tz_offset_hours` | 8.0 | 时区 |
| `day_start_hour` | 4 | 逻辑日从几点算起 |

### 向量与衰减

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `dims` | 1024 | 向量维度 |
| `d_max` / `d_min` | 0.6 / 0.2 | 遗忘速率上下界 |
| `smooth` | 60 | 防止除零的平滑项 |
| `tau` | 1.5 | 激活值转分数的温度 |
| `recall_beta` | 0.2 | 激活值在最终分里的权重 |

### 召回额度

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `recall_max_items` | 6 | 最终条数（宿主 app 里配成 3） |
| `recall_budget_tokens` | 450 | 总字数预算 |
| `recall_max_chars` | 80 | 单条截断 |
| `recall_min_rel` | 0.3 | 相关度阈值（宿主 app 里配成 0.45） |
| `dedupe_cosine` | 0.92 | 近重复丢弃线 |
| `block_max_chars` | 60 | `recall_old` 单条截断 |

### L2 每日精炼 / 召回

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `l2_max_active` | 100 | L2 活跃记忆硬上限，超出自动归档低分条目 |
| `l2_max_items` | 2 | `recall_l2` 单次最多返回条数 |
| `l2_min_rel` | 0.45 | `recall_l2` 相关度过滤阈值（宿主 app 里配成 0.8） |
| `l2_context_turns` | 2 | `recall_l2` 重排时补几轮当天对话（0 = 不带；外部传 `context` 时以外部为准） |

### 改写

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `rewrite_enabled` | True | 总开关 |
| `rewrite_max` | 3 | 检索式条数 |
| `rewrite_timeout` | 3.0 | 超时后退回原句 |
| `rewrite_skip_chars` | 4 | ≤N 字且无指代时**跳过改写**，直接用原句检索（省 0.5~1.3s） |
| `rewrite_context_chars` | 1200 | 前文截断 |
| `rewrite_context_turns` | 6 | 带几轮前文 |

跳过改写的判定（`_needs_rewrite`）：消息长度 ≤ `rewrite_skip_chars` **且**不含指代/时间指代词
（这/那/哪/谁/啥/他/她/它、上次/上回/之前/刚才/以前/记得/提过/说过/那次/那个/这个）时才跳。
阈值别调大：超过 4 字常带实词，要靠改写补出反义词（"复合" ↔ "分手"），否则关键词路失效。

### 多路与重排

| 参数                   | 默认    | 说明          |
| -------------------- | ----- | ----------- |
| `rrf_k`              | 60    | RRF 平滑      |
| `rrf_top`            | 20    | 每路取多少       |
| `keyword_enabled`    | True  | 关键词路开关      |
| `keyword_max`        | 50    | 关键词命中上限     |
| `keyword_floor`      | 0.9   | 命中者的 sim 下限 |
| `rerank_enabled`     | False | 重排开关        |
| `rerank_top`         | 120   | 送重排的候选数     |
| `rerank_weight`      | 0.3   | 重排分权重       |
| `rerank_replace_rel` | False | 是否用重排分覆盖阈值  |
| `rerank_timeout`     | 6.0   | 超时沿用 RRF    |

### 打分语境

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `score_context_turns` | 4 | 打分带几轮语境 |
| `rescore_turns` | 9 | 复评看几轮 |

## 命令行

```bash
python memory.py --selftest           # 不变量自检
python memory.py --demo               # 两种读取的演示
python memory.py --stats              # 条数与路径
python memory.py --old                # 打印全部分桶记忆
python memory.py --recall "关键词"     # 手动召回
python memory.py --add "他说的话" --reply "我回的" --day 2026-11-18 --score 0.7
```

## 已知限制

1. **反义/转折**：向量对“复合 ↔ 分手”这类对立关系几乎无能为力，
   靠关键词路兜底；
2. **时间指代**：“上次”“那天”不做日期解析，仍是语义匹配；
3. **长文**：一条记忆只取一个向量，回复内容不参与向量计算；
4. **重排**：通用重排模型（如 gte-rerank-v2）对口语对话校准很差，
   建议用记忆专用模型，并在开启前先小样本验证；
5. **L2 兜底打分**：无 rerank 时用的 bigram Jaccard 只看字面重叠，
   查询短、记忆长时分数天然偏低，阈值 0.45 下可能一条都不返回；
   线上建议配置 `rerank`。

## 版本

```text
2.3.1
```
