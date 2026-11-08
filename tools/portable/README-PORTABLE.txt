N-01 · 空 —— Windows 便携版
================================

用法
----
1. 解压到一个你有写权限的目录（中文、空格路径都行，比如 D:\N01）。
2. 双击「启动.bat」。
3. 浏览器会自动打开 http://127.0.0.1:8765；没打开就手动输。
4. 第一次进会看到初始化页：填一个 DeepSeek API Key（platform.deepseek.com 建），
   保存就能聊。视频/音频理解、画画、QQ 机器人那几项可以留空，以后再填。
5. 关掉黑窗口就是退出；「停止.bat」用来清残留进程。

这个包自带什么
--------------
- Python 3.12.10（embed 版，在 runtime\ 里，不写注册表、不改系统 PATH）
- Pillow 13（图片压缩）
- numpy + websockets（电话链路用）
- ffmpeg 9.0.2（视频抽帧 / GIF / 音频 / QQ 语音转码，在 runtime\ffmpeg.exe）
- SILK 编解码（qqbot\vendor，QQ 语音用）

这个包没有什么
--------------
- 本地语音模型（`tts/qwen3`，十几 GB）。**云端 TTS 不需要它**：
  `config.json` 里设 `tts_provider: dashscope`，填百炼 key / 业务空间 ID / 音色 ID 就能出声；
  本地模型是给想离线跑的人用的
- 你的 config.json、账号、聊天记录：第一次运行会自己生成，不会从别处带过来
- 表情包图片：把 gif/jpg 放进 stickers\，再按 stickers\README.md 登记

注意
----
- Windows 可能弹 SmartScreen（因为没签名），点「更多信息 → 仍要运行」。
- 端口默认 8765；被占用时可以命令行跑 `runtime\python.exe run.py 9000`。
- 想改模型、画画、打分这些参数，改 config.json；网页里能改的是
  API Key / 模型 / Omni / 画画 / 语音 TTS / QQ 机器人 / 记忆分桶。
