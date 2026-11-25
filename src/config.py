"""Configuración centralizada con `pydantic-settings` y logging estructurado.

Decisiones técnicas:
1. Cero credenciales hardcodeadas: `GEMINI_API_KEY` y `DISCORD_WEBHOOK_URL` usan
   `SecretStr` para impedir filtraciones accidentales al imprimir configuraciones en logs.
2. Las listas configurables en `.env` (`TARGET_ROLES`, `TARGET_STACK`, etc.) se reciben
   como texto crudo o JSON y se exponen como listas limpias, evitando el error clásico de
   `pydantic-settings` cuando intenta aplicar `json.loads()` a cadenas separadas por comas.
3. Todas las rutas relativas se resuelven contra la raíz del repositorio (`PROJECT_ROOT`),
   garantizando ejecuciones confiables desde el Programador de Tareas de Windows.
4. La validación estricta de credenciales (`validate_runtime_credentials`) se invoca en
   `--dry-run` y `--run`, permitiendo ejecutar `--help` o `--setup-login` sin fricción inicial.
"""

from __future__ import annotations

import json
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent


def _parse_csv_or_json_list(raw_value: str) -> list[str]:
    """Convierte una cadena CSV o lista JSON de `.env` en `list[str]` limpia sin vacíos."""
    cleaned = raw_value.strip()
    if not cleaned:
        return []
    if cleaned.startswith("[") and cleaned.endswith("]"):
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, list):
                return [str(item).strip() for item in parsed if str(item).strip()]
        except json.JSONDecodeError:
            pass
    return [token.strip() for token in cleaned.split(",") if token.strip()]


class Settings(BaseSettings):
    """Configuración tipada del sistema cargada desde `.env` o variables del sistema."""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        populate_by_name=True,
        extra="ignore",
    )

    # Credenciales y modelo IA (por defecto Flash-Lite para ultra bajo costo en tokens)
    gemini_api_key: SecretStr = Field(default=SecretStr(""), alias="GEMINI_API_KEY")
    gemini_model: str = Field(default="gemini-3.1-flash-lite", alias="GEMINI_MODEL")
    discord_webhook_url: SecretStr = Field(default=SecretStr(""), alias="DISCORD_WEBHOOK_URL")

    # Criterios de búsqueda y evaluación (almacenados como str para soportar CSV nativo en .env)
    target_roles_raw: str = Field(
        default="Data Engineer,Python Developer",
        alias="TARGET_ROLES",
    )
    target_stack_raw: str = Field(
        default="Python,SQL,BigQuery,Airflow,Docker",
        alias="TARGET_STACK",
    )
    preferred_work_modes_raw: str = Field(
        default="Remoto,Híbrido",
        alias="PREFERRED_WORK_MODES",
    )
    excluded_companies_raw: str = Field(
        default="BairesDev",
        alias="EXCLUDED_COMPANIES",
    )
    excluded_keywords_raw: str = Field(
        default="senior 10 años,presencial en otro estado,lunes a sábado",
        alias="EXCLUDED_KEYWORDS",
    )
    candidate_phone: str = Field(
        default="",
        alias="CANDIDATE_PHONE",
    )
    auto_answer_screening: bool = Field(
        default=True,
        alias="AUTO_ANSWER_SCREENING",
    )

    target_location: str = Field(default="México", alias="TARGET_LOCATION")
    country_indeed: str = Field(default="mexico", alias="COUNTRY_INDEED")
    computrabajo_base_url: str = Field(
        default="https://mx.computrabajo.com",
        alias="COMPUTRABAJO_BASE_URL",
    )
    occ_base_url: str = Field(
        default="https://www.occ.com.mx",
        alias="OCC_BASE_URL",
    )
    min_expected_salary: str = Field(
        default="No especificado",
        alias="MIN_EXPECTED_SALARY",
    )

    # Parámetros operativos y límites
    hours_old: int = Field(default=48, ge=1, le=168, alias="HOURS_OLD")
    results_per_search: int = Field(default=15, ge=1, le=100, alias="RESULTS_PER_SEARCH")
    match_score_threshold: int = Field(default=80, ge=0, le=100, alias="MATCH_SCORE_THRESHOLD")
    max_applications_per_run: int = Field(
        default=8,
        ge=0,
        le=50,
        alias="MAX_APPLICATIONS_PER_RUN",
    )

    # Anti-detección y throttling
    min_human_delay_sec: float = Field(default=3.5, ge=1.0, le=30.0, alias="MIN_HUMAN_DELAY_SEC")
    max_human_delay_sec: float = Field(default=8.0, ge=1.5, le=60.0, alias="MAX_HUMAN_DELAY_SEC")
    playwright_headless: bool = Field(default=True, alias="PLAYWRIGHT_HEADLESS")
    gemini_rate_limit_delay_sec: float = Field(
        default=1.5,
        ge=0.0,
        le=30.0,
        alias="GEMINI_RATE_LIMIT_DELAY_SEC",
    )

    # Rutas locales y CVs PDF opcionales por idioma
    cv_file_path: Path = Field(default=Path("profile/cv_base.txt"), alias="CV_FILE_PATH")
    cv_pdf_es: Path | None = Field(default=Path("profile/cv_es.pdf"), alias="CV_PDF_ES")
    cv_pdf_en: Path | None = Field(default=Path("profile/cv_en.pdf"), alias="CV_PDF_EN")
    sqlite_db_path: Path = Field(default=Path("data/jobs.db"), alias="SQLITE_DB_PATH")
    browser_profile_dir: Path = Field(
        default=Path("data/browser_profile"),
        alias="BROWSER_PROFILE_DIR",
    )
    log_file_path: Path = Field(default=Path("logs/bot.log"), alias="LOG_FILE_PATH")
    error_screenshots_dir: Path = Field(
        default=Path("logs/errors"),
        alias="ERROR_SCREENSHOTS_DIR",
    )
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(
        default="INFO",
        alias="LOG_LEVEL",
    )

    @model_validator(mode="after")
    def _resolve_paths_and_ranges(self) -> Settings:
        """Convierte rutas relativas en absolutas respecto al proyecto y valida rangos."""
        if self.max_human_delay_sec < self.min_human_delay_sec:
            self.max_human_delay_sec = self.min_human_delay_sec + 2.0

        self.computrabajo_base_url = self.computrabajo_base_url.rstrip("/")
        self.occ_base_url = self.occ_base_url.rstrip("/")

        for attr_name in (
            "cv_file_path",
            "sqlite_db_path",
            "browser_profile_dir",
            "log_file_path",
            "error_screenshots_dir",
        ):
            current_path: Path = getattr(self, attr_name)
            if not current_path.is_absolute():
                setattr(self, attr_name, (PROJECT_ROOT / current_path).resolve())

        for optional_pdf_attr in ("cv_pdf_es", "cv_pdf_en"):
            pdf_path: Path | None = getattr(self, optional_pdf_attr)
            if pdf_path is not None:
                raw_str = str(pdf_path).strip()
                if not raw_str:
                    setattr(self, optional_pdf_attr, None)
                elif not pdf_path.is_absolute():
                    setattr(self, optional_pdf_attr, (PROJECT_ROOT / pdf_path).resolve())

        return self

    def get_cv_pdf_path(self, job_language: Literal["ES", "EN"]) -> Path | None:
        """Retorna la ruta configurada del PDF correspondiente al idioma de la vacante."""
        return self.cv_pdf_en if job_language == "EN" else self.cv_pdf_es

    @property
    def target_roles(self) -> list[str]:
        """Lista limpia de roles objetivo a consultar en los buscadores."""
        return _parse_csv_or_json_list(self.target_roles_raw)

    @property
    def target_stack(self) -> list[str]:
        """Lista limpia de tecnologías clave del candidato."""
        return _parse_csv_or_json_list(self.target_stack_raw)

    @property
    def preferred_work_modes(self) -> list[str]:
        """Modalidades laborales aceptadas por el candidato."""
        return _parse_csv_or_json_list(self.preferred_work_modes_raw)

    @property
    def excluded_companies(self) -> list[str]:
        """Lista de empresas bloqueadas por el usuario (ej. BairesDev)."""
        return _parse_csv_or_json_list(self.excluded_companies_raw)

    @property
    def excluded_keywords(self) -> list[str]:
        """Frases o palabras clave que fuerzan el descarte inmediato de una vacante."""
        return _parse_csv_or_json_list(self.excluded_keywords_raw)

    def ensure_directories(self) -> None:
        """Crea de forma idempotente los directorios operativos requeridos por el bot."""
        self.sqlite_db_path.parent.mkdir(parents=True, exist_ok=True)
        self.browser_profile_dir.mkdir(parents=True, exist_ok=True)
        self.log_file_path.parent.mkdir(parents=True, exist_ok=True)
        self.error_screenshots_dir.mkdir(parents=True, exist_ok=True)

    def validate_runtime_credentials(self) -> None:
        """Verifica credenciales obligatorias y archivo de CV antes de `--dry-run` o `--run`."""
        missing_errors: list[str] = []

        api_key = self.gemini_api_key.get_secret_value().strip()
        if not api_key or "REEMPLAZA" in api_key.upper():
            missing_errors.append(
                "GEMINI_API_KEY no está configurada o conserva el valor de plantilla en .env."
            )

        webhook = self.discord_webhook_url.get_secret_value().strip()
        if not webhook or "TOKEN_WEBHOOK" in webhook.upper() or not webhook.startswith("https://"):
            missing_errors.append(
                "DISCORD_WEBHOOK_URL no es una URL HTTPS válida de Webhook de Discord en .env."
            )

        if not self.target_roles:
            missing_errors.append("TARGET_ROLES debe contener al menos un rol objetivo.")

        if not self.cv_file_path.exists() or self.cv_file_path.stat().st_size < 30:
            missing_errors.append(
                f"El archivo de perfil '{self.cv_file_path}' no existe o está vacío."
            )

        if missing_errors:
            joined = "\n  - ".join(missing_errors)
            raise ValueError(f"Error de configuración antes de iniciar el pipeline:\n  - {joined}")


def setup_logging(settings: Settings) -> logging.Logger:
    """Configura logging estructurado simultáneo hacia consola (UTF-8) y `logs/bot.log`.

    En Windows, la consola PowerShell/CMD suele usar páginas de códigos heredadas (cp1252/cp850)
    que fallan al imprimir emojis o caracteres Unicode de vacantes; por ello se reconfigura
    explícitamente `sys.stdout` con `errors='replace'` y el archivo rotativo en UTF-8 puro.
    """
    settings.ensure_directories()

    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    root_logger = logging.getLogger("job_bot")
    root_logger.setLevel(getattr(logging, settings.log_level, logging.INFO))
    root_logger.propagate = False

    if root_logger.handlers:
        return root_logger

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)

    file_handler = RotatingFileHandler(
        filename=settings.log_file_path,
        maxBytes=5 * 1024 * 1024,  # 5 MB por archivo
        backupCount=4,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    root_logger.addHandler(console_handler)
    root_logger.addHandler(file_handler)

    # Silenciar ruido excesivo de librerías HTTP/navegador de terceros
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    return root_logger


def load_settings() -> Settings:
    """Instancia y devuelve la configuración validada del entorno."""
    return Settings()
