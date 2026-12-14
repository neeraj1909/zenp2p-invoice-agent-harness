"""Load process configuration with a local dotenv file as a fallback."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from dotenv import dotenv_values


_DEFAULT_ERP_URL = "http://127.0.0.1:8100"
_DEFAULT_LLM_BASE_URL = "https://api.openai.com/v1"


@dataclass(frozen=True)
class Settings:
    database_url: str = field(default="", repr=False)
    erp_url: str = _DEFAULT_ERP_URL
    llm_api_key: str = field(default="", repr=False)
    llm_model: str = ""
    workers: int = 4
    llm_base_url: str = _DEFAULT_LLM_BASE_URL
    llm_input_price_inr_per_million: Decimal | None = None
    llm_output_price_inr_per_million: Decimal | None = None
    llm_max_output_tokens: int = 1024
    llm_temperature: float | None = None
    llm_reasoning_effort: str | None = None
    model_requests_per_minute: int = 0
    erp_requests_per_second: int = 0


def load_settings(env_file: Path = Path(".env")) -> Settings:
    file_values = dotenv_values(env_file, interpolate=False)

    def value(name: str, default: str = "") -> str:
        file_value = file_values.get(name)
        return os.environ.get(name, default if file_value is None else file_value)

    def price(name: str, fallback: Decimal | None) -> Decimal | None:
        raw = value(name)
        if not raw:
            return fallback
        try:
            amount = Decimal(raw)
        except InvalidOperation:
            raise ValueError(f"{name} must be a nonnegative INR amount") from None
        if not amount.is_finite() or amount < 0:
            raise ValueError(f"{name} must be a nonnegative INR amount")
        return amount

    workers = _integer("WORKERS", value("WORKERS", "4"))
    max_output_tokens = _integer(
        "LLM_MAX_OUTPUT_TOKENS", value("LLM_MAX_OUTPUT_TOKENS", "1024")
    )
    base_url = value("LLM_BASE_URL", _DEFAULT_LLM_BASE_URL).rstrip("/")
    model = value("LLM_MODEL")
    is_openai_luna = base_url == _DEFAULT_LLM_BASE_URL and model == "gpt-6-luna"
    reasoning_effort = value("LLM_REASONING_EFFORT") or ("none" if is_openai_luna else None)
    raw_temperature = value("LLM_TEMPERATURE")
    if not raw_temperature and is_openai_luna and reasoning_effort == "none":
        raw_temperature = "0"
    temperature = None
    if raw_temperature:
        try:
            temperature = float(raw_temperature)
        except ValueError:
            raise ValueError("LLM_TEMPERATURE must be between 0 and 2") from None
        if not 0 <= temperature <= 2:
            raise ValueError("LLM_TEMPERATURE must be between 0 and 2")

    # OpenAI Standard short-context rates of $0.10 and $0.50 per million at ₹100/USD.
    default_input_price = Decimal("10") if is_openai_luna else None
    default_output_price = Decimal("50") if is_openai_luna else None

    return Settings(
        database_url=value("DATABASE_URL"),
        erp_url=value("ERP_URL", _DEFAULT_ERP_URL).rstrip("/"),
        llm_api_key=value("LLM_API_KEY"),
        llm_model=model,
        workers=workers,
        llm_base_url=base_url,
        llm_input_price_inr_per_million=price(
            "LLM_INPUT_PRICE_INR_PER_MILLION", default_input_price
        ),
        llm_output_price_inr_per_million=price(
            "LLM_OUTPUT_PRICE_INR_PER_MILLION", default_output_price
        ),
        llm_max_output_tokens=max_output_tokens,
        llm_temperature=temperature,
        llm_reasoning_effort=reasoning_effort,
        model_requests_per_minute=_integer(
            "MODEL_REQUESTS_PER_MINUTE", value("MODEL_REQUESTS_PER_MINUTE", "0"), minimum=0
        ),
        erp_requests_per_second=_integer(
            "ERP_REQUESTS_PER_SECOND", value("ERP_REQUESTS_PER_SECOND", "0"), minimum=0
        ),
    )


def _integer(name: str, raw: str, *, minimum: int = 1) -> int:
    constraint = "positive" if minimum else "nonnegative"
    try:
        number = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be a {constraint} integer") from None
    if number < minimum:
        raise ValueError(f"{name} must be a {constraint} integer")
    return number
