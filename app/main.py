"""FastAPI 入口与 lifespan。"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from . import __version__, prompts, timeutil
from .api.routes import router
from call.server import router as call_router
from .chat.context import ContextBuilder
from .chat.heartbeat import HeartbeatEngine
from .chat.llm_router import LLMClient
from .chat.pipeline import Pipeline
from .config import ConfigStore
from .events import EventHub
from .memory_bridge import MemoryBridge
from .settler import Settler
from .qq.gateway import MockSender, QQAPI, QQGateway
from .qq.tts import TTSService
from .scheduler import Scheduler
from .storage import Store

log = logging.getLogger("app")
# 版本号只有一个来源：app/__init__.py 的 __version__
VERSION = __version__


def setup_logging(data_dir: Path) -> None:
    """把日志同时写到 data/logs/app.log，出问题不用靠截图。"""
    log_dir = Path(data_dir) / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    if any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        return
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    file_handler = RotatingFileHandler(log_dir / "app.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(fmt)
    stream = logging.StreamHandler()
    stream.setFormatter(fmt)
    root.setLevel(logging.INFO)
    root.addHandler(file_handler)
    root.addHandler(stream)
    # httpx 会把每个请求打一行，太吵；真正要看的是我们自己的日志
    logging.getLogger("httpx").setLevel(logging.WARNING)


class AppCtx:
    def __init__(self, data_dir: Path, demo: bool = False, force_mock: bool = False):
        self.data_dir = Path(data_dir)
        setup_logging(self.data_dir)
        self.demo = demo
        self.force_mock = force_mock
        self.version = VERSION
        self.config = ConfigStore(self.data_dir)
        self.store = Store(self.data_dir)
        self.hub = EventHub()
        self.llm = LLMClient(self.cfg)
        self._char_llms: dict[str, LLMClient] = {}
        self.memory_llm = LLMClient(lambda: {"llm": self.cfg_memory()})
        self.consolidate_llm = LLMClient(lambda: {"llm": self.cfg_consolidate()})
        self.tts = TTSService(self.cfg)
        self.memory = MemoryBridge(self.store, self.cfg, self.memory_llm,
                                   consolidate_llm=self.consolidate_llm,
                                   consolidate_cfg_getter=self.cfg_consolidate)
        self.context = ContextBuilder(self.store, self.cfg, self.llm, self.memory)
        self.gateway_running = False
        self.gateway: QQGateway | None = None
        # 一角色一 bot：每个角色的网关和状态分开存
        self.gateways: dict[str, QQGateway] = {}
        self.gateway_status: dict[str, str] = {}
        self._mock_senders: dict[str, MockSender] = {}
        self.sender = MockSender(self.hub)
        self.pipeline = Pipeline(
            store=self.store,
            cfg_getter=self.cfg,
            hub=self.hub,
            llm=self.llm,
            llm_for=self.llm_for,
            context=self.context,
            tts=self.tts,
            sender=self.sender,
            memory=self.memory,
        )
        self.settler = Settler(self.store, memory=self.memory)
        self.heartbeat = HeartbeatEngine(store=self.store, cfg_getter=self.cfg, pipeline=self.pipeline, hub=self.hub)
        self.scheduler = Scheduler()
        self.started_at = time.time()
        self._demo_dirty = False

    # demo 模式：没配 Key 时用 Mock；配了真实 Key 就走真实模型（便于端到端联调）
    def cfg(self) -> dict:
        base = self.config.load()
        if not self.demo:
            return base
        import copy

        overridden = copy.deepcopy(base)
        if self.force_mock or not (overridden.get("llm", {}).get("api_key") or "").strip():
            overridden.setdefault("llm", {})["provider"] = "mock"
        overridden.setdefault("qq", {})["enabled"] = False
        if not (overridden.get("tts", {}).get("api_key") or "").strip():
            overridden.setdefault("tts", {})["enabled"] = False
        return overridden

    def cfg_memory(self) -> dict:
        """记忆打分/改写专用模型；memory 段留空时沿用主模型。"""
        import copy

        base = copy.deepcopy(self.cfg().get("llm") or {})
        overrides = self.config.load().get("memory") or {}
        for key in ("provider", "base_url", "api_key", "model"):
            if overrides.get(key):
                base[key] = overrides[key]
        for key in ("temperature", "max_output_tokens", "reasoning_effort"):
            value = overrides.get(key)
            if value not in (None, ""):
                base[key] = value
        if "extra_body" in overrides:
            base["extra_body"] = copy.deepcopy(overrides.get("extra_body") or {})
        if self.force_mock:
            base["provider"] = "mock"
        base.setdefault("reasoning_effort", "low")
        base.setdefault("max_output_tokens", 256)
        return base

    def cfg_llm(self, cid: str | None = None) -> dict:
        """角色级模型覆盖：每个角色可单独指定 provider / base_url / model / key 等。"""
        import copy

        base = copy.deepcopy(self.cfg().get("llm") or {})
        over: dict = {}
        if cid is not None:
            chars = (self.config.load().get("llm") or {}).get("characters") or {}
            value = chars.get(str(cid))
            if isinstance(value, dict):
                over = value
        for key in ("provider", "base_url", "model", "api_key", "reasoning_effort"):
            if over.get(key):
                base[key] = over[key]
        for key in ("temperature", "max_output_tokens"):
            if over.get(key) not in (None, ""):
                base[key] = over[key]
        if "extra_body" in over:
            # 整体替换而不是深合并：不同家的 extra_body 参数互不认识
            base["extra_body"] = copy.deepcopy(over.get("extra_body") or {})
        if self.force_mock:
            base["provider"] = "mock"
        return base

    def llm_for(self, cid: str | None = None) -> LLMClient:
        if cid is None:
            return self.llm
        key = str(cid)
        client = self._char_llms.get(key)
        if client is None:
            client = LLMClient(lambda c=key: {"llm": self.cfg_llm(c)})
            self._char_llms[key] = client
        return client

    def clear_char_llm(self, cid: str) -> None:
        """丢弃某角色的 LLMClient 缓存：关闭独立模型后下一轮立刻回全局。"""
        self._char_llms.pop(str(cid), None)

    def cfg_consolidate(self) -> dict:
        """每日记忆精炼专用：默认 qwen4-max，输出/思考预算开大，基本不截断。"""
        import copy

        base = copy.deepcopy(self.cfg().get("llm") or {})
        # demo/无 Key 模式沿用主模型的 mock，别让精炼把整整一天的结算卡成失败
        if base.get("provider") == "mock" or self.force_mock:
            base["provider"] = "mock"
            return base

        overrides = (self.config.load().get("memory") or {}).get("consolidate") or {}
        for key in ("provider", "base_url", "model"):
            if overrides.get(key):
                base[key] = overrides[key]
        if overrides.get("temperature") not in (None, ""):
            base["temperature"] = float(overrides["temperature"])
        if overrides.get("max_output_tokens") not in (None, ""):
            base["max_output_tokens"] = int(overrides["max_output_tokens"])
        # 百炼要求 thinking_budget 和 reasoning_effort 不要同时传，默认只留 budget
        base["reasoning_effort"] = overrides.get("reasoning_effort") or None
        # 不继承聊天侧的 presence_penalty/top_p，只保留精炼自己的思考开关与预算
        base["extra_body"] = copy.deepcopy(overrides.get("extra_body") or {})
        base.setdefault("max_output_tokens", 16384)
        return base

    # ---------------- 生命周期 ----------------
    async def _migrate_bot_config(self) -> None:
        """老配置只有一个全局 bot：把它归给第一个角色，之后按角色分。"""
        cfg = self.config.load()
        qq = cfg.setdefault("qq", {})
        bots = qq.setdefault("bots", {})
        if bots:
            return
        if not (qq.get("app_id") and qq.get("app_secret")):
            return
        chars = await self.store.characters()
        if not chars:
            return
        cid = str(chars[0]["id"])
        bots[cid] = {
            "enabled": True,
            "app_id": qq["app_id"],
            "app_secret": qq["app_secret"],
            "sandbox": bool(qq.get("sandbox")),
        }
        self.config.save(cfg)
        log.info("已把全局 QQ bot 迁移到角色 %s", cid)

    async def _migrate_users(self) -> None:
        """联系人补 character_id / last_proactive_at：老数据兼容。"""
        chars = await self.store.characters()
        default = str(chars[0]["id"]) if chars else None

        def mutate(users: dict) -> bool:
            changed = False
            for user in users.get("users") or []:
                if not user.get("character_id"):
                    cid = str(user.get("active_character_id") or default or "")
                    if cid:
                        user["character_id"] = cid
                        user["active_character_id"] = cid
                        changed = True
                if "last_proactive_at" not in user:
                    user["last_proactive_at"] = None
                    changed = True
            return changed

        if await self.store.update_users(mutate):
            log.info("联系人已补齐角色归属")

    def _bot_of(self, cfg: dict, cid: str) -> dict:
        return ((cfg.get("qq") or {}).get("bots") or {}).get(str(cid)) or {}

    async def _stop_gateways(self) -> None:
        for cid, gateway in list(self.gateways.items()):
            try:
                await gateway.stop()
            except Exception:
                log.warning("停止角色 %s 的 QQ 网关失败", cid, exc_info=True)
        self.gateways.clear()
        self.gateway = None
        self.gateway_running = False
        self.pipeline.senders = {}

    async def reload_gateways(self) -> None:
        """按角色重建网关：改完某个角色的 bot 配置不用重启进程。"""
        await self._stop_gateways()
        self.gateway_status = {}
        self._mock_senders = {}
        self.pipeline.senders = {}

        if self.demo:
            return
        cfg = self.cfg()
        qq = cfg.get("qq") or {}
        chars = await self.store.characters()
        if not chars:
            return
        if not qq.get("enabled"):
            log.info("QQ 总开关关闭：所有角色使用离线发送器")
            for char in chars:
                cid = str(char["id"])
                self.gateway_status[cid] = "disabled"
            return

        dedup = set((await self.store.load(self.store.dedup_path(), {"ids": []})).get("ids", []))
        for char in chars:
            cid = str(char["id"])
            bot = self._bot_of(cfg, cid)
            if not (bot.get("enabled", True) and bot.get("app_id") and bot.get("app_secret")):
                self.gateway_status[cid] = "unconfigured"
                self._mock_senders[cid] = MockSender(self.hub, cid)
                self.pipeline.senders[cid] = self._mock_senders[cid]
                continue
            try:
                api = QQAPI(str(bot["app_id"]), str(bot["app_secret"]), bool(bot.get("sandbox")))
                gateway = QQGateway(
                    api,
                    on_message=self.pipeline.handle_inbound,
                    on_bind=self.pipeline.handle_bind,
                    character_id=cid,
                    on_ready=self._on_gateway_ready,
                    dedup=dedup,
                )
                await gateway.start()
                self.gateways[cid] = gateway
                self.pipeline.senders[cid] = gateway
                self.gateway_status[cid] = "connecting"
                self.gateway = self.gateway or gateway
                log.info("角色 %s 的 QQ 网关已启动（AppID %s）", cid, str(bot["app_id"])[:6] + "…")
            except Exception:
                log.exception("角色 %s 的 QQ 网关启动失败，改离线发送", cid)
                self.gateway_status[cid] = "error"
                self._mock_senders[cid] = MockSender(self.hub, cid)
                self.pipeline.senders[cid] = self._mock_senders[cid]
        self._refresh_gateway_running()

    async def _on_gateway_ready(self, character_id: str | None) -> None:
        """WebSocket 真正 READY 之后才算连上（拿 token 成功不代表网关可用）。"""
        cid = str(character_id) if character_id else ""
        if cid:
            self.gateway_status[cid] = "connected"
        self._refresh_gateway_running()

    def _refresh_gateway_running(self) -> None:
        self.gateway_running = any(s == "connected" for s in self.gateway_status.values())

    async def startup(self) -> None:
        self.sender = MockSender(self.hub)
        self.pipeline.sender = self.sender

        await self._migrate_bot_config()
        await self._migrate_users()
        await self.reload_gateways()

        if self.demo:
            await self.seed_demo()

        for ch in await self.store.characters():
            prompts.ensure_char_prompt(str(ch.get("id") or ""), ch.get("name") or "角色")

        await self.settler.ensure_today()

        self.scheduler.every(15, self.heartbeat.tick, "heartbeat-tick")
        self.scheduler.daily(4, 0, self._daily_settle, "daily-settle", catch_up=True)
        self.scheduler.every(300, self._retry_outbox, "outbox-retry")
        self._diag_tasks = [
            asyncio.create_task(self.pipeline.watch_slow_turns(), name="slow-turn-watch"),
            asyncio.create_task(self._loop_lag_watch(), name="loop-lag-watch"),
        ]
        log.info("启动完成：http://127.0.0.1:%s", getattr(self, "port", "?"))

    async def _loop_lag_watch(self, interval: float = 1.0, threshold: float = 2.0) -> None:
        """事件循环卡顿探针：sleep 迟到说明循环被同步调用堵住了（接口会跟着无响应）。"""
        while True:
            started = time.perf_counter()
            await asyncio.sleep(interval)
            lag = time.perf_counter() - started - interval
            if lag > threshold:
                log.warning("事件循环卡顿 %.1fs（控制台接口可能无响应）", lag)

    async def shutdown(self) -> None:
        for task in getattr(self, "_diag_tasks", []):
            task.cancel()
        await self.scheduler.stop()
        await self._stop_gateways()
        try:
            self.memory.close_all()
        except Exception:
            log.warning("关闭记忆库失败", exc_info=True)

    async def _daily_settle(self) -> None:
        log.info("开始每日结算 DAG")
        results = await self.settler.run_all()
        await self.hub.publish("settled", {"results": results})

    async def _retry_outbox(self) -> None:
        outbox = await self.store.outbox()
        pending = [k for k, v in outbox.items() if v.get("state") in ("pending", "running") and v.get("next_retry_at")]
        for key in pending:
            item = outbox[key]
            retry_at = timeutil.parse_iso(item.get("next_retry_at"))
            if retry_at and retry_at <= timeutil.now():
                _, day = key.split("|", 1)
                await self.settler.run_all(day=day, force=True)

    # ---------------- 演示数据 ----------------
    async def seed_demo(self) -> None:
        if await self.store.characters():
            return
        char = {
            "id": "1",
            "name": "小满",
            "avatar_url": "",
            "bank_id": "char_1",
            "tts_enabled": False,
            "tts_voice": "XiaoKong",
            "tts_speed": 1.0,
            "heartbeat_enabled": True,
            "heartbeat_interval_minutes": 30,
            "heartbeat_cooldown_minutes": 20,
            "heartbeat_active_start": "07:00",
            "heartbeat_active_end": "23:30",
            "daily_token_budget": 200000,
            "created_at": timeutil.iso(),
        }
        await self.store.save_character(char)

        def seed_users(users: dict):
            if users.get("users"):
                return
            users["users"] = [
                {
                    "id": "1",
                    "qq_openid": "demo-openid",
                    "nickname": "演示用户",
                    "character_id": "1",
                    "active_character_id": "1",
                    "is_bound": True,
                    "is_rejected": False,
                    "bind_code": {"code": None, "expires_at": None, "fail_count": 0, "locked_until": None},
                    "proactive_blocked": False,
                    "proactive_blocked_reason": None,
                    "last_interaction_at": timeutil.iso(),
                    "last_proactive_at": None,
                    "created_at": timeutil.iso(),
                }
            ]

        await self.store.update_users(seed_users)

        logical = timeutil.logical_date()
        # 一段示例对话（便于控制台首次打开就有内容）
        start_of_day, _ = timeutil.day_bounds(logical)
        base = timeutil.now() - __import__("datetime").timedelta(minutes=40)
        if base < start_of_day:
            base = start_of_day + __import__("datetime").timedelta(minutes=2)
        script = [
            ("user", "刚点了个夜宵，猜猜是啥"),
            ("assistant", "这点肯定不是烧烤就是炸鸡，总不能是夜宵喝白粥吧"),
        ]
        for index, (role, text) in enumerate(script):
            await self.store.append_message(
                "1",
                logical,
                {
                    "id": f"msg_seed_{index}",
                    "role": role,
                    "user_id": "1",
                    "user_nickname": "演示用户",
                    "user_relation_tag": "",
                    "content": text,
                    "media_type": "text",
                    "media_path": None,
                    "media_desc": None,
                    "media_meta": None,
                    "thought_summary": "这个点喊夜宵大概率又是烧烤或炸鸡，顺着互损语气猜一个。" if role == "assistant" else "",
                    "is_proactive": False,
                    "is_synthetic": False,
                    "ref_idx": None,
                    "qq_msg_id": "SEED",
                    "send_status": "sent" if role == "assistant" else None,
                    "reply_status": None if role == "assistant" else "ok",
                    "fail_reason": None,
                    "created_at": timeutil.iso(base + __import__("datetime").timedelta(minutes=index)),
                },
            )


def create_app(data_dir: Path | str, demo: bool = False, force_mock: bool = False) -> FastAPI:
    ctx = AppCtx(Path(data_dir), demo=demo, force_mock=force_mock)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await ctx.startup()
        try:
            yield
        finally:
            await ctx.shutdown()

    app = FastAPI(title="AI 陪伴", version=VERSION, lifespan=lifespan)
    app.state.ctx = ctx
    app.include_router(router)
    app.include_router(call_router)

    static_dir = Path(__file__).resolve().parent.parent / "static"

    class NoCacheStatic(StaticFiles):
        """静态文件（js/css）不让浏览器缓存——改了刷新就能看到，不用 Ctrl+F5。"""

        async def get_response(self, path, scope):
            response = await super().get_response(path, scope)
            if path.endswith((".js", ".css")):
                response.headers["Cache-Control"] = "no-store"
            return response

    if static_dir.exists():
        app.mount("/static", NoCacheStatic(directory=str(static_dir)), name="static")

    @app.get("/")
    async def index():
        target = static_dir / "index.html"
        if not target.exists():
            return Response("static/index.html 缺失", status_code=500)
        # 控制台首页别缓存：改完导航刷新就能看到，不用 Ctrl+F5
        return FileResponse(target, media_type="text/html", headers={"Cache-Control": "no-store"})

    @app.get("/favicon.ico")
    async def favicon():
        return Response(status_code=204)

    return app
