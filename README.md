# Resume Analysis Agent

Reads resumes, scores them against a job, and sorts them into **shortlist** or
**rejected** with a written scorecard for each decision. It runs from the command
line, a web dashboard or a REST API.

- Reads PDF, DOCX, Markdown and TXT, with OCR for scanned PDFs
- Works without an API key; an LLM is optional
- Works without email; connecting an inbox is optional
- Logs every step to `output/trajectory.json`

> **Before you connect email:** a normal run emails real people (HR gets the shortlist).
> Rejection emails to candidates are **off** until HR approves the role rubrics; see
> [Email](#3-email-optional). Use `run --dry-run` to preview safely.

**Contents:** [Quick start](#quick-start) · [Make it yours](#make-it-yours) ·
[Dashboard](#dashboard) · [Commands](#commands) · [How it works](#how-it-works) ·
[Every case](#every-case-and-what-happens) · [Scoring](#scoring) · [REST API](#rest-api) ·
[Tests](#tests) · [Troubleshooting](#troubleshooting) · [Known limitations](#known-limitations)

## Quick start

Tested with Python 3.12 on macOS.

```bash
cd resume-agent
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

mkdir -p input                     # put resumes in this folder
python agent.py run
```

To try it without a real resume, create a sample first:

```bash
cat > input/sample.md <<'EOF'
# Asha Rao
asha@example.com | +91 98765 43210

## Experience
Senior Backend Engineer | Acme | Jan 2018 - Present
- Built microservices in Rust and Python on AWS with Docker

## Education
B.Tech Computer Science, 2017

## Skills
Rust, Python, Docker, AWS
EOF
```

For the dashboard, run `python server.py` and open <http://localhost:8000>.

**Scanned PDFs** also need two system packages. Everything else works without them.

```bash
brew install tesseract poppler               # macOS
sudo apt install tesseract-ocr poppler-utils # Debian / Ubuntu
```

Results appear in `output/`:

```
output/
├── shortlist/          PASS_092.6_name.pdf + .scorecard.md
├── rejected/           FAIL_044.5_name.pdf + .scorecard.md
├── summary_report.md   ranking for this run
├── report/report.html  the same results with charts
└── trajectory.json     every step, retry and judgment
```

## Make it yours

As shipped, the agent screens for the 10 Soket AI openings described in `roles.yaml`.

### 1. Roles: one rubric per opening

`roles.yaml` holds a rubric for each open role, keyed by the slug at the end of the
posting's URL. While it has open roles, every CV is matched to a role and scored against
that role's rubric and thresholds. Edit it directly or in the dashboard's
**Role rubrics** tab.

```yaml
roles:
  kernel_engineer_fm:
    title: Kernel Engineer - Foundation Models
    url: https://soket.ai/careers/jobs/kernel_engineer_fm
    status: draft                # draft | approved | closed
    seniority: mid               # junior | mid | senior | lead | staff | principal
    education_level: bachelor    # high_school | associate | bachelor | master | doctorate
    fields_of_study: [computer science, electronics]
    min_years_experience: 3
    preferred_years_experience: 5
    must_have_skills: [cuda]     # missing any one is an automatic reject
    required_skills: [cuda, gpu kernel optimization, c++, gpu profiling]
    preferred_skills: [triton, quantization, llm inference]
    domain_keywords: [kernel, gpu, ptx, tensor core]
    signals: [kernel engineer, gpu kernel, cuda engineer]   # how a CV says "this role"
    thresholds:                  # optional: overrides the config.yaml thresholds
      min_years_experience: 2
      shortlist_score: 60
```

- **status:** `draft` rubrics are used but flagged in the dashboard until HR sets them to
  `approved`. `closed` roles no longer get CVs.
- **Skill names** must exist in `src/skills_db.py` (168 skills, 1,445 spellings). The
  dashboard and `python agent.py roles` warn about names it doesn't know.
- **New opening on the careers page?** Add a rubric for it. Until then the dashboard and
  `python agent.py roles` list it as "open on the careers page but with no rubric", and CVs
  for it are held for you to assign.

The 10 shipped rubrics are drafts written from the postings. Check each one, especially
the must-have skills and minimum years, before relying on the results.

### Use one job instead

Delete `roles.yaml`, or set every role to `closed`, and describe the job in `config.yaml`.
Every CV is then scored against it:

```yaml
job:
  title: Data Analyst
  source_url: ''
  min_years_experience: 2
  preferred_years_experience: 4
  seniority: mid
  education_level: bachelor
  fields_of_study: [statistics, computer science]
  required_skills: [python, sql]
  preferred_skills: [aws]
  domain_keywords: [analytics, reporting]
thresholds:
  shortlist_score: 60         # pass mark out of 100
  min_years_experience: 2     # hard minimum: below this is always rejected
  min_skill_match_ratio: 0.5  # share of required skills a candidate must have
```

To stop the careers-page check as well, set `JOBS_INDEX_URL = ""` in `src/job_sync.py`.

### 2. LLM (optional)

With no key, built-in rules do all the checking. To use any OpenAI-compatible API,
set **all three** variables:

```bash
export LLM_API_KEY=your-key
export LLM_BASE_URL=https://api.openai.com/v1
export LLM_MODEL=your-model-name
```

- `LLM_BASE_URL` defaults to `https://api.soket.ai/v1` and `LLM_MODEL` to `GLM-5.3`.
  If you set only a key, that key is sent to Soket's API.
- `OPENAI_API_KEY` also works and is used before `LLM_API_KEY`.
- If neither is set, a Soket key saved by the Loop app (`~/.loop/agent/auth.json`) is
  used automatically. Set `LOOP_SKIP_AUTH_JSON=1` to prevent that.
- With an LLM on, resume text is sent to that provider.

Optional limits: `LLM_MAX_TIMEOUT_S` (60 per call) and `LLM_TOTAL_BUDGET_S` (120 per run).
Each provider has its own limits.

#### Using Claude

To have Claude judge the CVs, set `llm.provider: claude` in `config.yaml`, or
`LLM_PROVIDER=claude` for one run. Then:

1. Install the SDK: `pip install anthropic`.
2. Sign in once with `ant auth login` (an Anthropic Console account, separate from
   claude.ai), or set `ANTHROPIC_API_KEY`.

If Claude fails or is too slow during a run, the provider in `llm.fallback` takes over
(GLM by default; `none` goes straight to the rules). The dashboard alert tells you
when that happens.

- The model is `llm.claude_model` (default `claude-opus-5-5`, $4 / $20 per million
  input / output tokens). `llm.claude_effort` is `low` by default. Use `medium` for more
  careful judgments, at the cost of more time and money.
- Replies must match a fixed JSON format, so they always parse.
- If Claude declines a request on safety grounds, Anthropic's API retries it on
  another Claude model (server-side fallback). Only if that also fails is the
  request counted as a failure.
- With Claude on, **resume text is sent to Anthropic**. Check that this is acceptable
  under your privacy notice to candidates.

### 3. Email (optional)

Email turns on as soon as `email_config.json` exists with valid fields. Every `run`,
`watch` cycle, dashboard analysis and upload can then:

1. download resumes from unread mail of the last 30 days and mark that mail as read
2. email HR the shortlist
3. email rejected candidates, **but only if you turn this on** (see below)

It does **not** email candidates whose CV names no role by itself. Those CVs are held,
and HR can click **Ask which role** on them in the dashboard:

- The question is sent from the CV inbox and lists the open roles, so the reply comes
  back to the agent.
- The server checks for replies every 10 minutes. When the reply names an open role,
  the CV is screened against it. If the reply names no open role, the CV goes back to
  HR with what the candidate wrote.
- Each CV can be asked at most twice. A copy of the question is also written to
  `output/drafts/`.

To ask automatically instead, set `notifications.ask_candidate_for_role: true`.

**Rejection emails are off.** `config.yaml` has `notifications.reject_emails: false`, so
the agent never emails a candidate it rejects. Rejected CVs still go to `output/rejected/`
and show in the dashboard, where HR emails each candidate with one click (below). The reason: the role rubrics
in `roles.yaml` are still drafts, and a wrong must-have skill or cutoff would reject good
candidates with an email that can't be taken back.

Turn them on only after all three are done:

1. HR has reviewed every rubric and set its `status` to `approved`.
2. A trial run on 20–30 CVs you have already decided on agrees with your own calls.
3. Your privacy notice tells candidates their CV is screened automatically.

Then set this in `config.yaml`:

```yaml
notifications:
  reject_emails: true
```

**To turn all email off,** rename or delete `email_config.json`.

**Which emails are screened.** The CV inbox also gets newsletters, invoices, bounces and
replies, so only attachments that read like a CV are screened:

1. **Sender.** Bounces, the agent's own mailboxes and anyone in `inbox.ignore_senders`
   are skipped.
2. **The attachment.** Its text must read like a CV: contact details plus CV sections
   (experience, education, skills…) and no invoice or contract wording. This decides
   most emails.
3. **The email.** It only settles close calls, such as a scanned PDF with no readable text:
   - Newsletters, mailing lists, automated senders and subjects like "invoice" are skipped.
   - Words like "application", "resume" or a role title get it screened.
   - With neither, it is held for HR. The Upload tab lists these emails with an
     **It's a CV: screen it** button.

The dashboard shows only emails that were screened or held for review. Skipped emails stay
unread in the mailbox and are noted only in `output/.inbox_log.json`. Emails are tracked by
their permanent mailbox ID, so each is looked at once. Up to 100 new emails are checked per
run; the rest wait for the next run.

```yaml
inbox:
  ignore_senders: [vendor.com, billing@example.com]   # never screened
  trusted_senders: [naukri.com]                       # job portals: close calls are screened
```

**HR emails candidates from the dashboard.** Every shortlisted or rejected CV has two
buttons, in the results table and in its scorecard:

| Button | Sends |
|---|---|
| **Next stage** | "You have moved to the next stage; our team will contact you to schedule it" |
| **Reject** | The polite "not moving forward" email |

- Clicking opens the email first. HR can edit the subject and message, then clicks
  **Send**. Scores and skill feedback are never included.
- It warns before sending when the choice goes against the agent's decision, when the
  role was flagged for review, or when a rejection is based on a draft rubric.
- The table then shows "✉ Rejection sent" or "✉ Next stage sent" with the date.
- Each CV is emailed once. To email about it again (for example, moving a rejected
  candidate forward), HR confirms in the dialog. Every email is kept in
  `output/.notified_candidates.json`.
- "Already emailed" goes by CV, not by person. If someone was emailed about an earlier CV
  and applies again, the buttons are back for the new CV, with a "⚠ emailed before"
  warning saying what was sent and when.
- The agent never sends an automatic rejection to someone HR has already emailed.
- These buttons work whether `reject_emails` is on or off. That setting only controls the
  emails the agent sends by itself. They need `email_config.json` and an email address on
  the CV, and can't be used on a CV that is on hold until it has a role.

To set it up:

1. `cp email_config.example.json email_config.json`
2. Fill in `cv_inbox` (receives resumes) and `hr_outbox` (sends mail; `to` is HR's address).
3. For Gmail, use an [App Password](https://myaccount.google.com/apppasswords), not your
   normal password. This needs 2-Step Verification.
4. If your address isn't Gmail, Outlook, Hotmail, Yahoo or soket.ai, add its mail servers
   to `PROVIDERS` in `src/email_bridge.py`.
5. Replace the "Soket AI" wording and links in the messages in `src/email_bridge.py`,
   `src/role_askback.py` and `src/outreach.py`.

`email_config.json` is in `.gitignore`. Never commit it.

## Dashboard

```bash
python agent.py user add priya@yourcompany.com --name "Priya"   # once per person
python server.py                                                # http://localhost:8000
```

**Sign-in.** Everyone signs in with their own account, so the Activity tab can show who
did what. `agent.py user add`, `user list` and `user remove` manage the accounts in
`users.json`, which keeps only password hashes and is in `.gitignore`.
- Passwords need 10 or more characters, mixing letters with numbers or symbols.
- Five wrong passwords from one address lock it out for 5 minutes.
- A sign-in lasts 12 hours; restarting the server signs everyone out.
- The server won't start until there is at least one account. On your own computer only,
  `python server.py --no-login` skips sign-in.
- **Forgot password?** on the sign-in page emails a reset link from the `hr_outbox`
  account in `email_config.json`.
  - The link works once, for 30 minutes. Asking again cancels the previous link.
  - Setting a new password signs that account out everywhere.
  - The page gives the same answer whether or not the email has an account.
  - Each address can ask 3 times an hour.
  - Set `server.public_url` in `config.yaml` to the address people open the dashboard at,
    for example `https://hr.yourcompany.com`. Links are built from it, never from the
    browser's request, so a forged request can't point a link at another site. Without
    it, links only work when the dashboard is opened on the server's own computer
    (127.0.0.1); otherwise no link is sent and the dashboard shows an alert.
  - Without email set up, an admin resets passwords with `agent.py user add EMAIL`.
  - Only a hash of each link is kept, in `password_resets.json` (in `.gitignore`).
  - After a reset, a confirmation email gives the email ID, the time and the sign-in
    address. It never includes the password, since emails stay in mailboxes.

**Results tab**

- **Filters:** role, decision, stage, a skill, minimum years, minimum score, and
  "needs HR review". The counts at the top follow the filters.
- **Stage:** each candidate's hiring stage (Screening, Interview, Offer, Hired, Rejected,
  Withdrawn). Sending a next-stage email moves them to Interview; a rejection email moves
  them to Rejected.
- **Next stage / Reject:** email one candidate (see [Email](#3-email-optional)).
- **Email in bulk:** one email to every rejected, or every shortlisted, candidate in the
  role picked in the filters.
  - HR sees who gets it and who is left out (already emailed, no address, role needs
    review), can untick people, and can edit the message.
  - `{first_name}` and `{role}` are filled in for each person.
  - If some emails fail, the rest are still sent and an alert says which failed.
- **CSV / Excel:** downloads the candidates the filters show.
- **Interview booking link:** if set, next-stage emails ask the candidate to pick a time
  there. Set one per role in the Role rubrics tab, or one for all roles with
  `notifications.interview_booking_url` in `config.yaml`.

**Alerts** appear at the top when something needs a person:
- the CV inbox can't be read
- the AI judge stopped during a run, so simpler rule checks were used
- an email to HR or a candidate failed
- a candidate's email bounced (checked after each run, or with **Check for bounced emails**)
- a run or automatic deletion failed

The same problem is counted, not repeated. Inbox and AI judge alerts clear themselves once
things work again.

**Settings tab**

- **Email templates.** Set the wording of the rejection, next-stage and "which role?"
  emails. Placeholders such as `{first_name}`, `{role}`, `{scheduling}` (the booking link
  or "we'll contact you") and `{open_roles}` are filled in for each candidate.
  - An unknown placeholder can't be saved, so a typo can't reach candidates.
  - **Preview** shows the email with example values.
  - **Go back to the default** restores the original wording.
  - Every change can be undone from the Activity tab.
  - HR can still edit each email before sending it.
- **Daily digest.** One email a day, at or after `digest.hour`, listing:
  - CVs from the last day
  - shortlisted candidates nobody has emailed
  - candidates who haven't answered "which role?"
  - CVs that need a role
  - candidates at Interview or Offer for more than `digest.stale_days`
  - the dashboard's alerts

  It goes to `digest.to`, or to `hr_outbox.to` in `email_config.json` when that's empty.
  **Send it now** and **Show today's digest** are there for checking. It's sent once a day,
  even across server restarts.
- **Accounts** (admins only):
  - Add people by emailing an invitation, where they choose their own password through a
    link that works for 3 days, or by setting a temporary password.
  - Make someone an admin, send them a reset link, or remove them. Removing someone signs
    them out at once.
  - You can't remove yourself, and there's always at least one admin.
  - Accounts made with `agent.py user add` are admins.
- **Clean up.**
  - Lists old "which role?" questions that no longer lead anywhere: the CV is gone, was
    already screened, or the question never went out.
  - Lists files in the CV folder that may not be CVs. Files that are clearly not CVs are
    ticked. Unsure or unreadable files are left unticked for you to decide.
  - Ticked files go to the trash and can be restored from the Activity tab.
  - A document that reads like a CV isn't listed: delete it from the Upload tab.

**Activity tab** lists sign-ins, uploads, deletions, role changes, rubric and setting edits,
stage changes, emails and exports, with who and when (`output/.audit_log.jsonl`). These can
be undone:

| Change | Undo |
|---|---|
| Stage change | Back to the previous stage |
| Role set for a CV | Back to the previous role (or none); the CV is screened again |
| Rubric or settings edit | Back to the previous version |
| CV deleted from the Upload tab | Restored from `output/.trash/` (kept for `retention.trash_days`, 30 by default) |

Emails can't be undone.

**Data retention.** India's DPDP Act expects personal data to be deleted once it is no
longer needed.
- A CV is due for deletion when it arrived more than `retention.delete_after_days` ago
  (180 by default), unless the candidate is at Interview, Offer or Hired.
- Deleting it removes the CV, its scorecards, its stage and email history, and its name
  from the activity log.
- HR deletes them from the Activity tab (typing DELETE to confirm), or with
  `python agent.py purge --yes`.
- With `retention.auto_delete: true`, the server deletes them once a day.
- Copies already sent to someone (HR emails, downloads) and the emails in the CV inbox
  are not touched; delete those separately.

## Commands

| Command | What it does | Can it send email? |
|---|---|---|
| `python agent.py run` | Full run on `input/` | Yes, if email is set up |
| `python agent.py run --input DIR` | Same, on another folder | Yes, if email is set up |
| `python agent.py run --dry-run` | Agent run that only shows scores: no mail fetched or sent, no files routed, no reports | No |
| `python agent.py run-legacy --dry-run` | Prints scores only, using the job in `config.yaml` | No |
| `python agent.py run-legacy` | Scores and routes files without the agent steps | No |
| `python agent.py score FILE` | Scores one file and prints JSON | No |
| `python agent.py scan` | Lists the files that would be processed | No |
| `python agent.py user add EMAIL` | Adds a dashboard account (asks for the password); also `user list`, `user remove EMAIL` | No |
| `python agent.py purge` | Lists CVs due for deletion; `--yes` deletes them for good | No |
| `python agent.py roles` | Lists role rubrics and checks them against the skill list and careers page (`--refresh` re-reads the page) | No |
| `python agent.py watch --interval 30` | Checks for new mail and files every 30 minutes (default 480). Needs email set up | Yes |
| `python agent.py inbox` | Separate email and LinkedIn flow, [explained below](#linkedin-and-the-inbox-command) | See below |
| `python server.py --port 9000` | Dashboard and API (default port 8000) | Yes, if email is set up |

**For a safe preview, use `run --dry-run`.** It skips resumes that were already scored, and
doesn't fetch new mail or check for candidates' replies. If `input/` holds two copies of a
new resume, it lists both; a real run skips the second.

The dashboard needs a sign-in ([Dashboard](#dashboard)). It has no HTTPS of its own: to
open it from other computers, put it behind a proxy that adds HTTPS, so passwords and CVs
aren't sent in plain text.

## How it works

### 1. What happens to each CV

Also as images to share: [docs/flowchart-cv.png](docs/flowchart-cv.png) and [docs/flowchart-hr.png](docs/flowchart-hr.png).

```mermaid
flowchart TD
    A["📧 CV inbox<br/>(checked at every run)"] --> F{"Does the email<br/>carry a CV?"}
    F -- "No: newsletter, invoice, reply…" --> X1["Skipped<br/>(never shown)"]
    F -- "Not sure" --> R1["Held in the Upload tab:<br/>HR clicks 'It's a CV: screen it'"]
    F -- "Yes" --> IN["CV folder (input/)"]
    R1 --> IN
    U["📁 Uploaded in the dashboard"] --> IN

    IN --> P["Read the file<br/>(PDF, Word, text; OCR for scans)"]
    P --> D{"Seen this CV<br/>before?"}
    D -- "Same CV" --> X2["Skipped as a duplicate"]
    D -- "New, or a newer version" --> ROLE{"Which role is it for?"}

    ROLE -- "HR picked one" --> S
    ROLE -- "Found in the email subject,<br/>file name or the CV" --> S
    ROLE -- "Two roles fit equally" --> S2["Scored for both;<br/>best fit kept and flagged for HR"]
    ROLE -- "No role found" --> H["⏳ ON HOLD"]
    H --> ASK["HR clicks 'Ask which role'<br/>(email from the CV inbox)"]
    ASK --> REP{"Candidate replies"}
    REP -- "Names an open role" --> S
    REP -- "Unclear" --> H
    H -. "or HR sets the role" .-> S
    S2 --> J

    S["Score against that role's rubric:<br/>must-have and required skills,<br/>experience, education"] --> J["AI judge checks the evidence for each skill<br/>(Claude or GLM; simple rules if the AI is off or slow)"]
    J --> DEC{"Must-haves met<br/>and score ≥ cutoff?"}
    DEC -- "Yes" --> SL["✅ SHORTLIST<br/>copy + scorecard in output/shortlist"]
    DEC -- "No" --> RJ["❌ REJECT<br/>copy + scorecard in output/rejected"]
    SL --> DASH["📊 Dashboard results table"]
    RJ --> DASH
```

### 2. What HR does next

```mermaid
flowchart LR
    DASH["📊 Results table"] --> REV["HR reviews the scorecard"]
    REV -- "Next stage" --> E1["✉ Next-stage email<br/>(with a booking link if set)"]
    REV -- "Reject" --> E2["✉ Rejection email"]
    E1 --> I["Interview"] --> O["Offer"] --> HI["Hired"]
    E2 --> RJ["Rejected"]
```

- **No email goes to a candidate unless HR sends it.** Automatic rejection emails are off.
  Emails can be sent one at a time or in bulk, and their wording is set in the Settings tab.
- **Every action is in the Activity tab**, and most can be undone.

### 3. What runs in the background

| When | What |
|---|---|
| Every 10 minutes | Checks for replies to "which role?" and screens those CVs |
| Every day at 9:00 | Digest email to HR: new CVs, who needs a role, who's waiting at a stage, problems |
| Every day | Empties the trash; with `retention.auto_delete` on, deletes CVs older than 180 days (never anyone at Interview, Offer or Hired) |
| When something breaks | A red alert at the top of the dashboard (email, AI judge, inbox) |

### The rules behind the score

1. **Rules give the score.** The same resume and job always give the same rule score.
2. **The evidence check** looks for proof of each skill. A skill used in work experience
   is *supported*; one that is only listed is *uncertain*.
3. **The self-audit** adjusts the score. The built-in rules take off 2 points for each
   uncertain skill. An LLM chooses its own adjustments.
4. **Hard rules always win.** A resume that fails one is rejected at any score.

When an LLM is on, it also plans the steps and chooses to continue, retry or skip after
most steps. Its plan is checked: an unknown tool causes the default plan to be used.

### Project layout

| File | Purpose |
|---|---|
| `agent.py` | Command line |
| `server.py`, `web/index.html` | API and dashboard |
| `config.yaml` | Weights, pass mark, folders, single-job fallback |
| `roles.yaml` | One screening rubric per open role |
| `src/screening_agent.py`, `src/agent_core.py` | Agent loop, its 12 tools and the log |
| `src/reasoner.py` | LLM and built-in judgment |
| `src/parser.py`, `src/candidate.py` | Text extraction and candidate profile |
| `src/skills_db.py`, `src/scoring.py` | Skill list, scoring and hard rules |
| `src/roles.py` | Role rubrics, matching a CV to a role, HR role assignments, careers-page check |
| `src/job_sync.py` | Reads the careers page |
| `src/dedup.py` | Duplicate detection |
| `src/email_bridge.py`, `src/role_askback.py` | Inbox, HR and candidate email, bounce checks |
| `src/mail_filter.py` | Which inbox emails carry a CV |
| `src/auth.py` | Dashboard accounts and sign-in |
| `src/stages.py`, `src/audit.py`, `src/alerts.py`, `src/retention.py` | Hiring stages, activity log and undo, alerts, data deletion |
| `tests/` | Automated tests, with fictional CVs in `tests/fixtures/cvs/` |
| `src/inbox.py`, `src/inbox_pipeline.py`, `src/outreach.py` | The `inbox` command |
| `src/router.py`, `src/reporting.py` | Scorecards, reports and charts |
| `test_fixtures/` | Sample emails and LinkedIn export |

## Every case and what happens

### Reading files

| Case | What happens |
|---|---|
| Normal PDF | Read with pypdf; if that finds under 80 characters, pdfplumber is tried |
| DOCX | Paragraphs and tables are read |
| Scanned PDF | Under 40 characters found, so it is retried with OCR |
| Scanned PDF, OCR not installed | Skipped and logged |
| Broken PDF | Retried with OCR, then skipped and logged |
| Almost empty file | Retried, then skipped and logged |
| Not a resume, such as an invoice | Scored low and rejected by the hard rules |
| Unsupported type (`.doc`, `.exe`) | Ignored in `input/`; refused by the dashboard with a reason |
| Upload over 15 MB | Refused with a reason |
| Name starts with `.`, `_` or `~$` | Ignored as a temporary file |
| No files | Nothing to do; the run ends |

Skipped files do **not** appear in the ranking or `rejected/`. Look in
`output/trajectory.json` for them.

### Duplicates

| Case | What happens |
|---|---|
| Same resume again, even renamed | Skipped, because the text matches `output/.cv_registry.json` |
| Same email fetched again | Skipped using `.email_seen_uids.json`, while the downloaded file still exists |
| Edited resume from the same person | Scored as a **new** resume; the old result stays |
| Second run with no new files | Everything is skipped. The dashboard and its reports keep showing earlier results; from the command line, `summary_report.md` shows 0 processed |
| You changed a rubric and want new scores | Delete `output/.cv_registry.json` and run again (or set the role again in a CV's scorecard to rescore just that CV) |

### Choosing the role

These cases apply while `roles.yaml` has open roles.

| Case | What happens |
|---|---|
| HR set the role (upload picker or the scorecard) | Scored against that role. This always wins |
| CV, file name or email subject mentions a role | Scored against that role. The email subject counts most; phrases must match whole words |
| Two or more roles match equally | Scored against each; the best fit is kept and flagged ⚑ for HR review. No rejection email is sent until HR confirms |
| No role found | `ON_HOLD`: not scored, not routed. A draft "which role?" email is written to `output/drafts/`. Pick the role in the scorecard and run again |
| No role, `ask_candidate_for_role: true` and email set up | Candidate is emailed (at most twice); `ON_HOLD` until they reply with a role |
| Email to the candidate fails | `ON_HOLD` for HR, never scored against a guessed role |
| HR changes the role of a scored CV | Its earlier result and routed files are cleared; the next run scores it again |
| Role's rubric is a draft | Scored, with a "draft rubric" note |
| Opening on the careers page has no rubric | Listed in the dashboard banner and `agent.py roles` |
| Careers page can't be reached | Screening carries on; only the banner check is skipped |

With no open roles, every CV is scored against the job in `config.yaml`.

### Decisions

| Case | What happens |
|---|---|
| Passes hard rules, score at or above the pass mark | `SHORTLIST` |
| Passes hard rules, score below the pass mark | `REJECT` |
| No email address found | `REJECT` (turn off with `require_contact_email`) |
| No education found | `REJECT` (turn off with `require_any_education`) |
| Missing a must-have skill of the role | `REJECT` |
| Too little experience or too few required skills | `REJECT` (the minimums can differ per role) |
| Self-audit moves the score across the pass mark | Decision changes, and the scorecard says why |
| Skill listed but never shown in use | Marked uncertain; built-in rules take off 2 points |
| Experience works out to over 25 years | Built-in rules treat it as a date error and take off 5 points |
| Shortlisted on weak evidence | Built-in rules add a note recommending human review |

The number in a `PASS_` or `FAIL_` file name is the rule score, before the self-audit.

### LLM

| Case | What happens |
|---|---|
| No key | Built-in rules are used |
| A call fails or takes over 60 seconds | Built-in rules make that judgment |
| 3 failures in a row, or 120 seconds used in total | LLM is off for the rest of the run |
| LLM plans an unknown or repeated step | Plan is dropped and the default plan is used |
| LLM is down and the PDF is scanned | **OCR is not tried**, so the resume is likely rejected |

### Email

| Case | What happens |
|---|---|
| No `email_config.json` | Email steps are skipped |
| Wrong password or no network | Logged; screening continues |
| Attachment looks like system noise | Skipped, for example tiny `.txt` files |
| Invoice, newsletter, contract or other non-CV attachment | Skipped; the email stays unread and doesn't appear in the dashboard |
| Bounce, or mail from the agent's own mailboxes | Skipped |
| Scanned CV with no readable text | Screened if the email looks like an application, skipped if it's a newsletter or automated mail, otherwise held for HR on the Upload tab |
| Email with no attachment | Left alone and unread |
| More than 100 new emails | The oldest 100 are checked now, the rest on the next run |
| Two CVs from email share a file name | The second is saved as `name_2.pdf` |
| An email to a candidate bounces | An alert names the address (checked after each run) |
| Nobody shortlisted | HR gets no email |
| Email and attached report disagree on the count | HR email is not sent |
| Candidate was already emailed (by the agent or by HR) | No automatic email again, even for another role. HR can send another from the dashboard after confirming |
| Rejected candidate has no email address | Can't be notified; logged |

### Server

| Case | What happens |
|---|---|
| File uploaded | Analysis starts in the background. To stop this, set `server.auto_analyze: false` in `config.yaml` |
| Upload with a role picked | Each uploaded CV is scored for that role, whatever it says |
| Upload with "Detect the role" | Role comes from the CV text or file name (uploads have no email subject); if none, `ON_HOLD` |
| Upload while an analysis is running | Queued: screened in a second run straight after |
| Upload with the same name as a different CV | Saved as `name_2.pdf`, so neither is lost |
| Upload of a CV already screened | Not screened again; the Upload tab says which CV it copies |
| Results after a run | Added to the table and reports alongside earlier results; kept across server restarts |
| Report or trajectory requested before any run | 404 with a message |
| Download outside `output/shortlist`, `rejected` or `report` | 403 |
| Not signed in | Every `/api/` call except health and sign-in returns 401; the dashboard shows the sign-in page |
| No accounts in `users.json` | The server won't start (unless `--no-login` on `127.0.0.1`) |

### LinkedIn and the `inbox` command

LinkedIn has no public messaging API, so this reads the file LinkedIn gives you under
*Settings → Get a copy of your data → Messages*:

```bash
python agent.py inbox --source linkedin --linkedin-export test_fixtures/linkedin_messages.csv
```

| Case | What happens |
|---|---|
| LinkedIn message | A reply asking for a CV is written to `output/outreach/linkedin_drafts.md`, to paste yourself |
| Email with a CV | Screened; if shortlisted, a message to HR is drafted |
| Email without a CV | A reply asking for one is drafted |
| With `--send` | Email drafts are sent, at most 40 per run |

The email part uses its own settings, not `email_config.json`: `INBOX_EMAIL`,
`INBOX_PASSWORD`, `OUTBOX_EMAIL`, `OUTBOX_PASSWORD` and `HR_EMAIL`, or an `inbox.yaml` file.

**Don't use `inbox` in a folder that has `email_config.json`.** Screening a CV there
also starts the normal email steps, even without `--send`.

## Scoring

| Part | Weight | Based on |
|---|---|---|
| Skills | 40% | Required skills (80 points) and preferred skills (20 points) |
| Experience | 25% | Years against the job's minimum and preferred, plus seniority |
| Education | 15% | Degree level and field of study |
| Keywords | 10% | Share of `domain_keywords` found |
| Resume quality | 10% | Contact details, clear sections, at least 200 words |

Change the weights in `config.yaml`; they don't need to add up to 1. Scorecards always
print the default percentages, even if you change them.

Scores are a first filter. Have a person review rejections as well as the shortlist.

## REST API

Every call except `/api/health` and `/api/login` needs the cookie from `/api/login`.
The interactive API docs page is turned off.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/health` | Check that the server is running |
| POST | `/api/login`, `/api/logout` | Sign in (`{"email", "password"}`) and out |
| GET | `/api/me` | Who is signed in |
| GET, PUT | `/api/config` | Read or change settings |
| GET | `/api/skills` | All known skills |
| GET | `/api/resumes` | Files in `input/` |
| POST | `/api/upload` | Upload resumes; optional form field `role=<slug>` |
| DELETE | `/api/resumes/{name}` | Move an uploaded resume to the trash (undo from the activity log) |
| GET | `/api/roles` | Role rubrics and careers-page check |
| GET, PUT | `/api/roles/{slug}` | Read or save one role rubric |
| POST | `/api/candidates/{file}/role` | HR sets a CV's role: `{"slug": "kernel_engineer_fm"}` |
| GET | `/api/candidates/{id}/email?kind=reject\|advance` | Preview the email to a candidate, with any warnings |
| POST | `/api/candidates/{id}/email` | Send it: `{"kind": "advance", "subject": ..., "body": ..., "resend": false}`. 409 if already emailed and `resend` is false |
| GET, POST | `/api/emails/bulk` | Preview (`?kind=reject&role=<slug>`) or send (`{kind, role, ids, subject, body}`) one email to many |
| POST | `/api/candidates/{id}/stage` | Set the hiring stage: `{"stage": "interview"}` |
| POST | `/api/export` | Candidates as a file: `{"ids": [...], "format": "csv"}` or `"xlsx"` |
| GET | `/api/audit` | Activity log |
| POST | `/api/audit/{id}/undo` | Undo one change |
| GET | `/api/alerts` | Open alerts |
| POST | `/api/alerts/{id}/dismiss`, `/api/alerts/check-bounces` | Dismiss an alert; look for bounced emails now |
| GET | `/api/retention` | CVs due for deletion |
| POST | `/api/retention/delete` | Delete them: `{"files": [...], "confirm": "DELETE"}` |
| GET | `/api/inbox` | Recent emails that carried a CV, screened or held for review |
| POST | `/api/inbox/{uid}/accept` | Screen an email that was held for review |
| POST | `/api/analyze` | Run and wait for results |
| GET | `/api/analysis-status` | Progress of an upload-triggered run |
| GET | `/api/results` | Latest results |
| GET | `/api/candidates/{id}` | One candidate, after `/api/analyze` |
| GET | `/api/trajectory` | Step-by-step log |
| GET | `/api/report`, `/api/report/visual` | Markdown or HTML report |
| GET | `/api/download/{path}` | A file from `output/shortlist`, `rejected` or `report` |

```bash
curl -c jar -H "Content-Type: application/json" \
     -d '{"email": "priya@yourcompany.com", "password": "..."}' http://localhost:8000/api/login
curl -b jar -F "files=@resume.pdf" -F "role=kernel_engineer_fm" http://localhost:8000/api/upload
curl -b jar -X POST http://localhost:8000/api/analyze
```

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```

The tests use fictional CVs in `tests/fixtures/cvs/`, a temporary folder for every test,
no LLM, and a fake mail server, so they never send email or touch your `input/` and
`output/`. They cover:
- skill matching, role detection and rubrics
- a full screening run with expected roles and decisions
- sign-in and lockout
- single and bulk emails
- stages, export, undo, alerts and data deletion
- the inbox filter

Run them after changing a rubric or the code.

## Troubleshooting

| Problem | Fix |
|---|---|
| `No module named ...` | Activate the virtual environment and run `pip install -r requirements.txt` |
| `0 resume(s)` | Add files to `input/`. If they were scored before, delete `output/.cv_registry.json` |
| A resume is missing from the results | It was skipped; search for its name in `output/trajectory.json` |
| Scored against the wrong role | Set the role in the candidate's scorecard and run again; add phrases to that role's `signals` |
| A CV is on hold | No role was found. Set it in the scorecard, or pick the role when uploading |
| Job page changed but scoring didn't | Rubrics are not read from the page; update the role in `roles.yaml` |
| Scanned PDFs are skipped | Install tesseract and poppler |
| Gmail error `535` | Use an App Password |
| `unknown email provider` | Add your domain to `PROVIDERS` in `src/email_bridge.py` |
| Port 8000 is in use | `python server.py --port 9000` |
| `No dashboard users yet` | `python agent.py user add you@yourcompany.com` |
| "too many failed sign-ins" | Wait 5 minutes, or restart the server |
| Forgotten password | `python agent.py user add` with the same email sets a new one |
| A CV sent by email never appeared | Check the Upload tab for emails held for review. Skipped emails are in `output/.inbox_log.json` with the reason; add the sender to `inbox.trusted_senders` if it's a job portal |
| Code changes have no effect | Restart the server |

## Known limitations

- Replacing an older resume with an edited one is written in `src/dedup.py` but doesn't
  take effect, because the check runs before the name and email are known.
- OCR isn't tried when an LLM is configured but not responding.
- `watch` doesn't work without `email_config.json`, even for files in `input/`.
- `inbox` reads only today's email, and stops with `KeyError: 'drafts'` if it finds no messages.
- In single-job mode with email on and `source_url` set, each run overwrites the job
  details in `config.yaml` from that page.
- The HR email lists only candidates shortlisted in that run; the dashboard and reports
  show all of them.
- Location detection knows only major Indian cities and "Remote".

## Privacy

Resumes are personal data. `.gitignore` excludes `input/`, `output/`, `users.json`, logs
and credential files. Check `git status` before your first commit. Old CVs can be deleted
on a schedule ([Dashboard](#dashboard), Data retention).
