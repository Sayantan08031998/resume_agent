"""The screening itself: skills, role detection, rubrics and the full agent run."""
from __future__ import annotations

import pytest

import roles as roles_mod
import server
from roles import RoleAssignments, RoleMatcher, load_roles, save_role
from skills_db import match_skills


# ------------------------------------------------------------------ skills
def test_skill_aliases_and_implied_skills():
    found = match_skills("trained models with megatron-lm on 512 gpus; wrote cuda kernels.")
    assert "megatron-lm" in found and "cuda" in found
    # megatron-lm implies these even when they are not written
    assert "distributed training" in found and "deep learning" in found


def test_skills_match_whole_words_only():
    assert "cuda" not in match_skills("our office in barracuda street")
    assert "rust" not in match_skills("trustworthy and robust")


# ------------------------------------------------------------- role matcher
@pytest.fixture
def matcher(workspace):
    return RoleMatcher(roles_mod.open_roles())


def test_role_from_cv_text(matcher):
    out = matcher.detect("Kernel Engineer. I write CUDA and Triton kernels.")
    assert out["slug"] == "kernel_engineer_fm"


def test_email_subject_outweighs_cv_text(matcher):
    out = matcher.detect("Data engineer with ETL pipelines.",
                         email_subject="Application: AI Data Curator")
    assert out["slug"] == "data_curator_fm"


def test_no_role_found(matcher):
    out = matcher.detect("I like hiking and photography.")
    assert out["slug"] is None


def test_close_call_between_roles_is_reported(matcher):
    out = matcher.detect("Research Scientist")
    assert out["tied_with"], "a bare 'Research Scientist' should tie between research roles"


# ------------------------------------------------------------------ rubrics
def test_rubric_rejects_unknown_skills(workspace):
    with pytest.raises(ValueError, match="unknown skill"):
        save_role("kernel_engineer_fm", {"required_skills": ["not-a-real-skill-xyz"]})


def test_rubric_booking_link_must_be_https(workspace):
    with pytest.raises(ValueError, match="https"):
        save_role("kernel_engineer_fm", {"booking_url": "http://example.com"})
    role = save_role("kernel_engineer_fm", {"booking_url": "https://cal.example.com/x"})
    assert role["booking_url"] == "https://cal.example.com/x"
    assert load_roles()["kernel_engineer_fm"]["booking_url"] == "https://cal.example.com/x"


def test_must_have_skills_count_as_required(workspace):
    role = load_roles()["kernel_engineer_fm"]
    assert "cuda" in role["must_have_skills"] and "cuda" in role["required_skills"]


def test_role_assignment_can_be_cleared(workspace):
    a = RoleAssignments(workspace / "output")
    a.set("cv.pdf", "kernel_engineer_fm")
    assert RoleAssignments(workspace / "output").get("cv.pdf") == "kernel_engineer_fm"
    a.set("cv.pdf", None)
    assert RoleAssignments(workspace / "output").get("cv.pdf") is None


# ------------------------------------------------------------ the full run
def _row(file):
    return next(r for r in server.state.last_results if r["file"] == file)


EXPECTED = {   # file: (decision, role)
    "Priya_Sharma_Resume.pdf": ("SHORTLIST", "full_stack_developer"),
    "Arjun_Nair_Resume.pdf": ("SHORTLIST", "kernel_engineer_fm"),
    "Kavya_Iyer_CV.docx": ("SHORTLIST", "ai_solutions_partnerships_architect"),
    "Rohit_Verma_CV.docx": ("REJECT", "full_stack_developer"),
    "Sameer_Khan_Resume.docx": ("ON_HOLD", None),
}


@pytest.mark.parametrize("file,expected", EXPECTED.items())
def test_decisions_and_roles(screened, file, expected):
    r = _row(file)
    assert (r["decision"], r.get("target_slug")) == expected


def test_missing_must_have_skill_is_a_reject(screened):
    r = _row("Rohit_Verma_CV.docx")
    assert any("must-have" in x for x in r["reasons"]), r["reasons"]


def test_close_call_is_flagged_for_hr(screened):
    r = _row("Ananya_Das_CV.pdf")
    assert r["needs_review"] and r["review_reason"]


def test_cv_with_no_role_is_held_with_a_draft_question(screened):
    r = _row("Sameer_Khan_Resume.docx")
    assert r["decision"] == "ON_HOLD" and r.get("draft")
    assert (screened / "output" / r["draft"]).is_file()


def test_second_run_skips_cvs_already_screened(screened):
    from screening_agent import run_agent

    cfg = server.load_config()
    summary = run_agent(cfg, server.resolve_paths(cfg))
    assert not [r for r in summary["results"] if r["decision"] in ("SHORTLIST", "REJECT")]


def test_hr_role_assignment_rescores_the_cv(screened):
    from screening_agent import run_agent

    server._apply_role("Sameer_Khan_Resume.docx", "ai_solutions_partnerships_architect")
    cfg = server.load_config()
    summary = run_agent(cfg, server.resolve_paths(cfg))
    r = next(x for x in summary["results"] if x["file"] == "Sameer_Khan_Resume.docx")
    assert r["target_slug"] == "ai_solutions_partnerships_architect"
    assert r["decision"] in ("SHORTLIST", "REJECT")
