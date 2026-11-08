# stickers

她的表情包库。图片本身**不随仓库分发**（版权原因），这里只放格式说明。

要让她会发表情包：

1. 把图片放进这个目录（gif / jpg / png）。
2. 把 `stickers.example.json` 复制成 `stickers.json`，按格式登记：key 是她的叫法，
   `file` 是文件名，`name` 是显示名，`when` 是「什么时候用」。
3. 重启服务。她会在回复里写 `[表情:名字]`，程序把对应的图发出去。

运行时她也会自己收藏收到的表情包（`[收藏:名字｜什么时候用]`），
自动写进 `stickers.json`。所以 `stickers.json` 是**状态**，已经在 `.gitignore` 里。
