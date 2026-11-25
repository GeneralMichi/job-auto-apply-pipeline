# Hybrid AI Job Scraper & Safe Auto-Apply Pipeline

Pipeline local CLI / Background Worker en **Python 3.11+** optimizado para **Windows** que recolecta vacantes recientes (24–48 h) en 5 portales, filtra y evalúa cada oferta contra tu CV usando **Google Gemini (`gemini-3.1-flash-lite`) con Structured Outputs**, selecciona automáticamente tu **CV en Español o Inglés (PDF)**, responde **preguntas filtro** con guardrails de privacidad, deduplica historial en **SQLite (WAL)** y publica reportes paginados en **Discord**.

---

## Arquitectura del Sistema

```text
├── .env.example                 # Plantilla de variables de entorno, filtros y umbrales
├── .gitignore                   # Protección estricta de .env, CVs reales, cookies, DB y logs
├── requirements.txt             # Dependencias del proyecto
├── README.md                    # Documentación técnica y operativa
├── profile/
│   ├── cv_base.example.txt      # Plantilla pública de perfil profesional y preferencias
│   ├── cv_base.txt              # (Local / Ignorado por Git) Tu CV en texto plano
│   ├── cv_es.pdf                # (Local / Ignorado por Git) Tu CV en Español
│   └── cv_en.pdf                # (Local / Ignorado por Git) Tu CV en Inglés
├── data/
│   ├── .gitkeep
│   ├── jobs.db                  # Historial SQLite (WAL) para deduplicación y caché $0
│   └── browser_profile/         # Contexto persistente Chromium (cookies OCC/Computrabajo)
├── logs/
│   ├── .gitkeep
│   ├── bot.log                  # Log rotativo estructurado en UTF-8
│   └── errors/                  # Evidencia PNG automática ante estados DOM inesperados
├── src/
│   ├── __init__.py
│   ├── config.py                # Configuración tipada con pydantic-settings (SecretStr)
│   ├── models.py                # Contratos Pydantic (JobListing, EvaluationResult, etc.)
│   ├── database.py              # Capa SQLite explícita (cero ORM, cero SELECT *)
│   ├── evaluator.py             # Evaluador Gemini + Pre-filtros $0 + Respuesta de cuestionarios
│   ├── notifier.py              # Paginador asíncrono de Discord Embeds vía HTTPX
│   ├── main.py                  # Orquestador principal y CLI multi-modo con auto-venv
│   └── scrapers/
│       ├── __init__.py
│       ├── jobspy_scraper.py    # Solo Scraping público (LinkedIn, Indeed, Glassdoor)
│       └── local_boards.py      # Scraping + Auto-Apply seguro (OCCMundial, Computrabajo)
└── tests/
    └── test_pipeline.py         # Suite de pruebas unitarias e integración DOM con Playwright
```

---

## Características Principales de Ingeniería

1. **Estrategia Híbrida Anti-Ban por Plataforma**:
   - **LinkedIn, Indeed y Glassdoor (`python-jobspy`)**: Extracción pública sin iniciar sesión para proteger tus cuentas personales. Las vacantes aprobadas se entregan con enlace directo e idioma sugerido en Discord.
   - **OCCMundial y Computrabajo (`playwright.async_api`)**: Reutilización de cookies reales en `data/browser_profile`, pausas aleatorias humanizadas (`3.5s` a `8.0s`) y tope configurable por corrida (`MAX_APPLICATIONS_PER_RUN`).
2. **Ultra Bajo Costo en Tokens (< $1 MXN por corrida)**:
   - Usa `gemini-3.1-flash-lite` con `ThinkingLevel.MINIMAL`, pre-filtros deterministas locales a **$0 costo** (empresas bloqueadas en `EXCLUDED_COMPANIES`, horarios en sábado sin falsos positivos en *"descanso sábados"*, y señales mínimas de TI/Datos) y reutilización de evaluaciones previas desde caché SQLite.
3. **Soporte Bilingüe Automático (`ES` / `EN`)**:
   - Gemini detecta el idioma principal de cada vacante (`job_language`), adjunta automáticamente `CV_PDF_EN` o `CV_PDF_ES` cuando el portal solicita subir PDF y etiqueta cada tarjeta en Discord con el CV sugerido.
4. **Auto-Llenado Seguro de Preguntas Filtro (Fail-Safe)**:
   - Resuelve automáticamente modales de nivel de conocimientos, desplegables personalizados y preguntas abiertas basándose únicamente en tu CV. Si un formulario solicita datos sensibles no incluidos (como CURP, RFC o NSS), **jamás inventa datos**: aborta el envío y lo clasifica como `MANUAL_REVIEW`.

---

## Instalación en Windows (PowerShell)

```powershell
# 1. Clonar repositorio y crear entorno virtual (Python 3.11+)
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Instalar dependencias y navegador Chromium
python -m pip install --upgrade pip
pip install -r requirements.txt
playwright install chromium

# 3. Configurar entorno y perfil local (ignorados por Git)
Copy-Item .env.example .env
Copy-Item profile\cv_base.example.txt profile\cv_base.txt
```
Edita `.env` con tu `GEMINI_API_KEY` y `DISCORD_WEBHOOK_URL`, pega tu experiencia real en `profile/cv_base.txt` y coloca opcionalmente tus PDFs en `profile/`.

---

## Modos de Ejecución (CLI)

*(El orquestador detecta y activa `.venv` automáticamente aunque lo invoques desde una terminal nueva).*

```powershell
# 1. Iniciar sesión manual por única vez en OCCMundial y Computrabajo (guarda cookies)
python -m src.main --setup-login

# 2. Simulación completa sin postular (guarda DRY_RUN en SQLite y envía reporte a Discord)
python -m src.main --dry-run

# 3. Ejecución productiva completa en los 5 portales (con ventana visible opcional --headed)
python -m src.main --run --headed

# 4. Ejecutar únicamente portales de Auto-Apply (OCCMundial + Computrabajo)
python -m src.main --run --local-only --headed

# 5. Reintentar Auto-Apply sobre vacantes locales ya guardadas en SQLite sin re-scrapear
python -m src.main --retry-apply --headed
```

### Ejecutar Suite de Pruebas Automatizadas
```powershell
python -m unittest discover -s tests -v
```

---

## Automatización en el Programador de Tareas de Windows

```powershell
$ProjectDir = "C:\Ruta\A\Tu\Repositorio"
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
