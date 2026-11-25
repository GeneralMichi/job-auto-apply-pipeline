"""Capa de persistencia SQLite explícita para deduplicación y auditoría de estados.

Decisiones técnicas:
1. Se usa `sqlite3` de la librería estándar sin ORM pesado para minimizar dependencias,
   arranque en frío instantáneo y control total sobre el plan de consultas.
2. Cero `SELECT *`: todas las lecturas enumeran explícitamente las columnas requeridas,
   protegiendo el código frente a futuras migraciones o cambios de orden de columnas.
3. Se activa `PRAGMA journal_mode=WAL` para lecturas concurrentes sin bloqueos (útil si el
   usuario inspecciona `data/jobs.db` en DBeaver/DB Browser mientras el bot corre).
4. Doble estrategia de deduplicación:
   - Exacta por `job_hash` (plataforma + ID externo o URL canónica limpia).
   - Semántica reciente por `role_fingerprint` (`empresa|título`) para no evaluar ni postular
     dos veces a la misma oferta republicada en otra plataforma o con distinto enlace.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.models import (
    ApplicationStatus,
    EvaluationResult,
    JobListing,
    JobPlatform,
    ProcessedJobRecord,
    WorkMode,
)

logger = logging.getLogger("job_bot.database")

_CREATE_JOBS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS jobs_history (
    job_hash TEXT PRIMARY KEY,
    role_fingerprint TEXT NOT NULL,
    platform TEXT NOT NULL,
    external_id TEXT,
    title TEXT NOT NULL,
    company TEXT NOT NULL,
    location TEXT NOT NULL,
    url TEXT NOT NULL,
    work_mode TEXT NOT NULL,
    job_language TEXT NOT NULL DEFAULT 'ES',
    extracted_salary TEXT,
    match_score INTEGER NOT NULL,
    should_apply INTEGER NOT NULL CHECK (should_apply IN (0, 1)),
    reason TEXT NOT NULL,
    status TEXT NOT NULL,
    status_notes TEXT,
    scraped_at TEXT NOT NULL,
    evaluated_at TEXT NOT NULL,
    applied_at TEXT
);
"""

_CREATE_INDEXES_SQL: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_jobs_role_fingerprint ON jobs_history (role_fingerprint);",
    "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs_history (status);",
    "CREATE INDEX IF NOT EXISTS idx_jobs_evaluated_at ON jobs_history (evaluated_at);",
)


class JobDatabase:
    """Repositorio transaccional sobre SQLite para historial de vacantes y postulaciones."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        """Gestiona conexiones atómicas con WAL habilitado y cierre garantizado."""
        conn = sqlite3.connect(str(self._db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        """Crea tablas, columnas de migración e índices de manera idempotente al arrancar."""
        with self._connection() as conn:
            conn.execute(_CREATE_JOBS_TABLE_SQL)
            existing_cols = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(jobs_history);").fetchall()
            }
            if "job_language" not in existing_cols:
                conn.execute(
                    "ALTER TABLE jobs_history ADD COLUMN job_language TEXT NOT NULL DEFAULT 'ES';"
                )
            # Limpiar entradas residuales de filtros salariales de la primera prueba de OCC
            conn.execute(
                """
                DELETE FROM jobs_history
                WHERE platform = 'occ'
                  AND match_score = 0
                  AND (title LIKE '%Empleos%' OR title LIKE '%Empresa verificada%');
                """
            )
            for idx_sql in _CREATE_INDEXES_SQL:
                conn.execute(idx_sql)
        logger.debug("Esquema SQLite verificado en: %s", self._db_path)

    def is_job_already_processed(
        self,
        job: JobListing,
        reprocess_dry_run: bool = False,
        promote_approved_dry_run: bool = False,
        reprocess_all: bool = False,
    ) -> bool:
        """Determina si una vacante ya fue procesada previamente en SQLite.

        Args:
            job: Vacante candidata recién recolectada.
            reprocess_dry_run: Si es True, ignora todos los registros con estado `DRY_RUN`.
            promote_approved_dry_run: Si es True (activo automáticamente en `--run`), permite
                procesar vacantes que en una prueba previa quedaron como `DRY_RUN` aprobadas.
            reprocess_all: Si es True, permite re-evaluar todo el historial EXCEPTO aquellas
                vacantes que ya tienen `status = 'AUTO_APPLIED'`.
        """
        if reprocess_all:
            sql_applied = """
                SELECT job_hash
                FROM jobs_history
                WHERE (job_hash = ? OR (company != 'Empresa Confidencial' AND role_fingerprint = ?))
                  AND status = ?
                LIMIT 1;
            """
            with self._connection() as conn:
                row = conn.execute(
                    sql_applied,
                    (job.job_hash, job.role_fingerprint, ApplicationStatus.AUTO_APPLIED.value),
                ).fetchone()
                return row is not None

        reprocess_all_flag = 1 if reprocess_dry_run else 0
        promote_approved_flag = 1 if promote_approved_dry_run else 0

        query_by_hash = """
            SELECT job_hash, status
            FROM jobs_history
            WHERE job_hash = ?
              AND status != ?
              AND reason NOT LIKE 'No evaluada por fallo en API Gemini%'
              AND COALESCE(status_notes, '') NOT LIKE 'Estado post-clic ambiguo%'
              AND NOT (? = 1 AND status = ?)
              AND NOT (? = 1 AND status = ? AND should_apply = 1)
            LIMIT 1;
        """

        query_by_fingerprint = """
            SELECT job_hash, status
            FROM jobs_history
            WHERE role_fingerprint = ?
              AND company != 'Empresa Confidencial'
              AND status != ?
              AND reason NOT LIKE 'No evaluada por fallo en API Gemini%'
              AND COALESCE(status_notes, '') NOT LIKE 'Estado post-clic ambiguo%'
              AND NOT (? = 1 AND status = ?)
              AND NOT (? = 1 AND status = ? AND should_apply = 1)
            LIMIT 1;
        """

        common_tail = (
            ApplicationStatus.FAILED.value,
            reprocess_all_flag,
            ApplicationStatus.DRY_RUN.value,
            promote_approved_flag,
            ApplicationStatus.DRY_RUN.value,
        )

        with self._connection() as conn:
            row_hash = conn.execute(
                query_by_hash,
                (job.job_hash, *common_tail),
            ).fetchone()
            if row_hash is not None:
                return True

            row_fp = conn.execute(
                query_by_fingerprint,
                (job.role_fingerprint, *common_tail),
            ).fetchone()
            return row_fp is not None

    def get_cached_dry_run_evaluation(self, job: JobListing) -> EvaluationResult | None:
        """Recupera la evaluación IA ya calculada en un `DRY_RUN` previo para ahorrar 100% de tokens."""
        sql = """
            SELECT
                match_score,
                should_apply,
                reason,
                extracted_salary,
                work_mode,
                job_language
            FROM jobs_history
            WHERE (job_hash = ? OR (company != 'Empresa Confidencial' AND role_fingerprint = ?))
              AND status = ?
              AND reason NOT LIKE 'No evaluada por fallo en API Gemini%'
            ORDER BY evaluated_at DESC
            LIMIT 1;
        """
        with self._connection() as conn:
            row = conn.execute(
                sql,
                (job.job_hash, job.role_fingerprint, ApplicationStatus.DRY_RUN.value),
            ).fetchone()
            if row is None:
                return None

            try:
                mode = WorkMode(str(row["work_mode"]))
            except ValueError:
                mode = WorkMode.UNSPECIFIED

            return EvaluationResult(
                match_score=int(row["match_score"]),
                should_apply=bool(row["should_apply"]),
                reason=str(row["reason"]),
                extracted_salary=row["extracted_salary"],
                work_mode=mode,
                job_language="EN" if str(row["job_language"]).upper() == "EN" else "ES",
            )

    def save_processed_job(self, record: ProcessedJobRecord) -> None:
        """Inserta o actualiza el estado y evaluación de una vacante procesada."""
        upsert_sql = """
            INSERT INTO jobs_history (
                job_hash,
                role_fingerprint,
                platform,
                external_id,
                title,
                company,
                location,
                url,
                work_mode,
                job_language,
                extracted_salary,
                match_score,
                should_apply,
                reason,
                status,
                status_notes,
                scraped_at,
                evaluated_at,
                applied_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_hash) DO UPDATE SET
                work_mode = excluded.work_mode,
                job_language = excluded.job_language,
                extracted_salary = excluded.extracted_salary,
                match_score = excluded.match_score,
                should_apply = excluded.should_apply,
                reason = excluded.reason,
                status = excluded.status,
                status_notes = excluded.status_notes,
                evaluated_at = excluded.evaluated_at,
                applied_at = COALESCE(excluded.applied_at, jobs_history.applied_at);
        """

        listing = record.listing
        evaluation = record.evaluation
        params = (
            listing.job_hash,
            listing.role_fingerprint,
            listing.platform.value,
            listing.external_id,
            listing.title,
            listing.company,
            listing.location,
            listing.url,
            evaluation.work_mode.value,
            evaluation.job_language,
            evaluation.extracted_salary or listing.salary_raw,
            evaluation.match_score,
            1 if evaluation.should_apply else 0,
            evaluation.reason,
            record.status.value,
            record.status_notes,
            listing.scraped_at.isoformat(),
            record.evaluated_at.isoformat(),
            record.applied_at.isoformat() if record.applied_at else None,
        )

        with self._connection() as conn:
            conn.execute(upsert_sql, params)

    def count_auto_applied_today_utc(self) -> int:
        """Cuenta cuántas postulaciones automáticas exitosas se han registrado en el día UTC actual."""
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        sql = """
            SELECT COUNT(job_hash) AS total_today
            FROM jobs_history
            WHERE status = ?
              AND applied_at LIKE ?;
        """
        with self._connection() as conn:
            row = conn.execute(
                sql,
                (ApplicationStatus.AUTO_APPLIED.value, f"{today_prefix}%"),
            ).fetchone()
            return int(row["total_today"]) if row else 0

    def list_jobs_by_status(
        self,
        status: ApplicationStatus,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Consulta explícita de vacantes filtradas por estado para diagnóstico o auditoría."""
        sql = """
            SELECT
                job_hash,
                platform,
                title,
                company,
                location,
                url,
                work_mode,
                job_language,
                extracted_salary,
                match_score,
                reason,
                status,
                status_notes,
                evaluated_at,
                applied_at
            FROM jobs_history
            WHERE status = ?
            ORDER BY evaluated_at DESC
            LIMIT ?;
        """
        with self._connection() as conn:
            rows = conn.execute(sql, (status.value, limit)).fetchall()
            return [dict(row) for row in rows]

    def list_all_local_board_jobs(self, limit: int = 40) -> list[dict[str, Any]]:
        """Devuelve un resumen explícito de todas las vacantes de OCC y Computrabajo en SQLite."""
        sql = """
            SELECT
                platform,
                title,
                company,
                match_score,
                should_apply,
                status,
                reason,
                url
            FROM jobs_history
            WHERE platform IN (?, ?)
            ORDER BY match_score DESC, evaluated_at DESC
            LIMIT ?;
        """
        with self._connection() as conn:
            rows = conn.execute(
                sql,
                (JobPlatform.OCC.value, JobPlatform.COMPUTRABAJO.value, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_retryable_local_candidates(
        self,
        min_score: int,
        limit: int = 25,
    ) -> list[ProcessedJobRecord]:
        """Recupera vacantes ya guardadas de OCC y Computrabajo pendientes de Auto-Apply."""
        sql = """
            SELECT
                job_hash,
                role_fingerprint,
                platform,
                external_id,
                title,
                company,
                location,
                url,
                work_mode,
                job_language,
                extracted_salary,
                match_score,
                should_apply,
                reason,
                status,
                status_notes,
                scraped_at,
                evaluated_at
            FROM jobs_history
            WHERE platform IN (?, ?)
              AND status != ?
              AND match_score >= ?
            ORDER BY match_score DESC, evaluated_at DESC
            LIMIT ?;
        """
        with self._connection() as conn:
            rows = conn.execute(
                sql,
                (
                    JobPlatform.OCC.value,
                    JobPlatform.COMPUTRABAJO.value,
                    ApplicationStatus.AUTO_APPLIED.value,
                    min_score,
                    limit,
                ),
            ).fetchall()

        records: list[ProcessedJobRecord] = []
        for row in rows:
            try:
                platform = JobPlatform(str(row["platform"]))
            except ValueError:
                continue
            try:
                mode = WorkMode(str(row["work_mode"]))
            except ValueError:
                mode = WorkMode.UNSPECIFIED

            listing = JobListing(
                platform=platform,
                external_id=row["external_id"],
                title=str(row["title"]),
                company=str(row["company"]),
                location=str(row["location"]),
                url=str(row["url"]),
                description="",
                salary_raw=row["extracted_salary"],
                job_hash=str(row["job_hash"]),
                role_fingerprint=str(row["role_fingerprint"]),
            )
            evaluation = EvaluationResult(
                match_score=int(row["match_score"]),
                should_apply=True,
                reason=str(row["reason"]),
                extracted_salary=row["extracted_salary"],
                work_mode=mode,
                job_language="EN" if str(row["job_language"]).upper() == "EN" else "ES",
            )
            records.append(
                ProcessedJobRecord(
                    listing=listing,
                    evaluation=evaluation,
                    status=ApplicationStatus.MANUAL_REVIEW,
                    status_notes=row["status_notes"],
                )
            )
        return records
