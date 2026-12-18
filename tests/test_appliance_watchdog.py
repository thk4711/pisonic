"""Worker-only stalls must not be concealed by unrelated healthy threads."""

from unittest import mock

from appliance_watchdog import ApplianceWatchdog, WorkerProgress


def test_stalled_adc_with_live_metadata_withholds_and_latches_health():
    now = [0.0]

    def clock():
        return now[0]

    adc = WorkerProgress(clock)
    metadata = WorkerProgress(clock)
    feed = mock.Mock()
    live = mock.Mock()
    live.is_alive.return_value = True
    health = ApplianceWatchdog(
        feed, [("adc", live, adc), ("metadata", live, metadata)], clock=clock
    )
    assert health.check()
    now[0] = 21
    metadata.working()
    assert not health.check()
    assert health.failure == "adc stalled"
    adc.working()
    assert not health.check()
    feed.assert_called_once()


def test_indefinite_standby_is_healthy_but_dead_display_is_not():
    now = [0.0]
    progress = WorkerProgress(lambda: now[0])
    progress.waiting()
    live = mock.Mock()
    live.is_alive.return_value = True
    health = ApplianceWatchdog(mock.Mock(), [("display", live, progress)], clock=lambda: now[0])
    now[0] = 10000
    assert health.check()
    live.is_alive.return_value = False
    assert not health.check()
    assert health.failure == "display exited"


def test_control_worker_becomes_watchable_after_idle_wait():
    now = [0.0]
    progress = WorkerProgress(lambda: now[0])
    progress.waiting()
    now[0] = 100
    assert not progress.stalled(now[0], 20)
    progress.working()
    assert not progress.stalled(119, 20)
    assert progress.stalled(121, 20)


def test_monitor_thread_starts_and_closes():
    feed = mock.Mock()
    health = ApplianceWatchdog(feed, [])
    health.start()
    health.close()
    assert not health._thread.is_alive()
    feed.assert_called_once()
