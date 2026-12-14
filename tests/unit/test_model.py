import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from harness.config import load_settings
from harness.model import Model


def settings(**overrides):
    return SimpleNamespace(
        **{
            "llm_base_url": "https://example.test/v1/",
            "llm_model": "test-model",
            "llm_api_key": "fake-key-never-log",
            "llm_input_price_inr_per_million": Decimal("10"),
            "llm_output_price_inr_per_million": Decimal("50"),
            "llm_max_output_tokens": 1024,
            "llm_temperature": None,
            "llm_reasoning_effort": None,
            "model_requests_per_minute": 0,
            **overrides,
        }
    )


def invoice_fields():
    return {
        "vendor_name": "Test Vendor",
        "gstin": None,
        "invoice_number": "T-01",
        "invoice_date": None,
        "po_number": None,
        "lines": [
            {
                "description": "Test item",
                "qty": 2.5,
                "unit_price": 100,
                "gst_rate": 18,
                "hsn": None,
                "unit": None,
                "line_no": None,
            }
        ],
        "invoice_total": 295,
        "bank_account": "001234567",
        "tax_type": "split",
        "uncertain": False,
    }


def envelope(content, *, status="completed"):
    return {
        "status": status,
        "output": [{"type": "message", "content": content}],
        "usage": {"input_tokens": 600, "output_tokens": 80, "total_tokens": 680},
    }


def test_extraction_sends_strict_read_only_request_and_records_usage():
    fields = invoice_fields()
    invoice = "test document\nकुल ₹295"

    def handle(request):
        assert str(request.url) == "https://example.test/v1/responses"
        assert request.headers["Authorization"] == "Bearer fake-key-never-log"
        payload = json.loads(request.content)
        assert payload["input"][-1] == {"role": "user", "content": invoice}
        assert (
            payload["input"][0]["content"]
            == "Extraction retry reason: model_output_invalid"
        )
        assert invoice not in payload["instructions"]
        assert payload["model"] == "test-model"
        assert payload["max_output_tokens"] == 1024
        assert payload["store"] is False
        assert {"temperature", "reasoning", "tools"}.isdisjoint(payload)
        assert payload["text"]["format"]["strict"] is True
        schema = payload["text"]["format"]["schema"]
        assert set(schema["required"]) == set(fields)
        assert schema["additionalProperties"] is False
        return httpx.Response(
            200, json=envelope([{"type": "output_text", "text": json.dumps(fields)}])
        )

    model = Model(settings(), transport=httpx.MockTransport(handle))
    assert (
        model.estimate(invoice, "model_output_invalid")[0] > model.estimate(invoice)[0]
    )
    result = model.extract(invoice, timeout=1, repair="model_output_invalid")
    assert result.pop("dispatch_ns") > 0
    assert result == {
        "data": fields,
        "tokens": 680,
        "input_tokens": 600,
        "output_tokens": 80,
        "cost_inr": pytest.approx(0.01),
        "error": None,
    }


@pytest.mark.parametrize(("effort", "expected"), [("none", 0), ("medium", None)])
def test_luna_sampling_defaults_follow_reasoning_effort(monkeypatch, tmp_path, effort, expected):
    monkeypatch.setenv("LLM_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("LLM_MODEL", "gpt-6-luna")
    monkeypatch.setenv("LLM_API_KEY", "fake-test-key")
    monkeypatch.setenv("LLM_REASONING_EFFORT", effort)
    monkeypatch.delenv("LLM_TEMPERATURE", raising=False)
    config = load_settings(tmp_path / ".env")

    def handle(request):
        body = json.loads(request.content)
        assert body["reasoning"] == {"effort": effort}
        assert body.get("temperature") == expected
        assert ("temperature" in body) == (expected is not None)
        return httpx.Response(200, json=envelope([
            {"type": "output_text", "text": json.dumps(invoice_fields())},
        ]))

    result = Model(config, transport=httpx.MockTransport(handle)).extract("test document", timeout=1)
    assert result["data"] == invoice_fields()


@pytest.mark.parametrize(
    "status,content,error",
    [
        ("completed", [{"type": "output_text", "text": "{"}], "model_output_invalid"),
        (
            "completed",
            [{"type": "output_text", "text": '{"vendor_name":"Test"}'}],
            "model_output_invalid",
        ),
        (
            "completed",
            [{"type": "refusal", "refusal": "private provider message"}],
            "model_refusal",
        ),
        (
            "incomplete",
            [{"type": "output_text", "text": "{"}],
            "model_output_incomplete",
        ),
    ],
)
def test_unusable_output_has_no_facts_and_preserves_usage(status, content, error):
    def handle(_request):
        return httpx.Response(200, json=envelope(content, status=status))

    model = Model(settings(), transport=httpx.MockTransport(handle))
    result = model.extract("invoice", timeout=1)
    assert result["data"] is None
    assert result["error"] == error
    assert result["tokens"] == 680


def test_invoice_number_outside_finite_float_range_is_rejected():
    fields = invoice_fields()
    fields["invoice_total"] = 10**400

    def handle(_request):
        return httpx.Response(
            200, json=envelope([{"type": "output_text", "text": json.dumps(fields)}])
        )

    model = Model(settings(), transport=httpx.MockTransport(handle))
    result = model.extract("invoice", timeout=1)
    assert result["data"] is None
    assert result["error"] == "model_output_invalid"


def test_missing_usage_reserves_the_request_and_discards_facts():
    def handle(_request):
        content = [{"type": "output_text", "text": json.dumps(invoice_fields())}]
        response = envelope(content)
        del response["usage"]
        return httpx.Response(200, json=response)

    model = Model(settings(), transport=httpx.MockTransport(handle))
    result = model.extract("invoice", timeout=1)
    assert result["data"] is None
    assert result["error"] == "model_usage_unavailable"
    assert (result["tokens"], result["cost_inr"]) == model.estimate("invoice")


def test_http_error_is_bounded_and_exposes_only_the_status_code():
    attempts = []

    def handle(request):
        attempts.append(request)
        payload = json.loads(request.content)
        assert payload["temperature"] == 0
        assert payload["reasoning"] == {"effort": "none"}
        return httpx.Response(429, json={"error": request.headers["Authorization"]})

    model = Model(
        settings(llm_temperature=0, llm_reasoning_effort="none"),
        transport=httpx.MockTransport(handle),
    )
    result = model.extract("invoice", timeout=1)
    assert len(attempts) == 1
    assert result["data"] is None
    assert result["error"] == "model_http_429"
    assert "fake-key" not in str(result)


def test_timeout_interrupts_the_http_call():
    interrupted = []

    async def handle(_request):
        try:
            await asyncio.sleep(10)
        finally:
            interrupted.append(True)

    model = Model(settings(), transport=httpx.MockTransport(handle))
    result = model.extract("invoice", timeout=0.05)
    assert interrupted == [True]
    assert result["error"] == "model_timeout"
    assert result["dispatch_ns"] > 0
    assert (result["tokens"], result["cost_inr"]) == model.estimate("invoice")


def test_model_pacing_deadline_prevents_dispatch():
    def handle(_request):
        pytest.fail("request exceeded the model pacing deadline")

    model = Model(settings(model_requests_per_minute=60), transport=httpx.MockTransport(handle))
    result = model.extract("invoice", timeout=0.1)
    assert result["error"] == "model_timeout"
    assert result["tokens"] == 0
    assert "dispatch_ns" not in result
