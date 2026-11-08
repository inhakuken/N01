# 安全策略

## 不要把密钥提交进来

仓库里**不包含**任何真实密钥或账号：

| 文件 | 内容 | 状态 |
| --- | --- | --- |
| `config.json` | API Key、音色 ID、工作空间 ID | `.gitignore` |
| `accounts.json` | 账号、密码哈希、openid | `.gitignore` |
| `qqbot/config.json` | QQ 机器人 AppID / Secret | `.gitignore` |
| `qqbot/state.json` | QQ 会话状态 | `.gitignore` |
| `data/` | 聊天记录、媒体、打分 | `.gitignore` |

第一次运行会自动生成配置和账号文件。提 PR 前请确认：

```bash
git status --short
git grep -nE "sk-|ark-|appid|secret" -- . ':!*.md'
```

## 误提交了怎么办

1. 立刻去对应平台**作废并重发**那个 key——历史提交里删掉也没用，它已经泄露了。
2. 用 `git filter-repo` 或 BFG 清理历史，再强推。
3. 如果是公开仓库，假设已经被镜像和爬虫抓走。

## 报告漏洞

这是一个个人项目，没有安全响应团队。发现密钥泄露、路径穿越、SSRF
（`app/search.py` 会抓外部页面）之类的问题，请开 issue 或私下联系维护者，
不要公开可复现的利用细节。
