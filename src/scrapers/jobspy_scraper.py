"""Scraper público sin sesión para LinkedIn, Indeed y Glassdoor usando `python-jobspy`.

Decisiones técnicas:
1. Estrategia Solo-Scraping sin cookies: LinkedIn, Indeed y Glassdoor aplican detección
   biométrica y de sesión agresiva; extraer vacantes públicas evita suspensiones de cuenta.
2. Aislamiento por portal y rol: Glassdoor ocasionalmente activa desafíos Cloudflare (403)
   dependiendo de la IP residencial. Ejecutar por plataforma aisla cualquier bloqueo sin
   perder los resultados de LinkedIn o Indeed.
3. Ejecución no bloqueante: `jobspy.scrape_jobs` es síncrono y basado en `requests`/`tls_client`
   y `pandas`; se delega a `asyncio.to_thread` para convivir limpiamente con el loop asíncrono.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import unicodedata
from typing import Any

from src.config import Settings
from src.models import JobListing, JobPlatform

logger = logging.getLogger("job_bot.scrapers.jobspy")

_JOBSPY_PLATFORMS: tuple[JobPlatform, ...] = (
    JobPlatform.LINKEDIN,
    JobPlatform.INDEED,
    JobPlatform.GLASSDOOR,
)


def _clean_cell(value: Any) -> str | None:
    """Convierte celdas potencialmente `NaN`, `None` o `pd.NA` en `str | None` limpio."""
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "nat", "<na>", "null"}:
        return None
    return text


def _format_jobspy_salary(row: dict[str, Any]) -> str | None:
    """Reconstruye el rango salarial cuando JobSpy reporta columnas numéricas separadas."""
    min_amt = _clean_cell(row.get("min_amount"))
    max_amt = _clean_cell(row.get("max_amount"))
    currency = _clean_cell(row.get("currency")) or ""
    interval = _clean_cell(row.get("interval")) or ""

    if not min_amt and not max_amt:
        return None

    if min_amt and max_amt and min_amt != max_amt:
        amount_part = f"{min_amt} - {max_amt}"
    else:
        amount_part = min_amt or max_amt or ""

    suffix = " ".join(part for part in (currency, f"({interval})" if interval else "") if part)
    return f"{amount_part} {suffix}".strip()


class JobSpyPublicScraper:
    """Adaptador resiliente sobre `python-jobspy` para portales globales."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def scrape_all(self) -> list[JobListing]:
        """Ejecuta búsquedas públicas en LinkedIn, Indeed y Glassdoor para todos los roles."""
        try:
            from jobspy import scrape_jobs  # type: ignore[import-untyped]
        except ImportError as exc:
            logger.error(
                "No se pudo importar `python-jobspy` (`from jobspy import scrape_jobs`): %s",
                exc,
            )
            return []

        collected: dict[str, JobListing] = {}

        for platform in _JOBSPY_PLATFORMS:
            for role in self._settings.target_roles:
                logger.info(
                    "[JobSpy] Consultando %s | Rol: '%s' | Ubicación: '%s' (últimas %dh)...",
                    platform.display_name,
                    role,
                    self._settings.target_location,
                    self._settings.hours_old,
                )
                try:
                    rows = await asyncio.to_thread(
                        self._run_single_query,
                        scrape_jobs,
                        platform.value,
                        role,
                    )
                    added_for_query = 0
                    for row in rows:
                        listing = self._row_to_listing(row, fallback_platform=platform)
                        if listing is not None and listing.job_hash not in collected:
                            collected[listing.job_hash] = listing
                            added_for_query += 1

                    logger.info(
                        "[JobSpy] %s ('%s'): %d vacantes nuevas en memoria (%d crudas).",
                        platform.display_name,
                        role,
                        added_for_query,
                        len(rows),
                    )
                except Exception as exc:
                    # Un fallo en Glassdoor/LinkedIn/Indeed jamás detiene las demás consultas
                    logger.warning(
                        "[JobSpy] Fallo aislado en %s para rol '%s': %s",
                        platform.display_name,
                        role,
                        exc,
                    )

                # Pequeña pausa cortés entre consultas públicas para reducir rate-limiting por IP
                await asyncio.sleep(random.uniform(1.5, 3.5))

        logger.info(
            "[JobSpy] Extracción pública finalizada. Total único recolectado: %d vacantes.",
            len(collected),
        )
        return list(collected.values())

    def _run_single_query(
        self,
        scrape_jobs_fn: Any,
        site_name: str,
        search_term: str,
    ) -> list[dict[str, Any]]:
        """Ejecuta `scrape_jobs` de forma síncrona dentro de un worker thread."""
        # LinkedIn/Glassdoor geocodifican mucho mejor 'Mexico' en ASCII sin tildes que 'México',
        # evitando que LinkedIn caiga por defecto a resultados de United States.
        ascii_location = "".join(
            ch
            for ch in unicodedata.normalize("NFKD", self._settings.target_location)
            if not unicodedata.combining(ch)
        )
        kwargs: dict[str, Any] = {
            "site_name": [site_name],
            "search_term": search_term,
            "location": ascii_location,
            "results_wanted": self._settings.results_per_search,
            "hours_old": self._settings.hours_old,
            "country_indeed": self._settings.country_indeed,
            "verbose": 0,
        }
        # En LinkedIn es crítico activar `linkedin_fetch_description=True` porque la vista de
        # tarjetas públicas solo entrega metadatos sin descripción completa para Gemini.
        if site_name == JobPlatform.LINKEDIN.value:
            kwargs["linkedin_fetch_description"] = True

        dataframe = scrape_jobs_fn(**kwargs)
        if dataframe is None or getattr(dataframe, "empty", True):
            return []
        return list(dataframe.to_dict(orient="records"))

    @staticmethod
    def _row_to_listing(
        row: dict[str, Any],
        fallback_platform: JobPlatform,
    ) -> JobListing | None:
        """Transforma un registro de DataFrame de JobSpy en `JobListing` validado."""
        title = _clean_cell(row.get("title"))
        # Preferimos la URL del portal (`job_url`) para trazabilidad; si falta, usamos `job_url_direct`
        url = _clean_cell(row.get("job_url")) or _clean_cell(row.get("job_url_direct"))
        if not title or not url:
            return None

        site_raw = (_clean_cell(row.get("site")) or fallback_platform.value).lower()
        try:
            platform = JobPlatform(site_raw)
        except ValueError:
            platform = fallback_platform

        company = _clean_cell(row.get("company")) or "Empresa Confidencial"
        location = _clean_cell(row.get("location")) or "No especificada"
        is_remote = row.get("is_remote")
        if is_remote is True and "remoto" not in location.lower() and "remote" not in location.lower():
            location = f"{location} (Remoto)"

        description = _clean_cell(row.get("description")) or ""
        external_id = _clean_cell(row.get("id"))
        date_posted = _clean_cell(row.get("date_posted"))
        salary_raw = _format_jobspy_salary(row)

        try:
            return JobListing(
                platform=platform,
                external_id=external_id,
                title=title,
                company=company,
                location=location,
                url=url,
                description=description,
                salary_raw=salary_raw,
                date_posted=date_posted,
            )
        except Exception as exc:
            logger.debug("Registro descartado por validación Pydantic en JobSpy: %s", exc)
            return None
