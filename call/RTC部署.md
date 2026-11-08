# 端到端打电话（WebRTC / LiveKit）

```
手机 ──WebRTC──► LiveKit（国内 VPS）◄──WebRTC── 你家电脑（rtc_agent.py）
                                                        │
                                                        ▼
                                               call.omni（端到端模型）
```

家里电脑**主动往外连**，不需要公网 IP、不需要隧道。
手机连的是 VPS，音频走 UDP，延迟和抗抖动都比 WebSocket 隧道好。

## 需要准备

| 项 | 说明 |
|---|---|
| 一台 VPS | 2 核 2G 够用，Ubuntu 22.04，要有公网 IP |
| 一个域名 | 比如 `rtc.example.com`，A 记录指向 VPS |
| 端口 | TCP 443、7880；UDP 50000–50100 |

## 一、VPS 上装 LiveKit

```bash
# 1. 建配置
mkdir -p /opt/livekit && cd /opt/livekit
cat > livekit.yaml <<'EOF'
port: 7880
rtc:
  tcp_port: 7881
  udp_port: 50000-50100
  use_external_ip: true
keys:
  APIxxxxxxxx: 你的secret至少32位
logging:
  level: info
EOF

# 2. 起服务
docker run -d --name livekit --restart unless-stopped \
  -p 7880:7880 -p 7881:7881 -p 50000-50100:50000-50100/udp \
  -v /opt/livekit/livekit.yaml:/livekit.yaml \
  livekit/livekit-server --config /livekit.yaml
```

> `use_external_ip: true` 必须有——VPS 在 NAT 后面时要靠它把公网 IP 告诉客户端。

## 二、Caddy 反代 + 托管页面

浏览器麦克风要求 HTTPS，LiveKit 也必须是 `wss://`。用 Caddy 自动签证书：

```bash
apt install -y caddy
```

`/etc/caddy/Caddyfile`：

```
rtc.example.com {
    handle /rtc* {
        reverse_proxy 127.0.0.1:7880
    }
    handle {
        root * /var/www/call
        file_server
    }
}
```

把 `web/call_rtc.html` 传到 `/var/www/call/index.html`，然后 `systemctl reload caddy`。

## 三、填配置（家里电脑）

`N01/config.json` 加：

```json
"livekit_url": "wss://rtc.example.com",
"livekit_api_key": "APIxxxxxxxx",
"livekit_api_secret": "你的secret至少32位",
"livekit_room": "call"
```

## 四、生成 token

```powershell
cd N01
python -m call.rtc_token --room call --identity caller --name uid00 --days 30
```

输出里有 `url` 和 `token`。token 直接粘到手机页面上，30 天有效。

## 五、起她

```powershell
cd N01
python -m call.rtc_agent
```

看到 `[rtc] 已加入房间 call，等对方进来…` 就成了。

## 六、手机上

打开 `https://rtc.example.com/`，填：

- 服务器：`wss://rtc.example.com`
- Token：上一步生成的

点 📞，授权麦克风。

## 验证顺序

1. VPS：`curl https://rtc.example.com/rtc` 应该返回 404 或 400（说明反代通了）
2. 家里：`rtc_agent` 打印“已加入房间”
3. 手机：点连接，页面显示“她进来了”
4. 说话，应该有回复

## 常见问题

| 现象 | 原因 |
|---|---|
| 手机连不上，报 401 | token 过期，或者 url 写成了 `https://`（要 `wss://`） |
| 连上但没声音 | UDP 50000–50100 没放行，或者 `use_external_ip` 没开 |
| 她说了一半就断 | 家里网络上行不稳；`rtc_agent` 的日志会打印断开原因 |
| 声音断续 | 检查 VPS 带宽；音频单路约 50kbps，但抖动会放大 |
| 页面打不开麦克风 | 不是 https，或者证书没签上 |

## 和 WS 版的关系

`/call`（WebSocket 版）继续可用，两条链路互不影响：

| | `/call` | `/call_rtc.html` |
|---|---|---|
| 传输 | 自建 WebSocket | LiveKit（WebRTC/UDP） |
| 需要 | 隧道或公网 | 一台 VPS |
| 抗抖动 | 差（TCP 重传） | 好 |
| 延迟 | 150–400ms（隧道） | 30–80ms（同区域） |
| 对话管线 | 同一套 `call.omni` | 同一套 `call.omni` |

两条路都能用端到端模型，音色、提示词、记忆完全一致。
