import json
import time
from types import SimpleNamespace

import httpx
import pytest

from harness import erp as erp_module, pacing
from harness.erp import ERP, ERPError


_BASE_URL = "http://erp.test"
_HOLD = {"invoice_id": "INV-0010", "reason": "qty_exceeds_grn"}


@pytest.mark.parametrize(("name", "args", "key", "error"), [
    ("release_payment", {"invoice_id": "INV-0010"}, "key", "unknown_tool"),
    ("get_po", {"po_number": "../_admin/reset"}, None, "invalid_arguments"),
    ("get_po", {"po_number": "PO-123", "url": "/payments/release"}, None, "invalid_arguments"),
    ("place_rejection", _HOLD, "key", "invalid_arguments"),
    ("place_hold", _HOLD, None, "invalid_idempotency_key"),
])
def test_invalid_tool_call_never_reaches_transport(name, args, key, error):
    def unexpected_request(request):
        pytest.fail(f"unexpected HTTP method {request.method}")

    with ERP(_BASE_URL, transport=httpx.MockTransport(unexpected_request)) as client:
        with pytest.raises(ERPError, match=error):
            client.call(name, args, key=key, deadline=time.monotonic() + 1)


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=0.0, sleeps=[])

    def sleep(delay):
        clock.sleeps.append(delay)
        clock.now += delay

    monkeypatch.setattr(erp_module, "time", SimpleNamespace(
        monotonic=lambda: clock.now, monotonic_ns=lambda: round(clock.now * 1e9), sleep=sleep,
    ))
    monkeypatch.setattr(pacing, "monotonic", lambda: clock.now)
    monkeypatch.setattr(pacing, "sleep", sleep)
    return clock


def test_rate_limit_and_postcommit_timeout_keep_identical_body_and_key(clock):
    responses = iter([
        httpx.Response(429, headers={"Retry-After": "2"}),
        httpx.Response(504),
        httpx.Response(200, json={"type": "hold", "id": "H-cafe", "idempotent_replay": True}),
    ])
    requests = []
    events = []

    def respond(request):
        requests.append((request.method, request.url.path, request.headers["Idempotency-Key"], request.content))
        return next(responses)

    with ERP(_BASE_URL, transport=httpx.MockTransport(respond)) as client:
        result = client.call(
            "place_hold", _HOLD, key="persistent-key", deadline=10,
            trace=lambda name, request, result: events.append((name, request, result)),
        )
    assert result["id"] == "H-cafe"
    assert requests == [requests[0]] * 3
    method, path, key, body = requests[0]
    assert (method, path, key, json.loads(body)) == ("POST", "/holds", "persistent-key", _HOLD)
    assert clock.sleeps == [2.0, 0.2]
    assert [result["status"] for _, _, result in events] == [429, 504, 200]
    assert events[1][2]["ambiguous"]


def test_erp_pacer_spaces_retries_and_traces_dispatch(clock):
    results = iter([httpx.Response(503), httpx.Response(200, json={"results": []})])
    trace = []

    with ERP(
        _BASE_URL, requests_per_second=1, transport=httpx.MockTransport(lambda request: next(results))
    ) as client:
        client.call(
            "search_vendors", {"q": "A & B Trading"}, deadline=4,
            trace=lambda name, request, result: trace.append(request["dispatch_ns"]),
        )

    assert trace == [1_000_000_000, 2_000_000_000]


def test_erp_recovers_after_a_burst_of_transient_failures(clock):
    results = iter([
        *[httpx.Response(503) for _ in range(6)],
        httpx.Response(200, json={"results": []}),
    ])

    with ERP(_BASE_URL, transport=httpx.MockTransport(lambda request: next(results))) as client:
        assert client.call("search_vendors", {"q": "A & B Trading"}, deadline=8) == {"results": []}

    assert clock.sleeps == [0.1, 0.2, 0.4, 0.8, 1.6, 2.0]


def test_retry_after_past_deadline_stops_without_another_request(clock):
    calls = []

    def slow_down(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "10"})

    with ERP(_BASE_URL, transport=httpx.MockTransport(slow_down)) as client:
        with pytest.raises(ERPError, match="deadline_exceeded") as error:
            client.call("get_po", {"po_number": "PO-123"}, deadline=3)
    assert error.value.status == 429
    assert len(calls) == 1
    assert clock.sleeps == []


def test_post_timeout_remains_ambiguous_after_a_conflict(clock):
    calls = []

    def respond(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ReadTimeout("credentials in raw transport error")
        return httpx.Response(409, json={"detail": "credentials in raw problem response"})

    with ERP(_BASE_URL, transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(ERPError, match="http_error") as error:
            client.call("place_hold", _HOLD, key="persistent-key", deadline=10)
    assert error.value.status == 409
    assert error.value.ambiguous
    assert "credentials" not in str(error.value)
    assert len(calls) == 2


def test_read_parameters_and_not_found_without_following_redirects():
    def respond(request):
        if request.url.path == "/grns":
            assert request.url.params == httpx.QueryParams(po="PO-123")
            return httpx.Response(200, json={"grns": []})
        if request.url.path == "/pos/PO-123":
            return httpx.Response(404)
        if request.url.path == "/vendors":
            assert request.url.params == httpx.QueryParams(q="A & B Trading")
            return httpx.Response(307, headers={"Location": "/_admin/reset"})
        pytest.fail("unexpected route")

    with ERP(_BASE_URL, transport=httpx.MockTransport(respond)) as client:
        observe_until = time.monotonic() + 1
        assert client.call("get_grns", {"po_number": "PO-123"}, deadline=observe_until) == {"grns": []}
        assert client.call("get_po", {"po_number": "PO-123"}, deadline=observe_until) is None
        with pytest.raises(ERPError) as error:
            client.call("search_vendors", {"q": "A & B Trading"}, deadline=observe_until)
        assert error.value.status == 307
