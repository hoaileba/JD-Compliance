import json
import os
import tempfile

# Must be set before `app` is imported: tests use throwaway SQLite + in-memory queue/cache.
os.environ["DATABASE_URL"] = f"sqlite:///{tempfile.mkdtemp()}/test.db"
os.environ["RABBITMQ_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["DEFAULT_POLICY_VERSION"] = "v1"
os.environ["ROUTER_HISTORY_PATH"] = ""
os.environ["LLM_PROVIDER"] = "mock"
os.environ["RETRY_BACKOFF_BASE_S"] = "0"
os.environ["LOG_DIR"] = ""

import pytest  # noqa: E402

from app.config import ROOT_DIR  # noqa: E402
from app.database import Base, engine, reset_store  # noqa: E402
from app.labeler import LLMResponse, ProviderError  # noqa: E402

POLICY_V1 = json.loads((ROOT_DIR / "policies" / "v1.json").read_text())

FEE_POSTING = {
    "title": "Data Entry Clerk",
    "company_profile": None,
    "description": "Work from home. Pay a $50 training fee before hiring. Contact us on Telegram.",
    "requirements": "None",
    "benefits": None,
    "salary_range": None,
    "has_company_logo": 0,
}


class ScriptedProvider:
    """Test double: returns pre-written answers in order. Not a model."""

    name = "scripted"

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list[list[dict]] = []

    def complete(self, messages):
        self.calls.append(messages)
        ans = self.answers.pop(0)
        if isinstance(ans, Exception):
            raise ans
        text = ans if isinstance(ans, str) else json.dumps(ans)
        return LLMResponse(text=text, model="scripted", input_tokens=100, output_tokens=20)


def answer(label="ALLOWED", sections=(), evidence=(), confidence=0.8):
    return {"label": label, "policy_sections": list(sections), "evidence": list(evidence),
            "observations": [], "rationale": "test", "confidence": confidence}


FEE_ANSWER = answer("VIOLATING", ["§1"], [{"section": "§1", "field": "description",
                                         "quote": "Pay a $50 training fee before hiring."}], 0.9)


@pytest.fixture(autouse=True)
def fresh_db():
    from app.database import schema  # noqa: F401

    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    reset_store()
    yield


__all__ = ["ScriptedProvider", "ProviderError", "answer", "FEE_ANSWER", "FEE_POSTING", "POLICY_V1"]
