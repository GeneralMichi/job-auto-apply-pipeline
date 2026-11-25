"""Evaluador inteligente de vacantes usando Google Gemini (`gemini-2.5-flash`).

Decisiones técnicas:
1. Se utiliza el SDK oficial `google-genai` con `response_schema=EvaluationResult` y
   `response_mime_type='application/json'` para garantizar salidas tipadas sin regex frágiles.
2. Pre-filtrado determinista local: antes de consumir cuota de API, se verifica si el título
   o la descripción contienen alguna frase de `EXCLUDED_KEYWORDS`, ahorrando latencia y tokens.
3. Guardrails post-inferencia: aunque el LLM evalúe semánticamente el CV contra la vacante,
   el código impone determinísticamente que `should_apply` sea `False` si `match_score` es
   inferior a `MATCH_SCORE_THRESHOLD`.
4. Resiliencia ante cuotas (HTTP 429 / 503): reintentos asíncronos con backoff exponencial
   y jitter aleatorio para no abortar ejecuciones por picos temporales en la API.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from typing import Final, Literal

from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from src.config import Settings
from src.models import (
    EvaluationResult,
    JobListing,
    ScreeningAnswersPayload,
    ScreeningQuestion,
    WorkMode,
)

logger = logging.getLogger("job_bot.evaluator")

_MAX_DESCRIPTION_CHARS: Final[int] = 4_500
_MAX_API_RETRIES: Final[int] = 3
_FALLBACK_GEMINI_MODELS: Final[tuple[str, ...]] = (
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
)

# Vocabulario técnico mínimo: si una oferta no contiene ni un solo término de TI/Datos/Software
# (ej. vacantes industriales de mantenimiento mecánico, ventas de piso o chofer), se descarta sin gastar tokens.
_MIN_TECH_SIGNALS: Final[tuple[str, ...]] = (
    "python",
    "sql",
    "data",
    "datos",
    "ai",
    "ia",
    "machine learning",
    "ml",
    "llm",
    "nlp",
    "backend",
    "software",
    "developer",
    "desarrollador",
    "engineer",
    "ingeniero de datos",
    "ciencia de datos",
    "scientist",
    "analytics",
    "analista",
    "etl",
    "cloud",
    "gcp",
    "aws",
    "azure",
    "api",
    "typescript",
    "javascript",
    "node",
    "nestjs",
    "n8n",
    "postgres",
    "bigquery",
)


class EvaluatorAPIError(RuntimeError):
    """Error lanzado cuando la API de Gemini falla de forma irrecuperable tras reintentos."""


def _infer_work_mode_heuristic(text: str) -> WorkMode:
    """Heurística ligera de respaldo cuando una vacante se descarta antes de llamar al LLM."""
    lowered = text.lower()
    if any(token in lowered for token in ("híbrido", "hibrido", "hybrid")):
        return WorkMode.HYBRID
    if any(
        token in lowered
        for token in ("100% remoto", "remoto", "home office", "teletrabajo", "remote")
    ):
        return WorkMode.REMOTE
    if any(token in lowered for token in ("presencial", "on-site", "onsite", "en oficina")):
        return WorkMode.ONSITE
    return WorkMode.UNSPECIFIED


def _infer_job_language_heuristic(text: str) -> Literal["ES", "EN"]:
    """Detecta heurísticamente el idioma predominante ('ES' o 'EN') cuando no se invoca al LLM."""
    lowered = f" {text.lower()} "
    en_hits = len(
        re.findall(
            r"\b(we are|requirements|responsibilities|experience with|must have|you will|working with|years of experience)\b",
            lowered,
        )
    )
    es_hits = len(
        re.findall(
            r"\b(requisitos|experiencia en|ofrecemos|conocimientos|buscamos|indispensable|años de experiencia|postúlate)\b",
            lowered,
        )
    )
    return "EN" if en_hits > es_hits and en_hits >= 2 else "ES"


class GeminiJobEvaluator:
    """Servicio de evaluación semántica de vacantes contra el CV base del candidato."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._active_model = settings.gemini_model
        self._cv_text = self._load_cv_text()
        self._client = genai.Client(api_key=settings.gemini_api_key.get_secret_value())
        self._system_instruction = self._build_system_instruction()

    def _load_cv_text(self) -> str:
        """Lee el archivo `profile/cv_base.txt` en UTF-8."""
        cv_path = self._settings.cv_file_path
        if not cv_path.exists():
            raise FileNotFoundError(f"No se encontró el archivo de CV base en: {cv_path}")
        content = cv_path.read_text(encoding="utf-8").strip()
        if not content:
            raise ValueError(f"El archivo de CV base está vacío: {cv_path}")
        return content

    def _build_system_instruction(self) -> str:
        """Construye el prompt de sistema anclando criterios objetivos desde `.env` y CV."""
        roles_str = ", ".join(self._settings.target_roles)
        stack_str = ", ".join(self._settings.target_stack)
        modes_str = ", ".join(self._settings.preferred_work_modes)
        excluded_companies_str = ", ".join(self._settings.excluded_companies) or "Ninguna"
        excluded_str = ", ".join(self._settings.excluded_keywords) or "Ninguna especificada"

        return (
            "Eres un Reclutador Técnico Senior e Ingeniero de Datos evaluando con rigor objetivo "
            "si una vacante laboral conviene al candidato.\n\n"
            "=== PARÁMETROS OBJETIVO DEL CANDIDATO (.env) ===\n"
            f"- Roles buscados: {roles_str}\n"
            f"- Stack técnico objetivo: {stack_str}\n"
            f"- Ubicación base: {self._settings.target_location}\n"
            f"- Modalidades aceptadas: {modes_str} (Estrictamente Lunes a Viernes)\n"
            f"- Salario mínimo esperado (si se menciona): {self._settings.min_expected_salary}\n"
            f"- Empresas bloqueadas (descarte total): {excluded_companies_str}\n"
            f"- Frases/criterios excluyentes estrictos: {excluded_str}\n"
            f"- Umbral mínimo para aprobar (`should_apply=true`): {self._settings.match_score_threshold}/100\n\n"
            "=== PERFIL PROFESIONAL Y PREFERENCIAS (CV BASE) ===\n"
            f"{self._cv_text}\n\n"
            "=== REGLAS DE EVALUACIÓN ESTRICTAS ===\n"
            "1. Calcula `match_score` (0 a 100) ponderando: coincidencia de stack técnico (40%), "
            "alineación de rol/responsabilidades (25%), nivel de experiencia/seniority realista (20%) "
            "y modalidad/ubicación/salario compatible (15%).\n"
            "2. Si la vacante exige años de experiencia muy superiores al CV, tecnologías centrales "
            "ajenas al candidato, modalidad incompatible o viola cualquier exclusión, asigna "
            "`match_score` menor a 50 y `should_apply=false`.\n"
            "3. HORARIO: Si la vacante menciona trabajar los sábados, Lunes a Sábado, medios sábados, "
            "fines de semana o rolar turnos, asigna `match_score=15` y `should_apply=false`. "
            "(Nota: frases como 'descanso sábados y domingos' SÍ son válidas).\n"
            "4. Si la empresa pertenece a las empresas bloqueadas (ej. BairesDev), asigna "
            "`match_score=0` y `should_apply=false`.\n"
            "5. Si la vacante NO menciona salario, NO penalices el puntaje siempre que el rol, "
            "stack y seniority sean coherentes; devuelve `extracted_salary=null`.\n"
            "6. Si menciona un salario claramente inferior al mínimo esperado, reduce el puntaje y "
            "marca `should_apply=false`.\n"
            f"7. Marca `should_apply=true` ÚNICAMENTE cuando `match_score >= {self._settings.match_score_threshold}` "
            "y no exista ninguna bandera roja.\n"
            "8. `reason` DEBE estar en español, ser concreto y tener MÁXIMO 150 caracteres.\n"
            "9. `work_mode` debe ser exactamente uno de: 'Remoto', 'Híbrido', 'Presencial', 'No especificado'.\n"
            "10. `job_language` debe ser 'EN' si la descripción de la vacante está escrita principalmente "
            "en inglés o exige enviar CV en inglés; de lo contrario devuelve 'ES'."
        )

    def _check_excluded_company(self, job: JobListing) -> str | None:
        """Verifica si el empleador coincide con alguna empresa bloqueada en `EXCLUDED_COMPANIES`."""
        company_lower = job.company.lower()
        title_desc_lower = f"{job.title}\n{job.description[:800]}".lower()
        for blocked in self._settings.excluded_companies:
            token = blocked.strip().lower()
            if not token:
                continue
            if token in company_lower or f" {token} " in f" {title_desc_lower} ":
                return blocked.strip()
        return None

    @staticmethod
    def _requires_saturday_work(job: JobListing) -> bool:
        """Detecta horarios que exigen trabajar sábados/fines de semana sin confundir 'descanso sábados'."""
        text = f"{job.title}\n{job.description}".lower()
        # Ignorar menciones explícitas de descanso en sábado antes de evaluar patrones
        cleaned = re.sub(
            r"(descanso|libres?|no\s+se\s+labora|sin\s+laborar)\s+(los\s+)?s[áa]bados?",
            " ",
            text,
        )
        saturday_patterns = (
            r"lunes\s+a\s+s[áa]bados?",
            r"\blun\.?\s*(?:a|-|al)\s*s[áa]b\.?\b",
            r"s[áa]bados?\s+(?:medio\s+d[íi]a|de\s+\d{1,2}|matutino|laborables?|rolados?)",
            r"laborar\s+(?:los\s+)?s[áa]bados?",
            r"trabajar\s+(?:los\s+)?s[áa]bados?",
            r"guardias?\s+sabatinas?",
            r"disponibilidad\s+(?:de\s+horario\s+)?fines\s+de\s+semana",
            r"monday\s+(?:to|through|-)\s+saturday",
            r"work(?:ing)?\s+(?:on\s+)?saturdays?",
        )
        return any(re.search(pat, cleaned) for pat in saturday_patterns)

    def _check_excluded_keywords(self, job: JobListing) -> str | None:
        """Retorna la primera palabra clave excluyente encontrada en título o descripción, o None."""
        haystack = f"{job.title}\n{job.description}".lower()
        for keyword in self._settings.excluded_keywords:
            normalized_kw = keyword.strip().lower()
            if normalized_kw and normalized_kw in haystack:
                return keyword.strip()
        return None

    @staticmethod
    def _has_any_tech_signal(job: JobListing) -> bool:
        """Verifica que la vacante tenga al menos un término relacionado con software, datos o IA."""
        haystack = f" {job.title} {job.description} ".lower()
        return any(signal in haystack for signal in _MIN_TECH_SIGNALS)

    def fast_local_reject(self, job: JobListing) -> EvaluationResult | None:
        """Aplica todos los filtros deterministas locales ($0 tokens) antes de consultar caché o LLM."""
        combined_text = f"{job.title} {job.location} {job.description}"

        blocked_company = self._check_excluded_company(job)
        if blocked_company is not None:
            logger.info(
                "[Pre-Filtro $0] '%s' descartada por empresa bloqueada (%s).",
                job.title,
                blocked_company,
            )
            return EvaluationResult(
                match_score=0,
                should_apply=False,
                reason=f"Descartada: empresa en lista de exclusión ({blocked_company})."[:150],
                extracted_salary=job.salary_raw,
                work_mode=_infer_work_mode_heuristic(combined_text),
                job_language=_infer_job_language_heuristic(combined_text),
            )

        if self._requires_saturday_work(job):
            logger.info(
                "[Pre-Filtro $0] '%s' en %s descartada por requerir trabajo en sábado.",
                job.title,
                job.company,
            )
            return EvaluationResult(
                match_score=10,
                should_apply=False,
                reason="Descartada: la jornada exige trabajar sábados o fines de semana.",
                extracted_salary=job.salary_raw,
                work_mode=_infer_work_mode_heuristic(combined_text),
                job_language=_infer_job_language_heuristic(combined_text),
            )

        matched_exclusion = self._check_excluded_keywords(job)
        if matched_exclusion is not None:
            reason_msg = f"Descartada localmente por exclusión: '{matched_exclusion}'."
            logger.info(
                "[Pre-Filtro $0] '%s' en %s descartada localmente (%s).",
                job.title,
                job.company,
                matched_exclusion,
            )
            return EvaluationResult(
                match_score=10,
                should_apply=False,
                reason=reason_msg[:150],
                extracted_salary=job.salary_raw,
                work_mode=_infer_work_mode_heuristic(combined_text),
                job_language=_infer_job_language_heuristic(combined_text),
            )

        if not self._has_any_tech_signal(job):
            logger.info(
                "[Pre-Filtro $0] '%s' en %s descartada sin gastar tokens (sin señales de TI/Datos).",
                job.title,
                job.company,
            )
            return EvaluationResult(
                match_score=5,
                should_apply=False,
                reason="Descartada localmente: puesto ajeno a software, datos o IA.",
                extracted_salary=job.salary_raw,
                work_mode=_infer_work_mode_heuristic(combined_text),
                job_language=_infer_job_language_heuristic(combined_text),
            )

        return None

    async def evaluate_job(self, job: JobListing) -> EvaluationResult:
        """Evalúa asíncronamente una vacante combinando reglas deterministas y Gemini Flash-Lite."""
        local_rejection = self.fast_local_reject(job)
        if local_rejection is not None:
            return local_rejection

        truncated_desc = (job.description or "Sin descripción detallada disponible.")[
            :_MAX_DESCRIPTION_CHARS
        ]
        user_prompt = (
            "Evalúa la siguiente vacante frente al perfil del candidato:\n\n"
            f"- Plataforma: {job.platform.display_name}\n"
            f"- Título del puesto: {job.title}\n"
            f"- Empresa: {job.company}\n"
            f"- Ubicación reportada: {job.location}\n"
            f"- Salario en metadatos: {job.salary_raw or 'No reportado en cabecera'}\n"
            f"- Fecha publicación: {job.date_posted or 'Reciente (últimas 24-48h)'}\n"
            f"- URL: {job.url}\n\n"
            "=== DESCRIPCIÓN COMPLETA DE LA VACANTE ===\n"
            f"{truncated_desc}"
        )

        # ThinkingLevel.MINIMAL desactiva el gasto masivo en tokens internos de razonamiento,
        # reduciendo el costo de salida ~90% en tareas estructuradas de clasificación.
        config_minimal = types.GenerateContentConfig(
            system_instruction=self._system_instruction,
            response_mime_type="application/json",
            response_schema=EvaluationResult,
            temperature=0.1,
            max_output_tokens=300,
            thinking_config=types.ThinkingConfig(
                thinking_level=types.ThinkingLevel.MINIMAL,
            ),
        )
        config_plain = types.GenerateContentConfig(
            system_instruction=self._system_instruction,
            response_mime_type="application/json",
            response_schema=EvaluationResult,
            temperature=0.1,
            max_output_tokens=300,
        )

        last_error: Exception | None = None
        candidate_models = [self._active_model] + [
            m for m in _FALLBACK_GEMINI_MODELS if m != self._active_model
        ]

        for model_name in candidate_models:
            model_not_found = False
            use_plain_config = False
            for attempt in range(1, _MAX_API_RETRIES + 1):
                try:
                    if self._settings.gemini_rate_limit_delay_sec > 0:
                        await asyncio.sleep(self._settings.gemini_rate_limit_delay_sec)

                    response = await self._client.aio.models.generate_content(
                        model=model_name,
                        contents=user_prompt,
                        config=config_plain if use_plain_config else config_minimal,
                    )

                    if model_name != self._active_model:
                        logger.warning(
                            "Modelo Gemini conmutado automáticamente de '%s' a '%s' para el resto de la sesión.",
                            self._active_model,
                            model_name,
                        )
                        self._active_model = model_name

                    result = self._parse_structured_response(
                        response,
                        fallback_salary=job.salary_raw,
                    )
                    return self._apply_post_guardrails(result)

                except genai_errors.APIError as api_err:
                    last_error = api_err
                    status_code = getattr(api_err, "code", None)
                    if status_code == 404:
                        logger.warning(
                            "Modelo '%s' devolvió HTTP 404 NOT_FOUND; probando modelo alternativo...",
                            model_name,
                        )
                        model_not_found = True
                        break

                    if (
                        status_code == 400
                        and not use_plain_config
                        and "thinking" in str(api_err).lower()
                    ):
                        use_plain_config = True
                        continue

                    is_retryable = status_code in {429, 500, 502, 503, 504}
                    if not is_retryable or attempt == _MAX_API_RETRIES:
                        logger.error(
                            "Error definitivo de Gemini API (%s) evaluando '%s' (%s) [HTTP %s]: %s",
                            model_name,
                            job.title,
                            job.company,
                            status_code,
                            api_err,
                        )
                        break
                    backoff = (2**attempt) + random.uniform(0.5, 2.0)
                    logger.warning(
                        "Cuota/error temporal Gemini [HTTP %s] en intento %d/%d. Reintentando en %.1fs...",
                        status_code,
                        attempt,
                        _MAX_API_RETRIES,
                        backoff,
                    )
                    await asyncio.sleep(backoff)

                except Exception as exc:
                    last_error = exc
                    if attempt == _MAX_API_RETRIES:
                        logger.exception(
                            "Excepción inesperada evaluando '%s' (%s) con Gemini (%s): %s",
                            job.title,
                            job.company,
                            model_name,
                            exc,
                        )
                        break
                    backoff = (2**attempt) + random.uniform(0.5, 1.5)
                    await asyncio.sleep(backoff)

            if not model_not_found:
                break

        error_summary = str(last_error)[:95] if last_error else "Error desconocido"
        raise EvaluatorAPIError(f"Fallo en API Gemini: {error_summary}")

    @staticmethod
    def _parse_structured_response(
        response: types.GenerateContentResponse,
        fallback_salary: str | None,
    ) -> EvaluationResult:
        """Extrae y valida `EvaluationResult` desde `response.parsed` o `response.text`."""
        parsed_obj = getattr(response, "parsed", None)
        if isinstance(parsed_obj, EvaluationResult):
            result = parsed_obj
        elif isinstance(parsed_obj, dict):
            result = EvaluationResult.model_validate(parsed_obj)
        elif response.text:
            result = EvaluationResult.model_validate_json(response.text)
        else:
            raise ValueError("Gemini devolvió una respuesta vacía sin payload JSON estructurado.")

        if not result.extracted_salary and fallback_salary:
            result.extracted_salary = fallback_salary[:120]
        return result

    def _apply_post_guardrails(self, result: EvaluationResult) -> EvaluationResult:
        """Garantiza consistencia matemática entre `match_score`, umbral y `should_apply`."""
        if result.match_score < self._settings.match_score_threshold and result.should_apply:
            result.should_apply = False
        return result

    async def answer_screening_questions(
        self,
        job: JobListing,
        questions: list[ScreeningQuestion],
    ) -> ScreeningAnswersPayload:
        """Responde preguntas filtro de Computrabajo/OCC con `gemini-3.1-flash-lite` a costo mínimo.

        Nunca inventa identificadores gubernamentales o datos sensibles ausentes en el CV/config:
        si falta un dato crítico (CURP, RFC, NSS o teléfono no configurado), marca `can_answer_all=False`
        para enviar limpiamente la vacante a `MANUAL_REVIEW`.
        """
        phone_context = (
            self._settings.candidate_phone.strip()
            if self._settings.candidate_phone.strip()
            else "NO CONFIGURADO (si una pregunta exige número telefónico y no está en el CV, marca can_answer_all=false)"
        )
        serialized_questions = json.dumps(
            [q.model_dump() for q in questions],
            ensure_ascii=False,
            indent=2,
        )

        prompt = (
            "Responde el siguiente formulario de 'Preguntas de selección' para postular al candidato "
            f"a la vacante '{job.title}' en '{job.company}'.\n\n"
            "=== DATOS DEL CANDIDATO ===\n"
            f"- Teléfono/WhatsApp configurado: {phone_context}\n"
            f"- Expectativa salarial mensual bruta: {self._settings.min_expected_salary} (si piden monto numérico razonable para el rol, usa ej. 30000 MXN)\n"
            f"- CV Base:\n{self._cv_text}\n\n"
            "=== PREGUNTAS EXTRAÍDAS DEL FORMULARIO (JSON) ===\n"
            f"{serialized_questions}\n\n"
            "=== REGLAS ESTRICTAS ===\n"
            "1. PROHIBIDO INVENTAR DATOS SENSIBLES: Si alguna pregunta pide CURP, RFC, NSS, pasaporte, "
            "dirección postal exacta con calle/número, o pide teléfono cuando dice 'NO CONFIGURADO' y "
            "tampoco aparece en el CV, devuelve `can_answer_all=false` y explica en `missing_info_reason` "
            "(máx 90 caracteres) qué dato faltó.\n"
            "2. Para todas las demás preguntas técnicas, años de experiencia, herramientas, estudios "
            "(ej. Ingeniería 100% créditos / Carta Pasante -> 'En proceso' si existe esa opción), "
            "residencia (Ciudad de México / CDMX), inglés o expectativa salarial, responde con "
            "veracidad usando el CV y marca `can_answer_all=true`.\n"
            "3. Si `field_type` es 'radio' o 'select', devuelve en `option_index` el índice entero "
            "exacto (0, 1, 2...) dentro de la lista `options` de esa pregunta.\n"
            "4. Si `field_type` es 'textarea' o 'text', devuelve en `text_answer` una respuesta "
            "profesional, directa y breve (máx 220 caracteres). Si `field_type` es 'number', devuelve "
            "solo dígitos (ej. '30000' o '2')."
        )

        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=ScreeningAnswersPayload,
            temperature=0.0,
            max_output_tokens=500,
            thinking_config=types.ThinkingConfig(
                thinking_level=types.ThinkingLevel.MINIMAL,
            ),
        )

        try:
            response = await self._client.aio.models.generate_content(
                model=self._active_model,
                contents=prompt,
                config=config,
            )
            parsed = getattr(response, "parsed", None)
            if isinstance(parsed, ScreeningAnswersPayload):
                return parsed
            if isinstance(parsed, dict):
                return ScreeningAnswersPayload.model_validate(parsed)
            if response.text:
                return ScreeningAnswersPayload.model_validate_json(response.text)
        except Exception as exc:
            logger.warning("No se pudieron generar respuestas IA para preguntas filtro: %s", exc)

        return ScreeningAnswersPayload(
            can_answer_all=False,
            missing_info_reason="No fue posible validar automáticamente las preguntas filtro.",
            answers=[],
        )
