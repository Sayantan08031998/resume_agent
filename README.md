# Resume Analysis Agent

Reads resumes, scores them against a job, and sorts them into **shortlist** or
**rejected** with a written scorecard for each decision. It runs from the command
line, a web dashboard or a REST API.

- Reads PDF, DOCX, Markdown and TXT, with OCR for scanned PDFs
- Works without an API key; an LLM is optional
- Works without email; connecting an inbox is optional
- Logs every step to `output/trajectory.json`

> **Before you connect email:** a normal run emails real people, including
> rejection messages to candidates. Use `run --dry-run` to preview safely, and
> read [Email](#3-email-optional) first.

**Contents:** [Quick start](#quick-start) · [Make it yours](#make-it-yours) ·
[Commands](#commands) · [How it works](#how-it-works) · [Every case](#every-case-and-what-happens) ·
[Scoring](#scoring) · [REST API](#rest-api) · [Troubleshooting](#troubleshooting) ·
[Known limitations](#known-limitations)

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

As shipped, the project reads job openings from the Soket AI careers page.

### 1. Use your own job (two changes)

**a.** Turn off the Soket careers page in `src/job_sync.py`:

```python
JOBS_INDEX_URL = ""
```

Without this change, a resume that mentions a role such as "software engineer" is
scored against the matching Soket opening, not your job. With it, the log says
`job matcher unavailable ... all CVs use default rubric`. That is expected.

**b.** Describe your job in `config.yaml`, and clear `source_url`:

```yaml
job:
  title: Data Analyst
  source_url: ''
  min_years_experience: 2
  preferred_years_experience: 4
  seniority: mid              # junior | mid | senior | lead | staff | principal
  education_level: bachelor   # high_school | associate | bachelor | master | doctorate
  fields_of_study: [statistics, computer science]
  required_skills: [python, sql]
  preferred_skills: [aws]
  domain_keywords: [analytics, reporting]
thresholds:
  shortlist_score: 60         # pass mark out of 100
  min_years_experience: 2     # hard minimum: below this is always rejected
  min_skill_match_ratio: 0.5  # share of required skills a candidate must have
```

Use skill names from `src/skills_db.py` (123 skills, 1,025 spellings). A name that
isn't in that file never matches, so add it there first.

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

### 3. Email (optional)

Email turns on as soon as `email_config.json` exists with valid fields. Every `run`,
`watch` cycle, dashboard analysis and upload can then:

1. download resumes from unread mail of the last 30 days and mark that mail as read
2. email HR the shortlist
3. email candidates who didn't name a role, asking which one they want
4. email rejected candidates

**To turn everything off,** rename or delete `email_config.json`.
**To stop only rejection emails,** set this in `config.yaml`:

```yaml
notifications:
  reject_emails: false
```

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
| `python agent.py watch --interval 30` | Checks for new mail and files every 30 minutes (default 480). Needs email set up | Yes |
| `python agent.py inbox` | Separate email and LinkedIn flow, [explained below](#linkedin-and-the-inbox-command) | See below |
| `python server.py --port 9000` | Dashboard and API (default port 8000) | Yes, if email is set up |

**For a safe preview, use `run --dry-run`.** It skips resumes that were already scored, and
doesn't fetch new mail or check for candidates' replies. If `input/` holds two copies of a
new resume, it lists both; a real run skips the second.

The server has no login. Keep the default address (`127.0.0.1`); with
`--host 0.0.0.0`, anyone on your network can read and delete resumes.

## How it works

```
 email inbox ─┐
 dashboard  ──┼─► input/ ─► parse ─► duplicate? ──yes──► skip
 folder     ──┘    (OCR if needed)      │ no
                                        ▼
             extract profile ─► pick the job ─► score ─► check evidence ─► self-audit
                                   │                                          │
                        no role named: ask candidate             hard rules pass and
                                (ON_HOLD)                        score ≥ pass mark?
                                                                  │ yes        │ no
                                                                  ▼            ▼
                                                              shortlist/   rejected/
                                                                  └──► reports ──► emails
```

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
| `config.yaml` | Job, weights, pass mark, folders |
| `src/screening_agent.py`, `src/agent_core.py` | Agent loop, its 12 tools and the log |
| `src/reasoner.py` | LLM and built-in judgment |
| `src/parser.py`, `src/candidate.py` | Text extraction and candidate profile |
| `src/skills_db.py`, `src/scoring.py` | Skill list, scoring and hard rules |
| `src/job_sync.py`, `src/job_match.py`, `src/job_validate.py` | Careers page, role matching, job check |
| `src/dedup.py` | Duplicate detection |
| `src/email_bridge.py`, `src/role_askback.py` | Inbox, HR and candidate email |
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
| Second run with no new files | Everything is skipped and `summary_report.md` shows 0 processed |
| You changed the job and want new scores | Delete `output/.cv_registry.json` and run again |

### Choosing the job

These cases apply while the careers page is in use.

| Case | What happens |
|---|---|
| Resume, file name or email subject mentions a role | Scored against that opening. The email subject counts most |
| Several roles match | The strongest match is used |
| No role, email set up | Candidate is asked; result is `ON_HOLD` |
| Candidate replies with a role | Scored against that role on the next run |
| No usable reply | Asked at most twice, then scored against the job in `config.yaml` |
| No role, email off or sending failed | Scored against the job in `config.yaml` |
| Careers page can't be reached | All resumes use the job in `config.yaml` |
| No job set | `POST /api/analyze` returns 409 and asks for a job link |
| Job isn't on the careers page | `POST /api/analyze` returns 409 and lists the openings |

The two 409 checks apply only to the dashboard's Run Analysis and `POST /api/analyze`.
The command line and upload-triggered runs don't stop for them.

### Decisions

| Case | What happens |
|---|---|
| Passes hard rules, score at or above the pass mark | `SHORTLIST` |
| Passes hard rules, score below the pass mark | `REJECT` |
| No email address found | `REJECT` (turn off with `require_contact_email`) |
| No education found | `REJECT` (turn off with `require_any_education`) |
| Too little experience or too few required skills | `REJECT` |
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
| Nobody shortlisted | HR gets no email |
| Email and attached report disagree on the count | HR email is not sent |
| Candidate was already sent a rejection | Not emailed again, even for another role |
| Rejected candidate has no email address | Can't be notified; logged |

### Server

| Case | What happens |
|---|---|
| File uploaded | Analysis starts in the background. To stop this, set `server.auto_analyze: false` in `config.yaml` |
| Upload while an upload-triggered analysis is running | No second run starts. Run the analysis again afterwards to include the new file |
| Report or trajectory requested before any run | 404 with a message |
| Download path outside `output/` | 403 |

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

Interactive docs: <http://localhost:8000/docs>

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/health` | Check that the server is running |
| GET, PUT | `/api/config` | Read or change settings |
| GET | `/api/skills` | All known skills |
| GET | `/api/resumes` | Files in `input/` |
| POST | `/api/upload` | Upload resumes |
| DELETE | `/api/resumes/{name}` | Delete an uploaded resume |
| GET | `/api/jobs` | Job check result |
| POST | `/api/jobs/resolve` | Choose an opening: `{"choice": "slug or title"}` |
| POST | `/api/analyze` | Run and wait for results |
| GET | `/api/analysis-status` | Progress of an upload-triggered run |
| GET | `/api/results` | Latest results |
| GET | `/api/candidates/{id}` | One candidate, after `/api/analyze` |
| GET | `/api/trajectory` | Step-by-step log |
| GET | `/api/report`, `/api/report/visual` | Markdown or HTML report |
| GET | `/api/download/{path}` | A file from `output/` |

```bash
curl -F "files=@resume.pdf" http://localhost:8000/api/upload
curl -X POST http://localhost:8000/api/analyze
curl -X PUT http://localhost:8000/api/config \
     -H "Content-Type: application/json" \
     -d '{"thresholds": {"shortlist_score": 70}}'
```

## Troubleshooting

| Problem | Fix |
|---|---|
| `No module named ...` | Activate the virtual environment and run `pip install -r requirements.txt` |
| `0 resume(s)` or an empty report | Add files to `input/`. If they were scored before, delete `output/.cv_registry.json` |
| A resume is missing from the results | It was skipped; search for its name in `output/trajectory.json` |
| Scored against the wrong job | Follow both steps in [Use your own job](#1-use-your-own-job-two-changes) |
| Job page changed but scoring didn't | Delete `output/.rubric_*.json` |
| Scanned PDFs are skipped | Install tesseract and poppler |
| Gmail error `535` | Use an App Password |
| `unknown email provider` | Add your domain to `PROVIDERS` in `src/email_bridge.py` |
| Port 8000 is in use | `python server.py --port 9000` |
| Code changes have no effect | Restart the server |

## Known limitations

- Replacing an older resume with an edited one is written in `src/dedup.py` but doesn't
  take effect, because the check runs before the name and email are known.
- OCR isn't tried when an LLM is configured but not responding.
- `watch` doesn't work without `email_config.json`, even for files in `input/`.
- `inbox` reads only today's email, and stops with `KeyError: 'drafts'` if it finds no messages.
- `/api/candidates/{id}` returns 404 for results from an upload-triggered run.
- With email on and `source_url` set, each run overwrites the job details in `config.yaml`
  from that page.
- Location detection knows only major Indian cities and "Remote".

## Privacy

Resumes are personal data. `.gitignore` excludes `input/`, `output/`, logs and credential
files. Check `git status` before your first commit.
