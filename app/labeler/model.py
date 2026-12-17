"""Model providers and output/validation/result data models for the labeling agent."""
import json
import random
import time
from dataclasses import asdict, dataclass, field
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from app.config import settings

Label = Literal["VIOLATING", "ALLOWED", "NEEDS_REVIEW"]


# ---------- 1. LLM providers ----------

@dataclass
class LLMResponse:
    text: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0


class ProviderError(Exception):
    """Operational failure (timeout, 5xx, rate limit, auth). Never turned into a label."""

    def __init__(self, message: str, code: str = "provider_error", retryable: bool = True):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class OpenAICompatibleProvider:
    """Any endpoint speaking POST {base_url}/chat/completions (OpenAI, Groq, OpenRouter, Ollama...)."""

    def __init__(self, base_url: str, api_key: str, model: str,
                 connect_timeout_s: float = 5.0, read_timeout_s: float = 20.0,
                 temperature: float = 0.0, max_tokens: int = 1500, json_mode: bool = True, retries: int = 2):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self.connect_timeout_s = connect_timeout_s
        self.read_timeout_s = read_timeout_s
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.json_mode = json_mode
        self.retries = retries
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        timeout = httpx.Timeout(connect=connect_timeout_s, read=read_timeout_s, write=10.0, pool=5.0)
        self._client = httpx.Client(headers=headers, timeout=timeout)

    @property
    def name(self) -> str:
        return self.model

    def complete(self, messages: list[dict], deadline: float | None = None) -> LLMResponse:
        payload = {"model": self.model, "messages": messages, "temperature": self.temperature}
        if self.max_tokens > 0:
            payload["max_tokens"] = self.max_tokens
        if self.json_mode:
            payload["response_format"] = {"type": "json_object"}

        last_error = ""
        last_code = "provider_error"
        last_retryable = True

        for attempt in range(self.retries + 1):
            req_timeout = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 1.0:
                    raise ProviderError("task deadline exceeded before LLM call", code="timeout", retryable=True)
                req_timeout = httpx.Timeout(
                    connect=min(self.connect_timeout_s, remaining),
                    read=min(self.read_timeout_s, remaining),
                    write=min(10.0, remaining),
                    pool=min(5.0, remaining),
                )

            retry_after: float | None = None
            try:
                resp = self._client.post(self.url, json=payload, timeout=req_timeout)
            except httpx.TimeoutException as exc:
                last_error, last_code, last_retryable = f"timeout: {exc!r}", "timeout", True
            except httpx.HTTPError as exc:
                last_error, last_code, last_retryable = f"network error: {exc!r}", "network_error", True
            else:
                if resp.status_code == 200:
                    return self._parse(resp.json())
                last_error = f"HTTP {resp.status_code}: {resp.text[:300]}"
                if resp.status_code in (401, 402, 403):
                    raise ProviderError(last_error, code="auth_error", retryable=False)
                if resp.status_code == 429:
                    last_code, last_retryable = "rate_limit", True
                    if resp.headers.get("Retry-After"):
                        try:
                            retry_after = min(15.0, float(resp.headers["Retry-After"]))
                        except ValueError:
                            retry_after = None
                elif resp.status_code >= 500:
                    last_code, last_retryable = "server_error", True
                elif resp.status_code == 400 and "response_format" in payload and "response_format" in resp.text:
                    payload.pop("response_format")
                    continue
                else:
                    raise ProviderError(last_error, code="bad_request", retryable=False)

            if attempt < self.retries:
                wait = retry_after if retry_after is not None else (2 ** attempt + random.random())
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= wait + 1.5:
                        raise ProviderError(f"task deadline exceeded ({last_error})", code="timeout", retryable=True)
                time.sleep(wait)
        raise ProviderError(last_error, code=last_code, retryable=last_retryable)

    def _parse(self, data: dict) -> LLMResponse:
        try:
            usage = data.get("usage") or {}
            return LLMResponse(
                text=data["choices"][0]["message"]["content"] or "",
                model=data.get("model", self.model),
                input_tokens=usage.get("prompt_tokens", 0),
                output_tokens=usage.get("completion_tokens", 0),
            )
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError(f"unexpected response shape: {exc!r}", code="bad_response", retryable=True)


class MockProvider:
    """Offline stub for UI smoke clicks and tests. Always answers NEEDS_REVIEW."""

    name = "mock"

    def complete(self, messages: list[dict], deadline: float | None = None) -> LLMResponse:
        answer = {
            "section_checks": {},
            "label": "NEEDS_REVIEW",
            "policy_sections": [],
            "evidence": [],
            "observations": [],
            "rationale": "Mock provider: no language model is configured (set LLM_PROVIDER=openai).",
            "confidence": 0.0,
        }
        return LLMResponse(text=json.dumps(answer), model="mock")


def get_provider():
    if settings.llm_provider == "mock":
        return MockProvider()
    if settings.llm_provider == "openai":
        return OpenAICompatibleProvider(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            model=settings.llm_model,
            connect_timeout_s=settings.llm_connect_timeout_s,
            read_timeout_s=settings.llm_read_timeout_s,
            temperature=settings.llm_temperature,
            max_tokens=settings.llm_max_tokens,
            json_mode=settings.llm_json_mode,
        )
    raise ValueError(f"Unknown LLM_PROVIDER: {settings.llm_provider}")


# ---------- 2. Output, validation & result models ----------

class EvidenceItem(BaseModel):
    section: str
    field: str
    quote: str


class ModelOutput(BaseModel):
    section_checks: dict[str, str] = Field(default_factory=dict)
    label: Label
    policy_sections: list[str] = []
    evidence: list[EvidenceItem] = []
    observations: list[str] = []
    rationale: str = ""
    confidence: float = Field(ge=0, le=1)


@dataclass
class ValidationResult:
    output: ModelOutput | None = None
    spans: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.output is not None and not self.errors


@dataclass
class LabelResult:
    label: str
    policy_sections: list[str]
    evidence: list[dict]
    observations: list[str]
    rationale: str
    confidence: float
    policy_version: str
    section_checks: dict[str, str] = field(default_factory=dict)
    router_signals: list[str] = field(default_factory=list)
    route: str = "auto"
    system_generated: bool = False
    validation_notes: list[str] = field(default_factory=list)
    model: str = ""
    prompt_hash: str = ""
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0

    def to_dict(self) -> dict:
        return asdict(self)

    def public_view(self, job_id: str) -> dict:
        return {
            "job_id": job_id,
            "label": self.label,
            "policy_sections": self.policy_sections,
            "evidence": [span["quote"] for span in self.evidence],
            "rationale": self.rationale,
            "confidence": self.confidence,
            "policy_version": self.policy_version,
        }
