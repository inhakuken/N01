# Windows Server 部署（阿里云 ECS）

这台机器是 **Windows Server 2019**，所以用不到 apt/systemd。

```
手机 ──https──► call.你的域名 ──► ECS:443 (Caddy)
                                    │
                                    ▼ 127.0.0.1:18443
                                  frps:7000
                                    ▲
                                    │ 隧道
                                    ▼
                          家里 frpc ──► 127.0.0.1:8765
```

前置：域名 A 记录指向 `YOUR_IP`，且已备案。

## 〇、先做两件安全的事

```powershell
# 1. 改密码（这个密码已经在聊天里出现过了）
net user administrator 新的强密码

# 2. 阿里云安全组：把 3389 的来源改成你家 IP，别对 0.0.0.0/0 开
```

> 端口全开 = RDP 暴露在公网，会被脚本持续撞库。改完密码、限了来源再做后面的事。

## 一、装 frps

```powershell
# 1. 下载（走镜像，直连 GitHub 很慢）
New-Item -ItemType Directory -Force C:\frp | Out-Null
cd C:\frp
Invoke-WebRequest -Uri "https://ghproxy.net/https://github.com/fatedier/frp/releases/download/v0.61.0/frp_0.61.0_windows_amd64.zip" -OutFile frp.zip
Expand-Archive frp.zip -DestinationPath . -Force
Move-Item .\frp_0.61.0_windows_amd64\* . -Force

# 2. 放配置：把 deploy\frps.toml 复制成 C:\frp\frps.toml，改掉 token
notepad C:\frp\frps.toml

# 3. 前台试跑
C:\frp\frps.exe -c C:\frp\frps.toml
```

看到 `frps started successfully` 就成了。按 Ctrl+C 停掉，接着做开机自启。

### 开机自启（任务计划程序）

```powershell
$action  = New-ScheduledTaskAction -Execute "C:\frp\frps.exe" -Argument "-c C:\frp\frps.toml" -WorkingDirectory "C:\frp"
$trigger = New-ScheduledTaskTrigger -AtStartup
$set     = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "frps" -Action $action -Trigger $trigger -Settings $set -RunLevel Highest -User "SYSTEM"
Start-ScheduledTask -TaskName "frps"
```

## 二、装 Caddy

```powershell
New-Item -ItemType Directory -Force C:\caddy\logs | Out-Null
cd C:\caddy
Invoke-WebRequest -Uri "https://ghproxy.net/https://github.com/caddyserver/caddy/releases/latest/download/caddy_2.8.4_windows_amd64.zip" -OutFile caddy.zip
Expand-Archive caddy.zip -DestinationPath . -Force

# 放配置：deploy\Caddyfile.win → C:\caddy\Caddyfile，改掉域名
notepad C:\caddy\Caddyfile

# 前台试跑（第一次会去签证书，等十几秒）
C:\caddy\caddy.exe run --config C:\caddy\Caddyfile
```

看到 `certificate obtained successfully` 和 `serving initial configuration` 就成了。

> **前提**：域名必须已经解析到这台机器的公网 IP，否则 Let's Encrypt 验证会失败。
> 验证前先在本地 `nslookup call.你的域名` 确认指对了。

### 开机自启

```powershell
$action  = New-ScheduledTaskAction -Execute "C:\caddy\caddy.exe" -Argument "run --config C:\caddy\Caddyfile" -WorkingDirectory "C:\caddy"
$trigger = New-ScheduledTaskTrigger -AtStartup
$set     = New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "caddy" -Action $action -Trigger $trigger -Settings $set -RunLevel Highest -User "SYSTEM"
Start-ScheduledTask -TaskName "caddy"
```

## 三、Windows 防火墙放行

```powershell
foreach ($p in 80,443,7000) {
  New-NetFirewallRule -DisplayName "n01-$p" -Direction Inbound -Protocol TCP -LocalPort $p -Action Allow
}
```

> 阿里云安全组里 80/443/7000 也要开。既然你说端口全开，这步应该已经有了。

## 四、家里这台

1. 下载 `frp_0.61.0_windows_amd64.zip`，解压到 `C:\frp`
2. 放 `deploy\frpc.toml`，改 `serverAddr` 和 `token`
3. 试跑：

```powershell
C:\frp\frpc.exe -c C:\frp\frpc.toml
```

看到 `start proxy success` 就成了。

浏览器验证一下隧道通不通：

```
http://YOUR_IP:18443/
```

能打开 N-01 的登录页，说明 ECS→家里 这段通了（此时还没有 https，手机先别试）。

## 五、验证整条链

```powershell
# 家里
nslookup call.你的域名        # 应该解析到 YOUR_IP
curl.exe -I https://call.你的域名/
```

手机上打开 `https://call.你的域名/`：

1. 先登录
2. 进 `/call`
3. 点话筒，授权麦克风

## 排错

| 现象 | 查这里 |
|---|---|
| 证书签不下来 | 域名没解析对；或者 80 端口被占（IIS 默认占 80，先停掉） |
| 502 | 家里 frpc 没连上；看 ECS `C:\frp\` 的日志窗口 |
| 能开页面，话筒连不上 | Caddy 的 `read_timeout` 没设，或者 frp 断了 |
| 一分钟就断 | 同样是超时；确认 Caddyfile 里 `read_timeout 1h` 生效 |
| IIS 占着 80 | `Stop-Service W3SVC; Set-Service W3SVC -StartupType Disabled` |

## 装 IIS 了？

Windows Server 默认可能装了 IIS，占着 80。先查：

```powershell
Get-NetTCPConnection -LocalPort 80 -State Listen -ErrorAction SilentlyContinue
```

有的话停掉 IIS，Caddy 才能签证书。
