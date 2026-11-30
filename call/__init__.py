"""打电话模块：独立提示词与路由，挂在主服务里（不单独起进程）。"""

from . import prompt  # noqa: F401

__all__ = ["prompt"]
