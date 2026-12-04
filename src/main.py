import asyncio
import json
import logging
import signal
from datetime import datetime, timezone

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand

from src.core.ai_triage import AITriageService
from src.core.config import load_settings
from src.core.crypto import SecretBox
from src.core.incident_engine import AlertStormBatcher, IncidentEngine
from src.core.scheduler import MonitorScheduler
from src.interfaces.mcp.server import MCPServer
from src.interfaces.telegram.middlewares import AllowlistMiddleware, ThrottleMiddleware
from src.interfaces.telegram.routers import setup_routers
from src.interfaces.web.server import WebControlPlane
from src.probes.engine import ProbeEngine
from src.storage.sqlite_repo import SQLiteRepository
from src.storage.yaml_sync import sync_yaml_monitors

logger = logging.getLogger(__name__)


class JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(log_format: str = "text") -> None:
    handler = logging.StreamHandler()
    if log_format == "json":
        handler.setFormatter(JsonLogFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s")
        )
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


async def _register_commands(bot: Bot) -> None:
    await bot.set_my_commands(
        [
            BotCommand(command="start", description="Главное меню"),
            BotCommand(command="add", description="Добавить монитор"),
            BotCommand(command="status", description="Сводка статуса"),
            BotCommand(command="incidents", description="Активные инциденты"),
            BotCommand(command="link", description="Связать мониторы в дерево"),
            BotCommand(command="tree", description="Дерево мониторов"),
            BotCommand(command="impact", description="Зависимые сервисы"),
            BotCommand(command="recheck", description="Перепроверить поддерево"),
            BotCommand(command="maintenance", description="Окно обслуживания"),
            BotCommand(command="heartbeats", description="Heartbeats"),
            BotCommand(command="expect", description="Проверка подстроки"),
            BotCommand(command="contract", description="JSON-контракт"),
            BotCommand(command="header", description="Секретный заголовок"),
            BotCommand(command="stats", description="Статистика 24ч"),
            BotCommand(command="export", description="Экспорт CSV"),
            BotCommand(command="cancel", description="Отменить анкету"),
            BotCommand(command="help", description="Список команд"),
        ]
    )


async def run_app() -> None:
    settings = load_settings(require_token=True)
    configure_logging(settings.log_format)

    secret_box = (
        SecretBox(settings.encryption_keys) if settings.encryption_keys else None
    )
    repo = SQLiteRepository(
        settings.db_path,
        max_tasks_per_user=settings.max_tasks_per_user,
        max_queue_size=settings.max_queue_size,
    )
    await repo.init_db()

    if settings.monitors_yaml_path and settings.mcp_owner_user_id:
        res = await sync_yaml_monitors(
            repo, settings.mcp_owner_user_id, settings.monitors_yaml_path
        )
        logger.info("Synced monitors.yaml: %s", res)

    bot = Bot(token=settings.bot_token)
    dp = Dispatcher()

    async def send_tg_alert(chat_id: int, text: str) -> None:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")

    batcher = AlertStormBatcher(
        sender=send_tg_alert, window_sec=settings.alert_batch_window_sec
    )
    incidents = IncidentEngine(
        repo=repo,
        batcher=batcher,
        escalation_interval_sec=settings.escalation_interval_sec,
    )
    prober = ProbeEngine(
        timeout_sec=settings.probe_timeout_sec,
        allow_private=settings.allow_private_endpoints,
        force_ipv4=settings.force_ipv4,
        secret_box=secret_box,
    )
    scheduler = MonitorScheduler(
        repo=repo,
        prober=prober,
        incidents=incidents,
        tick_sec=settings.scheduler_tick_sec,
        max_concurrent=settings.max_concurrent_probes,
        log_retention_days=settings.log_retention_days,
        rollup_retention_days=settings.rollup_retention_days,
    )
    ai_triage = AITriageService(
        api_url=settings.ai_api_url,
        api_key=settings.ai_api_key,
        model=settings.ai_model,
    )
    mcp = MCPServer(
        repo=repo,
        scheduler=scheduler,
        incidents=incidents,
        api_token=settings.mcp_api_token,
        owner_user_id=settings.mcp_owner_user_id,
        ai_triage=ai_triage,
    )
    web_cp = WebControlPlane(
        settings=settings,
        repo=repo,
        scheduler=scheduler,
        incidents=incidents,
        mcp=mcp,
    )

    allowlist = AllowlistMiddleware(
        settings.allowed_user_ids, allow_all_users=settings.allow_all_users
    )
    dp.message.middleware(allowlist)
    dp.callback_query.middleware(allowlist)
    throttle = ThrottleMiddleware(rate_limit_sec=settings.throttle_rate_sec)
    dp.message.middleware(throttle)
    dp.callback_query.middleware(throttle)
    setup_routers(dp)

    await _register_commands(bot)
    await scheduler.start()
    await web_cp.start()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, lambda: asyncio.create_task(dp.stop_polling()))
        except NotImplementedError:
            pass

    try:
        await dp.start_polling(
            bot,
            repo=repo,
            scheduler=scheduler,
            incidents=incidents,
            ai_triage=ai_triage,
            secret_box=secret_box,
        )
    finally:
        await scheduler.stop()
        await web_cp.stop()
        await repo.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(run_app())
