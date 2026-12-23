"""Reasoner: the agent's judgment layer.

Two interchangeable brains:
  - LLMReasoner   — uses an OpenAI-compatible API if a key is configured
  - HeuristicBrain — deterministic evidence-based reasoning (no network)

Both expose the same interface so the agent loop never knows which is running.
Every judgment returns (verdict, confidence, evidence citations).
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Optional
import logging

log = logging.getLogger(__name__)

# --------------------------------------------------------------- shared types
@dataclass
class Judgment:
    """One reasoned conclusion with citations back into the resume."""
    claim: str                     # e.g. "candidate knows kubernetes"
    verdict: str                   # "supported" | "unsupported" | "uncertain"
    confidence: float              # 0..1
    evidence: list[str] = field(default_factory=list)   # quoted resume lines
    reasoning: str = ""


@dataclass
class ReviewFinding:
    """Self-audit finding against the agent's own draft scorecard."""
    field: str                     # which scorecard field it concerns
    severity: str                  # "info" | "warn" | "error"
    message: str
    suggested_delta: float = 0.0   # points to add/remove from total
    reasoning: str = ""


# ------------------------------------------------------------ heuristic brain
class HeuristicBrain:
    """Deterministic evidence-based reasoner — the default, zero-dependency brain.

    Implements genuinely agentic behaviors without an LLM:
      - requires verbatim evidence for every skill credit
      - distinguishes claimed vs demonstrated skills
      - infers adjacent skills only via a curated implication graph
      - flags suspicious patterns (skill listed but never used in experience)
    """

    # skill A implies plausible familiarity with B (conservative, domain-standard)
    IMPLIES = {
        "docker": ["linux"],
        "kubernetes": ["docker", "linux"],
        "aws": ["linux"],
        "django": ["python"],
        "flask": ["python"],
        "fastapi": ["python"],
        "pandas": ["python"],
        "react": ["javascript"],
        "angular": ["typescript"],
        "vue": ["javascript"],
        "next.js": ["react"],
        "node.js": ["javascript"],
        "spring boot": ["java"],
        "spark": ["python"],
        "airflow": ["python"],
        "terraform": ["linux"],
        "graphql": ["rest api"],
        "selenium": ["testing"],
    }

    # seniority signals that count as leadership evidence
    LEADERSHIP_PATTERNS = [
        r"led (a )?team", r"managed (a )?team", r"mentored", r"supervised",
        r"team lead", r"tech lead", r"architected", r"owned the \w+",
    ]
    IMPACT_PATTERNS = [
        r"\d+(?:\.\d+)?\s*(?:%|percent)",          # reduced latency by 40%
        r"\$\s?\d",                                  # $2M revenue
        r"\b\d+[km]\b.*(?:users|requests|rps|qps)",  # 10k requests
        r"(?:improv|reduc|increas|decreas|cut|sav)\w*",  # action verbs
    ]

    def judge_skill(self, skill: str, resume_text: str, sections: dict) -> Judgment:
        """Decide whether a skill claim is supported by evidence in the resume."""
        text_lower = resume_text.lower()
        skill_l = skill.lower()

        # 1) verbatim mention? (tolerate plural forms: "rest api" ~ "rest apis")
        pattern = r"(?<![a-z0-9+#.])" + re.escape(skill_l).replace(r"\ ", r"[ ]?") + r"s?(?![a-z0-9+#.])"
        mentions = re.findall(pattern, text_lower)
        if not mentions:
            # 2) implied by a stronger skill they DO have?
            for strong, implied in self.IMPLIES.items():
                if skill_l in implied and re.search(
                        r"(?<![a-z0-9+#.])" + re.escape(strong).replace(r"\ ", r"[ ]?") + r"(?![a-z0-9+#.])",
                        text_lower):
                    return Judgment(
                        claim=f"knows {skill}",
                        verdict="uncertain", confidence=0.45,
                        evidence=[f"has '{strong}', which typically involves {skill}"],
                        reasoning=f"inferred from {strong}; not directly evidenced",
                    )
            return Judgment(claim=f"knows {skill}", verdict="unsupported",
                            confidence=0.9, evidence=[], reasoning="no mention anywhere in resume")

        # 3) where does it appear? skills-list-only is weaker than used-in-experience
        exp_text = (sections.get("experience", "") + " " + sections.get("projects", "")).lower()
        used_in_exp = re.search(pattern, exp_text) is not None
        skill_line_only = bool(re.search(pattern, sections.get("skills", "").lower())) and not used_in_exp

        evidence = _quote_context(text_lower, pattern, max_quotes=2)
        if used_in_exp:
            return Judgment(claim=f"knows {skill}", verdict="supported",
                            confidence=0.95, evidence=evidence,
                            reasoning="skill appears inside work experience — demonstrated")
        if skill_line_only:
            return Judgment(claim=f"knows {skill}", verdict="uncertain",
                            confidence=0.55, evidence=evidence,
                            reasoning="listed in skills section but never referenced in experience — claimed, not demonstrated")
        return Judgment(claim=f"knows {skill}", verdict="supported",
                        confidence=0.8, evidence=evidence,
                        reasoning="mentioned outside experience/projects; treating as supported")

    def judge_leadership(self, resume_text: str) -> Judgment:
        hits = []
        for pat in self.LEADERSHIP_PATTERNS:
            for m in re.finditer(pat, resume_text.lower()):
                hits.append(resume_text[max(0, m.start() - 30):m.end() + 30].replace("\n", " ").strip())
        if hits:
            return Judgment("has leadership experience", "supported", 0.9, hits[:3],
                            "explicit leadership language found")
        return Judgment("has leadership experience", "unsupported", 0.7, [],
                        "no leadership language found")

    def judge_impact(self, resume_text: str) -> Judgment:
        hits = [m.group(0) for pat in self.IMPACT_PATTERNS for m in re.finditer(pat, resume_text.lower())]
        quantified = [h for h in hits if re.search(r"\d", h)]
        if len(quantified) >= 2:
            return Judgment("demonstrates quantified impact", "supported", 0.85, quantified[:4],
                            f"{len(quantified)} quantified impact statements")
        if quantified:
            return Judgment("demonstrates quantified impact", "uncertain", 0.5, quantified,
                            "only one quantified statement")
        return Judgment("demonstrates quantified impact", "unsupported", 0.6, [],
                        "no quantified outcomes")

    def review_scorecard(self, payload: dict, judgments: list) -> list[ReviewFinding]:
        """Self-audit: catch over/under-crediting before finalizing the decision."""
        findings: list[ReviewFinding] = []

        def _jget(j, attr: str, default=None):
            return getattr(j, attr, j.get(attr, default) if isinstance(j, dict) else default)

        # 1) skills credited but never demonstrated
        uncertain = [j for j in judgments
                     if _jget(j, "verdict") == "uncertain" and "knows" in str(_jget(j, "claim", ""))]
        for j in uncertain:
            skill_name = str(_jget(j, "claim", "")).split(" ", 1)[1]
            findings.append(ReviewFinding(
                field="skills", severity="warn",
                message=f"{skill_name}: claimed but not demonstrated",
                suggested_delta=-2.0,
                reasoning=str(_jget(j, "reasoning", "")),
            ))

        # 2) required skills judged unsupported → decision may be too generous
        req_missing_evidence = [
            j for j in judgments
            if _jget(j, "verdict") == "unsupported" and "knows" in str(_jget(j, "claim", ""))
            and str(_jget(j, "claim", "")).split(" ", 1)[1].replace("knows ", "")
            in payload.get("missing_required", [])
        ]
        if req_missing_evidence:
            findings.append(ReviewFinding(
                field="decision", severity="info",
                message="required skills already counted missing by rule engine — consistent",
                suggested_delta=0.0,
                reasoning="cross-check passed",
            ))

        # 3) experience estimate sanity: date-span vs explicit claim divergence
        if payload.get("experience_years", 0) > 25:
            findings.append(ReviewFinding(
                field="experience", severity="error",
                message=f"experience estimate {payload['experience_years']}y implausible (>25y)",
                suggested_delta=-5.0,
                reasoning="likely date-parsing artifact; capping trust in this figure",
            ))

        # 4) shortlisted with weak evidence → flag for human review
        if payload.get("decision") == "SHORTLIST":
            weak = [j for j in judgments if (_jget(j, "confidence") or 0) < 0.5]
            if weak:
                findings.append(ReviewFinding(
                    field="decision", severity="warn",
                    message=f"shortlisted, but {len(weak)} judgment(s) below 0.5 confidence — "
                            "recommend human review of: "
                            + ", ".join(str(_jget(w, "claim", "")) for w in weak[:3]),
                    suggested_delta=0.0,
                    reasoning="low-confidence judgments on a positive decision",
                ))
        return findings

    # ------------------------------------------- planning fallback (deterministic)
    def plan_for_resume(self, file_name: str, observation: dict, goal: str,
                        tools: list[str]) -> Optional[list[dict]]:
        """Heuristic planner: a sensible default sequence (never None)."""
        steps = [
            {"tool": "parse_resume", "args": {"path_str": observation.get("path", file_name)},
             "why": "extract text first"},
            {"tool": "extract_profile", "args": {"file_name": file_name}, "why": "structure the text"},
            {"tool": "score_candidate", "args": {"file_name": file_name}, "why": "rule-engine score"},
            {"tool": "verify_evidence", "args": {"file_name": file_name},
             "why": "evidence-check skill credits"},
            {"tool": "self_audit", "args": {"file_name": file_name}, "why": "review own scorecard"},
            {"tool": "route_resume", "args": {"file_name": file_name}, "why": "shortlist or reject"},
        ]
        # heuristic adaptation: tiny PDFs are likely scanned → plan OCR upfront
        if observation.get("size_bytes", 99999) < 20000 and observation.get("suffix") == ".pdf":
            steps[0]["args"]["strategy"] = "ocr"
            steps[0]["why"] = "small PDF, likely image-only — parse with OCR directly"
        return steps

    # ------------------------------------------ reflection fallback (deterministic)
    def reflect_on_step(self, step_name: str, purpose: str, result: dict,
                        error: str, attempts: int, trajectory_summary: str,
                        strategies: list[str]) -> Optional[dict]:
        """Heuristic reflector: mirrors the classic if-chain (never None)."""
        if error:
            if step_name == "parse_resume" and attempts < 2 and (
                    "PDF extraction" in error or "too little text" in error):
                return {"action": "retry", "strategy": "ocr",
                        "reason": "extraction failed; scanned PDF suspected"}
            if attempts >= 2:
                return {"action": "skip", "reason": "repeated failure — give up on this file"}
            return {"action": "retry", "strategy": "", "reason": "transient error; retry same way"}
        if step_name == "parse_resume" and result and result.get("chars", 0) < 40:
            if attempts < 2:
                return {"action": "retry", "strategy": "ocr",
                        "reason": "almost no text extracted; try OCR"}
            return {"action": "skip", "reason": "OCR also yielded nothing"}
        return {"action": "proceed", "strategy": "", "reason": ""}


def _quote_context(text: str, pattern: str, max_quotes: int = 2) -> list[str]:
    quotes = []
    for m in re.finditer(pattern, text):
        start = max(0, m.start() - 40)
        quote = text[start:m.end() + 40].replace("\n", " ").strip()
        quotes.append("…" + quote + "…")
        if len(quotes) >= max_quotes:
            break
    return quotes


# ------------------------------------------------------------------ LLM brain
def _load_loop_soket_key() -> Optional[str]:
    """Read the Soket API key from Loop's own auth store (~/.loop/agent/auth.json).

    This lets the resume agent use the same GLM-5.3 endpoint Loop uses,
    without duplicating secrets into this project.
    """
    import os
    from pathlib import Path

    if os.environ.get("LOOP_SKIP_AUTH_JSON"):  # escape hatch for tests
        return None
    candidates = [
        Path.home() / ".loop" / "agent" / "auth.json",
        Path(os.environ.get("LOOP_CONFIG_DIR", "")) / "agent" / "auth.json"
        if os.environ.get("LOOP_CONFIG_DIR") else None,
    ]
    for path in candidates:
        if not path or not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            key = data.get("providers", {}).get("soket", {}).get("key", "")
            if key:
                return str(key)
        except (OSError, ValueError):
            continue
    return None


# JSON shapes the AI judge must return. Claude enforces them (structured
# outputs); GLM gets the short hints and its reply is parsed leniently.
_VERDICT = {"type": "string", "enum": ["supported", "unsupported", "uncertain"]}
_STRINGS = {"type": "array", "items": {"type": "string"}}
JUDGMENT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["claim", "verdict", "confidence", "evidence", "reasoning"],
    "properties": {"claim": {"type": "string"}, "verdict": _VERDICT, "confidence": {"type": "number"},
                   "evidence": _STRINGS, "reasoning": {"type": "string"}},
}
BATCH_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["judgments"],
    "properties": {"judgments": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["skill", "verdict", "confidence", "evidence", "reasoning"],
        "properties": {"skill": {"type": "string"}, "verdict": _VERDICT,
                       "confidence": {"type": "number"}, "evidence": _STRINGS,
                       "reasoning": {"type": "string"}}}}},
}
FINDINGS_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["findings"],
    "properties": {"findings": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["field", "severity", "message", "suggested_delta", "reasoning"],
        "properties": {"field": {"type": "string"},
                       "severity": {"type": "string", "enum": ["info", "warn", "error"]},
                       "message": {"type": "string"}, "suggested_delta": {"type": "number"},
                       "reasoning": {"type": "string"}}}}},
}
REFLECT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["action", "strategy", "reason"],
    "properties": {"action": {"type": "string", "enum": ["proceed", "retry", "skip"]},
                   "strategy": {"type": "string"}, "reason": {"type": "string"}},
}

# Claude models that accept the server-side refusal fallback
_CLAUDE_FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5",
                           "claude-fable-5-2", "claude-fable-5-1"}


class _Backend:
    """One LLM provider with its own time budget and circuit breaker."""

    label = "LLM"

    def __init__(self, model: str) -> None:
        self.model = model
        self.MAX_TIMEOUT_S = int(os.environ.get("LLM_MAX_TIMEOUT_S", 60))
        self.TOTAL_BUDGET_S = float(os.environ.get("LLM_TOTAL_BUDGET_S", 120))
        self.MAX_CONSECUTIVE_FAILURES = 3
        self.time_spent = 0.0
        self.failures = 0
        self.calls_made = 0
        self.deactivated_reason = ""

    @property
    def configured(self) -> bool:
        return False

    def call(self, system: str, prompt: str, schema_hint: str,
             json_schema: Optional[dict], timeout: int) -> str:
        """Return the model's text reply. Raises on any failure."""
        raise NotImplementedError


class SoketBackend(_Backend):
    """GLM on Soket's OpenAI-compatible API (the original provider)."""

    label = "GLM"

    def __init__(self) -> None:
        import urllib.request  # lazy import; only needed when LLM enabled

        super().__init__(os.environ.get("LLM_MODEL", "GLM-5.3"))
        self._urllib = urllib.request
        self.api_key = (os.environ.get("OPENAI_API_KEY") or os.environ.get("LLM_API_KEY")
                        or _load_loop_soket_key())
        self.base_url = os.environ.get("LLM_BASE_URL", "https://api.soket.ai/v1")
        self.label = self.model

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    def call(self, system, prompt, schema_hint, json_schema, timeout):
        body = json.dumps({
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": f"{prompt}\n\nReturn JSON: {schema_hint}"},
            ],
            "temperature": 0.1,
        }).encode()
        req = self._urllib.Request(
            f"{self.base_url}/chat/completions", data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"},
        )
        with self._urllib.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
        return data["choices"][0]["message"]["content"]


class ClaudeBackend(_Backend):
    """Claude through Anthropic's official SDK.

    Credentials: ANTHROPIC_API_KEY, or an `ant auth login` profile.
    Model: CLAUDE_MODEL env → llm.claude_model in config.yaml → claude-opus-5-5.
    Effort: llm.claude_effort (low by default: these are short judgment calls).
    """

    def __init__(self, model: str = "", effort: str = "") -> None:
        super().__init__(os.environ.get("CLAUDE_MODEL") or model or "claude-opus-5-5")
        self.effort = effort or "low"
        self.label = "Claude (" + self.model + ")"
        self.client = None
        self.setup_error = ""
        try:
            import anthropic

            self._anthropic = anthropic
            self.client = anthropic.Anthropic()
        except Exception as exc:  # noqa: BLE001 — missing SDK or credentials
            self.setup_error = f"{type(exc).__name__}: {exc}"

    @property
    def configured(self) -> bool:
        return self.client is not None

    def call(self, system, prompt, schema_hint, json_schema, timeout):
        output_config: dict = {"effort": self.effort}
        if json_schema:
            output_config["format"] = {"type": "json_schema", "schema": json_schema}
            content = prompt
        else:
            content = f"{prompt}\n\nReturn JSON only: {schema_hint}"
        kwargs = dict(model=self.model, max_tokens=16000, system=system,
                      messages=[{"role": "user", "content": content}],
                      output_config=output_config)
        client = self.client.with_options(timeout=float(timeout), max_retries=1)
        try:
            if self.model in _CLAUDE_FALLBACK_MODELS:
                # if Claude's safety checks decline a request, the API retries it
                # on a suitable model instead of failing the judgment
                resp = client.beta.messages.create(
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
            else:
                resp = client.messages.create(**kwargs)
        except (self._anthropic.AuthenticationError, self._anthropic.PermissionDeniedError,
                self._anthropic.NotFoundError) as exc:
            # no sign-in, a bad key or an unknown model won't fix itself: stop now
            self.deactivated_reason = f"{type(exc).__name__} (check the sign-in and llm.claude_model)"
            raise
        except TypeError as exc:   # the SDK found no credentials at all
            self.deactivated_reason = "not signed in (run `ant auth login` or set ANTHROPIC_API_KEY)"
            raise RuntimeError(str(exc)) from exc
        if resp.stop_reason in ("refusal", "max_tokens"):
            raise RuntimeError(f"Claude stopped: {resp.stop_reason}")
        return next((b.text for b in resp.content if b.type == "text"), "")


def _llm_settings(cfg: Optional[dict]) -> dict:
    llm = dict((cfg or {}).get("llm") or {})
    provider = (os.environ.get("LLM_PROVIDER") or llm.get("provider") or "soket").lower()
    fallback = (os.environ.get("LLM_FALLBACK") or llm.get("fallback")
                or ("soket" if provider == "claude" else "none")).lower()
    return {"provider": provider, "fallback": fallback,
            "claude_model": str(llm.get("claude_model") or ""),
            "claude_effort": str(llm.get("claude_effort") or "")}


class LLMReasoner:
    """Optional LLM-backed reasoner with a chain of providers.

    llm.provider in config.yaml (or LLM_PROVIDER) picks the first provider:
      soket  — GLM-5.3 on Soket's API (default). Key: OPENAI_API_KEY /
               LLM_API_KEY → Loop's auth.json. LLM_BASE_URL, LLM_MODEL override.
      claude — Claude through Anthropic's SDK; GLM is then the fallback.
    If the provider in use fails or is too slow during a run, the next one
    takes over; when none is left, the heuristic brain does the rest.

    Robustness rules (per provider):
      - MAX_TIMEOUT_S caps any single call (a wedged socket can't stall a run)
      - TOTAL_BUDGET_S caps all LLM work per agent run
      - consecutive failures trip a circuit breaker
    """

    SYSTEM_PROMPT = """You are a rigorous resume-screening auditor. You judge claims
strictly from provided evidence. Rules:
- verdict must be one of: supported, unsupported, uncertain
- cite exact quotes from the resume as evidence; never invent text
- confidence between 0.0 and 1.0
- be conservative: if evidence is thin, say uncertain with low confidence
Respond ONLY with valid JSON."""

    def __init__(self, brain: HeuristicBrain, cfg: Optional[dict] = None) -> None:
        import hashlib

        self._hashlib = hashlib
        self.brain = brain  # fallback
        st = _llm_settings(cfg)
        order = [st["provider"]] + ([st["fallback"]] if st["fallback"] not in ("none", st["provider"]) else [])
        self.backends: list[_Backend] = []
        self.unavailable: list[str] = []
        for name in order:
            b: _Backend = (ClaudeBackend(st["claude_model"], st["claude_effort"])
                           if name == "claude" else SoketBackend())
            if b.configured:
                self.backends.append(b)
            else:
                why = getattr(b, "setup_error", "") or "no API key"
                self.unavailable.append(f"{b.label}: {why}")
                log.warning("LLM provider %s is not available (%s)", b.label, why)
        self.cache_hits = 0
        self._cache: dict[str, Optional[dict]] = {}

    # ---- summary of the chain, read by the agent and its alerts
    @property
    def enabled(self) -> bool:
        return bool(self.backends)

    @property
    def active(self) -> Optional[_Backend]:
        return next((b for b in self.backends if not b.deactivated_reason), None)

    @property
    def model(self) -> str:
        b = self.active or (self.backends[0] if self.backends else None)
        return b.model if b else ""

    @property
    def provider(self) -> str:
        b = self.active or (self.backends[0] if self.backends else None)
        return b.label if b else "none"

    @property
    def calls_made(self) -> int:
        return sum(b.calls_made for b in self.backends)

    @property
    def _deactivated_reason(self) -> str:
        """Why providers stopped during this run ("" when all is well)."""
        stopped = [f"{b.label}: {b.deactivated_reason}" for b in self.backends if b.deactivated_reason]
        if not stopped:
            return ""
        nxt = self.active
        return "; ".join(stopped) + (f" (switched to {nxt.label})" if nxt else "")

    def _cache_key(self, model: str, user_prompt: str) -> str:
        raw = f"{model}|{user_prompt}"
        return self._hashlib.sha256(raw.encode()).hexdigest()[:24]

    def _chat(self, user_prompt: str, schema_hint: str, timeout: int = 45,
              json_schema: Optional[dict] = None) -> Optional[dict]:
        for b in self.backends:
            if b.deactivated_reason:
                continue
            key = self._cache_key(b.model, user_prompt)
            # judgment cache: same resume + same question => same verdict (also
            # makes repeated runs instant and keeps results reproducible)
            if key in self._cache:
                self.cache_hits += 1
                return self._cache[key]
            if b.time_spent >= b.TOTAL_BUDGET_S:
                b.deactivated_reason = f"budget exhausted ({b.TOTAL_BUDGET_S:.0f}s of LLM time)"
                continue
            # hard safety cap: no single call may exceed this, whatever the caller asked
            t = min(timeout, b.MAX_TIMEOUT_S)
            started = time.time()
            try:
                text = b.call(self.SYSTEM_PROMPT, user_prompt, schema_hint, json_schema, t)
            except Exception as exc:  # noqa: BLE001 — degrade on any failure
                b.time_spent += min(time.time() - started, t)
                b.failures += 1
                log.info("%s call failed: %s", b.label, exc)
                if b.deactivated_reason:
                    continue            # a fatal error: hand this call to the next provider
                if b.failures >= b.MAX_CONSECUTIVE_FAILURES:
                    b.deactivated_reason = (f"circuit breaker: {b.failures} consecutive failures "
                                            f"(last: {type(exc).__name__})")
                    continue            # hand this call to the next provider
                return None
            elapsed = time.time() - started
            b.time_spent += elapsed
            b.calls_made += 1
            b.failures = 0
            if elapsed > t * 0.9 and b.time_spent > b.TOTAL_BUDGET_S * 0.5:
                # consistently slow responses will blow the budget — flag it
                b.deactivated_reason = f"responses too slow (last {elapsed:.0f}s)"
            out = self._extract_json(text)
            if out is not None:
                self._cache[key] = out
            return out
        return None

    @staticmethod
    def _extract_json(content: str) -> Optional[dict]:
        """Parse JSON from a model reply, tolerating ```json fences and prose."""
        content = content.strip()
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.S)
        try:
            parsed = json.loads(content)
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            pass
        match = re.search(r"\{.*\}", content, re.S)
        if match:
            try:
                parsed = json.loads(match.group(0))
                return parsed if isinstance(parsed, dict) else None
            except json.JSONDecodeError:
                return None
        return None

    def judge_skill(self, skill: str, resume_text: str, sections: dict) -> Judgment:
        prompt = (
            f"Resume:\n```\n{resume_text[:4000]}\n```\n\n"
            f"Question: does this resume show evidence that the candidate knows '{skill}'?"
        )
        schema = '{"claim": str, "verdict": "supported|unsupported|uncertain", "confidence": float, "evidence": [str], "reasoning": str}'
        out = self._chat(prompt, schema, json_schema=JUDGMENT_SCHEMA)
        if out and out.get("verdict") in ("supported", "unsupported", "uncertain"):
            return Judgment(
                claim=out.get("claim", f"knows {skill}"),
                verdict=out["verdict"],
                confidence=float(out.get("confidence", 0.5)),
                evidence=[str(e)[:200] for e in out.get("evidence", [])][:4],
                reasoning=str(out.get("reasoning", ""))[:500],
            )
        return self.brain.judge_skill(skill, resume_text, sections)

    def judge_skills_batch(self, skills: list[str], resume_text: str, sections: dict) -> list[Judgment]:
        """Judge ALL skills in ONE LLM call (6s each serially is too slow).

        Falls back to per-skill heuristic judgments if the batch call fails.
        """
        if not skills:
            return []
        # cap batch size: GLM-5.3 takes ~4s/skill; >12 skills risks the
        # gateway's 60s limit, so split into chunks and judge sequentially
        if len(skills) > 12:
            out_js: list[Judgment] = []
            for i in range(0, len(skills), 12):
                out_js.extend(self.judge_skills_batch(skills[i:i + 12], resume_text, sections))
            return out_js
        prompt = (
            f"Resume:\n```\n{resume_text[:6000]}\n```\n\n"
            f"For EACH skill below, judge whether the resume shows evidence the candidate "
            f"actually knows it. Skills: {', '.join(skills)}."
        )
        schema = ('{"judgments": [{"skill": str, "verdict": "supported|unsupported|uncertain", '
                  '"confidence": float, "evidence": [str], "reasoning": str}]}')
        # GLM-5.3 needs ~10-15s per skill in a batch; allow generous headroom
        # timeout is capped by MAX_TIMEOUT_S inside _chat; a batch that would
        # legitimately need longer simply falls back to heuristic per-skill
        out = self._chat(prompt, schema, timeout=180, json_schema=BATCH_SCHEMA)
        if out and isinstance(out.get("judgments"), list):
            by_skill: dict[str, Judgment] = {}
            for j in out["judgments"]:
                skill_name = str(j.get("skill", "")).lower().strip()
                verdict = j.get("verdict")
                if skill_name and verdict in ("supported", "unsupported", "uncertain"):
                    by_skill[skill_name] = Judgment(
                        claim=f"knows {skill_name}",
                        verdict=verdict,
                        confidence=max(0.0, min(1.0, float(j.get("confidence", 0.5)))),
                        evidence=[str(e)[:200] for e in j.get("evidence", [])][:4],
                        reasoning=str(j.get("reasoning", ""))[:500],
                    )
            # preserve input order; heuristic-fill any the model skipped
            return [by_skill.get(s.lower(), self.brain.judge_skill(s, resume_text, sections))
                    for s in skills]
        # whole batch failed → heuristic for all
        return [self.brain.judge_skill(s, resume_text, sections) for s in skills]

    def judge_leadership(self, resume_text: str) -> Judgment:
        prompt = (
            f"Resume:\n```\n{resume_text[:4000]}\n```\n\n"
            "Question: does this resume show evidence of leadership experience "
            "(leading teams, mentoring, ownership)?"
        )
        schema = '{"claim": str, "verdict": "supported|unsupported|uncertain", "confidence": float, "evidence": [str], "reasoning": str}'
        out = self._chat(prompt, schema, json_schema=JUDGMENT_SCHEMA)
        if out and out.get("verdict") in ("supported", "unsupported", "uncertain"):
            return Judgment(
                claim=out.get("claim", "has leadership experience"),
                verdict=out["verdict"],
                confidence=float(out.get("confidence", 0.5)),
                evidence=[str(e)[:200] for e in out.get("evidence", [])][:4],
                reasoning=str(out.get("reasoning", ""))[:500],
            )
        return self.brain.judge_leadership(resume_text)

    def judge_impact(self, resume_text: str) -> Judgment:
        prompt = (
            f"Resume:\n```\n{resume_text[:4000]}\n```\n\n"
            "Question: does this resume demonstrate quantified impact "
            "(metrics, percentages, scale numbers tied to outcomes)?"
        )
        schema = '{"claim": str, "verdict": "supported|unsupported|uncertain", "confidence": float, "evidence": [str], "reasoning": str}'
        out = self._chat(prompt, schema, json_schema=JUDGMENT_SCHEMA)
        if out and out.get("verdict") in ("supported", "unsupported", "uncertain"):
            return Judgment(
                claim=out.get("claim", "demonstrates quantified impact"),
                verdict=out["verdict"],
                confidence=float(out.get("confidence", 0.5)),
                evidence=[str(e)[:200] for e in out.get("evidence", [])][:4],
                reasoning=str(out.get("reasoning", ""))[:500],
            )
        return self.brain.judge_impact(resume_text)

    def review_scorecard(self, payload: dict, judgments: list) -> list[ReviewFinding]:
        jlist = [{'claim': getattr(j, 'claim', j.get('claim') if isinstance(j, dict) else ''),
                  'verdict': getattr(j, 'verdict', j.get('verdict') if isinstance(j, dict) else ''),
                  'confidence': getattr(j, 'confidence', j.get('confidence') if isinstance(j, dict) else 0)}
                 for j in judgments]
        # compact payload — the Soket gateway 504s on requests > ~60s,
        # so keep the prompt lean and rely on one retry before falling back
        slim = {
            "name": payload.get("name"), "score": payload.get("score"),
            "decision": payload.get("decision"),
            "matched_required": payload.get("matched_required", [])[:8],
            "missing_required": payload.get("missing_required", [])[:8],
            "experience_years": payload.get("experience_years"),
        }
        # give the auditor the evidence excerpts behind each judgment so it
        # can actually verify (it rightly complains otherwise)
        ev_lines = []
        for j in judgments[:10]:
            claim = getattr(j, 'claim', j.get('claim') if isinstance(j, dict) else '')
            evid = getattr(j, 'evidence', j.get('evidence') if isinstance(j, dict) else []) or []
            if evid:
                ev_lines.append(f"- {claim}: \"{str(evid[0])[:120]}\"")
        evidence_block = "\n".join(ev_lines)[:1200]
        prompt = (
            f"Draft scorecard: {json.dumps(slim)[:1200]}\n\n"
            f"Judgments made: {json.dumps(jlist)[:900]}\n\n"
            f"Evidence excerpts behind those judgments:\n{evidence_block}\n\n"
            "Audit this scorecard for over-crediting, under-crediting, or inconsistencies. Be concise."
        )
        schema = ('{"findings": [{"field": str, "severity": "info|warn|error", '
                  '"message": str, "suggested_delta": float, "reasoning": str}]}')
        out = self._chat(prompt, schema, timeout=55, json_schema=FINDINGS_SCHEMA)
        if out is None:   # one retry (gateway 504s are transient)
            out = self._chat(prompt, schema, timeout=55, json_schema=FINDINGS_SCHEMA)
        if out and isinstance(out.get("findings"), list):
            return [
                ReviewFinding(
                    field=str(f.get("field", "?")), severity=str(f.get("severity", "info")),
                    message=str(f.get("message", ""))[:300],
                    suggested_delta=float(f.get("suggested_delta", 0) or 0),
                    reasoning=str(f.get("reasoning", ""))[:300],
                )
                for f in out["findings"][:8]
            ]
        return self.brain.review_scorecard(payload, judgments)

    # ------------------------------------------------------ planning (agentic)
    def plan_for_resume(self, file_name: str, observation: dict, goal: str,
                        tools: list[str]) -> Optional[list[dict]]:
        """LLM PLANNER: propose the step sequence for one resume.

        Returns list of {"tool": name, "args": {...}, "why": str} dicts, or
        None to fall back to the default plan. Tool names are validated by
        the caller against the registry — hallucinated tools are rejected.
        """
        prompt = (
            f"Goal: {goal}\n\n"
            f"You must screen ONE resume file: {file_name}\n"
            f"File observations: {json.dumps(observation)[:800]}\n\n"
            f"Available tools (in registry order): {', '.join(tools)}\n\n"
            "Propose the minimal ordered sequence of tool calls to screen this file. Rules:\n"
            "- parse_resume MUST come first (args: path_str)\n"
            "- extract_profile needs file_name; score_candidate needs file_name\n"
            "- verify_evidence and self_audit need file_name and depend on scoring\n"
            "- route_resume needs file_name and must come after self_audit\n"
            "- for a scanned/image PDF, parse_resume may take strategy='ocr'\n"
            "- skip steps that cannot add information (e.g. no point auditing an empty parse)\n"
            "Return ONLY the JSON plan."
        )
        schema = ('{"steps": [{"tool": str, "args": {}, "why": str}]}')
        out = self._chat(prompt, schema, timeout=45)
        if out and isinstance(out.get("steps"), list) and out["steps"]:
            return [
                {"tool": str(s.get("tool", "")), "args": s.get("args") or {},
                 "why": str(s.get("why", ""))[:200]}
                for s in out["steps"][:12]
            ]
        return None

    # ---------------------------------------------------- reflection (agentic)
    def reflect_on_step(self, step_name: str, purpose: str, result: dict,
                        error: str, attempts: int, trajectory_summary: str,
                        strategies: list[str]) -> Optional[dict]:
        """LLM REFLECTOR: choose the next action after observing a step.

        Returns {"action": "proceed"|"retry"|"skip", "strategy": str, "reason": str}
        or None to fall back to the deterministic reflect rules. `strategy`
        must be one of `strategies` (validated by the caller).
        """
        outcome = f"ERROR: {error[:200]}" if error else f"OK: {json.dumps(result)[:300]}"
        prompt = (
            f"You are orchestrating a resume-screening agent. A step just finished.\n\n"
            f"Step: {step_name} — purpose: {purpose}\n"
            f"Attempt #{attempts}. Outcome: {outcome}\n\n"
            f"What happened before (recent steps):\n{trajectory_summary[:1200]}\n\n"
            f"Choose the next action:\n"
            f"- proceed: continue to the next planned step\n"
            f"- retry: run this step again with a different strategy "
            f"(one of: {', '.join(strategies)})\n"
            f"- skip: give up on this step and its downstream steps for this file\n\n"
            "Rules: never retry the same way more than twice; if text extraction "
            "produced almost nothing and OCR was already tried, skip; otherwise prefer "
            "the cheapest action that still reaches the goal."
        )
        schema = '{"action": "proceed|retry|skip", "strategy": str_or_empty, "reason": str}'
        out = self._chat(prompt, schema, timeout=30, json_schema=REFLECT_SCHEMA)
        if out and out.get("action") in ("proceed", "retry", "skip"):
            return {
                "action": out["action"],
                "strategy": str(out.get("strategy", "")),
                "reason": str(out.get("reason", ""))[:300],
            }
        return None


def get_reasoner(cfg: Optional[dict] = None) -> LLMReasoner | HeuristicBrain:
    """Return the best available reasoner (LLM if one is set up, else heuristic)."""
    brain = HeuristicBrain()
    llm = LLMReasoner(brain, cfg)
    if llm.enabled:
        return llm
    return brain
