"""Agent core: goal, plan steps, tools registry, trajectory, and the agent loop.

The agent runs a plan → act → observe → reflect cycle:
  1. PLAN    — decompose the screening goal into ordered steps
  2. ACT     — execute one step via a registered tool
  3. OBSERVE — record the tool's result + confidence
  4. REFLECT — reasoner decides: retry / re-strategize / proceed / done

Everything is logged to a Trajectory so every decision is auditable.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Optional


# --------------------------------------------------------------------- types
class StepStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass
class PlanStep:
    name: str                       # tool name to call
    purpose: str                    # why this step exists (human-readable)
    args: dict = field(default_factory=dict)
    status: StepStatus = StepStatus.PENDING
    attempts: int = 0
    result: Any = None
    error: str = ""
    started_at: float = 0.0
    duration_ms: float = 0.0
    reflections: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "name": self.name, "purpose": self.purpose, "status": self.status.value,
            "attempts": self.attempts, "duration_ms": round(self.duration_ms, 1),
            "error": self.error, "reflections": self.reflections,
        }


@dataclass
class Goal:
    description: str
    job_title: str
    input_dir: str
    success_criteria: str = "all resumes parsed, scored with evidence, routed correctly"
    max_steps: int = 60
    max_retries_per_step: int = 2


# ------------------------------------------------------------------ registry
TOOL_REGISTRY: dict[str, Callable[..., Any]] = {}


def tool(name: str) -> Callable:
    """Decorator registering a function as an agent tool."""
    def wrap(fn: Callable[..., Any]) -> Callable[..., Any]:
        TOOL_REGISTRY[name] = fn
        fn.__tool_name__ = name
        return fn
    return wrap


def get_tool(name: str) -> Callable[..., Any]:
    if name not in TOOL_REGISTRY:
        raise KeyError(f"tool '{name}' not registered")
    return TOOL_REGISTRY[name]


# --------------------------------------------------------------- trajectory
@dataclass
class Observation:
    step: str
    ok: bool
    summary: str
    detail: dict = field(default_factory=dict)


class Trajectory:
    """Append-only log of everything the agent did and why."""

    def __init__(self, goal: Goal) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.goal = goal
        self.started = time.time()
        self.steps: list[PlanStep] = []
        self.observations: list[Observation] = []
        self.strategy_changes: list[str] = []

    def observe(self, step: PlanStep, summary: str, detail: Optional[dict] = None) -> None:
        self.observations.append(Observation(
            step=step.name, ok=step.status != StepStatus.FAILED, summary=summary,
            detail=detail or {},
        ))

    def note_strategy_change(self, msg: str) -> None:
        self.strategy_changes.append(msg)

    def to_dict(self) -> dict:
        return {
            "run_id": self.id,
            "goal": self.goal.description,
            "elapsed_s": round(time.time() - self.started, 2),
            "steps": [s.to_dict() for s in self.steps],
            "strategy_changes": self.strategy_changes,
            "observations": [
                {"step": o.step, "ok": o.ok, "summary": o.summary} for o in self.observations
            ],
        }
