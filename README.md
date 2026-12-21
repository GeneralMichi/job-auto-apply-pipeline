# Job Auto-Apply Pipeline

A local, fault-tolerant Python 3.11+ ETL and automation pipeline that aggregates job postings from five job boards, filters and scores candidates against your resume using **Google Gemini Structured Outputs**, and safely executes rate-limited auto-applications on supported local boards with **Playwright**, **SQLite** transactional deduplication, and **Discord** webhook reporting.

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![Playwright](https://img.shields.io/badge/Playwright-Async-2EAD33?logo=playwright&logoColor=white)
![JobSpy](https://img.shields.io/badge/Scraper-JobSpy-1F2937)
![Google Gemini](https://img.shields.io/badge/LLM-Gemini%20Structured%20Outputs-8E75B2?logo=googlegemini&logoColor=white)
![Pydantic](https://img.shields.io/badge/Pydantic-v2-E92063?logo=pydantic&logoColor=white)
![SQLite](https://img.shields.io/badge/Database-SQLite-003B57?logo=sqlite&logoColor=white)
![Discord](https://img.shields.io/badge/Alerts-Discord%20Webhooks-5865F2?logo=discord&logoColor=white)

## Architecture & Data Flow

```mermaid
flowchart TD
    CLI["CLI Orchestrator (src/main.py)\n--setup-login · --dry-run · --run · --retry-apply"] --> S1["JobSpyPublicScraper\nLinkedIn · Indeed · Glassdoor\n(Read-Only Scraping)"]
    CLI --> S2["LocalBoardsManager (Playwright)\nOCCMundial · Computrabajo\n(Persistent Browser Profile)"]
    S1 --> Dedup["Canonical URL & Hash Deduplication\n+ SQLite State Lookup (src/database.py)"]
    S2 --> Dedup
    Dedup --> FastFilter["Zero-Token Local Pre-Filter\nExcluded companies · keywords · schedule · tech signal"]
    FastFilter -->|Passed| Eval["GeminiJobEvaluator (src/evaluator.py)\nStructured Pydantic EvaluationResult\nmatch_score · work_mode · job_language"]
    FastFilter -->|Rejected| DB[("SQLite (data/jobs.db)\nTransactional Audit & Deduplication")]
    Eval --> Rank["Priority Queue (match_score DESC)\nThreshold >= MATCH_SCORE_THRESHOLD"]
    Rank -->|"OCC / Computrabajo\n<= MAX_APPLICATIONS_PER_RUN"| Apply["Safe Auto-Apply (Playwright)\nHumanized delays · Bilingual CV (ES/EN)\nAI Screening Q&A"]
    Rank -->|"LinkedIn / Indeed / Glassdoor\nor Quota Exceeded"| Manual["MANUAL_REVIEW Queue"]
    Apply --> DB
    Manual --> DB
    DB --> Notify["DiscordNotifier (src/notifier.py)\nAsync httpx · Auto-Chunked Embeds"]
```

## Key Technical Features

- **Hybrid Multi-Board Scraping:** Combines `python-jobspy` (public read-only scraping for LinkedIn, Indeed, and Glassdoor) with async Playwright browser automation over a persistent Chromium profile for OCCMundial and Computrabajo.
- **Two-Stage Cost-Controlled Filtering:** Applies deterministic `$0`-token pre-filters (blocked companies, exclusion keywords, Saturday shifts, tech-stack signals) before invoking `google-genai` with strict Pydantic v2 structured output schemas (`EvaluationResult`, `ScreeningAnswersPayload`).
- **Value-Prioritized Safe Auto-Apply:** Sorts approved roles by `match_score DESC` so daily application caps (`MAX_APPLICATIONS_PER_RUN`) target the highest-fit opportunities first, using randomized human-like delays, bilingual CV routing (`ES`/`EN`), and overflow routing to `MANUAL_REVIEW`.
- **Transactional SQLite Persistence:** Immediately persists every evaluated, skipped, or applied job in `data/jobs.db`, ensuring crash recovery, dry-run evaluation caching, and zero duplicate applications across runs.
- **Paginated Async Reporting:** Sends summary metrics and categorized job embeds to Discord via `httpx`, automatically chunking payloads to stay within Discord API character and embed limits.

## Project Structure

```text
job-auto-apply-pipeline/
├── src/
│   ├── main.py                      # CLI orchestrator, deduplication, and priority queue
│   ├── config.py                    # pydantic-settings configuration & structured logging
│   ├── models.py                    # Strict Pydantic schemas (JobListing, EvaluationResult, etc.)
│   ├── database.py                  # SQLite persistence layer for deduplication & audit trail
│   ├── evaluator.py                 # Zero-token pre-filter + Gemini Structured Outputs evaluator
│   ├── notifier.py                  # Async httpx Discord Webhook reporter with embed chunking
│   └── scrapers/
│       ├── jobspy_scraper.py        # Public scraper for LinkedIn, Indeed, and Glassdoor
│       └── local_boards.py          # Async Playwright scraper & auto-apply for OCC & Computrabajo
├── profile/
│   └── cv_base.example.txt          # Plain-text CV template (copy to profile/cv_base.txt)
├── tests/
│   └── test_pipeline.py             # Unit tests for models, deduplication, and filters
├── data/                            # Local runtime directory (SQLite DB & browser profile, gitignored)
├── logs/                            # Execution logs & error screenshots (gitignored)
├── requirements.txt                 # Python dependencies
└── .env.example                     # Complete environment variable template
```

## Quick Start (Local Execution)

### 1. Clone & install dependencies

```bash
git clone https://github.com/GeneralMichi/job-auto-apply-pipeline.git
cd job-auto-apply-pipeline
python3 -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
```

### 2. Configure environment variables & CV files

```bash
cp .env.example .env
cp profile/cv_base.example.txt profile/cv_base.txt
```

Populate `.env` with your local credentials and preferences (never commit `.env` or personal CVs):
- **Required credentials:** `GEMINI_API_KEY`, `DISCORD_WEBHOOK_URL`
- **Search & scoring:** `TARGET_ROLES`, `TARGET_STACK`, `TARGET_LOCATION`, `PREFERRED_WORK_MODES`, `EXCLUDED_COMPANIES`, `EXCLUDED_KEYWORDS`, `MATCH_SCORE_THRESHOLD`
- **Safety & rate limits:** `MAX_APPLICATIONS_PER_RUN`, `MIN_HUMAN_DELAY_SEC`, `MAX_HUMAN_DELAY_SEC`, `PLAYWRIGHT_HEADLESS`, `GEMINI_RATE_LIMIT_DELAY_SEC`
- **Bilingual CVs:** Place your resume files at `profile/cv_base.txt`, `profile/cv_es.pdf`, and `profile/cv_en.pdf` (configured via `CV_FILE_PATH`, `CV_PDF_ES`, `CV_PDF_EN`).

### 3. Run the pipeline

```bash
# 1. One-time interactive browser login to persist OCCMundial & Computrabajo cookies
python -m src.main --setup-login

# 2. Dry run: scrape + Gemini evaluation + SQLite log + Discord report (no applications submitted)
python -m src.main --dry-run

# 3. Full production run (add --headed to watch Playwright live)
python -m src.main --run

# 4. Retry auto-apply on previously stored OCC/Computrabajo jobs without re-scraping
python -m src.main --retry-apply --min-score 75 --headed

# Run unit tests
python -m unittest discover -s tests
```
