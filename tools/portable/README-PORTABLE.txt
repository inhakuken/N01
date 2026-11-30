N01 · AI 伴侣 —— Windows 便携版
================================

这个包已经内置了 Python 3.12 和运行依赖，不需要另外安装 Python。

使用方法
--------
1. 把整个文件夹解压到一个你有写权限的普通目录，例如：
   D:\N01
   （不要放在 C:\Program Files 下面，那里普通程序不能随便写配置和数据。）
2. 双击「启动.bat」。
3. 浏览器会自动打开控制台；如果没打开，复制窗口里打印的“控制台”地址到浏览器。
4. 第一次使用：
   - 系统设置 → 模型：填 Base URL、模型名、API Key，保存后点“测试连通”；
   - 人设工坊 → 新建角色：写人设，保存；
   - 想接 QQ 的话，再在角色页填 QQ 机器人 AppID / AppSecret。
5. 关闭黑色窗口就是停止服务。

这个包自带什么
--------------
- Python 3.12.10 嵌入式运行时（runtime\，不写注册表、不改系统 PATH）
- fastapi / uvicorn / httpx / websockets / cryptography / pillow / tzdata 等运行依赖
- 当前版本的 app / memory / static / prompts / docs
- 聊天和记忆的完整功能；第一次启动会自动创建 data/ 和记忆库

这个包没有什么
--------------
- 你的 API Key、QQ 凭据、聊天记录、记忆库（都不会从发布者那里带过来）
- 个人角色人设；第一次启动后自动生成通用模板
- ffprobe / ffmpeg：只影响视频宽高和时长的读取，不影响聊天和图片
- 本地语音模型：语音走云端 MiniMax / 百炼，不需要本地大模型

常见问题
--------
- Windows 提示“已保护你的电脑”：这是未签名程序的正常提示，点“更多信息 → 仍要运行”。
- 双击没反应：确认解压完整，路径不要太深，安全软件没有删除 runtime\python.exe。
- 端口被占用：可以在命令行运行
    runtime\python.exe run.py --port 58081
- 想先看演示数据：在命令行运行
    runtime\python.exe run.py --demo
- 想完全重来：停止服务后删除 data\ 和 memory\data\，再启动。

更详细的图文步骤见 docs\新手使用教程.md。
