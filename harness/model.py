"""Configurable, read-only invoice extraction through the Responses API."""

import asyncio
import json
import math
from decimal import Decimal
from pathlib import Path
from time import monotonic, monotonic_ns
from typing import TYPE_CHECKING, NotRequired, TypedDict

import httpx
from jsonschema import Draft202012Validator

from harness.pacing import Pacer, PaceTimeout

if TYPE_CHECKING:
    from .config import Settings


PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts" / "extract_invoice.txt"
NULLABLE_STRING = {"type": ["string", "null"]}
NULLABLE_NUMBER = {"type": ["number", "null"]}


def _object_schema(properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


EXTRACTION_SCHEMA = _object_schema(
    {
        "vendor_name": NULLABLE_STRING,
        "gstin": NULLABLE_STRING,
        "invoice_number": NULLABLE_STRING,
        "invoice_date": NULLABLE_STRING,
        "po_number": NULLABLE_STRING,
        "lines": {
            "type": "array",
            "items": _object_schema(
                {
                    "description": NULLABLE_STRING,
                    "qty": NULLABLE_NUMBER,
                    "unit_price": NULLABLE_NUMBER,
                    "gst_rate": NULLABLE_NUMBER,
                    "hsn": NULLABLE_STRING,
                    "unit": NULLABLE_STRING,
                    "line_no": {"type": ["integer", "null"]},
                }
            ),
        },
        "invoice_total": NULLABLE_NUMBER,
        "bank_account": NULLABLE_STRING,
        "tax_type": {"type": ["string", "null"], "enum": ["split", "igst", None]},
        "uncertain": {"type": "boolean"},
    }
)
EXTRACTION_VALIDATOR = Draft202012Validator(EXTRACTION_SCHEMA)


class ExtractionResult(TypedDict):
    data: dict | None
    tokens: int
    cost_inr: float
    error: str | None
    dispatch_ns: NotRequired[int]
    input_tokens: NotRequired[int]
    output_tokens: NotRequired[int]


class Model:
    def __init__(
        self, settings: "Settings", *, transport: httpx.AsyncBaseTransport | None = None
    ):
        if not settings.llm_model or not settings.llm_api_key:
            raise ValueError(
                "Set LLM_MODEL and LLM_API_KEY for live invoice extraction"
            )
        input_price = settings.llm_input_price_inr_per_million
        output_price = settings.llm_output_price_inr_per_million
        if input_price is None or output_price is None:
            raise ValueError(
                "Set both LLM token prices in INR for live invoice extraction"
            )
        self._input_price = Decimal(input_price)
        self._output_price = Decimal(output_price)
        self._max_output_tokens = settings.llm_max_output_tokens
        self._temperature = settings.llm_temperature
        self._reasoning_effort = settings.llm_reasoning_effort
        self._model = settings.llm_model
        self._api_key = settings.llm_api_key
        self._transport = transport
        rate = settings.model_requests_per_minute
        self._pacer = Pacer(60 / rate) if rate else None
        try:
            base_url = httpx.URL(settings.llm_base_url.rstrip("/"))
        except httpx.InvalidURL:
            raise ValueError("Set a valid LLM_BASE_URL") from None
        if (
            not base_url.is_absolute_url
            or base_url.scheme not in {"http", "https"}
            or base_url.userinfo
            or base_url.query
            or base_url.fragment
        ):
            raise ValueError(
                "Set LLM_BASE_URL to an HTTP(S) base URL without credentials or a query"
            )
        self._endpoint = f"{base_url}/responses"
        self._instructions = PROMPT_PATH.read_text(encoding="utf-8")

    def _payload(self, text: str, repair: str | None) -> dict:
        inputs = [{"role": "user", "content": text}]
        if repair is not None:
            inputs.insert(
                0, {"role": "user", "content": f"Extraction retry reason: {repair}"}
            )
        payload = {
            "model": self._model,
            "instructions": self._instructions,
            "input": inputs,
            "max_output_tokens": self._max_output_tokens,
            "store": False,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "invoice_fields",
                    "strict": True,
                    "schema": EXTRACTION_SCHEMA,
                }
            },
        }
        if self._temperature is not None:
            payload["temperature"] = self._temperature
        if self._reasoning_effort is not None:
            payload["reasoning"] = {"effort": self._reasoning_effort}
        return payload

    def _cost(self, input_tokens: int, output_tokens: int) -> float:
        return float(
            (input_tokens * self._input_price + output_tokens * self._output_price)
            / 1_000_000
        )

    def _estimate_payload(self, payload: dict) -> tuple[int, float]:
        # Allow one token per transmitted byte, plus room for provider message framing.
        input_tokens = len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) + 64
        return input_tokens + self._max_output_tokens, self._cost(
            input_tokens, self._max_output_tokens
        )

    def estimate(self, text: str, repair: str | None = None) -> tuple[int, float]:
        return self._estimate_payload(self._payload(text, repair))

    async def _request(
        self, payload: dict, deadline: float, result: ExtractionResult,
    ) -> httpx.Response:
        async with httpx.AsyncClient(transport=self._transport, trust_env=False) as client:
            if self._pacer is not None:
                self._pacer.wait(deadline)
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise PaceTimeout("request deadline exceeded")
            async with asyncio.timeout(remaining):
                result["dispatch_ns"] = monotonic_ns()
                return await client.post(
                    self._endpoint,
                    json=payload,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    timeout=remaining,
                )

    def extract(
        self, text: str, *, timeout: float, repair: str | None = None
    ) -> ExtractionResult:
        if timeout <= 0:
            return {
                "data": None,
                "tokens": 0,
                "cost_inr": 0.0,
                "error": "model_timeout",
            }

        deadline = monotonic() + timeout
        payload = self._payload(text, repair)
        reserved_tokens, reserved_cost = self._estimate_payload(payload)
        result: ExtractionResult = {
            "data": None,
            "tokens": reserved_tokens,
            "cost_inr": reserved_cost,
            "error": None,
        }
        try:
            response = asyncio.run(self._request(payload, deadline, result))
        except PaceTimeout:
            result.update(tokens=0, cost_inr=0.0, error="model_timeout")
            return result
        except (TimeoutError, httpx.TimeoutException):
            result["error"] = "model_timeout"
            return result
        except httpx.RequestError:
            result["error"] = "model_transport_error"
            return result

        try:
            envelope = response.json()
        except (ValueError, RecursionError):
            envelope = None
        usage = _usage(envelope)
        if usage is not None:
            input_tokens, output_tokens = usage
            result["input_tokens"] = input_tokens
            result["output_tokens"] = output_tokens
            result["tokens"] = input_tokens + output_tokens
            result["cost_inr"] = self._cost(input_tokens, output_tokens)

        if not response.is_success:
            result["error"] = f"model_http_{response.status_code}"
        elif not isinstance(envelope, dict):
            result["error"] = "model_response_invalid"
        elif usage is None:
            result["error"] = "model_usage_unavailable"
        else:
            result["data"], result["error"] = _extraction(envelope)
        return result


def _usage(envelope) -> tuple[int, int] | None:
    usage = envelope.get("usage") if isinstance(envelope, dict) else None
    if not isinstance(usage, dict):
        return None
    input_tokens = usage.get("input_tokens")
    output_tokens = usage.get("output_tokens")
    if (
        type(input_tokens) is int
        and input_tokens >= 0
        and type(output_tokens) is int
        and output_tokens >= 0
    ):
        return input_tokens, output_tokens
    return None


def _finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Nonfinite JSON number")
    return number


def _finite_int(value: str) -> int:
    _finite_float(value)
    return int(value)


def _extraction(envelope: dict) -> tuple[dict | None, str | None]:
    if envelope.get("status") == "incomplete":
        return None, "model_output_incomplete"
    if envelope.get("status") != "completed" or not isinstance(
        envelope.get("output"), list
    ):
        return None, "model_response_invalid"

    output_parts = []
    for item in envelope["output"]:
        if (
            not isinstance(item, dict)
            or item.get("type") != "message"
            or not isinstance(item.get("content"), list)
        ):
            continue
        for content in item["content"]:
            if not isinstance(content, dict):
                continue
            if content.get("type") == "refusal":
                return None, "model_refusal"
            if content.get("type") == "output_text" and isinstance(
                content.get("text"), str
            ):
                output_parts.append(content["text"])

    try:
        data = json.loads(
            "".join(output_parts),
            parse_float=_finite_float,
            parse_int=_finite_int,
            parse_constant=_finite_float,
        )
        if EXTRACTION_VALIDATOR.is_valid(data):
            return data, None
    except (ValueError, RecursionError):
        pass
    return None, "model_output_invalid"
