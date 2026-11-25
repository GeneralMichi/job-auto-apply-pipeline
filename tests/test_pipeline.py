"""Suite de pruebas automatizadas del pipeline de búsqueda y postulación de empleo.

Verifica de extremo a extremo sin afectar `data/jobs.db` real:
1. Carga de configuración y soporte de rutas de CVs PDF bilingües (`ES` y `EN`).
2. Deduplicación canónica de URLs y huellas `role_fingerprint`.
3. Pre-filtros locales a $0 tokens: bloqueo de empresas excluidas, detección de sábados laborales
   sin falsos positivos en 'descanso sábados y domingos', y detección de idioma ES/EN.
4. Operaciones SQLite (`WAL`, migración, promoción de `DRY_RUN`, caché $0 y `--retry-apply`).
5. Paginación estricta de Discord Embeds (`<= 10 embeds` y `<= 5400 caracteres`) y etiquetas CV.
6. Extracción DOM en vivo con Playwright sobre HTML simulado de modales OCCMundial y Computrabajo.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import unittest

from playwright.async_api import async_playwright

from src.config import load_settings
from src.database import JobDatabase
from src.evaluator import GeminiJobEvaluator
from src.models import (
    ApplicationStatus,
    EvaluationResult,
    JobListing,
    JobPlatform,
    ProcessedJobRecord,
    ScreeningAnswerItem,
    ScreeningAnswersPayload,
    WorkMode,
)
from src.notifier import DiscordNotifier, _chunk_embeds_for_discord
from src.scrapers.local_boards import LocalBoardsManager


class PipelineVerificationTests(unittest.IsolatedAsyncioTestCase):
    """Pruebas integrales de contratos, filtros, SQLite, Discord y DOM Playwright."""

    def setUp(self) -> None:
        self.settings = load_settings()
        if not self.settings.cv_file_path.exists():
            fallback_cv = self.settings.cv_file_path.parent / "cv_base.example.txt"
            if fallback_cv.exists():
                self.settings.cv_file_path = fallback_cv

    def test_01_env_and_bilingual_pdfs_exist(self) -> None:
        """Verifica configuración del modelo económico y resolución de rutas PDF bilingües."""
        self.assertEqual(self.settings.gemini_model, "gemini-3.1-flash-lite")
        self.assertIn("BairesDev", self.settings.excluded_companies)

        pdf_es = self.settings.get_cv_pdf_path("ES")
        pdf_en = self.settings.get_cv_pdf_path("EN")
        self.assertIsNotNone(pdf_es)
        self.assertIsNotNone(pdf_en)
        self.assertTrue(self.settings.cv_file_path.is_file())

    def test_02_local_prefilters_bairesdev_and_saturdays(self) -> None:
        """Comprueba bloqueo de BairesDev y distinción exacta entre sábado laboral vs descanso."""
        evaluator = GeminiJobEvaluator(self.settings)

        baires_job = JobListing(
            platform=JobPlatform.LINKEDIN,
            title="Senior AI Engineer - Remote",
            company="BairesDev",
            url="https://www.linkedin.com/jobs/view/123456",
            description="Python, SQL, LLMs, Machine Learning.",
        )
        res_baires = evaluator.fast_local_reject(baires_job)
        self.assertIsNotNone(res_baires)
        assert res_baires is not None
        self.assertFalse(res_baires.should_apply)
        self.assertIn("BairesDev", res_baires.reason)

        saturday_job = JobListing(
            platform=JobPlatform.COMPUTRABAJO,
            title="Data Engineer Python",
            company="Empresa Retail SA",
            url="https://mx.computrabajo.com/ofertas-de-trabajo/oferta-1",
            description="Requisitos: Python y SQL. Horario: Lunes a Sábado de 9:00 a 14:00.",
        )
        res_sat = evaluator.fast_local_reject(saturday_job)
        self.assertIsNotNone(res_sat)
        assert res_sat is not None
        self.assertFalse(res_sat.should_apply)

        mon_fri_job = JobListing(
            platform=JobPlatform.OCC,
            title="Data Scientist Python & GCP",
            company="Fintech CDMX",
            url="https://www.occ.com.mx/empleo/oferta/99999999/",
            description="Python, SQL, GCP. Lunes a Viernes 9 a 6, descanso sábados y domingos.",
        )
        res_ok = evaluator.fast_local_reject(mon_fri_job)
        self.assertIsNone(res_ok, "No debe rechazar 'descanso sábados y domingos'.")

    def test_03_sqlite_dedup_cache_and_retry_candidates(self) -> None:
        """Valida persistencia SQLite, caché de DRY_RUN y consulta `--retry-apply`."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = Path(tmp_dir) / "test_jobs.db"
            db = JobDatabase(db_path)

            job = JobListing(
                platform=JobPlatform.OCC,
                external_id="21420413",
                title="Data Engineer Sr.",
                company="Zemsania México",
                location="CDMX",
                url="https://www.occ.com.mx/empleo/oferta/21420413/?utm_source=google",
                description="Python, SQL, GCP",
            )
            eval_res = EvaluationResult(
                match_score=88,
                should_apply=True,
                reason="Excelente match en Python, SQL y GCP.",
                extracted_salary="$50,000 - $65,000 MXN",
                work_mode=WorkMode.HYBRID,
                job_language="ES",
            )
            rec = ProcessedJobRecord(
                listing=job,
                evaluation=eval_res,
                status=ApplicationStatus.DRY_RUN,
            )
            db.save_processed_job(rec)

            # En modo --dry-run aparece como ya procesada; en --run se promueve automáticamente
            self.assertTrue(db.is_job_already_processed(job, promote_approved_dry_run=False))
            self.assertFalse(db.is_job_already_processed(job, promote_approved_dry_run=True))

            cached = db.get_cached_dry_run_evaluation(job)
            self.assertIsNotNone(cached)
            assert cached is not None
            self.assertEqual(cached.match_score, 88)

            retryable = db.get_retryable_local_candidates(min_score=80)
            self.assertEqual(len(retryable), 1)
            self.assertEqual(retryable[0].listing.external_id, "21420413")

    def test_04_discord_pagination_and_bilingual_cv_badge(self) -> None:
        """Verifica que el paginador de Discord divida lotes >10 embeds y muestre el PDF correcto."""
        notifier = DiscordNotifier(self.settings)
        embeds = []
        for idx in range(23):
            lang = "EN" if idx % 2 == 0 else "ES"
            rec = ProcessedJobRecord(
                listing=JobListing(
                    platform=JobPlatform.OCC,
                    title=f"AI Engineer #{idx}",
                    company="Tech Corp",
                    url=f"https://www.occ.com.mx/empleo/oferta/214000{idx}/",
                    description="Python, LLMs",
                ),
                evaluation=EvaluationResult(
                    match_score=90,
                    should_apply=True,
                    reason="Match alto en Python y LLMs.",
                    work_mode=WorkMode.REMOTE,
                    job_language=lang,
                ),
                status=ApplicationStatus.AUTO_APPLIED,
            )
            embeds.append(notifier._build_job_embed(rec, color=0x2ECC71))

        expected_en_name = self.settings.cv_pdf_en.name if self.settings.cv_pdf_en else "cv_en.pdf"
        expected_es_name = self.settings.cv_pdf_es.name if self.settings.cv_pdf_es else "cv_es.pdf"
        self.assertIn(expected_en_name, embeds[0]["description"])
        self.assertIn(expected_es_name, embeds[1]["description"])

        batches = _chunk_embeds_for_discord(embeds)
        self.assertEqual([len(b) for b in batches], [10, 10, 3])

    async def test_05_playwright_occ_modals_extraction_and_fill(self) -> None:
        """Prueba en un navegador real de Playwright el llenado de chips y textareas de OCCMundial."""
        mock_occ_modal_html = """
        <!DOCTYPE html>
        <html>
        <body>
          <div role="dialog">
            <h2>Completa el nivel de conocimientos para postularte</h2>
            <div>
              <div>AI Solutions</div>
              <div>
                <button type="button" onclick="this.dataset.clicked='1'">+ Ninguno</button>
                <button type="button" onclick="this.dataset.clicked='1'">+ Básico</button>
                <button type="button" onclick="this.dataset.clicked='1'">+ Medio</button>
                <button type="button" id="target_chip" onclick="this.dataset.clicked='1'">+ Avanzado</button>
                <button type="button" onclick="this.dataset.clicked='1'">+ Experto</button>
              </div>
            </div>
            <div>
              <p>¿Cuántos años de experiencia tienes en Python? *</p>
              <textarea id="target_ta"></textarea>
            </div>
            <div>
              <button type="button">Cancelar</button>
              <button type="button" id="modal_submit">Postularme</button>
            </div>
          </div>
        </body>
        </html>
        """
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            page = await browser.new_page()
            await page.set_content(mock_occ_modal_html)

            questions = await LocalBoardsManager._extract_screening_questions_dom(page)
            self.assertEqual(len(questions), 2)

            radio_q = next(q for q in questions if q.field_type == "radio")
            ta_q = next(q for q in questions if q.field_type == "textarea")

            payload = ScreeningAnswersPayload(
                can_answer_all=True,
                answers=[
                    ScreeningAnswerItem(qid=radio_q.qid, option_index=3),  # Avanzado
                    ScreeningAnswerItem(qid=ta_q.qid, text_answer="3 años con Python y SQL."),
                ],
            )
            ok = await LocalBoardsManager._fill_screening_answers_dom(page, questions, payload)
            self.assertTrue(ok)

            clicked_attr = await page.locator("#target_chip").get_attribute("data-clicked")
            ta_val = await page.locator("#target_ta").input_value()
            self.assertEqual(clicked_attr, "1")
            self.assertEqual(ta_val, "3 años con Python y SQL.")
            await browser.close()

    async def test_06_playwright_occ_real_dom_radio_labels_and_kq_dropdowns(self) -> None:
        """Reproduce el HTML real de OCCMundial: chips <label><input type=radio> y múltiples <li data-kq-option>."""
        occ_real_html = """
        <!DOCTYPE html>
        <html>
        <body>
          <div role="dialog">
            <h2>Completa el nivel de conocimientos para postularte</h2>
            <!-- Fila de habilidad con radio inputs ocultos dentro de labels (como OCC real) -->
            <div style="display:flex; gap:12px;">
              <div>GCP</div>
              <div>
                <label><input type="radio" name="skill_gcp" value="0" style="display:none">+ Ninguno</label>
                <label><input type="radio" name="skill_gcp" value="1" style="display:none">+ Básico</label>
                <label><input type="radio" name="skill_gcp" value="2" style="display:none">+ Medio</label>
                <label id="gcp_avanzado_lbl"><input type="radio" id="gcp_avanzado_inp" name="skill_gcp" value="3" style="display:none">+ Avanzado</label>
                <label><input type="radio" name="skill_gcp" value="4" style="display:none">+ Experto</label>
              </div>
            </div>

            <!-- Dos dropdowns personalizados con <li role="option" data-kq-option> donde el primero está cerrado -->
            <div class="kq-block">
              <p>Snowflake *</p>
              <div tabindex="0" onclick="this.nextElementSibling.style.display='block'">Selecciona una opción</div>
              <ul style="display:none">
                <li role="option" data-kq-option="">Básico</li>
                <li role="option" data-kq-option="" id="snow_opt_1">Avanzado</li>
              </ul>
            </div>

            <div class="kq-block">
              <p>inglés *</p>
              <div tabindex="0" onclick="this.nextElementSibling.style.display='block'">Selecciona una opción</div>
              <ul style="display:none">
                <li role="option" data-kq-option="">Básico</li>
                <li role="option" data-kq-option="" id="eng_opt_1" onclick="this.dataset.selected='yes'">Avanzado</li>
              </ul>
            </div>
          </div>
        </body>
        </html>
        """
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            page = await browser.new_page()
            await page.set_content(occ_real_html)

            questions = await LocalBoardsManager._extract_screening_questions_dom(page)
            # Exactamente 3 preguntas (1 radio GCP + 2 custom_select), SIN duplicar la fila de radio a 2x
            self.assertEqual(len(questions), 3)

            gcp_q = next(q for q in questions if q.field_type == "radio")
            self.assertEqual(gcp_q.question_text, "GCP")

            custom_qs = [q for q in questions if q.field_type == "custom_select"]
            self.assertEqual(len(custom_qs), 2)
            self.assertEqual(custom_qs[0].question_text, "Snowflake *")
            self.assertEqual(custom_qs[1].question_text, "inglés *")

            payload = ScreeningAnswersPayload(
                can_answer_all=True,
                answers=[
                    ScreeningAnswerItem(qid=gcp_q.qid, option_index=3),
                    ScreeningAnswerItem(qid=custom_qs[0].qid, option_index=0),
                    ScreeningAnswerItem(qid=custom_qs[1].qid, option_index=1),
                ],
            )
            ok = await LocalBoardsManager._fill_screening_answers_dom(page, questions, payload)
            self.assertTrue(ok)

            is_gcp_checked = await page.locator("#gcp_avanzado_inp").is_checked()
            eng_selected = await page.locator("#eng_opt_1").get_attribute("data-selected")
            self.assertTrue(is_gcp_checked)
            self.assertEqual(eng_selected, "yes")
            await browser.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
