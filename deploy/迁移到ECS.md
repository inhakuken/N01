# 迁移到阿里云 ECS

目标：端到端模式整机搬到云上，家里那台不再参与。
搬完之后手机直接访问域名，不需要 frp、不需要隧道。

```
手机 ──https──► call.你的域名 ──► ECS:443 (Caddy) ──► 127.0.0.1:8765 (N-01)
```

## 一、打包（家里）

```powershell
cd N01
.\deploy\pack.ps1
```

产物在桌面：`n01-migrate.zip`，约 250 MB。

排除掉的东西：

| 排除 | 大小 | 原因 |
|---|---|---|
| `tts\` | 11.3 GB | 本地 TTS 环境和模型，端到端用不到 |
| `__pycache__` / `.venv` | 小 | 缓存和虚拟环境 |
| `*.log` | 小 | 日志不带 |

**带着的**：`data\`（chatlog、scores、recall、calls、media、voice）、`app\`、`call\`、`web\`、`系统提示词\`、`config.json`、`accounts.json`。

## 二、上传（RDP 里）

最省事：RDP 连接时展开「本地资源 → 驱动器」，勾上桌面，然后在服务器里直接复制。

或者用 PowerShell：

```powershell
# 在家里
scp n01-migrate.zip administrator@YOUR_IP:C:/n01-migrate.zip
```

## 三、ECS 装环境

```powershell
# Python 3.12
winget install --id Python.Python.3.12 -e --accept-source-agreements --accept-package-agreements

# ffmpeg（视频帧编码要用）
winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements

# 刷新 PATH 后确认
python --version
ffmpeg -version | Select-Object -First 1

# 依赖
python -m pip install --upgrade pip
python -m pip install numpy websockets requests
```

> 用国内源会快很多：`-i https://pypi.tuna.tsinghua.edu.cn/simple`

## 四、解压并改配置

```powershell
Expand-Archive C:\n01-migrate.zip -DestinationPath C:\
# 得到 C:\N01（或者你打包时的目录名）
cd C:\N01
```

改 `config.json`，这两行必须有：

```json
"tts_enabled": false,
"tts_autostart": false,
```

不关的话 `run.py` 会尝试启动本地 TTS，而这台机器没有 GPU，会在后台空转几十秒然后报错。

顺带检查：

```json
"tts_provider": "qwen3"          // 留着不影响，反正不会启动
"call_voice": "qwen-omni-vc-..." // 端到端用的云端音色，这个要在
```

## 五、Caddy 反代

`C:\caddy\Caddyfile`：

```
call.你的域名 {
	reverse_proxy 127.0.0.1:8765 {
		transport http {
			read_timeout 1h
			write_timeout 1h
		}
	}
}
```

启动：

```powershell
C:\caddy\caddy.exe run --config C:\caddy\Caddyfile
```

第一次会去签证书——**域名 A 记录必须已经指向这台机器**，否则会失败。

## 六、起 N-01

```powershell
cd C:\N01
python run.py --no-browser
```

看到 `http://127.0.0.1:8765` 就成了。

### 开机自启

```powershell
$action  = New-ScheduledTaskAction -Execute "python" -Argument "run.py --no-browser" -WorkingDirectory "C:\N01"
$trigger = New-ScheduledTaskTrigger -AtStartup
$set     = New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "n01" -Action $action -Trigger $trigger -Settings $set -RunLevel Highest -User "SYSTEM"
```

## 七、验证

```powershell
# 服务器上
curl.exe -I http://127.0.0.1:8765/

# 家里
curl.exe -I https://call.你的域名/
```

手机：

1. 打开 `https://call.你的域名/`，登录
2. 进 `/call`
3. 点话筒，应该听到「喂，宝宝。」

## 八、家里那台收尾

确认云上跑通一周之后再停。之前别删——那是唯一一份完整数据。

停的时候双击 `N01\停止.bat`，它会关掉网页服务和 TTS。**但别删目录**——
那是唯一一份完整数据，留作回滚。

## 迁移之后要注意

**① 数据只剩一份。** 以后备份就是备份 ECS 上的 `C:\N01\data\`：

```powershell
Compress-Archive C:\N01\data -DestinationPath "D:\backup\n01-data-$(Get-Date -f yyyyMMdd).zip"
```

**② 家里那台不再更新。** 如果哪天又用它，记得两边数据已经分叉了。

**③ 视频帧的 ffmpeg 在云上是 CPU 编码。** 4 核 8G 编一帧 320px 大约 200–400ms，比家里慢一点，但每 3 秒才一次，无感。

**④ QQ 机器人。** 如果也要搬，`python qqbot\main.py` 单独起一个计划任务即可；不搬就还是在家里跑，两边互不影响（但历史会分叉，因为 chatlog 在云上）。
