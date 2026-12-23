#!/usr/bin/env python3
"""Resume Analysis Agent — parse, score, and route resumes for a job opening.

Usage:
    ./agent.py run                       # process everything in input/
    ./agent.py run --input my_folder     # custom input folder
    ./agent.py run --dry-run             # score without moving files
    ./agent.py scan                      # list files the agent would process
    ./agent.py score resume.pdf          # score one file, print to stdout
    ./agent.py report                    # regenerate summary from last run (JSON cache)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
import time
from pathlib import Path

# make sibling modules importable when run as a script
sys.path.insert(0, str(Path(__file__).parent / "src"))

import yaml  # noqa: E402

from candidate import extract_candidate  # noqa: E402
from parser import SUPPORTED_EXTENSIONS, ExtractionError, extract_text  # noqa: E402
from reporting import generate_visual_report  # noqa: E402
from router import route, write_summary_report  # noqa: E402
from scoring import evaluate  # noqa: E402

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = BASE_DIR / "config.yaml"
CACHE_FILE = BASE_DIR / ".last_run.json"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("resume-agent")


# ----------------------------------------------------------------- helpers
def load_config(config_path: Path) -> dict:
    if not config_path.is_file():
        log.error("config not found: %s", config_path)
        sys.exit(1)
    with config_path.open(encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    for key in ("paths", "weights", "thresholds", "hard_rules", "job"):
        cfg.setdefault(key, {})
    return cfg


def resolve_paths(cfg: dict, base: Path) -> dict:
    paths = dict(cfg["paths"])
    for key, value in paths.items():
        p = Path(str(value))
        paths[key] = p if p.is_absolute() else (base / p)
    return paths


def discover(input_dir: Path) -> list[Path]:
    """Find supported resume files, skipping hidden/temp files."""
    if not input_dir.is_dir():
        return []
    files = [
        p
        for p in sorted(input_dir.rglob("*"))
        if p.is_file()
        and p.suffix.lower() in SUPPORTED_EXTENSIONS
        and not p.name.startswith(("~$", ".", "_"))
    ]
    return files


def process_file(path: Path, cfg: dict) -> dict | None:
    """Parse + score one resume. Returns evaluation dict or None on failure."""
    try:
        text = extract_text(path)
    except ExtractionError as exc:
        log.error("extraction failed for %s: %s", path.name, exc)
        return None
    if len(text.strip()) < 40:
        log.error("too little text extracted from %s (possible scanned image)", path.name)
        return None

    candidate = extract_candidate(str(path), text)
    ev = evaluate(candidate, cfg["job"], cfg["weights"], cfg["thresholds"], cfg["hard_rules"])

    icon = "✅" if ev.decision == "SHORTLIST" else "❌"
    log.info(
        "%s %-28s score=%-5s exp=%.1fy  %s",
        icon, candidate.name[:28], ev.total_score,
        candidate.total_experience_years, ev.decision,
    )
    return {
        "file": str(path),
        "name": candidate.name,
        "email": candidate.email,
        "score": ev.total_score,
        "decision": ev.decision,
        "matched_required": ev.matched_required,
        "missing_required": ev.missing_required,
        "matched_preferred": ev.matched_preferred,
        "reasons": ev.reasons,
    }


def cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config))
    base = Path(args.config).resolve().parent
    paths = resolve_paths(cfg, base)

    input_dir = Path(args.input) if args.input else paths["input_dir"]

    # ---------- AGENTIC MODE (default): plan → act → observe → reflect ----------
    from screening_agent import run_agent

    agent_summary = run_agent(cfg, {**paths, "input_dir": input_dir}, dry_run=args.dry_run)
    results = agent_summary.get("results", [])

    n_short = sum(1 for r in results if r["decision"] == "SHORTLIST")
    n_rej = sum(1 for r in results if r["decision"] == "REJECT")
    mode = "LLM reasoner" if agent_summary.get("llm_mode") else "heuristic reasoner"
    log.info("agent run complete (%s): %d shortlisted, %d rejected%s", mode, n_short, n_rej,
             "" if args.dry_run else " | trajectory: output/trajectory.json")

    if args.dry_run:
        log.info("--dry-run: scores only; no email sent, no files routed, no reports written")
    # ON_HOLD candidates have no score yet (awaiting role reply) — sort them last
    for r in sorted(results, key=lambda x: (x.get("adjusted_score") is None,
                                            -(x.get("adjusted_score") or 0)),
                    reverse=False):
        if r["decision"] == "ON_HOLD" or r.get("adjusted_score") is None:
            print(f"  ----  {'ON_HOLD':<10} {r['name']}  ({r.get('note', 'no role yet')})")
            continue
        adj = f"{r['adjusted_score']:>5}" if r.get("adjusted_score") != r.get("rule_score") else f"{r['rule_score']:>5} "
        role = f"  [{r['target_role']}]" if r.get("target_role") else ""
        flag = "  ⚑ role needs HR review" if r.get("needs_review") else ""
        print(f"{adj}  {r['decision']:<10} {r['name']}{role}{flag}")
    return 0


def cmd_run_legacy(args: argparse.Namespace) -> int:
    """Deterministic pipeline (no agent loop) — kept for comparison/testing."""
    cfg = load_config(Path(args.config))
    base = Path(args.config).resolve().parent
    paths = resolve_paths(cfg, base)

    input_dir = Path(args.input) if args.input else paths["input_dir"]
    files = discover(input_dir)
    if not files:
        log.warning("no resumes found in %s (supported: %s)", input_dir, ", ".join(sorted(SUPPORTED_EXTENSIONS)))
        return 0
    log.info("found %d resume(s) in %s", len(files), input_dir, )

    results = [r for r in (process_file(f, cfg) for f in files) if r]

    if args.dry_run:
        log.info("--dry-run: no files routed, no report written")
        for r in sorted(results, key=lambda x: x["score"], reverse=True):
            print(f"{r['score']:>5}  {r['decision']:<10} {r['name']}")
        return 0

    # route each file into shortlist/rejected folders
    routed = []
    for f in files:
        try:
            text = extract_text(f)
            cand = extract_candidate(str(f), text)
            ev = evaluate(cand, cfg["job"], cfg["weights"], cfg["thresholds"], cfg["hard_rules"])
            dest = route(ev, paths, copy_mode=cfg["output"].get("copy_mode", True),
                         write_feedback=cfg["output"].get("write_feedback_files", True))
            routed.append((ev, dest))
        except (ExtractionError, OSError) as exc:
            log.error("routing failed for %s: %s", f.name, exc)

    evaluations = [ev for ev, _ in routed]
    write_summary_report(evaluations, cfg["job"], paths["report_file"])

    # visual report (charts + HTML)
    report_dir = paths["output_root"] / "report"
    generate_visual_report(
        evaluations, cfg["job"], report_dir,
        cutoff=float(cfg["thresholds"].get("shortlist_score", 60)),
    )

    if cfg["output"].get("include_debug_dump", False):
        CACHE_FILE.write_text(json.dumps(results, indent=2), encoding="utf-8")

    n_short = sum(1 for e in evaluations if e.decision == "SHORTLIST")
    n_rej = len(evaluations) - n_short
    log.info("done: %d shortlisted, %d rejected. report: %s", n_short, n_rej, paths["report_file"])
    return 0


def _unprocessed_uploads(paths: dict) -> list[str]:
    """Files sitting in input/ that the agent hasn't processed yet.

    Uses the same content-hash registry as the agent (hash of EXTRACTED
    TEXT, not raw bytes), so this catches UI uploads, drag-and-drop files,
    and anything else that appears in input/ without going through email —
    while ignoring files already scored.
    """
    try:
        from dedup import DuplicateRegistry, content_hash_of
        from parser import extract_text
        from role_askback import PendingRoles
        from roles import RoleAssignments, held_cvs
        registry = DuplicateRegistry(paths["output_root"])
        pending = PendingRoles(paths["output_root"])
        held = held_cvs(paths["output_root"])
        assigned = RoleAssignments(paths["output_root"])
        fresh = []
        for f in sorted(paths["input_dir"].glob("*")):
            if not f.is_file() or f.name.startswith("."):
                continue
            if f.suffix.lower() not in {".pdf", ".docx", ".md", ".markdown", ".txt"}:
                continue
            try:
                digest = content_hash_of(extract_text(f))
            except Exception:  # noqa: BLE001 — unreadable now, agent will log it
                fresh.append(f.name)
                continue
            if registry._data["by_hash"].get(digest) is not None:
                continue                      # already scored
            if pending.get(digest) is not None:
                continue                      # ON_HOLD awaiting candidate's role reply
            if held.get(f.name) == digest and not assigned.get(f.name):
                continue                      # ON_HOLD until HR assigns a role
            fresh.append(f.name)
        return fresh
    except Exception as exc:  # noqa: BLE001 — detection must never kill watch mode
        log.warning("upload detection failed: %s", exc)
        return []


def cmd_watch(args: argparse.Namespace) -> int:
    """Watch mode: poll the CV inbox; run the full agent when new mail lands.

    The loop is intentionally simple and robust:
        probe (peek, nothing marked read) → new CVs? → run_agent() → sleep
    Any error in one cycle never kills the watcher.
    """
    import signal
    import sys as _sys

    interval = args.interval * 3600 if args.interval_hours else args.interval * 60
    log.info("watch mode started — polling CV inbox every %d min (%s)",
             interval // 60, "8h schedule" if interval == 8 * 3600 else "custom")
    log.info("stop with Ctrl+C")

    # email bridge is required for watching; check up front
    try:
        _sys.path.insert(0, str(BASE_DIR / "src"))
        from email_bridge import peek_new_cvs
        from screening_agent import run_agent   # ← was missing: caused NameError each cycle
    except Exception as exc:  # noqa: BLE001
        log.error("cannot start watch mode: %s", exc)
        return 1

    state = {"running": False, "cycles": 0, "runs": 0}

    def _handle(signum, frame):  # noqa: ARG001
        log.info("watch mode stopped by user after %d cycle(s), %d agent run(s)",
                 state["cycles"], state["runs"])
        raise SystemExit(0)

    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)

    while True:
        state["cycles"] += 1
        try:
            probe = peek_new_cvs()
            # ── also detect UI/dropped uploads: files in input/ not yet processed ──
            cfg = load_config(Path(args.config))
            base = Path(args.config).resolve().parent
            paths = resolve_paths(cfg, base)
            new_uploads = _unprocessed_uploads(paths)

            if probe.get("error") and not new_uploads:
                log.warning("cycle %d: inbox probe failed: %s",
                            state["cycles"], probe["error"][:120])
            elif probe.get("new_cv_emails", 0) > 0 or new_uploads:
                if probe.get("new_cv_emails"):
                    log.info("cycle %d: ✉ %d new CV email(s) detected — running agent",
                             state["cycles"], probe["new_cv_emails"])
                    for s in (probe.get("subjects") or [])[:5]:
                        log.info("    · %s", s)
                if new_uploads:
                    log.info("cycle %d: ⬆ %d unprocessed upload(s) in input/: %s",
                             state["cycles"], len(new_uploads),
                             ", ".join(new_uploads[:4]))
                run_agent(cfg, paths)
                state["runs"] += 1
                log.info("agent run #%d complete — next check in %d min",
                         state["runs"], interval // 60)
            else:
                log.info("cycle %d: no new CVs — sleeping %d min",
                         state["cycles"], interval // 60)
        except Exception as exc:  # noqa: BLE001 — the watcher must survive anything
            log.error("cycle %d crashed (%s: %s) — continuing",
                      state["cycles"], type(exc).__name__, str(exc)[:150])

        time.sleep(interval)


def cmd_scan(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config))
    base = Path(args.config).resolve().parent
    paths = resolve_paths(cfg, base)
    input_dir = Path(args.input) if args.input else paths["input_dir"]
    files = discover(input_dir)
    print(f"{len(files)} resume file(s) in {input_dir}:")
    for f in files:
        print(f"  {f.relative_to(input_dir) if f.is_relative_to(input_dir) else f}")
    return 0


def cmd_score(args: argparse.Namespace) -> int:
    cfg = load_config(Path(args.config))
    path = Path(args.file)
    if not path.is_file():
        log.error("no such file: %s", path)
        return 1
    result = process_file(path, cfg)
    if result is None:
        return 1
    print(json.dumps(result, indent=2))
    return 0


def cmd_inbox(args: argparse.Namespace) -> int:
    """Screen email/LinkedIn applicants: analyze CVs, notify HR, request missing CVs."""
    from inbox_pipeline import screen_inbox

    linkedin_export = Path(args.linkedin_export) if args.linkedin_export else None
    summary = screen_inbox(
        dry_run=not args.send,
        linkedin_export=linkedin_export,
        source_filter=args.source,
    )
    print("\n═══ INBOX SCREENING ═══")
    print(f"threads scanned      : {summary['threads']}")
    print(f"CVs analyzed         : {summary['analyzed']}")
    print(f"shortlisted → HR     : {summary['shortlisted']}")
    print(f"rejected             : {summary.get('rejected', 0)}")
    print(f"CV requests sent     : {summary['cv_requested']}")
    if args.send:
        print(f"emails actually sent : {summary['emails_sent']}")
    else:
        print(f"drafts written       : {summary['drafts']} (dry-run — pass --send to deliver)")
    for r in summary["results"]:
        status = r["status"]
        if status == "analyzed":
            print(f"  📄 {r['name']:<20} {r['adjusted_score']:>5}/100  {r['decision']}")
        elif status == "needs_cv":
            print(f"  ✉️  {r['name']:<20} no CV → request drafted")
        else:
            print(f"  ⚠️  {r['name']:<20} {status}: {r.get('error', '')[:50]}")
    return 0


def cmd_roles(args: argparse.Namespace) -> int:
    """List role rubrics and check them against the skills list and careers page."""
    cfg = load_config(Path(args.config))
    paths = resolve_paths(cfg, Path(args.config).resolve().parent)
    from roles import careers_check, load_roles, unknown_skills

    roles = load_roles()
    if not roles:
        print(f"single-job mode: no roles in roles.yaml; every CV is scored against "
              f"'{cfg['job'].get('title', '')}' from config.yaml")
        return 0
    problems = 0
    for r in roles.values():
        bad = unknown_skills(r)
        problems += bool(bad)
        cutoff = r["thresholds"].get("shortlist_score", cfg["thresholds"].get("shortlist_score", 60))
        print(f"{r['status']:<9} {r['slug']:<38} {r['title']}")
        print(f"          must: {', '.join(r['must_have_skills']) or '—'} | "
              f"required: {', '.join(r['required_skills'])} | "
              f"{r['min_years_experience']:g}+ yrs | cutoff {cutoff}")
        if bad:
            print(f"          ⚠ unknown skills: {', '.join(bad)}")
    check = careers_check(roles, paths["output_root"], refresh=args.refresh)
    if check.get("error"):
        print(f"\ncareers page: not checked ({check['error']})")
    else:
        for job in check["missing_rubric"]:
            problems += 1
            print(f"\n⚠ open on the careers page with no rubric: {job['slug']} ({job['title']})")
        for slug in check["not_on_site"]:
            print(f"\n⚠ {slug} is not on the careers page any more; set status: closed if it is filled")
        if not check["missing_rubric"] and not check["not_on_site"]:
            print(f"\ncareers page: every opening has a rubric (checked {check['checked_at']})")
    return 1 if problems else 0


def cmd_user(args: argparse.Namespace) -> int:
    """Manage dashboard sign-in accounts (users.json)."""
    import getpass

    from auth import Users

    store = Users()
    if args.action == "list":
        rows = store.list()
        if not rows:
            print("no users yet: python agent.py user add you@yourcompany.com")
        for u in rows:
            print(f"{u['email']:<36} {u['name']:<24} added {u['created']}")
        return 0
    if not args.email:
        print("give an email address", file=sys.stderr)
        return 2
    if args.action == "remove":
        if store.remove(args.email):
            print(f"removed {args.email} (they are signed out when the server restarts)")
            return 0
        print(f"no user {args.email}", file=sys.stderr)
        return 1
    password = getpass.getpass(f"Password for {args.email}: ")
    if password != getpass.getpass("Type it again: "):
        print("the passwords don't match", file=sys.stderr)
        return 1
    try:
        store.add(args.email, password, name=args.name or "")
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"saved {args.email}. They can now sign in to the dashboard.")
    return 0


def cmd_purge(args: argparse.Namespace) -> int:
    """Delete CVs older than retention.delete_after_days (not in interview/offer/hired)."""
    import retention

    cfg = load_config(Path(args.config))
    paths = resolve_paths(cfg, Path(args.config).resolve().parent)
    root = paths["output_root"]
    try:
        rows = json.loads((root / ".last_results.json").read_text(encoding="utf-8")).get("results", [])
    except (OSError, json.JSONDecodeError):
        rows = []
    rs = retention.settings(cfg)
    if rs["delete_after_days"] <= 0:
        print("retention.delete_after_days is 0: nothing is ever deleted")
        return 0
    due = retention.due(cfg, paths["input_dir"], root, rows)
    if not due:
        print(f"no CVs older than {rs['delete_after_days']} days")
        return 0
    for d in due:
        print(f"{d['received']}  {d['age_days']:>4} days  {d['stage']:<10} {d['file']}  {d['name']}")
    if not args.yes:
        print(f"\n{len(due)} CV(s) would be deleted for good. Run again with --yes to delete them.")
        return 0
    out = retention.delete_cvs(paths["input_dir"], root, rows, [d["file"] for d in due])
    import audit
    audit.record(root, "command line", "retention_delete", f"{len(due)} CV(s)",
                 f"permanently deleted {len(due)} CV(s) older than {rs['delete_after_days']} days")
    print(f"deleted {len(out['deleted'])} CV(s) and {len(out['removed_files'])} file(s). "
          "Restart the dashboard to refresh its table.")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(DEFAULT_CONFIG), help="path to config.yaml")
    sub = ap.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="agentic run: plan → act → observe → reflect (default)")
    p_run.add_argument("--input", help="override input directory")
    p_run.add_argument("--dry-run", action="store_true", help="score only; don't move files or write reports")
    p_run.set_defaults(func=cmd_run)

    p_leg = sub.add_parser("run-legacy", help="deterministic pipeline (no agent loop)")
    p_leg.add_argument("--input", help="override input directory")
    p_leg.add_argument("--dry-run", action="store_true")
    p_leg.set_defaults(func=cmd_run_legacy)

    p_watch = sub.add_parser("watch", help="autonomous mode: poll inbox, run agent on new CVs")
    p_watch.add_argument("--interval", type=int, default=480,
                         help="poll interval in minutes (default 480 = 8 hours)")
    p_watch.add_argument("--interval-hours", action="store_true",
                         help="interpret --interval as hours instead of minutes")
    p_watch.set_defaults(func=cmd_watch)

    p_scan = sub.add_parser("scan", help="list resumes that would be processed")
    p_scan.add_argument("--input", help="override input directory")
    p_scan.set_defaults(func=cmd_scan)

    p_score = sub.add_parser("score", help="score a single resume and print JSON")
    p_score.add_argument("file", help="resume file path")
    p_score.set_defaults(func=cmd_score)

    p_inbox = sub.add_parser("inbox", help="screen email/LinkedIn applicants end-to-end")
    p_inbox.add_argument("--linkedin-export", help="path to LinkedIn messages export (CSV/HTML)")
    p_inbox.add_argument("--source", choices=["all", "email", "linkedin"], default="all")
    p_inbox.add_argument("--send", action="store_true",
                         help="ACTUALLY send emails (default is dry-run drafting)")
    p_inbox.set_defaults(func=cmd_inbox)

    p_roles = sub.add_parser("roles", help="list role rubrics and check them against the careers page")
    p_roles.add_argument("--refresh", action="store_true", help="re-read the careers page now")
    p_roles.set_defaults(func=cmd_roles)

    p_user = sub.add_parser("user", help="manage dashboard sign-in accounts")
    p_user.add_argument("action", choices=["add", "list", "remove"])
    p_user.add_argument("email", nargs="?")
    p_user.add_argument("--name", help="display name (with add)")
    p_user.set_defaults(func=cmd_user)

    p_purge = sub.add_parser("purge", help="delete CVs older than retention.delete_after_days")
    p_purge.add_argument("--yes", action="store_true", help="actually delete (default: list only)")
    p_purge.set_defaults(func=cmd_purge)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
