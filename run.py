"""run.py — 唯一入口。

    python run.py            启动网页版（默认 8765）
    python run.py 9000       换端口
    python run.py --no-browser

「想起」不用在这里补扫：她每说完一轮，后台会自己判断一次，
把「什么时候想起了哪句话」追加进 data/recall.jsonl。
"""

from app.server import main


if __name__ == "__main__":
    main()
