from aiogram import Dispatcher

from src.interfaces.telegram.routers import (
    common,
    heartbeats,
    incidents,
    monitors,
    tree,
)


def setup_routers(dp: Dispatcher) -> None:
    """Register domain routers first and common (with fallback) LAST."""
    dp.include_router(monitors.router)
    dp.include_router(incidents.router)
    dp.include_router(heartbeats.router)
    dp.include_router(tree.router)
    dp.include_router(common.router)
