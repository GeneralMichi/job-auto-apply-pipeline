"""Modelos de dominio y esquemas Pydantic con tipado estricto.

Decisiones técnicas:
1. Se usan `StrEnum` nativos de Python 3.11+ para garantizar serialización limpia
   hacia JSON (Gemini Structured Outputs / Discord) y hacia texto en SQLite.
2. `JobListing` calcula de forma determinista dos identificadores:
   - `job_hash`: llave primaria basada en plataforma + ID externo o URL canónica
     (eliminando parámetros UTM/tracking que cambian en cada búsqueda).
   - `role_fingerprint`: huella normalizada `empresa|título` para evitar aplicar dos
     veces a la misma vacante republicada o duplicada entre portales.
3. `EvaluationResult` define exactamente el contrato exigido para `response_schema`
   en el SDK `google-genai`, incluyendo truncamiento defensivo a 150 caracteres en
   `reason` para evitar fallos de validación si el LLM excede por pocos caracteres.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timezone
from enum import StrEnum
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Parámetros de rastreo comunes en portales de empleo que ensucian las URLs
_TRACKING_QUERY_PARAMS: frozenset[str] = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "trk",
        "refId",
        "trackingId",
        "fccid",
        "vjs",
        "from",
        "xpse",
        "pos",
        "page",
    }
)


class JobPlatform(StrEnum):
    """Plataformas soportadas por el pipeline híbrido."""

    LINKEDIN = "linkedin"
    INDEED = "indeed"
    GLASSDOOR = "glassdoor"
    OCC = "occ"
    COMPUTRABAJO = "computrabajo"

    @property
    def supports_auto_apply(self) -> bool:
        """Indica si la plataforma permite Auto-Apply seguro con sesión persistente."""
        return self in {JobPlatform.OCC, JobPlatform.COMPUTRABAJO}

    @property
    def display_name(self) -> str:
        """Nombre legible para reportes en Discord y logs."""
        names: dict[JobPlatform, str] = {
            JobPlatform.LINKEDIN: "LinkedIn",
            JobPlatform.INDEED: "Indeed",
            JobPlatform.GLASSDOOR: "Glassdoor",
            JobPlatform.OCC: "OCCMundial",
            JobPlatform.COMPUTRABAJO: "Computrabajo",
        }
        return names[self]


class WorkMode(StrEnum):
    """Modalidad de trabajo estandarizada devuelta por el evaluador Gemini."""

    REMOTE = "Remoto"
    HYBRID = "Híbrido"
    ONSITE = "Presencial"
    UNSPECIFIED = "No especificado"


class ApplicationStatus(StrEnum):
    """Estados posibles del ciclo de vida de una vacante en SQLite."""

    AUTO_APPLIED = "AUTO_APPLIED"
    MANUAL_REVIEW = "MANUAL_REVIEW"
    DISCARDED = "DISCARDED"
    DRY_RUN = "DRY_RUN"
    FAILED = "FAILED"


def normalize_text_token(value: str) -> str:
    """Normaliza texto removiendo acentos, símbolos y espacios redundantes."""
    normalized = unicodedata.normalize("NFKD", value.strip().lower())
    ascii_only = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    cleaned = re.sub(r"[^a-z0-9]+", " ", ascii_only)
    return re.sub(r"\s+", " ", cleaned).strip()


def canonicalize_job_url(raw_url: str) -> str:
    """Limpia fragmentos y query params de tracking conservando identificadores reales."""
    raw_url = raw_url.strip()
    if not raw_url:
        return ""
    parts = urlsplit(raw_url)
    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if k not in _TRACKING_QUERY_PARAMS and not k.lower().startswith("utm_")
    ]
    filtered_query.sort(key=lambda pair: pair[0])
    clean_path = parts.path.rstrip("/") or "/"
    return urlunsplit(
        (
            parts.scheme.lower() or "https",
            parts.netloc.lower(),
            clean_path,
            urlencode(filtered_query),
            "",
        )
    )


class JobListing(BaseModel):
    """Representación normalizada de una vacante extraída de cualquier portal."""

    model_config = ConfigDict(str_strip_whitespace=True)

    platform: JobPlatform
    external_id: str | None = Field(default=None)
    title: str = Field(..., min_length=2)
    company: str = Field(default="Empresa Confidencial")
    location: str = Field(default="No especificada")
    url: str = Field(..., min_length=8)
    description: str = Field(default="")
    salary_raw: str | None = Field(default=None)
    date_posted: str | None = Field(default=None)
    scraped_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    job_hash: str = Field(default="")
    role_fingerprint: str = Field(default="")

    @field_validator("company", mode="before")
    @classmethod
    def _default_company(cls, value: object) -> str:
        """Garantiza un nombre de empresa válido cuando el portal oculta el empleador."""
        if value is None:
            return "Empresa Confidencial"
        text = str(value).strip()
        if not text or text.lower() in {"nan", "none", "null"}:
            return "Empresa Confidencial"
        return text

    @field_validator("location", mode="before")
    @classmethod
    def _default_location(cls, value: object) -> str:
        """Evita valores NaN provenientes de DataFrames de pandas/jobspy."""
        if value is None:
            return "No especificada"
        text = str(value).strip()
        if not text or text.lower() in {"nan", "none", "null"}:
            return "No especificada"
        return text

    @model_validator(mode="after")
    def _populate_deterministic_identifiers(self) -> JobListing:
        """Calcula la URL canónica, `job_hash` y `role_fingerprint` tras validar campos."""
        self.url = canonicalize_job_url(self.url)

        norm_company = normalize_text_token(self.company)
        norm_title = normalize_text_token(self.title)
        self.role_fingerprint = f"{norm_company}|{norm_title}"

        if not self.job_hash:
            unique_anchor = (
                f"{self.platform.value}:id:{self.external_id.strip()}"
                if self.external_id and self.external_id.strip().lower() not in {"nan", "none"}
                else f"{self.platform.value}:url:{self.url}"
            )
            self.job_hash = hashlib.sha256(unique_anchor.encode("utf-8")).hexdigest()

        return self


class EvaluationResult(BaseModel):
    """Esquema estricto de salida estructurada para Gemini (`gemini-2.5-flash`)."""

    match_score: int = Field(
        ...,
        ge=0,
        le=100,
        description="Puntaje entero de 0 a 100 que mide qué tan bien encaja la vacante con el CV.",
    )
    should_apply: bool = Field(
        ...,
        description="True únicamente si la vacante cumple el perfil, modalidad y no viola exclusiones.",
    )
    reason: str = Field(
        ...,
        description="Explicación directa en español (máximo 150 caracteres) del motivo de aceptación o descarte.",
    )
    extracted_salary: str | None = Field(
        default=None,
        description="Salario o rango salarial mencionado en el texto, o null si no se especifica.",
    )
    work_mode: WorkMode = Field(
        default=WorkMode.UNSPECIFIED,
        description="Modalidad laboral clasificada: Remoto, Híbrido, Presencial o No especificado.",
    )
    job_language: Literal["ES", "EN"] = Field(
        default="ES",
        description="Idioma principal en que está redactada la vacante: 'ES' (Español) o 'EN' (Inglés).",
    )

    @field_validator("job_language", mode="before")
    @classmethod
    def _normalize_job_language(cls, value: object) -> Literal["ES", "EN"]:
        """Normaliza variaciones como 'en', 'english', 'inglés' a 'EN' o 'ES'."""
        text = str(value or "ES").strip().upper()
        if text in {"EN", "ENG", "ENGLISH", "INGLES", "INGLÉS"}:
            return "EN"
        return "ES"

    @field_validator("reason", mode="before")
    @classmethod
    def _enforce_reason_length(cls, value: object) -> str:
        """Recorta defensivamente a 150 caracteres para evitar rechazos por 1-5 caracteres extra."""
        text = re.sub(r"\s+", " ", str(value or "").strip())
        if not text:
            return "Sin justificación detallada proporcionada por el modelo."
        if len(text) > 150:
            return text[:147].rstrip() + "..."
        return text

    @field_validator("extracted_salary", mode="before")
    @classmethod
    def _clean_null_salary(cls, value: object) -> str | None:
        """Normaliza strings vacíos o marcadores nulos devueltos ocasionalmente por LLMs."""
        if value is None:
            return None
        text = str(value).strip()
        if not text or text.lower() in {"none", "null", "n/a", "no especificado", "no menciona"}:
            return None
        return text[:120]


class ProcessedJobRecord(BaseModel):
    """Agregado completo de vacante + evaluación + resultado operativo para persistencia y notificación."""

    listing: JobListing
    evaluation: EvaluationResult
    status: ApplicationStatus
    status_notes: str | None = Field(default=None)
    evaluated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    applied_at: datetime | None = Field(default=None)


class ExecutionMetrics(BaseModel):
    """Métricas consolidadas de una corrida del pipeline para observabilidad y Discord."""

    mode: str
    started_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: datetime | None = Field(default=None)
    total_found: int = 0
    duplicates_skipped: int = 0
    evaluated_by_ai: int = 0
    discarded_by_ai: int = 0
    auto_applied: int = 0
    manual_review: int = 0
    errors_count: int = 0

    @property
    def duration_seconds(self) -> float:
        """Duración total de la ejecución en segundos."""
        end = self.finished_at or datetime.now(timezone.utc)
        return max(0.0, (end - self.started_at).total_seconds())


class ScreeningQuestion(BaseModel):
    """Pregunta de selección extraída dinámicamente del DOM en Computrabajo u OCCMundial."""

    qid: str
    field_type: Literal["radio", "select", "custom_select", "textarea", "text", "number"]
    question_text: str
    options: list[str] = Field(default_factory=list)


class ScreeningAnswerItem(BaseModel):
    """Respuesta individual generada por Gemini para una pregunta de selección."""

    qid: str = Field(..., description="Identificador exacto `qid` de la pregunta recibida.")
    option_index: int | None = Field(
        default=None,
        description="Índice entero base-0 de la opción elegida cuando `field_type` es 'radio' o 'select'.",
    )
    text_answer: str | None = Field(
        default=None,
        description="Texto conciso (o dígitos si es numérico) cuando `field_type` es 'textarea', 'text' o 'number'.",
    )


class ScreeningAnswersPayload(BaseModel):
    """Esquema estructurado devuelto por Gemini al evaluar un formulario de preguntas filtro."""

    can_answer_all: bool = Field(
        ...,
        description="True solo si TODAS las preguntas pueden responderse con veracidad sin inventar datos sensibles faltantes (como CURP, RFC, NSS o teléfono ausente).",
    )
    missing_info_reason: str | None = Field(
        default=None,
        description="Si `can_answer_all` es False, indica brevemente qué dato faltó (ej. 'Pide CURP y teléfono').",
    )
    answers: list[ScreeningAnswerItem] = Field(default_factory=list)
