# Hybrid AI Job Scraper & Safe Auto-Apply Pipeline

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](#)
[![Playwright Async](https://img.shields.io/badge/Playwright-Async-2EAD33?logo=playwright&logoColor=white)](#)
[![Google Gemini](https://img.shields.io/badge/Gemini-Structured%20Outputs-4285F4?logo=google&logoColor=white)](#)
[![SQLite WAL](https://img.shields.io/badge/SQLite-WAL-003B57?logo=sqlite&logoColor=white)](#)
[![Platform Windows](https://img.shields.io/badge/Platform-Windows-0078D6?logo=windows&logoColor=white)](#)

> 🌐 **Idioma / Language:** [Español](#-documentación-en-español) | [English](#-english-documentation)

---

# 🇲🇽 Documentación en Español

Pipeline local CLI / Background Worker en **Python 3.11+** optimizado para **Windows** que automatiza la búsqueda, evaluación con IA y postulación híbrida de empleo en **5 plataformas** (**LinkedIn, Indeed, Glassdoor, OCCMundial y Computrabajo**), manteniendo un costo inferior a **\$1 MXN por corrida** y protegiendo tus cuentas frente a bloqueos.

---

## ⚙️ ¿Cómo Funciona el Pipeline? (Flujo Paso a Paso)

```text
[1. Recolección Híbrida]
 ├── LinkedIn, Indeed, Glassdoor (python-jobspy) ──▶ Solo scraping público (sin login = 0 riesgo de ban)
 └── OCCMundial, Computrabajo (Playwright Async) ──▶ Sesión persistente (cookies locales en data/browser_profile)
           │
           ▼
[2. Deduplicación y Pre-Filtro Local ($0 Tokens)]
 ├── SQLite (data/jobs.db): Omite URLs o huellas empresa|título ya procesadas
 └── Reglas locales instantáneas: Bloquea EXCLUDED_COMPANIES, EXCLUDED_KEYWORDS y horarios en sábado
           │
           ▼
[3. Evaluación Inteligente con Gemini Flash-Lite]
 ├── Compara la vacante contra tu `profile/cv_base.txt` + preferencias de `.env`
 └── Devuelve JSON estricto: `match_score` (0-100), `should_apply`, `work_mode`, `job_language` (ES/EN) y `reason`
           │
           ▼
[4. Ejecución Híbrida sobre Vacantes Aprobadas (>= Umbral, ordenadas por mayor Score)]
 ├── LinkedIn / Indeed / Glassdoor ────────────────▶ Se guardan como MANUAL_REVIEW (link directo)
 └── OCCMundial / Computrabajo (hasta MAX_APPLICATIONS_PER_RUN):
      ├── Selecciona y sube automáticamente tu PDF en Español (`CV_PDF_ES`) o Inglés (`CV_PDF_EN`)
      ├── Responde con IA modales de habilidades, desplegables y preguntas abiertas usando tu CV
      └── Candado de Privacidad: Si pide datos sensibles no incluidos (CURP, RFC, NSS) o redirige a
          un ATS externo, NO inventa datos ──▶ la pasa a MANUAL_REVIEW
           │
           ▼
[5. Reporte Consolidado en Discord (Webhook Paginado)]
 ├── Resumen ejecutivo de métricas (Encontradas, Duplicadas, Evaluadas, Descartadas, Auto-Aplicadas, Manuales)
 ├── Sección 1: ✅ Postulaciones Enviadas Automáticamente
 └── Sección 2: 🔎 Vacantes Filtradas para Revisión Manual (con link directo, score, motivo y qué PDF adjuntar)
```

---

## 🛠️ ¿Qué Debe Modificar el Usuario para Adaptarlo a su Perfil?

**No necesitas tocar ni una sola línea de código Python.** Todo el comportamiento del bot se controla desde **3 archivos locales** (todos protegidos en `.gitignore` para que nunca se suban tus datos personales a Git):

### 1. Tu archivo `.env` *(copiado desde `.env.example`)*

| Variable en `.env` | Qué debes poner | Ejemplo |
| :--- | :--- | :--- |
| `GEMINI_API_KEY` | Tu clave API obtenida gratis o con saldo en [Google AI Studio](https://aistudio.google.com/apikey). | `AIzaSy...` |
| `GEMINI_MODEL` | Modelo a usar (`gemini-3.1-flash-lite` recomendado por su mínimo costo). | `gemini-3.1-flash-lite` |
| `DISCORD_WEBHOOK_URL` | En tu servidor de Discord: *Ajustes del canal → Integraciones → Webhooks → Nuevo Webhook → Copiar URL*. | `https://discord.com/api/webhooks/...` |
| `TARGET_ROLES` | Lista separada por comas con los puestos que estás buscando. | `Data Engineer,Backend Python,Data Scientist` |
| `TARGET_STACK` | Tecnologías principales que dominas para guiar el puntaje de afinidad. | `Python,SQL,PostgreSQL,GCP,Docker,FastAPI` |
| `TARGET_LOCATION` | País o ciudad objetivo **sin acentos** (mejora la geolocalización en LinkedIn). | `Mexico` *(o `Colombia`, `Chile`, `Spain`)* |
| `COUNTRY_INDEED` | País para Indeed en inglés y minúsculas. | `mexico` *(o `colombia`, `argentina`, `spain`)* |
| `COMPUTRABAJO_BASE_URL` | Dominio de Computrabajo de tu país (`mx`, `co`, `pe`, `cl`, `ar`, `es`). | `https://mx.computrabajo.com` |
| `OCC_BASE_URL` | Dominio de OCCMundial (aplica para México). | `https://www.occ.com.mx` |
| `PREFERRED_WORK_MODES` | Modalidades que aceptas. | `Remoto,Híbrido en CDMX` |
| `MIN_EXPECTED_SALARY` | Sueldo mínimo mensual bruto deseado *(si la vacante no publica sueldo, no se penaliza)*. | `30000 MXN mensuales` |
| `EXCLUDED_COMPANIES` | Empresas a las que **nunca** quieres aplicar (descarte instantáneo a \$0). | `BairesDev,OtraConsultora` |
| `EXCLUDED_KEYWORDS` | Frases que descartan una oferta de inmediato sin gastar tokens. | `10+ years,java legacy,lunes a sábado,plc` |
| `CANDIDATE_PHONE` | *(Opcional)* Tu celular/WhatsApp para que la IA responda cuando un cuestionario lo pida. | `5512345678` |
| `MATCH_SCORE_THRESHOLD` | Puntaje mínimo (0–100) para aprobar una vacante o postular en automático. | `80` |
| `MAX_APPLICATIONS_PER_RUN`| Tope máximo de postulaciones automáticas por ejecución (evita actividad sospechosa). | `8` |
| `CV_PDF_ES` / `CV_PDF_EN` | Rutas a tus archivos PDF en español e inglés. | `profile/cv_es.pdf` y `profile/cv_en.pdf` |

### 2. Tu currículum maestro en texto: `profile/cv_base.txt` *(copiado desde `profile/cv_base.example.txt`)*
- Pega aquí en texto plano tu experiencia laboral, proyectos, tecnologías, nivel de inglés, estudios (ej. *Titulado* o *Carta Pasante*) y tus **reglas no negociables** (ej. *"Solo horario de Lunes a Viernes"*, *"Solo presencial si es en mi ciudad"*).
- Gemini usa este archivo tanto para **calificar cada vacante** como para **responder con veracidad las preguntas filtro** en OCCMundial y Computrabajo.
- **Nota de privacidad**: **No** incluyas identificadores fiscales o gubernamentales sensibles (CURP, RFC, DNI, NSS) en este archivo; si una vacante rara los exige en etapa temprana, el bot lo detectará y te dejará el link en Revisión Manual.

### 3. Tus CVs en PDF *(Opcional pero recomendado)*: `profile/*.pdf`
- Guarda tu CV en español (`profile/cv_es.pdf`) y tu CV en inglés (`profile/cv_en.pdf`) — o pon sus nombres exactos en `CV_PDF_ES` y `CV_PDF_EN` dentro de `.env`.
- Si la vacante está redactada en inglés (`job_language = "EN"`), Playwright adjuntará el PDF en inglés automáticamente cuando el portal pida archivo, y Discord te indicará qué versión usar en las postulaciones manuales.

---

## 🚀 Instalación y Puesta en Marcha (Windows PowerShell)

```powershell
# 1. Clonar el repositorio y entrar a la carpeta
git clone https://github.com/GeneralMichi/job-auto-apply-pipeline.git
cd job-auto-apply-pipeline

# 2. Crear entorno virtual e instalar dependencias (Python 3.11+)
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt

# 3. Instalar el navegador Chromium para Playwright
playwright install chromium

# 4. Crear tus archivos locales de configuración y perfil
Copy-Item .env.example .env
Copy-Item profile\cv_base.example.txt profile\cv_base.txt
# -> Edita .env y profile\cv_base.txt con tus propios datos
```

---

## 💻 Comandos de Uso (CLI)

*(El script cuenta con auto-detección de `.venv`, por lo que funcionará aunque abras una nueva terminal sin activar manualmente el entorno virtual).*

```powershell
# Paso 1 (Una sola vez): Abre OCCMundial y Computrabajo para iniciar sesión manualmente y guardar cookies
python -m src.main --setup-login

# Paso 2 (Prueba segura): Scrapea, evalúa con IA y manda reporte a Discord SIN hacer clic en postular
python -m src.main --dry-run

# Paso 3 (Producción): Flujo completo en las 5 plataformas + Auto-Apply en OCC y Computrabajo
python -m src.main --run --headed

# Modo rápido local: Ejecuta únicamente OCCMundial y Computrabajo (omite LinkedIn/Indeed/Glassdoor)
python -m src.main --run --local-only --headed

# Reintentar postulación solo sobre vacantes locales ya guardadas en SQLite (puedes ajustar --min-score)
python -m src.main --retry-apply --min-score 75 --headed

# Ejecutar suite de pruebas unitarias e integración DOM
python -m unittest discover -s tests -v
```

### Programar Ejecución Automática en Windows (Task Scheduler)
```powershell
$ProjectDir = "C:\Ruta\A\job-auto-apply-pipeline"
$Action = New-ScheduledTaskAction `
    -Execute "$ProjectDir\.venv\Scripts\python.exe" `
    -Argument "-m src.main --run" `
    -WorkingDirectory $ProjectDir

$TriggerMorning = New-ScheduledTaskTrigger -Daily -At 8:30AM
$TriggerEvening = New-ScheduledTaskTrigger -Daily -At 6:30PM

Register-ScheduledTask `
    -TaskName "JobScraperAutoApplyBot" `
    -Action $Action `
    -Trigger @($TriggerMorning, $TriggerEvening) `
    -Description "Pipeline híbrido de búsqueda y postulación automatizada con Gemini"
```

---
---

# 🇺🇸 English Documentation

Local CLI / Background Worker pipeline built in **Python 3.11+** and optimized for **Windows** that automates job discovery, structured LLM evaluation, and safe hybrid auto-application across **5 job boards** (**LinkedIn, Indeed, Glassdoor, OCCMundial, and Computrabajo**) at ultra-low token cost (**< \$0.05 USD per full run**).

---

## ⚙️ How It Works (Architecture & Flow)

1. **Hybrid Anti-Ban Scraping Strategy**:
   - **Public Scraping Only (`python-jobspy`)**: Extracts recent listings (24–48h) from **LinkedIn, Indeed, and Glassdoor** *without logging in*, keeping your personal accounts 100% safe from anti-bot bans. Approved matches are delivered as direct links in Discord.
   - **Persistent-Session Scraping & Auto-Apply (`playwright.async_api`)**: Reuses your manually authenticated browser profile (`data/browser_profile`) on **OCCMundial and Computrabajo** with humanized random delays (`3.5s–8.0s`) and strict per-run caps (`MAX_APPLICATIONS_PER_RUN`).
2. **Zero-Cost Deduplication & Pre-Filtering**:
   - Uses **SQLite in `WAL` mode** (`data/jobs.db`, explicit SQL with zero `SELECT *`) combining canonical URL hashes and `company|title` fingerprints.
   - Instant `$0` local pre-filters discard blocked companies (`EXCLUDED_COMPANIES`), excluded keywords (`EXCLUDED_KEYWORDS`), non-tech roles, and weekend/Saturday schedules before calling the LLM.
3. **Low-Cost Structured AI Evaluation (`google-genai`)**:
   - Uses `gemini-3.1-flash-lite` with `ThinkingLevel.MINIMAL` and Pydantic `response_schema` (`EvaluationResult`) against your plain-text resume (`profile/cv_base.txt`), returning `match_score` (0–100), `should_apply`, `work_mode`, `extracted_salary`, `job_language` (`ES`/`EN`), and a concise `reason`.
4. **Bilingual PDF Upload & Safe AI Screening Auto-Filler**:
   - Automatically attaches `CV_PDF_EN` for English job postings or `CV_PDF_ES` for Spanish postings when an upload input is detected.
   - Parses and answers recruiter screening modals (skill-level chips, custom dropdowns, radio buttons, and open textareas) strictly from your resume.
   - **Privacy Fail-Safe**: If a form asks for sensitive government/tax IDs not in your CV (e.g., SSN, CURP, RFC) or redirects to an external corporate ATS (Workday, Greenhouse), the bot **never hallucinates data**—it aborts submission and routes the job to `MANUAL_REVIEW`.
5. **Paginated Discord Reporting (`httpx`)**:
   - Sends an executive metrics summary followed by two paginated Embed sections (**Auto-Applied Jobs** and **Manual Review Links** with suggested CV language badges), respecting Discord's 10-embed / character payload limits and HTTP `429` rate limits.

---

## 🛠️ What You Need to Customize for Your Own Profile

**You do not need to edit any Python source files.** Everything is configured through **3 local files** (all excluded via `.gitignore` so your personal data and keys are never pushed to GitHub):

### 1. Environment Variables: `.env` *(copied from `.env.example`)*

| Variable | What to Configure | Example |
| :--- | :--- | :--- |
| `GEMINI_API_KEY` | Your API key from [Google AI Studio](https://aistudio.google.com/apikey). | `AIzaSy...` |
| `GEMINI_MODEL` | Gemini model ID (`gemini-3.1-flash-lite` recommended for lowest cost). | `gemini-3.1-flash-lite` |
| `DISCORD_WEBHOOK_URL` | Discord Channel *Settings → Integrations → Webhooks → New Webhook → Copy URL*. | `https://discord.com/api/webhooks/...` |
| `TARGET_ROLES` | Comma-separated list of job titles to search for. | `Data Engineer,AI Engineer,Backend Developer` |
| `TARGET_STACK` | Core skills/technologies used to weight candidate affinity. | `Python,SQL,PostgreSQL,GCP,Docker,FastAPI` |
| `TARGET_LOCATION` | Target country or city in plain ASCII (improves LinkedIn geocoding). | `Mexico` *(or `United States`, `Colombia`, `Spain`)* |
| `COUNTRY_INDEED` | Target country code/name for Indeed in lowercase. | `mexico` *(or `usa`, `colombia`, `spain`)* |
| `COMPUTRABAJO_BASE_URL` | Regional Computrabajo domain (`mx`, `co`, `pe`, `cl`, `ar`, `es`). | `https://mx.computrabajo.com` |
| `OCC_BASE_URL` | OCCMundial base domain (Mexico). | `https://www.occ.com.mx` |
| `PREFERRED_WORK_MODES` | Accepted work arrangements. | `Remote,Hybrid` |
| `MIN_EXPECTED_SALARY` | Minimum expected gross monthly salary *(unlisted salaries are not penalized)*. | `30000 MXN monthly` |
| `EXCLUDED_COMPANIES` | Comma-separated company blocklist (instant `$0` rejection). | `BairesDev,SomeAgency` |
| `EXCLUDED_KEYWORDS` | Comma-separated deal-breaker phrases (instant `$0` rejection). | `10+ years,java legacy,monday to saturday,plc` |
| `CANDIDATE_PHONE` | *(Optional)* Your phone/WhatsApp number for recruiter screening questions. | `5512345678` |
| `MATCH_SCORE_THRESHOLD` | Minimum AI match score (0–100) required to approve / auto-apply. | `80` |
| `MAX_APPLICATIONS_PER_RUN`| Hard cap on automated applications per run to keep account activity natural. | `8` |
| `CV_PDF_ES` / `CV_PDF_EN` | Paths to your Spanish and English PDF resumes. | `profile/cv_es.pdf` / `profile/cv_en.pdf` |

### 2. Master Plain-Text Resume: `profile/cv_base.txt` *(copied from `profile/cv_base.example.txt`)*
- Paste your full plain-text resume here: summary, work history, tech stack, languages, education status, and **strict personal preferences** (e.g., *"Monday to Friday only — reject Saturday shifts"*, *"Remote or Hybrid in Mexico City only"*).
- Gemini uses this document as the single source of truth both to **score job listings** and to **truthfully answer screening questions**.
- **Security Tip**: Never put government/tax IDs (SSN, CURP, RFC, passport) here—let the bot's fail-safe route those rare forms to Manual Review.

### 3. Bilingual PDF Resumes *(Optional)*: `profile/*.pdf`
- Place your Spanish (`cv_es.pdf`) and English (`cv_en.pdf`) resumes inside `profile/` (or point `CV_PDF_ES` and `CV_PDF_EN` in `.env` to your filenames).

---

## 🚀 Quick Start (Windows PowerShell)

```powershell
# 1. Clone repository
git clone https://github.com/GeneralMichi/job-auto-apply-pipeline.git
cd job-auto-apply-pipeline

# 2. Create virtual environment and install dependencies (Python 3.11+)
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
playwright install chromium

# 3. Initialize your local config and resume files
Copy-Item .env.example .env
Copy-Item profile\cv_base.example.txt profile\cv_base.txt
# -> Fill in .env and profile\cv_base.txt with your own credentials and resume
```

---

## 💻 CLI Execution Modes

```powershell
# 1. One-time interactive login to save OCCMundial & Computrabajo cookies in data/browser_profile
python -m src.main --setup-login

# 2. Dry-Run simulation: scrape + AI score + SQLite DRY_RUN + Discord report (never clicks Apply)
python -m src.main --dry-run

# 3. Full productive run across all 5 boards (--headed optional to watch browser live)
python -m src.main --run --headed

# 4. Run local auto-apply boards only (OCCMundial + Computrabajo, skipping JobSpy)
python -m src.main --run --local-only --headed

# 5. Retry auto-apply on pending local candidates already stored in SQLite (no re-scraping)
python -m src.main --retry-apply --min-score 75 --headed

# 6. Run automated unit & Playwright DOM integration test suite
python -m unittest discover -s tests -v
```

---

## 📂 Project Structure

```text
├── .env.example                 # Environment & filter template (safe to commit)
├── .gitignore                   # Blocks .env, personal CVs, cookies, SQLite DB, and logs
├── requirements.txt             # Python dependencies
├── README.md                    # Bilingual documentation (ES / EN)
├── profile/
│   └── cv_base.example.txt      # Master CV & preferences template
├── data/
│   └── .gitkeep                 # Runtime storage for jobs.db & browser_profile/
├── logs/
│   └── .gitkeep                 # Runtime storage for bot.log & errors/*.png
├── src/
│   ├── config.py                # Typed settings (pydantic-settings + SecretStr) & UTF-8 logging
│   ├── models.py                # Pydantic schemas (JobListing, EvaluationResult, Screening)
│   ├── database.py              # Explicit SQLite WAL repository (zero ORM, zero SELECT *)
│   ├── evaluator.py             # Gemini Flash-Lite evaluator, $0 pre-filters & form responder
│   ├── notifier.py              # Async paginated Discord Webhook client (httpx)
│   ├── main.py                  # Main orchestrator, auto-venv bootstrap & CLI modes
│   └── scrapers/
│       ├── jobspy_scraper.py    # Public scraper for LinkedIn, Indeed & Glassdoor
│       └── local_boards.py      # Async Playwright scraper & safe auto-apply (OCC & Computrabajo)
└── tests/
    └── test_pipeline.py         # End-to-end unit & Playwright DOM test suite
```
