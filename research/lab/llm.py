"""OpenRouter (OpenAI-compatible) client. Reports real token usage AND the real billed cost.

OpenRouter returns usage.cost (USD) when the request sets usage={"include": true}, so cost figures
in the results are measured, not computed from a price table.
"""
import os
import random
import time
from dataclasses import dataclass

import httpx

BASE_URL = os.environ.get("LLM_BASE_URL", "https://openrouter.ai/api/v1")


@dataclass
class Reply:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float


class ProviderError(Exception):
    pass


_client = httpx.Client(timeout=float(os.environ.get("LLM_TIMEOUT_S", "90")))


def complete(model: str, messages: list[dict], max_tokens: int = 1500, extra: dict | None = None,
             retries: int = 3) -> Reply:
    payload = {"model": model, "messages": messages, "temperature": 0, "max_tokens": max_tokens,
               "response_format": {"type": "json_object"}, "usage": {"include": True}, **(extra or {})}
    headers = {"Authorization": f"Bearer {os.environ['LLM_API_KEY']}"}
    last = ""
    for attempt in range(retries + 1):
        try:
            resp = _client.post(f"{BASE_URL}/chat/completions", json=payload, headers=headers)
        except httpx.HTTPError as exc:
            last = f"network: {exc!r}"
        else:
            if resp.status_code == 200:
                data = resp.json()
                if "choices" in data:
                    usage = data.get("usage") or {}
                    return Reply(text=data["choices"][0]["message"].get("content") or "",
                                 model=data.get("model", model),
                                 input_tokens=usage.get("prompt_tokens", 0),
                                 output_tokens=usage.get("completion_tokens", 0),
                                 cost_usd=float(usage.get("cost") or 0.0))
                last = f"bad body: {str(data)[:200]}"
            else:
                last = f"HTTP {resp.status_code}: {resp.text[:200]}"
                if resp.status_code == 400 and "response_format" in payload and "response_format" in resp.text:
                    payload.pop("response_format")  # provider has no JSON mode: rely on the prompt + validator
                    continue
                if resp.status_code != 429 and resp.status_code < 500:
                    break
        if attempt < retries:
            time.sleep(2 ** attempt + random.random())
    raise ProviderError(last)
