"""Orquestador principal y CLI del pipeline de búsqueda y postulación de empleo.

Decisiones técnicas:
1. CLI explícito con `argparse` y grupo mutuamente excluyente (`--setup-login`, `--dry-run`, `--run`)
   para impedir ejecuciones ambiguas en tareas programadas de Windows.
2. Priorización por Valor (`match_score DESC`):
   Antes de ejecutar la fase de Auto-Apply en OCCMundial y Computrabajo, todas las vacantes
   aprobadas por Gemini se ordenan de mayor a menor puntaje. Así, el presupuesto diario
   (`MAX_APPLICATIONS_PER_RUN`) se invierte siempre en las mejores oportunidades del día, y
   cualquier excedente pasa limpiamente a `MANUAL_REVIEW` sin perderse.
3. Persistencia Transaccional Inmediata:
   Cada vacante evaluada o postulada se persiste al instante en SQLite (`data/jobs.db`), de modo
   que si el proceso se interrumpe a mitad de camino, jamás se re-aplica a una vacante ya enviada.
4. Compatibilidad Windows Asyncio:
   En Python 3.11+ sobre Windows se conserva el `ProactorEventLoop` predeterminado porque
   Playwright necesita pipes asíncronos de subprocesos que `SelectorEventLoop` no soporta.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime, timezone

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))


def _ensure_virtualenv() -> None:
    """Re-lanza automáticamente dentro de `.venv` si se invocó con el Python global de Windows.

    Evita `ModuleNotFoundError: No module named 'pydantic'` cuando se abre una nueva terminal
    PowerShell/CMD o tarea programada sin haber ejecutado antes `.\\.venv\\Scripts\\Activate.ps1`.
    """
    if sys.prefix != sys.base_prefix or os.environ.get("_JOB_BOT_VENV_ACTIVE") == "1":
        return
    venv_python = _PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
    if venv_python.is_file():
        child_env = {**os.environ, "_JOB_BOT_VENV_ACTIVE": "1"}
        result = subprocess.run(
            [str(venv_python), "-m", "src.main", *sys.argv[1:]],
            cwd=str(_PROJECT_ROOT),
            env=child_env,
            check=False,
        )
        sys.exit(result.returncode)


_ensure_virtualenv()

from src.config import Settings, load_settings, setup_logging
from src.database import JobDatabase
from src.evaluator import EvaluatorAPIError, GeminiJobEvaluator
from src.models import (
    ApplicationStatus,
    EvaluationResult,
    ExecutionMetrics,
    JobListing,
    ProcessedJobRecord,
)
from src.notifier import DiscordNotifier
from src.scrapers.jobspy_scraper import JobSpyPublicScraper
from src.scrapers.local_boards import LocalBoardsManager


def build_arg_parser() -> argparse.ArgumentParser:
    """Define la interfaz de línea de comandos para operación manual o Task Scheduler."""
    parser = argparse.ArgumentParser(
        prog="job-automation-bot",
        description=(
            "Pipeline local híbrido de scraping, evaluación con Gemini 2.5 Flash "
            "y Auto-Apply seguro en Windows."
        ),
    )
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--setup-login",
        action="store_true",
        help=(
            "Abre Chromium visible en data/browser_profile con OCCMundial y Computrabajo "
            "para iniciar sesión manualmente y guardar las cookies."
        ),
    )
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Ejecuta scraping + evaluación Gemini + persistencia DRY_RUN + reporte Discord, "
            "sin hacer clic en postular en ninguna plataforma."
        ),
    )
    mode_group.add_argument(
        "--run",
        action="store_true",
        help=(
            "Ejecuta el flujo productivo completo: Scraping + Evaluación IA + Auto-Apply seguro "
            "en OCC/Computrabajo (hasta MAX_APPLICATIONS_PER_RUN) + Reporte Discord."
        ),
    )
    mode_group.add_argument(
        "--retry-apply",
        action="store_true",
        help=(
            "Toma directamente de data/jobs.db las vacantes ya recolectadas de OCCMundial y "
            "Computrabajo (sin volver a scrapear LinkedIn/Indeed/Glassdoor) e intenta postular."
        ),
    )

    parser.add_argument(
        "--reprocess-dry-run",
        action="store_true",
        default=False,
        help=(
            "Permite volver a procesar vacantes que en una corrida previa solo quedaron con "
            "estado DRY_RUN en SQLite."
        ),
    )
    parser.add_argument(
        "--reprocess-all",
        action="store_true",
        default=False,
        help=(
            "En modo --run, vuelve a evaluar vacantes previas de SQLite (excepto las que ya "
            "fueron enviadas con estado AUTO_APPLIED)."
        ),
    )
    parser.add_argument(
        "--min-score",
        type=int,
        default=None,
        help=(
            "Sobrescribe temporalmente MATCH_SCORE_THRESHOLD para esta corrida (ej. --min-score 60 "
            "para probar Auto-Apply con las vacantes guardadas de Computrabajo/OCC)."
        ),
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        default=False,
        help=(
            "Abre el navegador Chromium de forma visible en pantalla para observar el Auto-Apply "
            "en vivo y evitar bloqueos anti-headless en OCCMundial."
        ),
    )
    parser.add_argument(
        "--local-only",
        action="store_true",
        default=False,
        help=(
            "Omite LinkedIn/Indeed/Glassdoor y ejecuta únicamente OCCMundial + Computrabajo "
            "(ideal para probar extracción y Auto-Apply local rápidamente)."
        ),
    )
    return parser


def _deduplicate_scraped_batch(
    listings: list[JobListing],
    database: JobDatabase,
    reprocess_dry_run: bool,
    promote_approved_dry_run: bool,
    reprocess_all: bool = False,
) -> tuple[list[JobListing], int]:
    """Filtra duplicados tanto dentro del lote en memoria como frente al historial SQLite."""
    unique_candidates: list[JobListing] = []
    seen_hashes: set[str] = set()
    seen_fingerprints: set[str] = set()
    duplicates_count = 0

    for job in listings:
        has_real_company = job.company != "Empresa Confidencial"
        in_memory_dup = job.job_hash in seen_hashes or (
            has_real_company and job.role_fingerprint in seen_fingerprints
        )
        if in_memory_dup:
            duplicates_count += 1
            continue

        if database.is_job_already_processed(
            job,
            reprocess_dry_run=reprocess_dry_run,
            promote_approved_dry_run=promote_approved_dry_run,
            reprocess_all=reprocess_all,
        ):
            duplicates_count += 1
            continue

        seen_hashes.add(job.job_hash)
        if has_real_company:
            seen_fingerprints.add(job.role_fingerprint)
        unique_candidates.append(job)

    return unique_candidates, duplicates_count


async def execute_setup_login(settings: Settings, logger: logging.Logger) -> int:
    """Ejecuta el flujo interactivo `--setup-login` forzando ventana visible."""
    logger.info("Iniciando flujo --setup-login con perfil persistente en: %s", settings.browser_profile_dir)
    async with LocalBoardsManager(settings=settings, force_headed=True) as boards_manager:
        await boards_manager.run_interactive_login_setup()
    logger.info("Configuración de sesión completada. Ya puedes ejecutar `--dry-run` o `--run`.")
    return 0


async def execute_retry_apply(
    settings: Settings,
    logger: logging.Logger,
    min_score_override: int | None,
    force_headed: bool,
) -> int:
    """Reintenta el Auto-Apply directamente sobre las vacantes de OCC/Computrabajo ya guardadas en SQLite."""
    settings.validate_runtime_credentials()
    effective_min_score = (
        min_score_override if min_score_override is not None else settings.match_score_threshold
    )

    database = JobDatabase(settings.sqlite_db_path)
    evaluator = GeminiJobEvaluator(settings)
    notifier = DiscordNotifier(settings)
    metrics = ExecutionMetrics(mode="retry-apply")

    all_local = database.list_all_local_board_jobs(limit=30)
    logger.info(
        "=== HISTORIAL LOCAL EN SQLITE (OCCMundial + Computrabajo: %d registradas) ===",
        len(all_local),
    )
    for idx, row in enumerate(all_local, start=1):
        logger.info(
            "  %2d. [%s] %3d%% | %-13s | %s @ %s",
            idx,
            str(row["platform"]).upper(),
            int(row["match_score"]),
            str(row["status"]),
            row["title"],
            row["company"],
        )

    candidates = database.get_retryable_local_candidates(
        min_score=effective_min_score,
        limit=settings.max_applications_per_run * 2,
    )
    metrics.total_found = len(candidates)

    if not candidates:
        logger.warning(
            "No hay vacantes pendientes de OCC/Computrabajo en SQLite con score >= %d%%. "
            "Tip: prueba pasando `--min-score 50` (ej. `python -m src.main --retry-apply --min-score 50 --headed`) "
            "para probar el Auto-Apply con las ofertas locales guardadas arriba.",
            effective_min_score,
        )
        return 0

    logger.info(
        "=== INICIANDO RETRY-APPLY SOBRE %d VACANTES LOCALES (Score >= %d%% | Headed=%s) ===",
        len(candidates),
        effective_min_score,
        force_headed,
    )

    processed_records: list[ProcessedJobRecord] = []
    applications_sent = 0

    async with LocalBoardsManager(settings=settings, force_headed=force_headed) as local_boards:
        for rec in candidates:
            # Respetar lista de empresas bloqueadas actual
            if evaluator.fast_local_reject(rec.listing) is not None and (
                evaluator._check_excluded_company(rec.listing) is not None
            ):
                continue

            if applications_sent >= settings.max_applications_per_run:
                rec.status = ApplicationStatus.MANUAL_REVIEW
                rec.status_notes = (
                    f"Límite por ejecución alcanzado ({settings.max_applications_per_run})."
                )
                processed_records.append(rec)
                metrics.manual_review += 1
                continue

            final_status, status_note = await local_boards.safe_auto_apply(
                job=rec.listing,
                job_language=rec.evaluation.job_language,
                evaluator=evaluator,
            )
            rec.status = final_status
            rec.status_notes = status_note

            if final_status == ApplicationStatus.AUTO_APPLIED:
                rec.applied_at = datetime.now(timezone.utc)
                applications_sent += 1
                metrics.auto_applied += 1
            else:
                metrics.manual_review += 1

            database.save_processed_job(rec)
            processed_records.append(rec)

    metrics.finished_at = datetime.now(timezone.utc)
    logger.info(
        "=== RETRY-APPLY FINALIZADO en %.1fs | Candidatas=%d | Auto-Applied=%d | Manual=%d ===",
        metrics.duration_seconds,
        metrics.total_found,
        metrics.auto_applied,
        metrics.manual_review,
    )
    await notifier.send_execution_report(metrics=metrics, processed_records=processed_records)
    return 0


async def execute_pipeline(
    settings: Settings,
    logger: logging.Logger,
    dry_run: bool,
    reprocess_dry_run: bool,
    reprocess_all: bool = False,
    force_headed: bool = False,
    local_only: bool = False,
) -> int:
    """Orquesta de extremo a extremo el scraping, evaluación Gemini, auto-apply y reporte."""
    settings.validate_runtime_credentials()

    mode_label = "dry-run" if dry_run else "run"
    metrics = ExecutionMetrics(mode=mode_label)
    database = JobDatabase(settings.sqlite_db_path)
    evaluator = GeminiJobEvaluator(settings)
    notifier = DiscordNotifier(settings)
    jobspy_scraper = JobSpyPublicScraper(settings)

    processed_records: list[ProcessedJobRecord] = []

    logger.info(
        "=== INICIANDO PIPELINE [%s] | Roles: %s | Umbral IA: %d%% | Máx Auto-Apply: %d ===",
        mode_label.upper(),
        ", ".join(settings.target_roles),
        settings.match_score_threshold,
        settings.max_applications_per_run,
    )

    # 1. Fase de Scraping Híbrido (JobSpy público opcional + Playwright OCC/Computrabajo)
    all_scraped: list[JobListing] = []
    if not local_only:
        try:
            public_jobs = await jobspy_scraper.scrape_all()
            all_scraped.extend(public_jobs)
        except Exception as exc:
            metrics.errors_count += 1
            logger.exception("Error no controlado en módulo JobSpy: %s", exc)
    else:
        logger.info("[Modo --local-only] Omitiendo LinkedIn/Indeed/Glassdoor para enfocar en OCC + Computrabajo.")

    async with LocalBoardsManager(settings=settings, force_headed=force_headed) as local_boards:
        try:
            local_jobs = await local_boards.scrape_all_boards()
            all_scraped.extend(local_jobs)
        except Exception as exc:
            metrics.errors_count += 1
            logger.exception("Error general durante scraping en portales locales: %s", exc)

        metrics.total_found = len(all_scraped)

        # 2. Deduplicación contra memoria e historial SQLite
        # En modo `--run` promovemos automáticamente vacantes aprobadas en `--dry-run` previo
        candidates, skipped_dups = _deduplicate_scraped_batch(
            listings=all_scraped,
            database=database,
            reprocess_dry_run=reprocess_dry_run,
            promote_approved_dry_run=(not dry_run),
            reprocess_all=reprocess_all,
        )
        metrics.duplicates_skipped = skipped_dups
        logger.info(
            "Resumen post-deduplicación: %d encontradas | %d duplicadas omitidas | %d nuevas a evaluar.",
            metrics.total_found,
            metrics.duplicates_skipped,
            len(candidates),
        )

        # 3. Evaluación con Gemini (Structured Outputs)
        approved_queue: list[ProcessedJobRecord] = []

        for idx, job in enumerate(candidates, start=1):
            # Primero evaluamos pre-filtros locales ($0 tokens: empresas bloqueadas como BairesDev,
            # horarios de lunes a sábado o exclusiones nuevas) incluso antes de leer caché SQLite.
            instant_reject = evaluator.fast_local_reject(job)
            if instant_reject is not None:
                evaluation = instant_reject
            else:
                cached_eval = (
                    database.get_cached_dry_run_evaluation(job)
                    if (not dry_run and not reprocess_dry_run)
                    else None
                )
                if cached_eval is not None:
                    logger.info(
                        "[Caché SQLite $0 %d/%d] Reutilizando evaluación previa (%d%%) para '%s' @ %s.",
                        idx,
                        len(candidates),
                        cached_eval.match_score,
                        job.title,
                        job.company,
                    )
                    evaluation = cached_eval
                else:
                    logger.info(
                        "[Evaluación %d/%d] Analizando '%s' @ %s (%s)...",
                        idx,
                        len(candidates),
                        job.title,
                        job.company,
                        job.platform.display_name,
                    )
                    try:
                        evaluation = await evaluator.evaluate_job(job)
                        metrics.evaluated_by_ai += 1
                    except EvaluatorAPIError as api_exc:
                        metrics.errors_count += 1
                        failed_record = ProcessedJobRecord(
                            listing=job,
                            evaluation=EvaluationResult(
                                match_score=0,
                                should_apply=False,
                                reason=f"No evaluada por fallo en API Gemini: {str(api_exc)[:100]}",
                                extracted_salary=job.salary_raw,
                            ),
                            status=ApplicationStatus.FAILED,
                            status_notes="Error de API Gemini; quedará elegible para reintento en la próxima corrida.",
                        )
                        database.save_processed_job(failed_record)
                        continue

            is_approved = (
                evaluation.should_apply
                and evaluation.match_score >= settings.match_score_threshold
            )

            if dry_run:
                # Requerimiento estricto: en --dry-run todo registro nuevo queda con estado DRY_RUN en SQLite
                note = (
                    "Simulación DRY_RUN (Candidata aprobada por IA; sin clic en postular)."
                    if is_approved
                    else "Simulación DRY_RUN (Descartada por IA)."
                )
                record = ProcessedJobRecord(
                    listing=job,
                    evaluation=evaluation,
                    status=ApplicationStatus.DRY_RUN,
                    status_notes=note,
                )
                database.save_processed_job(record)
                processed_records.append(record)
                if is_approved:
                    metrics.manual_review += 1
                else:
                    metrics.discarded_by_ai += 1
                continue

            if not is_approved:
                discard_record = ProcessedJobRecord(
                    listing=job,
                    evaluation=evaluation,
                    status=ApplicationStatus.DISCARDED,
                    status_notes="Debajo del umbral o descartada por criterios del perfil.",
                )
                database.save_processed_job(discard_record)
                processed_records.append(discard_record)
                metrics.discarded_by_ai += 1
                continue

            # Vacante aprobada en modo --run: encolamos para priorizar por match_score antes de postular
            approved_queue.append(
                ProcessedJobRecord(
                    listing=job,
                    evaluation=evaluation,
                    status=ApplicationStatus.MANUAL_REVIEW,
                )
            )

        # 4. Fase de Decisión Híbrida y Auto-Apply Seguro (solo en modo --run)
        if not dry_run and approved_queue:
            approved_queue.sort(key=lambda r: r.evaluation.match_score, reverse=True)
            applications_sent = 0

            for candidate_rec in approved_queue:
                platform = candidate_rec.listing.platform

                # Caso A: LinkedIn, Indeed, Glassdoor -> Siempre Revisión Manual (Solo Scraping)
                if not platform.supports_auto_apply:
                    candidate_rec.status = ApplicationStatus.MANUAL_REVIEW
                    candidate_rec.status_notes = (
                        f"Solo scraping habilitado en {platform.display_name}; postular manualmente."
                    )
                    database.save_processed_job(candidate_rec)
                    processed_records.append(candidate_rec)
                    metrics.manual_review += 1
                    continue

                # Caso B: OCCMundial / Computrabajo pero ya alcanzamos MAX_APPLICATIONS_PER_RUN
                if applications_sent >= settings.max_applications_per_run:
                    candidate_rec.status = ApplicationStatus.MANUAL_REVIEW
                    candidate_rec.status_notes = (
                        f"Límite por ejecución alcanzado ({settings.max_applications_per_run}); "
                        "enviada a revisión manual."
                    )
                    database.save_processed_job(candidate_rec)
                    processed_records.append(candidate_rec)
                    metrics.manual_review += 1
                    continue

                # Caso C: OCCMundial / Computrabajo elegible para Auto-Apply seguro (con CV e IA para preguntas filtro)
                final_status, status_note = await local_boards.safe_auto_apply(
                    job=candidate_rec.listing,
                    job_language=candidate_rec.evaluation.job_language,
                    evaluator=evaluator,
                )
                candidate_rec.status = final_status
                candidate_rec.status_notes = status_note

                if final_status == ApplicationStatus.AUTO_APPLIED:
                    candidate_rec.applied_at = datetime.now(timezone.utc)
                    applications_sent += 1
                    metrics.auto_applied += 1
                else:
                    metrics.manual_review += 1

                database.save_processed_job(candidate_rec)
                processed_records.append(candidate_rec)

    # 5. Cierre de métricas y envío de notificación consolidada a Discord
    metrics.finished_at = datetime.now(timezone.utc)
    logger.info(
        "=== EJECUCIÓN FINALIZADA en %.1fs | Encontradas=%d | Evaluadas=%d | "
        "Descartadas=%d | Auto-Applied=%d | Manual=%d ===",
        metrics.duration_seconds,
        metrics.total_found,
        metrics.evaluated_by_ai,
        metrics.discarded_by_ai,
        metrics.auto_applied,
        metrics.manual_review,
    )

    try:
        await notifier.send_execution_report(metrics=metrics, processed_records=processed_records)
    except Exception as notify_exc:
        metrics.errors_count += 1
        logger.exception("Fallo enviando notificación final a Discord: %s", notify_exc)

    return 0


async def async_main(argv: list[str] | None = None) -> int:
    """Punto de entrada asíncrono principal."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    settings = load_settings()
    if args.min_score is not None:
        settings.match_score_threshold = max(0, min(100, args.min_score))
    logger = setup_logging(settings)

    try:
        if args.setup_login:
            return await execute_setup_login(settings=settings, logger=logger)
        if args.retry_apply:
            return await execute_retry_apply(
                settings=settings,
                logger=logger,
                min_score_override=args.min_score,
                force_headed=bool(args.headed),
            )
        return await execute_pipeline(
            settings=settings,
            logger=logger,
            dry_run=bool(args.dry_run),
            reprocess_dry_run=bool(args.reprocess_dry_run),
            reprocess_all=bool(args.reprocess_all),
            force_headed=bool(args.headed),
            local_only=bool(args.local_only),
        )
    except ValueError as config_err:
        logger.error("%s", config_err)
        return 2
    except KeyboardInterrupt:
        logger.warning("Ejecución interrumpida manualmente por el usuario (Ctrl+C).")
        return 130
    except Exception as fatal_exc:
        logger.exception("Fallo crítico no recuperable en el orquestador: %s", fatal_exc)
        return 1


def main() -> None:
    """Wrapper síncrono invocado por `python -m src.main`."""
    exit_code = asyncio.run(async_main())
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
