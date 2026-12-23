"""The AI judge's provider chain: Claude first, then GLM, then the rule-based checks.

No network: both providers are replaced by fakes.
"""
import json
from types import SimpleNamespace

import anthropic
import pytest

import reasoner
from reasoner import ClaudeBackend, HeuristicBrain, LLMReasoner, SoketBackend


class FakeMessages:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def create(self, **kw):
        self.calls.append(kw)
        r = self.replies.pop(0) if self.replies else self.replies_default
        if isinstance(r, Exception):
            raise r
        return r

    replies_default = None


class FakeClaude:
    def __init__(self, replies):
        self.messages = FakeMessages(replies)
        self.beta = SimpleNamespace(messages=self.messages)

    def with_options(self, **kw):
        return self


def claude_reply(obj, stop="end_turn"):
    return SimpleNamespace(stop_reason=stop, content=[
        SimpleNamespace(type="thinking", thinking=""),
        SimpleNamespace(type="text", text=json.dumps(obj))])


VERDICT = {"claim": "python", "verdict": "supported", "confidence": 0.9,
           "evidence": ["Python at Acme"], "reasoning": "listed"}


@pytest.fixture
def chain(monkeypatch):
    """A Claude → GLM chain with fakes; returns (reasoner, claude fake, glm calls)."""
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.delenv("LLM_FALLBACK", raising=False)
    monkeypatch.delenv("CLAUDE_MODEL", raising=False)

    fake = FakeClaude([])
    monkeypatch.setattr(ClaudeBackend, "__init__", _fake_claude_init(fake))
    glm_calls = []

    def glm_call(self, system, prompt, hint, schema, timeout):
        glm_calls.append(prompt)
        return json.dumps(dict(VERDICT, reasoning="from glm"))

    monkeypatch.setattr(SoketBackend, "call", glm_call)
    r = LLMReasoner(HeuristicBrain(), {"llm": {"provider": "claude"}})
    return r, fake, glm_calls


def _fake_claude_init(fake):
    def init(self, model="", effort=""):
        reasoner._Backend.__init__(self, model or "claude-opus-5-5")
        self.effort = effort or "low"
        self.label = f"Claude ({self.model})"
        self.client = fake
        self.setup_error = ""
        self._anthropic = anthropic
    return init


def test_default_is_glm(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    r = LLMReasoner(HeuristicBrain(), {})
    assert [b.label for b in r.backends] == [r.backends[0].model]
    assert isinstance(r.backends[0], SoketBackend)


def test_claude_request_shape(chain):
    r, fake, glm = chain
    fake.messages.replies = [claude_reply(VERDICT)]
    out = r._chat("Is python supported?", "{...}", json_schema=reasoner.JUDGMENT_SCHEMA)
    assert out["verdict"] == "supported" and not glm
    kw = fake.messages.calls[0]
    assert kw["model"] == "claude-opus-5-5"
    assert kw["output_config"]["effort"] == "low"
    assert kw["output_config"]["format"]["schema"] is reasoner.JUDGMENT_SCHEMA
    assert kw["fallbacks"] == "default" and kw["betas"] == ["server-side-fallback-2026-07-01"]
    assert "temperature" not in kw
    assert r.provider.startswith("Claude")


def test_refusal_is_a_failure_not_an_answer(chain):
    r, fake, glm = chain
    fake.messages.replies = [claude_reply({}, stop="refusal")]
    assert r._chat("q", "{...}") is None
    assert r.backends[0].failures == 1 and not glm


def test_claude_breaker_hands_over_to_glm(chain):
    r, fake, glm = chain
    fake.messages.replies = [RuntimeError("down")] * 3
    assert r._chat("q1", "{}") is None
    assert r._chat("q2", "{}") is None
    out = r._chat("q3", "{}")          # third failure trips the breaker; GLM answers
    assert out["reasoning"] == "from glm"
    assert r.active is r.backends[1]
    assert "Claude" in r._deactivated_reason and "switched to" in r._deactivated_reason


def test_everything_down_means_rule_based(chain, monkeypatch):
    r, fake, glm = chain
    monkeypatch.setattr(SoketBackend, "call",
                        lambda *a: (_ for _ in ()).throw(RuntimeError("glm down")))
    fake.messages.replies = [RuntimeError("down")] * 10
    for i in range(6):
        r._chat(f"q{i}", "{}")
    assert r.active is None
    # the skill judge falls back to the heuristic brain
    j = r.judge_skill("python", "python developer at acme for 3 years", {})
    assert j.verdict in ("supported", "unsupported", "uncertain")


def test_no_claude_credentials_falls_back_to_glm(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-key")

    def no_creds(self, model="", effort=""):
        reasoner._Backend.__init__(self, "claude-opus-5-5")
        self.label, self.client, self.setup_error = "Claude", None, "no credentials"

    monkeypatch.setattr(ClaudeBackend, "__init__", no_creds)
    r = LLMReasoner(HeuristicBrain(), {"llm": {"provider": "claude"}})
    assert len(r.backends) == 1 and isinstance(r.backends[0], SoketBackend)
    assert r.unavailable and "no credentials" in r.unavailable[0]


def test_env_overrides_config(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "claude")
    monkeypatch.setenv("LLM_FALLBACK", "none")
    st = reasoner._llm_settings({"llm": {"provider": "soket"}})
    assert st["provider"] == "claude" and st["fallback"] == "none"


def test_bad_sign_in_switches_at_once(chain):
    r, fake, glm = chain
    req = __import__("httpx").Request("POST", "https://api.anthropic.com/v1/messages")
    resp = __import__("httpx").Response(401, request=req)
    fake.messages.replies = [anthropic.AuthenticationError("bad key", response=resp, body=None)]
    out = r._chat("q", "{}")
    assert out["reasoning"] == "from glm"
    assert "AuthenticationError" in r.backends[0].deactivated_reason
