"""Notificador asíncrono hacia Discord vía Webhook usando `httpx` con paginación estricta.

Decisiones técnicas:
1. Cumplimiento estricto de cuotas de payload de Discord API:
   - Máximo 10 objetos `embed` por mensaje HTTP POST.
   - Máximo 4096 caracteres en `embed.description`.
   - Máximo 6000 caracteres acumulados entre todos los embeds de un mismo request (usamos
     un margen de seguridad de 5400 caracteres para evitar rechazos HTTP 400).
2. Separación visual clara en tres bloques:
   - Resumen Ejecutivo con métricas operativas de la corrida.
   - Sección 1: Postulaciones Enviadas Automáticamente (`AUTO_APPLIED`).
   - Sección 2: Vacantes Filtradas para Revisión Manual (`MANUAL_REVIEW` o aprobadas en `DRY_RUN`).
3. Manejo automático de Rate Limit (HTTP 429): respeta el campo `retry_after` devuelto por
   Discord antes de reenviar el lote pendiente.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Final, Literal

import httpx

from src.config import Settings
from src.models import ApplicationStatus, ExecutionMetrics, ProcessedJobRecord

logger = logging.getLogger("job_bot.notifier")

_MAX_EMBEDS_PER_MESSAGE: Final[int] = 10
_MAX_DESCRIPTION_CHARS: Final[int] = 4096
_MAX_TOTAL_EMBED_CHARS_SAFE: Final[int] = 5400

# Paleta semántica hexadecimal (enteros decimales requeridos por Discord API)
_COLOR_SUMMARY: Final[int] = 0x3498DB       # Azul informativo
_COLOR_AUTO_APPLIED: Final[int] = 0x2ECC71  # Verde éxito
_COLOR_MANUAL_REVIEW: Final[int] = 0xF39C12 # Ámbar revisión manual
_COLOR_EMPTY_INFO: Final[int] = 0x95A5A6    # Gris neutro


def _estimate_embed_char_size(embed: dict[str, Any]) -> int:
    """Calcula la longitud total de caracteres contabilizada por Discord en un Embed."""
    total = len(str(embed.get("title", ""))) + len(str(embed.get("description", "")))
    footer = embed.get("footer")
    if isinstance(footer, dict):
        total += len(str(footer.get("text", "")))
    for field in embed.get("fields", []):
        total += len(str(field.get("name", ""))) + len(str(field.get("value", "")))
    return total


def _chunk_embeds_for_discord(embeds: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Divide una lista arbitraria de embeds en lotes válidos para Discord (<=10 y <=5400 chars)."""
    batches: list[list[dict[str, Any]]] = []
    current_batch: list[dict[str, Any]] = []
    current_chars = 0

    for embed in embeds:
        embed_chars = _estimate_embed_char_size(embed)
        exceeds_count = len(current_batch) >= _MAX_EMBEDS_PER_MESSAGE
        exceeds_chars = (current_chars + embed_chars) > _MAX_TOTAL_EMBED_CHARS_SAFE

        if current_batch and (exceeds_count or exceeds_chars):
            batches.append(current_batch)
            current_batch = []
            current_chars = 0

        current_batch.append(embed)
        current_chars += embed_chars

    if current_batch:
        batches.append(current_batch)

    return batches


class DiscordNotifier:
    """Cliente asíncrono para publicación de reportes consolidados en Discord."""

    def __init__(self, settings: Settings) -> None:
        self._webhook_url = settings.discord_webhook_url.get_secret_value().strip()
        self._threshold = settings.match_score_threshold
        self._cv_es_name = settings.cv_pdf_es.name if settings.cv_pdf_es else "cv_es.pdf"
        self._cv_en_name = settings.cv_pdf_en.name if settings.cv_pdf_en else "cv_en.pdf"

    def _format_suggested_cv(self, job_language: Literal["ES", "EN"]) -> str:
        """Devuelve la etiqueta legible indicando qué archivo PDF de CV corresponde adjuntar."""
        if job_language == "EN":
            return f"Inglés ({self._cv_en_name})"
        return f"Español ({self._cv_es_name})"

    async def send_execution_report(
        self,
        metrics: ExecutionMetrics,
        processed_records: list[ProcessedJobRecord],
    ) -> None:
        """Envía el resumen ejecutivo y las dos secciones de vacantes aprobadas a Discord."""
        if not self._webhook_url or not self._webhook_url.startswith("https://"):
            logger.warning("DISCORD_WEBHOOK_URL no configurada; se omite envío de reporte.")
            return

        auto_applied_jobs = sorted(
            [r for r in processed_records if r.status == ApplicationStatus.AUTO_APPLIED],
            key=lambda r: r.evaluation.match_score,
            reverse=True,
        )

        # En modo --run incluye MANUAL_REVIEW; en --dry-run incluye las vacantes DRY_RUN que aprobaron IA
        manual_review_jobs = sorted(
            [
                r
                for r in processed_records
                if r.status == ApplicationStatus.MANUAL_REVIEW
                or (r.status == ApplicationStatus.DRY_RUN and r.evaluation.should_apply)
            ],
            key=lambda r: r.evaluation.match_score,
            reverse=True,
        )

        async with httpx.AsyncClient(timeout=20.0) as client:
            # 1. Mensaje Resumen con Métricas Globales
            summary_embed = self._build_summary_embed(metrics)
            await self._post_payload(
                client,
                content=f"📊 **Reporte de Ejecución del Bot de Empleo (`{metrics.mode.upper()}`)**",
                embeds=[summary_embed],
            )

            # 2. Sección 1: Postulaciones Enviadas Automáticamente
            await self._send_job_section(
                client=client,
                header_title="✅ Postulaciones Enviadas Automáticamente",
                empty_message=(
                    "No se realizaron postulaciones automáticas en esta ejecución "
                    "(modo Dry-Run activo o sin vacantes elegibles 1-clic en OCC/Computrabajo)."
                ),
                records=auto_applied_jobs,
                color=_COLOR_AUTO_APPLIED,
            )

            # 3. Sección 2: Vacantes Filtradas para Revisión Manual
            await self._send_job_section(
                client=client,
                header_title="🔎 Vacantes Filtradas para Revisión Manual",
                empty_message=(
                    f"Ninguna vacante adicional superó el umbral de {self._threshold}% "
                    "para revisión manual en esta corrida."
                ),
                records=manual_review_jobs,
                color=_COLOR_MANUAL_REVIEW,
            )

        logger.info(
            "Reporte consolidado enviado a Discord (Auto-Apply: %d | Revisión Manual: %d).",
            len(auto_applied_jobs),
            len(manual_review_jobs),
        )

    def _build_summary_embed(self, metrics: ExecutionMetrics) -> dict[str, Any]:
        """Construye el Embed principal con las métricas clave de la corrida."""
        description = (
            f"Ejecución finalizada en **{metrics.duration_seconds:.1f} segundos**.\n"
            f"Umbral mínimo configurado para match IA: **{self._threshold}%**."
        )[:_MAX_DESCRIPTION_CHARS]

        return {
            "title": "Resumen Consolidado del Pipeline",
            "description": description,
            "color": _COLOR_SUMMARY,
            "fields": [
                {
                    "name": "📥 Total Encontradas",
                    "value": f"**{metrics.total_found}**",
                    "inline": True,
                },
                {
                    "name": "♻️ Duplicadas (SQLite)",
                    "value": f"**{metrics.duplicates_skipped}**",
                    "inline": True,
                },
                {
                    "name": "🧠 Evaluadas por IA",
                    "value": f"**{metrics.evaluated_by_ai}**",
                    "inline": True,
                },
                {
                    "name": "🚫 Descartadas por IA",
                    "value": f"**{metrics.discarded_by_ai}**",
                    "inline": True,
                },
                {
                    "name": "✅ Aplicadas Automáticamente",
                    "value": f"**{metrics.auto_applied}**",
                    "inline": True,
                },
                {
                    "name": "🔗 Para Revisión Manual",
                    "value": f"**{metrics.manual_review}**",
                    "inline": True,
                },
            ],
            "footer": {
                "text": f"Modo: {metrics.mode.upper()} | Errores aislados: {metrics.errors_count}"
            },
        }

    def _build_job_embed(self, record: ProcessedJobRecord, color: int) -> dict[str, Any]:
        """Formatea una vacante aprobada en un Embed limpio con hipervínculo directo y CV sugerido."""
        job = record.listing
        ev = record.evaluation
        salary_display = ev.extracted_salary or job.salary_raw or "No especificado"
        suggested_cv = self._format_suggested_cv(ev.job_language)

        # Descripción compacta con enlace directo redundante en Markdown + CV sugerido + motivo IA
        desc_lines = [
            f"🔗 **[Abrir vacante en {job.platform.display_name}]({job.url})**",
            f"📄 **CV Sugerido:** {suggested_cv}",
            f"💬 **Motivo IA:** {ev.reason}",
        ]
        if record.status_notes:
            desc_lines.append(f"📌 **Nota operativa:** {record.status_notes}")

        description = "\n".join(desc_lines)[:_MAX_DESCRIPTION_CHARS]

        return {
            "title": f"{job.title[:210]} — {ev.match_score}% Match",
            "url": job.url,
            "description": description,
            "color": color,
            "fields": [
                {"name": "🏢 Empresa", "value": job.company[:100], "inline": True},
                {"name": "🌐 Plataforma", "value": job.platform.display_name, "inline": True},
                {"name": "🏠 Modalidad", "value": ev.work_mode.value, "inline": True},
                {"name": "📄 CV Sugerido", "value": suggested_cv, "inline": True},
                {"name": "💰 Salario", "value": salary_display[:100], "inline": True},
                {"name": "🎯 Score", "value": f"**{ev.match_score}%** ({ev.job_language})", "inline": True},
            ],
        }

    async def _send_job_section(
        self,
        client: httpx.AsyncClient,
        header_title: str,
        empty_message: str,
        records: list[ProcessedJobRecord],
        color: int,
    ) -> None:
        """Envía una sección completa paginando automáticamente en múltiples mensajes si es necesario."""
        if not records:
            empty_embed: dict[str, Any] = {
                "title": f"{header_title} (0)",
                "description": empty_message[:_MAX_DESCRIPTION_CHARS],
                "color": _COLOR_EMPTY_INFO,
            }
            await self._post_payload(client, content="", embeds=[empty_embed])
            return

        job_embeds = [self._build_job_embed(rec, color=color) for rec in records]
        batches = _chunk_embeds_for_discord(job_embeds)
        total_batches = len(batches)

        for idx, batch in enumerate(batches, start=1):
            page_suffix = f" — Página {idx}/{total_batches}" if total_batches > 1 else ""
            header_text = (
                f"### {header_title} ({len(records)} vacantes){page_suffix}"
                if idx == 1 or total_batches > 1
                else ""
            )
            await self._post_payload(client, content=header_text, embeds=batch)
            # Pausa preventiva entre lotes para no saturar el bucket de 5 req / 2s de Discord Webhooks
            await asyncio.sleep(1.1)

    async def _post_payload(
        self,
        client: httpx.AsyncClient,
        content: str,
        embeds: list[dict[str, Any]],
    ) -> None:
        """Envía un request JSON al Webhook de Discord gestionando códigos 429 (Rate Limit)."""
        payload: dict[str, Any] = {"embeds": embeds[:_MAX_EMBEDS_PER_MESSAGE]}
        if content:
            payload["content"] = content[:2000]

        for attempt in range(1, 4):
            try:
                response = await client.post(self._webhook_url, json=payload)
                if response.status_code in {200, 204}:
                    return

                if response.status_code == 429:
                    retry_after = 2.5
                    try:
                        retry_after = float(response.json().get("retry_after", 2.5)) + 0.5
                    except Exception:
                        pass
                    logger.warning(
                        "Rate limit de Discord alcanzado (HTTP 429). Esperando %.2fs (intento %d/3)...",
                        retry_after,
                        attempt,
                    )
                    await asyncio.sleep(retry_after)
                    continue

                logger.error(
                    "Discord Webhook devolvió HTTP %d: %s",
                    response.status_code,
                    response.text[:300],
                )
                return
            except httpx.HTTPError as exc:
                logger.warning(
                    "Error de red enviando mensaje a Discord (intento %d/3): %s",
                    attempt,
                    exc,
                )
                await asyncio.sleep(2.0 * attempt)
