from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from time import monotonic, sleep as real_sleep

import pytest

from harness import pacing
from harness.config import load_settings
from harness.pacing import Pacer, PaceTimeout


@pytest.fixture
def clock(monkeypatch):
    def now():
        return now.value

    now.value = 0.0

    def sleep(delay):
        now.value += delay

    monkeypatch.setattr(pacing, "monotonic", now)
    monkeypatch.setattr(pacing, "sleep", sleep)
    return now


def test_workers_receive_spaced_permits(clock):
    workers = 4
    ready = Barrier(workers)
    pacer = Pacer(0.5)

    def wait():
        ready.wait(timeout=2)
        return pacer.wait(deadline=5)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        grants = [pool.submit(wait) for _ in range(workers)]
        assert sorted(grant.result(timeout=2) for grant in grants) == [0.5, 1, 1.5, 2]

    # A resumed process starts with one period of separation from previous work.
    resumed = Pacer(0.5)
    assert resumed.wait(deadline=5) == 2.5


def test_too_late_permit_leaves_next_slot_available(clock):
    pacer = Pacer(1)
    with pytest.raises(PaceTimeout, match="no request permit"):
        pacer.wait(deadline=1)
    assert clock() == 0
    assert pacer.wait(deadline=2) == 1


def test_wait_uses_the_caller_deadline_when_another_worker_holds_the_lock(monkeypatch):
    started_sleep = Event()
    release_sleep = Event()

    def sleep(delay):
        started_sleep.set()
        assert release_sleep.wait(timeout=2)
        real_sleep(delay)

    monkeypatch.setattr(pacing, "sleep", sleep)
    pacer = Pacer(0.1)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(pacer.wait, monotonic() + 2)
        try:
            assert started_sleep.wait(timeout=1)
            with pytest.raises(PaceTimeout):
                pacer.wait(deadline=monotonic() + 0.01)
        finally:
            release_sleep.set()
        first.result(timeout=2)


def test_rate_settings_support_disable_and_env_file(monkeypatch, tmp_path):
    monkeypatch.delenv("MODEL_REQUESTS_PER_MINUTE", raising=False)
    monkeypatch.delenv("ERP_REQUESTS_PER_SECOND", raising=False)
    env_file = tmp_path / ".env"
    settings = load_settings(env_file)
    assert settings.model_requests_per_minute == settings.erp_requests_per_second == 0

    env_file.write_text("MODEL_REQUESTS_PER_MINUTE=49\nERP_REQUESTS_PER_SECOND=20\n")
    settings = load_settings(env_file)
    assert (settings.model_requests_per_minute, settings.erp_requests_per_second) == (49, 20)
    monkeypatch.setenv("MODEL_REQUESTS_PER_MINUTE", "0")
    assert load_settings(env_file).model_requests_per_minute == 0
