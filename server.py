#!/usr/bin/env python3
"""Resume Analysis Agent — REST API + web dashboard (FastAPI).

Run:
    .venv/bin/python server.py            # http://localhost:8000
    .venv/bin/python server.py --port 9000

Endpoints:
    GET  /                     web dashboard
    GET  /api/health           liveness + version
    GET  /api/config           current job config, weights, thresholds
    PUT  /api/config           update config (job/weights/thresholds/hard_rules)
    GET  /api/skills           canonical skill taxonomy (for autocomplete)
    GET  /api/resumes          list input files
    POST /api/upload           upload one or more resumes (multipart)
    DELETE /api/resumes/{name} delete an uploaded resume
    POST /api/analyze          run analysis; returns ranked results
    GET  /api/results          last analysis results (JSON)
    GET  /api/report           summary report markdown
    GET  /api/candidates/{id}  one candidate's full scorecard data
    GET  /api/download/{path}  download a routed file from output/
"""
from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent / "src"))

import yaml
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from candidate import extract_candidate
from parser import SUPPORTED_EXTENSIONS, ExtractionError, extract_text
from reporting import generate_visual_report
from router import render_scorecard, route, write_summary_report
from scoring import evaluate
from skills_db import TAXONOMY

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.yaml"
STATIC_DIR = BASE_DIR / "web"
VERSION = "1.1.0"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("resume-agent.server")

app = FastAPI(title="Resume Analysis Agent", version=VERSION)

# ------------------------------------------------------------------ state
class State:
    """In-memory session state for the running server."""

    def __init__(self) -> None:
        self.last_results: list[dict] = []
        self.last_run_at: Optional[str] = None
        self.evaluations: dict[str, dict] = {}   # candidate_id -> payload


state = State()


# --------------------------------------------------------------- helpers
def load_config() -> dict:
    with CONFIG_PATH.open(encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    for key in ("paths", "weights", "thresholds", "hard_rules", "job", "output"):
        cfg.setdefault(key, {})
    return cfg


def save_config(cfg: dict) -> None:
    with CONFIG_PATH.open("w", encoding="utf-8") as fh:
        yaml.safe_dump(cfg, fh, sort_keys=False, allow_unicode=True)


def config_flag(name: str, default: bool = True) -> bool:
    """Read a boolean toggle from config.yaml (server section)."""
    cfg = load_config()
    return bool(cfg.get("server", {}).get(name, default))


def resolve_paths(cfg: dict) -> dict:
    paths = dict(cfg["paths"])
    for key, value in paths.items():
        p = Path(str(value))
        paths[key] = p if p.is_absolute() else (BASE_DIR / p)
    return paths


def input_dir(cfg: Optional[dict] = None) -> Path:
    cfg = cfg or load_config()
    return resolve_paths(cfg)["input_dir"]


def output_root() -> Path:
    return resolve_paths(load_config())["output_root"]


def discover(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return [
        p for p in sorted(folder.rglob("*"))
        if p.is_file()
        and p.suffix.lower() in SUPPORTED_EXTENSIONS
        and not p.name.startswith(("~$", ".", "_"))
    ]


def analyze_all() -> list[dict]:
    """Score every resume in input/. Returns enriched result dicts."""
    cfg = load_config()
    paths = resolve_paths(cfg)
    folder = paths["input_dir"]
    files = discover(folder)
    results: list[dict] = []

    for path in files:
        try:
            text = extract_text(path)
            if len(text.strip()) < 40:
                raise ExtractionError("too little text extracted (scanned image?)")
            cand = extract_candidate(str(path), text)
            ev = evaluate(cand, cfg["job"], cfg["weights"], cfg["thresholds"], cfg["hard_rules"])
        except ExtractionError as exc:
            log.warning("extraction failed for %s: %s", path.name, exc)
            results.append({
                "id": path.stem, "file": path.name, "name": path.stem,
                "error": str(exc), "score": None, "decision": "ERROR",
                "matched_required": [], "missing_required": [], "matched_preferred": [],
                "reasons": [f"could not parse: {exc}"],
                "email": "", "experience_years": 0, "skills": [],
                "breakdown": {}, "routed_to": None, "processed_at": _now(),
            })
            continue

        dest = route(ev, paths, copy_mode=cfg["output"].get("copy_mode", True),
                     write_feedback=cfg["output"].get("write_feedback_files", True))

        payload = {
            "id": path.stem,
            "file": path.name,
            "name": cand.name,
            "email": cand.email,
            "phone": cand.phone,
            "location": cand.location,
            "experience_years": cand.total_experience_years,
            "seniority_level": cand.seniority_level,
            "max_job_title": cand.max_job_title,
            "education_level": cand.max_education_level,
            "fields_of_study": cand.fields_of_study,
            "skills": cand.skills,
            "matched_required": ev.matched_required,
            "missing_required": ev.missing_required,
            "matched_preferred": ev.matched_preferred,
            "score": ev.total_score,
            "decision": ev.decision,
            "reasons": ev.reasons,
            "breakdown": {
                "skills": ev.score.skills_score,
                "experience": ev.score.experience_score,
                "education": ev.score.education_score,
                "keywords": ev.score.keyword_score,
                "quality": ev.score.quality_score,
            },
            "routed_to": str(dest.relative_to(BASE_DIR)) if dest else None,
            "error": None,
            "processed_at": _now(),
        }
        results.append(payload)
        state.evaluations[path.stem] = payload

    scored = [r for r in results if r["score"] is not None]
    write_summary_report_from(scored, cfg, paths["report_file"])
    visual_report_path = _generate_visual_report(scored, cfg, paths)

    state.last_results = sorted(results, key=lambda r: (r["score"] is not None, r["score"] or 0), reverse=True)
    state.last_run_at = _now()
    return state.last_results


def write_summary_report_from(results: list[dict], cfg: dict, report_path: Path) -> None:
    """Reuse router.write_summary_report by rebuilding lightweight Evaluation objects."""
    from types import SimpleNamespace

    class _Ev(SimpleNamespace):
        pass

    evals = []
    for r in results:
        ev = _Ev(
            candidate=_Ev(
                name=r["name"], email=r["email"], phone=r.get("phone", ""),
                location=r.get("location", ""), total_experience_years=r["experience_years"],
                max_job_title=r.get("max_job_title", ""), fields_of_study=r.get("fields_of_study", []),
                skills=r.get("skills", []),
            ),
            total_score=r["score"], decision=r["decision"], reasons=r["reasons"],
            matched_required=r["matched_required"], missing_required=r["missing_required"],
            matched_preferred=r["matched_preferred"],
        )
        evals.append(ev)
    try:
        write_summary_report(evals, cfg["job"], report_path)  # type: ignore[arg-type]
    except Exception as exc:  # noqa: BLE001 - reporting must never kill a run
        log.error("summary report failed: %s", exc)


def _generate_visual_report(results: list[dict], cfg: dict, paths: dict) -> Optional[Path]:
    """Build the chart-based HTML report via src/reporting.py (never fatal)."""
    from types import SimpleNamespace

    class _Ev(SimpleNamespace):
        pass

    evals = []
    for r in results:
        b = r.get("breakdown") or {}
        ev = _Ev(
            candidate=_Ev(name=r["name"], email=r["email"],
                          total_experience_years=r["experience_years"]),
            score=_Ev(skills_score=b.get("skills", 0), experience_score=b.get("experience", 0),
                      education_score=b.get("education", 0), keyword_score=b.get("keywords", 0),
                      quality_score=b.get("quality", 0)),
            total_score=r["score"] or 0, decision=r["decision"],
            matched_required=r["matched_required"], missing_required=r["missing_required"],
            reasons=r.get("reasons", []),
        )
        evals.append(ev)
    out_dir = resolve_paths(cfg).get("report_dir") or (BASE_DIR / "output" / "report")
    try:
        return generate_visual_report(evals, cfg["job"], Path(out_dir),  # type: ignore[arg-type]
                                      cutoff=float(cfg["thresholds"].get("shortlist_score", 60)))
    except Exception as exc:  # noqa: BLE001
        log.error("visual report failed: %s", exc)
        return None


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- routes
@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "version": VERSION, "time": _now()}


@app.get("/api/config")
def get_config() -> dict:
    return load_config()


@app.put("/api/config")
def update_config(payload: dict) -> dict:
    """Merge-update top-level config sections (job/weights/thresholds/hard_rules/output)."""
    cfg = load_config()
    allowed = {"job", "weights", "thresholds", "hard_rules", "output", "notifications"}
    for key, value in payload.items():
        if key not in allowed:
            raise HTTPException(400, f"cannot update '{key}' via API; allowed: {sorted(allowed)}")
        if not isinstance(value, dict):
            raise HTTPException(400, f"'{key}' must be an object")
        cfg[key] = {**cfg.get(key, {}), **value}
    save_config(cfg)
    log.info("config updated (sections: %s)", ", ".join(payload))
    return {"status": "saved", "config": cfg}


@app.get("/api/skills")
def skills_catalog() -> dict:
    """Canonical skills grouped by category — powers frontend autocomplete."""
    by_cat: dict[str, list[str]] = {}
    for canonical, (_aliases, category) in TAXONOMY.items():
        by_cat.setdefault(category, []).append(canonical)
    return {"count": len(TAXONOMY), "categories": by_cat}


@app.get("/api/resumes")
def list_resumes() -> dict:
    folder = input_dir()
    files = discover(folder)
    outcomes = _registry_outcomes()
    return {
        "count": len(files),
        "resumes": [
            {
                "name": f.name,
                "size_kb": round(f.stat().st_size / 1024, 1),
                "decision": outcomes.get(f.name, {}).get("decision"),
                "score": outcomes.get(f.name, {}).get("score"),
                "target_role": outcomes.get(f.name, {}).get("target_role"),
            }
            for f in files
        ],
    }


def _registry_outcomes() -> dict[str, dict]:
    """file → {decision, score, target_role} from the dedup registry + last run."""
    out: dict[str, dict] = {}
    try:
        reg_path = output_root() / ".cv_registry.json"
        if reg_path.is_file():
            data = json.loads(reg_path.read_text(encoding="utf-8"))
            # map by stored file name
            for entry in data.get("by_hash", {}).values():
                out[entry["file"]] = {
                    "decision": entry.get("decision"),
                    "score": entry.get("score"),
                    "target_role": entry.get("target_role"),
                }
        # overlay richer info (scores, roles) from the last analysis results
        for r in state.last_results:
            if r.get("file") in out or r.get("file"):
                out[r["file"]] = {
                    "decision": r.get("decision"),
                    "score": r.get("adjusted_score", r.get("score")),
                    "target_role": r.get("target_role"),
                }
    except Exception:  # noqa: BLE001 — display-only, never break listing
        pass
    return out


@app.post("/api/upload")
async def upload(files: list[UploadFile] = File(...)) -> dict:
    folder = input_dir()
    folder.mkdir(parents=True, exist_ok=True)
    saved, rejected = [], []
    for f in files:
        suffix = Path(f.filename or "").suffix.lower()
        if suffix not in SUPPORTED_EXTENSIONS:
            rejected.append({"name": f.filename, "reason": f"unsupported type '{suffix}'"})
            continue
        dest = folder / Path(f.filename).name  # basename only — no traversal
        data = await f.read()
        if len(data) > 15 * 1024 * 1024:
            rejected.append({"name": f.filename, "reason": "file too large (>15MB)"})
            continue
        dest.write_bytes(data)
        saved.append(dest.name)
        log.info("uploaded %s (%.1f KB)", dest.name, len(data) / 1024)

    # ── async pipeline: screen the new uploads in the background ──────────
    analysis = None
    if saved and config_flag("auto_analyze", True):
        analysis = trigger_background_analysis(
            reason=f"{len(saved)} upload(s): {', '.join(saved[:3])}")
    return {"saved": saved, "rejected": rejected,
            "analysis": analysis}


# ─────────────────────────── background analysis ───────────────────────────
_analysis_lock = threading.Lock()
_analysis_state: dict = {"running": False, "started_at": None, "reason": "",
                         "finished_at": None, "summary": None, "error": None}


def trigger_background_analysis(reason: str = "manual") -> Optional[dict]:
    """Run the full agent once in a daemon thread; returns run info.

    Safe to call repeatedly — concurrent triggers collapse into one run.
    """
    with _analysis_lock:
        if _analysis_state["running"]:
            log.info("analysis already running (%s) — skipping trigger", _analysis_state["reason"])
            return {"status": "already_running"}
        _analysis_state.update(running=True, started_at=time.time(),
                               reason=reason, finished_at=None, summary=None, error=None)

    def _run():
        try:
            sys.path.insert(0, str(Path(__file__).parent / "src"))
            from screening_agent import run_agent
            cfg = load_config()
            paths = resolve_paths(cfg)
            summary = run_agent(cfg, paths)
            results = summary.get("results", [])
            # publish to the dashboard so /api/results reflects this run
            state.last_results = sorted(
                results,
                key=lambda r: (r.get("adjusted_score") is not None,
                               r.get("adjusted_score") or 0),
                reverse=True)
            state.last_run_at = _now()
            state.trajectory = summary.get("trajectory", {})
            with _analysis_lock:
                _analysis_state.update(
                    running=False, finished_at=time.time(), summary={
                        "processed": len(results),
                        "shortlisted": sum(1 for r in results
                                           if r.get("decision") == "SHORTLIST"),
                        "rejected": sum(1 for r in results
                                        if r.get("decision") == "REJECT"),
                    })
            log.info("background analysis done (%s)", reason)
        except Exception as exc:  # noqa: BLE001 — surface, never crash the server
            log.error("background analysis failed: %s", exc)
            with _analysis_lock:
                _analysis_state.update(running=False, error=str(exc),
                                       finished_at=time.time())

    threading.Thread(target=_run, name="auto-analyze", daemon=True).start()
    return {"status": "started", "reason": reason}


@app.get("/api/analysis-status")
def analysis_status() -> dict:
    """Poll this from the UI to know when an auto-triggered run finishes."""
    with _analysis_lock:
        s = dict(_analysis_state)
    if s.get("started_at"):
        s["elapsed_s"] = round((s.get("finished_at") or time.time()) - s["started_at"], 1)
    return s


@app.delete("/api/resumes/{name}")
def delete_resume(name: str) -> dict:
    target = (input_dir() / name).resolve()
    if input_dir().resolve() not in target.parents or not target.is_file():
        raise HTTPException(404, "resume not found")
    target.unlink()
    return {"status": "deleted", "name": name}


@app.get("/api/jobs")
def jobs_endpoint() -> dict:
    """Live openings from the careers page + current validation state."""
    import yaml as _yaml
    from job_validate import validate_configured_job

    cfg = load_config()
    v = validate_configured_job(cfg["job"].get("title", ""),
                                cfg["job"].get("source_url", ""))
    return {
        "validation": v,
        "configured_title": cfg["job"].get("title", ""),
        "source_url": cfg["job"].get("source_url", ""),
    }


@app.post("/api/jobs/resolve")
def resolve_job_endpoint(payload: dict) -> dict:
    """User picked a job (slug or title) — sync the rubric to it."""
    from job_validate import resolve_job

    choice = str(payload.get("choice", "")).strip()
    if not choice:
        raise HTTPException(400, "provide 'choice' (slug or exact title)")
    try:
        result = resolve_job(choice, CONFIG_PATH)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    # hot-reload config into server state
    return {"status": "synced", **result}


@app.post("/api/analyze")
def run_analysis() -> dict:
    started = time.time()
    from job_validate import validate_configured_job
    from screening_agent import run_agent

    cfg = load_config()
    paths = resolve_paths(cfg)

    # ---- job posting gate: refuse to screen against a bad/missing rubric --
    v = validate_configured_job(cfg["job"].get("title", ""),
                                cfg["job"].get("source_url", ""))
    if v["status"] == "missing":
        raise HTTPException(
            409,
            "No job posting configured. Send the job posting URL from the "
            "careers page (e.g. https://soket.ai/careers/jobs/<slug>) — or pick "
            "one via GET /api/jobs then POST /api/jobs/resolve {'choice': slug}.",
        )
    if v["status"] == "no_match":
        options = ", ".join(j["slug"] for j in v["available"])
        raise HTTPException(
            409,
            f"Configured job '{v['configured']}' does not match any opening on "
            f"the careers page. Send the exact name/slug matching the job "
            f"portal. Available: {options}",
        )

    summary = run_agent(cfg, paths)
    results = summary.get("results", [])
    state.last_results = sorted(
        results, key=lambda r: (r.get("adjusted_score") or 0), reverse=True
    )
    state.last_run_at = _now()
    state.trajectory = summary.get("trajectory", {})
    for r in results:
        state.evaluations[r["id"]] = r

    n_short = sum(1 for r in results if r["decision"] == "SHORTLIST")
    n_rej = sum(1 for r in results if r["decision"] == "REJECT")
    n_err = sum(1 for r in results if r["decision"] == "ERROR")
    return {
        "processed": len(results),
        "shortlisted": n_short,
        "rejected": n_rej,
        "errors": n_err,
        "llm_mode": summary.get("llm_mode", False),
        "duration_ms": round((time.time() - started) * 1000, 1),
        "results": state.last_results,
    }


@app.get("/api/trajectory")
def trajectory() -> dict:
    """The agent's audit trail: steps, retries, strategy changes."""
    if not getattr(state, "trajectory", None):
        raise HTTPException(404, "no run yet — call /api/analyze first")
    return state.trajectory


@app.get("/api/results")
def results() -> dict:
    return {"ran_at": state.last_run_at, "results": state.last_results}


@app.get("/api/candidates/{cid}")
def candidate_detail(cid: str) -> dict:
    if cid not in state.evaluations:
        raise HTTPException(404, "candidate not found (run /api/analyze first)")
    return state.evaluations[cid]


@app.get("/api/report")
def report() -> dict:
    cfg = load_config()
    path = resolve_paths(cfg)["report_file"]
    if not path.is_file():
        raise HTTPException(404, "no report yet — run /api/analyze first")
    return {"markdown": path.read_text(encoding="utf-8")}


@app.get("/api/report/visual")
def visual_report() -> FileResponse:
    """Self-contained HTML report with embedded charts."""
    path = BASE_DIR / "output" / "report" / "report.html"
    if not path.is_file():
        raise HTTPException(404, "no visual report yet — run /api/analyze first")
    return FileResponse(path, media_type="text/html")


@app.get("/api/download/{file_path:path}")
def download(file_path: str) -> FileResponse:
    root = (BASE_DIR / "output").resolve()
    target = (root / file_path).resolve()
    if root != target and root not in target.parents:
        raise HTTPException(403, "path outside output/")
    if not target.is_file():
        raise HTTPException(404, "file not found")
    return FileResponse(target, filename=target.name)


# ------------------------------------------------------------- dashboard
if STATIC_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="dashboard")
else:  # pragma: no cover
    @app.get("/")
    def fallback_index() -> JSONResponse:
        return JSONResponse({"error": "web/ dashboard not found"}, status_code=500)


if __name__ == "__main__":
    import uvicorn

    ap = argparse.ArgumentParser(description="Resume Analysis Agent server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    log.info("dashboard: http://%s:%d  |  docs: http://%s:%d/docs", args.host, args.port, args.host, args.port)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
