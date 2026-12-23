"""The opt-in keep-warm ping: off by default, inside its active hours only, and never fatal, without a database."""

import asyncio
from datetime import UTC, datetime

import pytest
from db.keepwarm import ActiveWindow, KeepWarm


def _at(hour: int, *, day: int = 7) -> datetime:
    return datetime(2026, 12, day, hour, 30, tzinfo=UTC)  # 2026-12-07 is a Monday


@pytest.mark.parametrize(
    ("hours", "hour", "active"),
    [
        pytest.param("", 3, True, id="no_hours_means_always"),
        pytest.param("7-19", 6, False, id="before_start"),
        pytest.param("7-19", 7, True, id="start_is_inclusive"),
        pytest.param("7-19", 18, True, id="last_hour"),
        pytest.param("7-19", 19, False, id="end_is_exclusive"),
        pytest.param("22-6", 23, True, id="wraps_midnight_evening"),
        pytest.param("22-6", 5, True, id="wraps_midnight_morning"),
        pytest.param("22-6", 12, False, id="wraps_midnight_day"),
        pytest.param("0-24", 12, True, id="the_whole_day"),
        pytest.param("22-0", 23, True, id="ends_at_midnight_inside"),
        pytest.param("22-0", 3, False, id="ends_at_midnight_outside"),
    ],
)
def test_the_window_follows_the_hours(hours: str, hour: int, active: bool) -> None:
    assert ActiveWindow(hours, "UTC", weekdays_only=False).contains(_at(hour)) is active


def test_hours_are_read_in_the_configured_timezone() -> None:
    window = ActiveWindow("7-19", "Europe/Paris", weekdays_only=False)
    assert window.contains(_at(6)) is True  # 07:30 in Paris
    assert window.contains(_at(18)) is False  # 19:30 in Paris


def test_weekdays_only_skips_the_weekend() -> None:
    window = ActiveWindow("", "UTC", weekdays_only=True)
    assert window.contains(_at(12, day=11)) is True  # Friday
    assert window.contains(_at(12, day=12)) is False  # Saturday


@pytest.mark.parametrize("hours", ["7", "a-b", "19-19", "7-25", "-1-5", "24-5"])
def test_unusable_hours_are_refused(hours: str) -> None:
    with pytest.raises(ValueError, match="DB_KEEPWARM_ACTIVE_HOURS"):
        ActiveWindow(hours, "UTC", weekdays_only=False)


async def _run_until(keep_warm: KeepWarm, done: asyncio.Event) -> None:
    keep_warm.start()
    try:
        await asyncio.wait_for(done.wait(), timeout=5)
    finally:
        await keep_warm.stop()


async def test_it_pings_on_every_interval_inside_the_window() -> None:
    pings: list[int] = []
    pinged_thrice = asyncio.Event()

    async def ping() -> bool:
        pings.append(1)
        if len(pings) == 3:
            pinged_thrice.set()
        return True

    keep_warm = KeepWarm(interval_s=0, window=ActiveWindow("", "UTC", False), ping=ping)
    await _run_until(keep_warm, pinged_thrice)
    assert len(pings) >= 3


async def test_it_does_not_ping_outside_the_window() -> None:
    pings: list[int] = []
    clock_reads = 0
    read_thrice = asyncio.Event()

    async def ping() -> bool:
        pings.append(1)
        return True

    def clock() -> datetime:
        nonlocal clock_reads
        clock_reads += 1
        if clock_reads == 3:
            read_thrice.set()
        return _at(3)

    keep_warm = KeepWarm(interval_s=0, window=ActiveWindow("7-19", "UTC", False), ping=ping, clock=clock)
    await _run_until(keep_warm, read_thrice)
    assert pings == []


async def test_a_failed_or_raising_ping_is_logged_and_the_loop_goes_on(caplog: pytest.LogCaptureFixture) -> None:
    outcomes = iter([False, RuntimeError("boom"), True])
    seen: list[str] = []
    pinged_thrice = asyncio.Event()

    async def ping() -> bool:
        outcome = next(outcomes, True)
        seen.append(repr(outcome))
        if len(seen) == 3:
            pinged_thrice.set()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    keep_warm = KeepWarm(interval_s=0, window=ActiveWindow("", "UTC", False), ping=ping)
    await _run_until(keep_warm, pinged_thrice)
    assert caplog.text.count("db.keepwarm.ping_failed") == 2


async def test_stop_ends_the_task_promptly_in_the_middle_of_a_long_interval() -> None:
    pinged = asyncio.Event()

    async def ping() -> bool:
        pinged.set()
        return True

    keep_warm = KeepWarm(interval_s=3600, window=ActiveWindow("", "UTC", False), ping=ping)
    keep_warm.start()
    await pinged.wait()
    await asyncio.wait_for(keep_warm.stop(), timeout=1)


async def test_a_cancellation_of_the_caller_waiting_on_stop_is_not_swallowed() -> None:
    pinging = asyncio.Event()
    cleaning_up = asyncio.Event()

    async def ping() -> bool:
        pinging.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cleaning_up.set()
            await asyncio.Event().wait()
            raise
        return True

    keep_warm = KeepWarm(interval_s=3600, window=ActiveWindow("", "UTC", False), ping=ping)
    keep_warm.start()
    await pinging.wait()
    stopping = asyncio.create_task(keep_warm.stop())
    await cleaning_up.wait()
    stopping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping


async def test_a_stopped_handle_can_start_again_and_a_live_one_is_not_started_twice() -> None:
    pings: list[int] = []
    pinged = asyncio.Event()

    async def ping() -> bool:
        pings.append(1)
        pinged.set()
        return True

    keep_warm = KeepWarm(interval_s=3600, window=ActiveWindow("", "UTC", False), ping=ping)
    keep_warm.start()
    keep_warm.start()
    await asyncio.wait_for(pinged.wait(), timeout=5)
    await keep_warm.stop()
    assert pings == [1]

    pinged.clear()
    keep_warm.start()
    await asyncio.wait_for(pinged.wait(), timeout=5)
    await keep_warm.stop()
    assert pings == [1, 1]
