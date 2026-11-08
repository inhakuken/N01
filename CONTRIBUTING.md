# 参与

这是个个人项目，但欢迎 issue 和 PR。

## 提 issue 前

- 先跑 `python tools/check_env.py`，它能查出大部分环境问题。
- 贴日志时把 key、openid、聊天内容删掉。

## 代码约定

- 只用标准库 + `requirements.txt` 里的依赖。加依赖要先在 issue 里说清楚为什么。
- 注释和文档用中文，和现有代码保持一致。
- 提示词都在 `系统提示词/`，不要在 Python 里写死人设句子。
- 改完跑一遍：

```bash
python -m compileall -q app call tools memory qqbot run.py
python tools/check_env.py
```

- 动了提示词，再跑 `python tools/check_names.py`（扫提示词里有没有写死的真名）。

## PR

- 一个 PR 只做一件事；行为变化请附带 before/after 的日志或截图。
- 涉及记忆 / 打分的改动，说明它怎么影响 `data/scores.jsonl` 里的旧数据。
