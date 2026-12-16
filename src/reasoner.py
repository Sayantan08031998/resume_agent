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


class LLMReasoner:
    """Optional LLM-backed reasoner — defaults to Soket's GLM-5.3 (Loop's provider).

    Resolution order:
      API key : OPENAI_API_KEY / LLM_API_KEY env → Loop's auth.json (soket)
      Base URL: LLM_BASE_URL env → https://api.soket.ai/v1
      Model   : LLM_MODEL env → GLM-5.3
    All judgments come back structured; failures degrade gracefully to the
    heuristic brain.

    Robustness rules:
      - MAX_TIMEOUT_S caps any single call (a wedged socket can't stall a run)
      - TOTAL_BUDGET_S caps all LLM work per agent run; when exceeded, the
        reasoner switches permanently to the heuristic brain
      - consecutive failures trip a circuit breaker → heuristic fallback
    """

    SYSTEM_PROMPT = """You are a rigorous resume-screening auditor. You judge claims
strictly from provided evidence. Rules:
- verdict must be one of: supported, unsupported, uncertain
- cite exact quotes from the resume as evidence; never invent text
- confidence between 0.0 and 1.0
- be conservative: if evidence is thin, say uncertain with low confidence
Respond ONLY with valid JSON."""

    def __init__(self, brain: HeuristicBrain) -> None:
        import hashlib
        import urllib.request  # lazy import; only needed when LLM enabled

        self._hashlib = hashlib
        self._urllib = urllib.request
        self.brain = brain  # fallback
        self.api_key = (
            os.environ.get("OPENAI_API_KEY")
            or os.environ.get("LLM_API_KEY")
            or _load_loop_soket_key()
        )
        self.base_url = os.environ.get("LLM_BASE_URL", "https://api.soket.ai/v1")
        self.model = os.environ.get("LLM_MODEL", "GLM-5.3")
        self.calls_made = 0
        self.cache_hits = 0
        self.provider = "soket" if self.api_key and "soket" in self.base_url else "custom"
        self._cache: dict[str, Optional[dict]] = {}
        # circuit breaker + budget
        self.MAX_TIMEOUT_S = int(os.environ.get("LLM_MAX_TIMEOUT_S", 60))
        self.TOTAL_BUDGET_S = float(os.environ.get("LLM_TOTAL_BUDGET_S", 120))
        self.MAX_CONSECUTIVE_FAILURES = 3
        self._llm_time_spent = 0.0
        self._consecutive_failures = 0
        self._deactivated_reason = ""

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def _cache_key(self, user_prompt: str) -> str:
        raw = f"{self.model}|{user_prompt}"
        return self._hashlib.sha256(raw.encode()).hexdigest()[:24]

    def _chat(self, user_prompt: str, schema_hint: str, timeout: int = 45) -> Optional[dict]:
        if not self.enabled:
            return None
        # hard safety cap: no single LLM call may exceed this, whatever the
        # caller asked for — a wedged connection must never stall the run
        timeout = min(timeout, self.MAX_TIMEOUT_S)
        # judgment cache: same resume + same question => same verdict (also
        # makes repeated runs instant and keeps results reproducible)
        key = self._cache_key(user_prompt)
        if key in self._cache:
            self.cache_hits += 1
            return self._cache[key]

        # budget exhausted or breaker open → behave as "disabled" so callers
        # fall back to the heuristic brain instantly
        if self._deactivated_reason:
            return None
        if self._llm_time_spent >= self.TOTAL_BUDGET_S:
            self._deactivated_reason = f"budget exhausted ({self.TOTAL_BUDGET_S:.0f}s of LLM time)"
            return None

        body = json.dumps({
            "model": self.model,
            "messages": [
                {"role": "system", "content": self.SYSTEM_PROMPT},
                {"role": "user", "content": f"{user_prompt}\n\nReturn JSON: {schema_hint}"},
            ],
            "temperature": 0.1,
        }).encode()
        req = self._urllib.Request(
            f"{self.base_url}/chat/completions",
            data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.api_key}"},
        )
        try:
            started = time.time()
            with self._urllib.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode())
            elapsed = time.time() - started
            self._llm_time_spent += elapsed
            if elapsed > timeout * 0.9 and self._llm_time_spent > self.TOTAL_BUDGET_S * 0.5:
                # consistently slow responses will blow the budget — flag it
                self._deactivated_reason = (
                    f"responses too slow (last {elapsed:.0f}s); switching to heuristic"
                )
            self.calls_made += 1
            self._consecutive_failures = 0
            content = data["choices"][0]["message"]["content"]
            out = self._extract_json(content)
            if out is not None:
                self._cache[key] = out
            return out
        except Exception as exc:  # noqa: BLE001 — degrade to heuristic on any failure
            self._llm_time_spent += min(time.time() - started, timeout) if started else 0
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.MAX_CONSECUTIVE_FAILURES:
                self._deactivated_reason = (
                    f"circuit breaker: {self._consecutive_failures} consecutive failures "
                    f"(last: {type(exc).__name__})"
                )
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
        out = self._chat(prompt, schema)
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
        out = self._chat(prompt, schema, timeout=180)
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
        out = self._chat(prompt, schema)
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
        out = self._chat(prompt, schema)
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
        out = self._chat(prompt, schema, timeout=55)
        if out is None:
            out = self._chat(prompt, schema, timeout=55)   # one retry (gateway 504s are transient)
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
        out = self._chat(prompt, schema, timeout=30)
        if out and out.get("action") in ("proceed", "retry", "skip"):
            return {
                "action": out["action"],
                "strategy": str(out.get("strategy", "")),
                "reason": str(out.get("reason", ""))[:300],
            }
        return None


def get_reasoner() -> LLMReasoner | HeuristicBrain:
    """Return the best available reasoner (LLM if key set, else heuristic)."""
    brain = HeuristicBrain()
    llm = LLMReasoner(brain)
    if llm.enabled:
        return llm
    return brain
