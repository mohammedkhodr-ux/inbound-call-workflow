"""Opt-in keep-warm: one cheap query every few minutes so the managed Postgres never idles into its suspend.

Mistral Cloud suspends the app database after 5 minutes without a query, and the first request afterwards pays
0.6 to 1.1 s to reconnect. Off by default (``DB_KEEPWARM_ENABLED=true`` turns it on); a suspended database is free,
a kept-warm one is not, so ``DB_KEEPWARM_ACTIVE_HOURS`` limits it to the hours people use the app.

``start_keep_warm()`` returns a handle to ``await handle.stop()`` on shutdown, or ``None`` while disabled. Its
``settings`` set the cadence and the window; the ping always goes through the app's engine (``db.engine``).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from env.db import Env, env

from . import engine

_log = logging.getLogger(__name__)

_PING_TIMEOUT_S = 10.0
_WEEKEND = frozenset({5, 6})


class ActiveWindow:
    """The local hours (and optionally weekdays) the ping runs; ``start == end`` is refused, ``22-6`` wraps midnight."""

    def __init__(self, hours: str, timezone: str, weekdays_only: bool) -> None:
        self.hours = _parse_hours(hours)
        self.zone = _parse_zone(timezone)
        self.weekdays_only = weekdays_only

    def contains(self, moment: datetime) -> bool:
        local = moment.astimezone(self.zone)
        if self.weekdays_only and local.weekday() in _WEEKEND:
            return False
        if self.hours is None:
            return True
        start, end = self.hours
        return start <= local.hour < end if start < end else local.hour >= start or local.hour < end


def _parse_zone(timezone: str) -> ZoneInfo:
    try:
        return ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"DB_KEEPWARM_TIMEZONE must be an IANA zone like Europe/Paris, got {timezone!r}") from None


def _parse_hours(hours: str) -> tuple[int, int] | None:
    if not hours.strip():
        return None
    try:
        start, end = (int(part) for part in hours.split("-"))
    except ValueError:
        raise ValueError(f"DB_KEEPWARM_ACTIVE_HOURS must look like 7-19, got {hours!r}") from None
    if not (0 <= start <= 23 and 0 <= end <= 24 and start != end):
        raise ValueError(f"DB_KEEPWARM_ACTIVE_HOURS needs hours in 0-24 that differ, got {hours!r}")
    return start, end


class KeepWarm:
    def __init__(
        self,
        *,
        interval_s: float,
        window: ActiveWindow,
        ping: Callable[[], Awaitable[bool]],
        clock: Callable[[], datetime] = lambda: datetime.now(ZoneInfo("UTC")),
    ) -> None:
        self._interval_s = interval_s
        self._window = window
        self._ping = ping
        self._clock = clock
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run(), name="db-keep-warm")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise

    async def _run(self) -> None:
        while True:
            if self._window.contains(self._clock()):
                try:
                    reached = await self._ping()
                except Exception:
                    reached = False
                if not reached:
                    _log.warning("db.keepwarm.ping_failed")
            await asyncio.sleep(self._interval_s)


def start_keep_warm(settings: Env = env) -> KeepWarm | None:
    if not settings.db_keepwarm_enabled:
        return None

    async def ping() -> bool:
        return await engine.ping(timeout_s=_PING_TIMEOUT_S)

    window = ActiveWindow(
        settings.db_keepwarm_active_hours, settings.db_keepwarm_timezone, settings.db_keepwarm_weekdays_only
    )
    keep_warm = KeepWarm(interval_s=settings.db_keepwarm_interval_s, window=window, ping=ping)
    keep_warm.start()
    return keep_warm
