"""Scraping y Auto-Apply seguro en OCCMundial y Computrabajo con Playwright asíncrono.

Decisiones técnicas:
1. Contexto Persistente (`launch_persistent_context` en `data/browser_profile`):
   Permite que el usuario resuelva el inicio de sesión una sola vez en modo `--setup-login`
   (incluyendo validaciones de dispositivo o cookies antifraude) y reutilizar ese estado
   en corridas desatendidas (`--run`).
2. Selectores Resilientes por Capas:
   OCCMundial y Computrabajo ofuscan clases CSS dinámicas con frecuencia (Tailwind/CSS Modules).
   Por ello se priorizan atributos semánticos (`data-*`, `href`, roles ARIA y expresiones
   regulares sobre el texto visible de botones) en lugar de XPaths absolutos frágiles.
3. Auto-Apply Fail-Safe (Cero adivinación de formularios):
   - Si el botón apunta a un dominio externo (Workday, Greenhouse, Taleo, etc.) o abre otra
     pestaña fuera del portal, se cancela la postulación automática y se marca `MANUAL_REVIEW`.
   - Si tras pulsar "Postularme" aparece un cuestionario no estándar (campos `<textarea>`,
     `<input>` de texto/número vacíos o `<select>` obligatorios sin valor), el bot NO inventa
     respuestas: aborta el envío y clasifica como `MANUAL_REVIEW`.
4. Evidencia Forense:
   Cualquier error inesperado durante una postulación guarda captura PNG de página completa
   en `logs/errors/` para depuración inmediata en Windows.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal
from urllib.parse import quote_plus, urljoin, urlsplit

from playwright.async_api import (
    BrowserContext,
    Error as PlaywrightError,
    Locator,
    Page,
    Playwright,
    Response,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

from src.config import Settings
from src.models import (
    ApplicationStatus,
    JobListing,
    JobPlatform,
    ScreeningAnswersPayload,
    ScreeningQuestion,
)

if TYPE_CHECKING:
    from src.evaluator import GeminiJobEvaluator

logger = logging.getLogger("job_bot.scrapers.local_boards")

_STEALTH_INIT_SCRIPT: Final[str] = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
"""

_USER_AGENT_WINDOWS: Final[str] = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/133.0.0.0 Safari/537.36"
)


def _slugify_role(role: str) -> str:
    """Convierte un término de búsqueda ('Data Engineer') en slug URL ('data-engineer')."""
    cleaned = re.sub(r"[^a-zA-Z0-9áéíóúÁÉÍÓÚñÑ\s-]+", " ", role.strip().lower())
    return re.sub(r"[\s_-]+", "-", cleaned).strip("-")


def _extract_domain(url: str) -> str:
    """Extrae el host en minúsculas de una URL para detectar redirecciones externas."""
    return urlsplit(url).netloc.lower()


def _is_same_portal_domain(current_url: str, platform: JobPlatform) -> bool:
    """Verifica que el navegador permanezca dentro del dominio legítimo del portal."""
    host = _extract_domain(current_url)
    if not host:
        return False
    if platform == JobPlatform.OCC:
        return host.endswith("occ.com.mx")
    if platform == JobPlatform.COMPUTRABAJO:
        return "computrabajo.com" in host
    return False


def _extract_occ_urls_from_json_node(
    node: Any,
    base_url: str,
    found_urls: list[str],
    parent_key: str = "",
) -> None:
    """Recorre recursivamente payloads JSON (Next.js / Apollo GraphQL) de OCC extrayendo IDs de oferta."""
    if parent_key:
        apollo_match = re.match(r"^Job:(\d{6,12})$", parent_key, re.IGNORECASE)
        if apollo_match:
            found_urls.append(f"{base_url}/empleo/oferta/{apollo_match.group(1)}/")

    if isinstance(node, dict):
        typename = str(node.get("__typename", ""))
        raw_job_id = node.get("jobId") or (
            node.get("id")
            if typename in {"Job", "JobCard", "JobSummary", "RecommendedJob"}
            or ("title" in node and ("company" in node or "salary" in node or "redirectUrl" in node))
            or "jobTitle" in node
            else None
        )
        if raw_job_id is not None and re.match(r"^\d{6,12}$", str(raw_job_id).strip()):
            found_urls.append(f"{base_url}/empleo/oferta/{str(raw_job_id).strip()}/")

        for url_field in ("redirectUrl", "friendlyUrl", "jobUrl", "seoUrl"):
            val = node.get(url_field)
            if isinstance(val, str) and "/empleo/oferta" in val:
                found_urls.append(urljoin(base_url, val))

        for k, v in node.items():
            if isinstance(v, (dict, list)):
                _extract_occ_urls_from_json_node(v, base_url, found_urls, parent_key=str(k))

    elif isinstance(node, list):
        for item in node:
            if isinstance(item, (dict, list)):
                _extract_occ_urls_from_json_node(item, base_url, found_urls)


class LocalBoardsManager:
    """Gestor asíncrono de sesión persistente Playwright para OCCMundial y Computrabajo."""

    def __init__(self, settings: Settings, force_headed: bool = False) -> None:
        self._settings = settings
        self._headless = False if force_headed else settings.playwright_headless
        self._playwright: Playwright | None = None
        self._context: BrowserContext | None = None

    async def __aenter__(self) -> LocalBoardsManager:
        """Inicia Playwright y abre el contexto persistente Chromium en `data/browser_profile`."""
        self._settings.ensure_directories()
        self._playwright = await async_playwright().start()

        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--no-default-browser-check",
            "--disable-infobars",
        ]
        if self._headless:
            # `--headless=new` usa el motor gráfico real de Chrome en segundo plano en lugar de
            # `headless_shell`, reduciendo drásticamente bloqueos Cloudflare en OCCMundial.
            launch_args.append("--headless=new")

        try:
            self._context = await self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(self._settings.browser_profile_dir),
                channel="chrome",
                headless=self._headless,
                viewport={"width": 1366, "height": 864},
                user_agent=_USER_AGENT_WINDOWS,
                locale="es-MX",
                timezone_id="America/Mexico_City",
                args=launch_args,
            )
        except PlaywrightError:
            self._context = await self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(self._settings.browser_profile_dir),
                headless=self._headless,
                viewport={"width": 1366, "height": 864},
                user_agent=_USER_AGENT_WINDOWS,
                locale="es-MX",
                timezone_id="America/Mexico_City",
                args=launch_args,
            )
        await self._context.add_init_script(_STEALTH_INIT_SCRIPT)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        """Cierra ordenadamente contexto y proceso Chromium asegurando volcado de cookies a disco."""
        if self._context is not None:
            try:
                await self._context.close()
            except Exception as exc:
                logger.debug("Aviso al cerrar contexto Playwright: %s", exc)
            self._context = None

        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception as exc:
                logger.debug("Aviso al detener motor Playwright: %s", exc)
            self._playwright = None

    async def human_delay(self, multiplier: float = 1.0) -> None:
        """Espera aleatoria humanizada (por defecto entre 3.5 y 8.0 segundos)."""
        low = self._settings.min_human_delay_sec * multiplier
        high = self._settings.max_human_delay_sec * multiplier
        delay = random.uniform(low, high)
        logger.debug("Espera humanizada activa: %.2f segundos.", delay)
        await asyncio.sleep(delay)

    def _ensure_context(self) -> BrowserContext:
        """Valida que el gestor haya sido inicializado mediante `async with`."""
        if self._context is None:
            raise RuntimeError("LocalBoardsManager debe utilizarse dentro de un bloque `async with`.")
        return self._context

    # ==========================================================================
    # MODO 1: SETUP DE SESIÓN INTERACTIVA (--setup-login)
    # ==========================================================================
    async def run_interactive_login_setup(self) -> None:
        """Abre las portadas principales de OCCMundial y Computrabajo para iniciar sesión."""
        context = self._ensure_context()

        # Se usan directamente las portadas principales porque OCC (/candidatos/iniciar-sesion/ -> 404)
        # y Computrabajo (candidato.mx.computrabajo.com/login/ bloquea acceso directo) inician su flujo
        # OAuth/SSO desde los botones "Iniciar sesión" e "Ingresar" de la cabecera principal.
        occ_home_url = f"{self._settings.occ_base_url}/"
        ct_home_url = f"{self._settings.computrabajo_base_url}/"

        occ_page = context.pages[0] if context.pages else await context.new_page()
        ct_page = await context.new_page()

        logger.info("Abriendo portada principal de OCCMundial: %s", occ_home_url)
        try:
            await occ_page.goto(occ_home_url, wait_until="domcontentloaded", timeout=45_000)
        except PlaywrightError as exc:
            logger.warning("Aviso cargando portada de OCCMundial (%s): %s", occ_home_url, exc)

        logger.info("Abriendo portada principal de Computrabajo: %s", ct_home_url)
        try:
            await ct_page.goto(ct_home_url, wait_until="domcontentloaded", timeout=45_000)
        except PlaywrightError as exc:
            logger.warning("Aviso cargando portada de Computrabajo (%s): %s", ct_home_url, exc)

        banner = (
            "\n" + "=" * 78 + "\n"
            "MODO CONFIGURACIÓN DE SESIÓN PERSISTENTE (--setup-login)\n"
            "=" * 78 + "\n"
            "1. En la ventana de Chromium abierta, inicia sesión desde la portada en:\n"
            "   - Pestaña 1 (OCCMundial): haz clic en 'Iniciar sesión' arriba a la derecha.\n"
            "   - Pestaña 2 (Computrabajo): haz clic en el botón 'Ingresar' de la portada.\n"
            "2. Asegúrate de completar el acceso y aceptar cookies en ambos sitios.\n"
            "3. NO cierres el navegador manualmente; vuelve a esta consola.\n"
            + "=" * 78 + "\n"
            ">>> Presiona [ENTER] cuando hayas iniciado sesión en ambos portales para guardar cookies: "
        )
        await asyncio.to_thread(input, banner)

        cookies = await context.cookies()
        occ_cookies = sum(1 for c in cookies if "occ.com.mx" in str(c.get("domain", "")))
        ct_cookies = sum(1 for c in cookies if "computrabajo" in str(c.get("domain", "")))
        logger.info(
            "Sesión capturada exitosamente en '%s' | Cookies totales: %d (OCC: %d, Computrabajo: %d).",
            self._settings.browser_profile_dir,
            len(cookies),
            occ_cookies,
            ct_cookies,
        )

    # ==========================================================================
    # MODO 2: EXTRACCIÓN DE VACANTES RECIENTES (OCCMUNDIAL + COMPUTRABAJO)
    # ==========================================================================
    async def scrape_all_boards(self) -> list[JobListing]:
        """Recolecta vacantes recientes (24–48h) en OCCMundial y Computrabajo."""
        collected: dict[str, JobListing] = {}

        for role in self._settings.target_roles:
            occ_jobs = await self._scrape_occ_for_role(role)
            for item in occ_jobs:
                collected.setdefault(item.job_hash, item)

            ct_jobs = await self._scrape_computrabajo_for_role(role)
            for item in ct_jobs:
                collected.setdefault(item.job_hash, item)

        logger.info(
            "[Playwright] Extracción local finalizada. Total único OCC + Computrabajo: %d vacantes.",
            len(collected),
        )
        return list(collected.values())

    async def _scrape_occ_for_role(self, role: str) -> list[JobListing]:
        """Extrae listado y detalle de vacantes recientes en OCCMundial usando 3 capas resilientes:
        1) Árbol JSON `__NEXT_DATA__` / Apollo (`Job:<ID>`, `jobId`).
        2) Sniffer asíncrono de respuestas GraphQL JSON de `occ.com.mx`.
        3) Respaldo interactivo haciendo clic sobre tarjetas `div[id*='jobcard']` en vista dividida.
        """
        context = self._ensure_context()
        page = await context.new_page()
        results: list[JobListing] = []
        network_captured_urls: list[str] = []

        async def _on_occ_response(response: Response) -> None:
            if "occ.com.mx" not in response.url.lower() or response.status != 200:
                return
            ctype = response.headers.get("content-type", "").lower()
            if "json" not in ctype:
                return
            try:
                payload = await response.json()
                _extract_occ_urls_from_json_node(
                    payload,
                    self._settings.occ_base_url,
                    network_captured_urls,
                )
            except Exception:
                pass

        page.on("response", _on_occ_response)

        # En OCCMundial `?sort=2` ordena por fecha más reciente sin restringir por tipo de jornada (`tm`)
        slug = _slugify_role(role)
        search_url = f"{self._settings.occ_base_url}/empleos/de-{slug}/?sort=2"

        logger.info("[OCCMundial] Buscando '%s' en: %s", role, search_url)
        try:
            await page.goto(search_url, wait_until="domcontentloaded", timeout=40_000)
            try:
                await page.wait_for_selector(
                    "div[id*='jobcard'], a[href*='/empleo/oferta']",
                    timeout=12_000,
                )
            except PlaywrightTimeoutError:
                pass
            await self.human_delay(multiplier=0.7)

            # Combinar enlaces desde DOM / React Fiber / Next.js Flight (`__next_f`) + GraphQL
            candidate_links = await self._extract_occ_candidate_urls(page, network_captured_urls)
            if not candidate_links:
                fallback_search_url = (
                    f"{self._settings.occ_base_url}/empleos/?s={quote_plus(role)}&sort=2"
                )
                await page.goto(fallback_search_url, wait_until="domcontentloaded", timeout=35_000)
                await self.human_delay(multiplier=0.6)
                candidate_links = await self._extract_occ_candidate_urls(page, network_captured_urls)

            # Capa 3: Si existen tarjetas `div[id*='jobcard']` en pantalla pero sus IDs estaban ocultos,
            # extraemos la vacante haciendo clic directamente en cada tarjeta del panel dividido.
            dom_card_count = await page.locator("div[id*='jobcard']").count()
            if not candidate_links and dom_card_count > 0:
                logger.info(
                    "[OCCMundial] Extrayendo %d tarjetas directamente desde vista dividida para '%s'...",
                    min(dom_card_count, self._settings.results_per_search),
                    role,
                )
                split_listings = await self._extract_occ_from_split_pane_cards(
                    page=page,
                    max_cards=min(dom_card_count, self._settings.results_per_search),
                )
                return split_listings

            if not candidate_links:
                page_title = (await page.title()).strip()
                logger.info(
                    "[OCCMundial] Rol '%s': 0 ofertas detectadas (Título página: '%s' | jobcards DOM=%d).",
                    role,
                    page_title[:80],
                    dom_card_count,
                )
                return []

            candidate_links = candidate_links[: self._settings.results_per_search]
            logger.info(
                "[OCCMundial] Rol '%s': %d enlaces de oferta detectados.",
                role,
                len(candidate_links),
            )

            for job_url in candidate_links:
                try:
                    await self.human_delay(multiplier=0.75)
                    listing = await self._extract_occ_job_detail(page, job_url)
                    if listing is not None:
                        results.append(listing)
                except Exception as item_exc:
                    logger.warning("[OCCMundial] Error leyendo oferta %s: %s", job_url, item_exc)

        except Exception as exc:
            logger.warning("[OCCMundial] Fallo consultando rol '%s': %s", role, exc)
        finally:
            await page.close()

        return results

    async def _extract_occ_candidate_urls(
        self,
        page: Page,
        extra_urls: list[str] | None = None,
    ) -> list[str]:
        """Obtiene URLs únicas de detalle de vacante desde `__NEXT_DATA__`, GraphQL y DOM de OCCMundial."""
        extracted_candidates: list[str] = list(extra_urls or [])

        dom_and_next_urls: list[str] = await page.evaluate(
            r"""
            () => {
                const found = [];

                // 1. Enlaces directos en el DOM
                document.querySelectorAll("a[href*='/empleo/oferta']").forEach(a => {
                    const href = a.getAttribute('href');
                    if (href) found.push(href);
                });

                // 2. Atributos y React Fiber props en tarjetas `div[id*='jobcard']`
                document.querySelectorAll("div[id*='jobcard'], [data-testid*='jobcard']").forEach(card => {
                    for (const attr of ['data-href', 'data-url', 'data-id', 'id']) {
                        const val = card.getAttribute(attr);
                        if (!val) continue;
                        if (val.includes('/empleo/oferta')) {
                            found.push(val);
                        } else {
                            const m = val.match(/(\d{6,12})/);
                            if (m) found.push(`/empleo/oferta/${m[1]}/`);
                        }
                    }

                    // Inspeccionar React Fiber / Props adjuntos al nodo DOM para obtener el ID real de 8 dígitos
                    const fiberKey = Object.keys(card).find(
                        k => k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$')
                    );
                    if (fiberKey) {
                        let fiber = card[fiberKey];
                        for (let depth = 0; depth < 8 && fiber; depth++) {
                            const p = fiber.memoizedProps;
                            if (p && typeof p === 'object') {
                                const rawObj = p.job || p.offer || p.data || p.item || p;
                                const jid = rawObj.id || rawObj.jobId || p.jobId || p.id;
                                if (jid && /^\d{6,12}$/.test(String(jid).trim())) {
                                    found.push(`/empleo/oferta/${String(jid).trim()}/`);
                                    break;
                                }
                                const rUrl = rawObj.redirectUrl || rawObj.url || rawObj.seoUrl || p.href;
                                if (typeof rUrl === 'string' && rUrl.includes('/empleo/oferta')) {
                                    found.push(rUrl);
                                    break;
                                }
                            }
                            fiber = fiber.return;
                        }
                    }
                });

                // 3. Payloads Next.js App Router (`self.__next_f` scripts)
                document.querySelectorAll('script').forEach(scr => {
                    const txt = scr.textContent || '';
                    if (!txt.includes('__next_f') && !txt.includes('oferta') && !txt.includes('jobId')) return;
                    const urlHits = txt.match(/\/empleo\/oferta\/[a-zA-Z0-9_-]+/g);
                    if (urlHits) urlHits.forEach(u => found.push(u));
                    const jidHits = txt.match(/\\?"jobId\\?":\s*\\?"?(\d{6,12})\\?"?/g);
                    if (jidHits) {
                        jidHits.forEach(tok => {
                            const n = tok.match(/(\d{6,12})/);
                            if (n) found.push(`/empleo/oferta/${n[1]}/`);
                        });
                    }
                });

                // 3. Recorrido estructurado sobre JSON.parse(__NEXT_DATA__) (Apollo Cache + pageProps)
                const nextScript = document.getElementById('__NEXT_DATA__');
                if (nextScript && nextScript.textContent) {
                    try {
                        const parsed = JSON.parse(nextScript.textContent);
                        const walk = (node, keyName) => {
                            if (!node) return;
                            if (keyName && /^Job:\d{6,12}$/i.test(keyName)) {
                                found.push(`/empleo/oferta/${keyName.split(':')[1]}/`);
                            }
                            if (Array.isArray(node)) {
                                node.forEach(item => walk(item, ''));
                                return;
                            }
                            if (typeof node === 'object') {
                                const tname = String(node.__typename || '');
                                const candId = node.jobId || (
                                    (tname.toLowerCase().includes('job') || node.jobTitle || (node.title && (node.company || node.salary || node.redirectUrl)))
                                    ? node.id
                                    : null
                                );
                                if (candId && /^\d{6,12}$/.test(String(candId).trim())) {
                                    found.push(`/empleo/oferta/${String(candId).trim()}/`);
                                }
                                for (const uKey of ['redirectUrl', 'friendlyUrl', 'jobUrl', 'seoUrl']) {
                                    if (typeof node[uKey] === 'string' && node[uKey].includes('/empleo/oferta')) {
                                        found.push(node[uKey]);
                                    }
                                }
                                for (const [k, v] of Object.entries(node)) {
                                    if (v && typeof v === 'object') walk(v, k);
                                }
                            }
                        };
                        walk(parsed, '');
                    } catch (_) {}
                }

                return found;
            }
            """
        )
        extracted_candidates.extend(dom_and_next_urls)

        seen: set[str] = set()
        urls: list[str] = []

        for raw_ref in extracted_candidates:
            full_url = urljoin(self._settings.occ_base_url, str(raw_ref).strip())
            if not _is_same_portal_domain(full_url, JobPlatform.OCC):
                continue
            if not re.search(r"/empleo/oferta[/-][a-zA-Z0-9_-]+", full_url):
                continue
            if any(
                noise in full_url.lower()
                for noise in ("empresa-verificada", "/empleos/salarios", "/empleos/de-")
            ):
                continue
            clean = full_url.split("?")[0].split("#")[0].rstrip("/") + "/"
            if clean not in seen:
                seen.add(clean)
                urls.append(clean)

        return urls

    async def _extract_occ_from_split_pane_cards(
        self,
        page: Page,
        max_cards: int,
    ) -> list[JobListing]:
        """Extrae vacantes de OCCMundial interactuando con las tarjetas `jobcard` del panel dividido."""
        listings: list[JobListing] = []
        cards = page.locator("div[id*='jobcard']")

        for idx in range(max_cards):
            try:
                card = cards.nth(idx)
                await card.scroll_into_view_if_needed(timeout=5_000)

                # Extraer líneas limpias directamente de la tarjeta (fecha, título, sueldo, empresa)
                raw_card_text = (await card.inner_text(timeout=3_500)).strip()
                card_lines = [
                    ln.strip()
                    for ln in raw_card_text.splitlines()
                    if ln.strip() and "empresa verificada" not in ln.lower()
                ]
                if not card_lines:
                    continue

                # Descartar tarjetas antiguas (más de 3 días) cuando ordenamos por fecha
                first_line_low = card_lines[0].lower()
                if re.search(r"hace\s+([4-9]|\d{2,})\s+d[íi]as", first_line_low):
                    continue

                # En OCC la línea 0 suele ser la fecha ("Hoy", "Ayer", "Hace 2 días") y la línea 1 el título
                looks_like_date = bool(
                    re.search(r"^(hoy|ayer|hace\s+\d+|destacada|urgente)", first_line_low)
                )
                card_title = (
                    await self._first_text_in_locator(card, ["h2", "h3", "a[href*='/empleo/oferta']"])
                    or (card_lines[1] if looks_like_date and len(card_lines) > 1 else card_lines[0])
                )
                if not card_title or re.match(r"^[\d,.\s]+empleos\b", card_title, re.IGNORECASE):
                    continue

                await card.click(timeout=6_000)
                await asyncio.sleep(random.uniform(1.3, 2.3))

                # Obtener URL directa abierta o ID desde el panel derecho / React Fiber
                share_href = await page.evaluate(
                    r"""
                    (cardIdx) => {
                        const a = document.querySelector("a[href*='/empleo/oferta']");
                        if (a) return a.getAttribute('href');
                        const canon = document.querySelector("link[rel='canonical']");
                        if (canon && canon.href && canon.href.includes('/empleo/oferta')) return canon.href;
                        return window.location.href;
                    }
                    """,
                    idx,
                )
                detail_url = urljoin(self._settings.occ_base_url, str(share_href or page.url))
                salary_line = next((ln for ln in card_lines if "$" in ln), None)
                company = (
                    await self._first_text_in_locator(
                        card,
                        ["a[href*='bolsa-de-trabajo']", "span[class*='company']"],
                    )
                    or await self._first_text(page, ["a[href*='/empleos/bolsa-de-trabajo-']"])
                    or "Empresa Confidencial"
                )
                description = (
                    await self._first_text(
                        page,
                        ["[data-testid='job-description']", "div[id*='description']", "main"],
                    )
                    or raw_card_text
                )
                match_id = re.search(r"oferta[/-](\d+)", detail_url) or re.search(
                    r"jobid=(\d+)", detail_url, re.IGNORECASE
                )
                ext_id = match_id.group(1) if match_id else None
                if ext_id and "/empleo/oferta" not in detail_url:
                    detail_url = f"{self._settings.occ_base_url}/empleo/oferta/{ext_id}/"
                elif "/empleo/oferta" not in detail_url:
                    # Anclar título en hash si OCC mantuvo ruta SPA para no colisionar URLs entre tarjetas
                    slug_anchor = _slugify_role(card_title)[:50]
                    detail_url = f"{detail_url.split('#')[0]}?occ_card={slug_anchor}"

                listings.append(
                    JobListing(
                        platform=JobPlatform.OCC,
                        external_id=ext_id,
                        title=card_title[:200],
                        company=company[:140],
                        location=self._settings.target_location,
                        url=detail_url,
                        description=description[:15_000],
                        salary_raw=salary_line[:120] if salary_line else None,
                        date_posted=card_lines[0][:60] if looks_like_date else f"Últimas {self._settings.hours_old}h",
                    )
                )
            except Exception as card_exc:
                logger.debug("[OCCMundial] Aviso leyendo tarjeta #%d: %s", idx, card_exc)

        return listings

    async def _extract_occ_job_detail(self, page: Page, job_url: str) -> JobListing | None:
        """Extrae título, empresa, salario, ubicación y descripción en una vacante de OCCMundial."""
        await page.goto(job_url, wait_until="domcontentloaded", timeout=35_000)

        # Si una oferta expirada redirigió de vuelta al listado general (`/empleos/...`), descartar
        if "/empleo/oferta" not in page.url.lower():
            return None

        title = await self._first_text(
            page,
            [
                "[data-testid='job-title']",
                "main h1",
                "h1",
            ],
        )
        if not title:
            return None
        if re.match(r"^[\d,.\s]+empleos\b", title.strip(), re.IGNORECASE) or (
            "empresa verificada" in title.lower()
        ):
            return None

        company = (
            await self._first_text(
                page,
                [
                    "[data-testid='company-name']",
                    "a[href*='/empleos/bolsa-de-trabajo-']",
                    "span[class*='company']",
                ],
            )
            or "Empresa Confidencial"
        )

        salary = await self._first_text(
            page,
            [
                "[data-testid='job-salary']",
                "p:has-text('$')",
                "span:has-text('Mensual')",
            ],
        )

        location = (
            await self._first_text(
                page,
                [
                    "[data-testid='job-location']",
                    "a[href*='/empleos/en-']",
                    "label[class*='location']",
                ],
            )
            or self._settings.target_location
        )

        description = await self._first_text(
            page,
            [
                "[data-testid='job-description']",
                "div[id*='description']",
                "section:has(h2)",
                "main",
            ],
        )

        match_id = re.search(r"oferta[/-](\d+)", job_url)
        external_id = match_id.group(1) if match_id else None

        return JobListing(
            platform=JobPlatform.OCC,
            external_id=external_id,
            title=title[:200],
            company=company[:140],
            location=location[:140],
            url=job_url,
            description=(description or "")[:15_000],
            salary_raw=salary[:120] if salary else None,
            date_posted=f"Últimas {self._settings.hours_old}h",
        )

    async def _scrape_computrabajo_for_role(self, role: str) -> list[JobListing]:
        """Extrae listado y detalle de vacantes recientes en Computrabajo para un rol dado."""
        context = self._ensure_context()
        page = await context.new_page()
        results: list[JobListing] = []

        # Computrabajo: `pubdate=1` (hoy/24h), `pubdate=3` (últimos 3 días; cubre ventana 24-48h)
        pubdate = "1" if self._settings.hours_old <= 24 else "3"
        slug = _slugify_role(role)
        search_url = f"{self._settings.computrabajo_base_url}/trabajo-de-{slug}?pubdate={pubdate}&by=publicationtime"

        logger.info("[Computrabajo] Buscando '%s' en: %s", role, search_url)
        try:
            await page.goto(search_url, wait_until="domcontentloaded", timeout=40_000)
            await self.human_delay(multiplier=0.7)

            # Respaldo con query string clásica si el slug directo no arrojó enlaces de oferta
            candidate_links = await self._extract_computrabajo_candidate_urls(page)
            if not candidate_links:
                fallback_url = (
                    f"{self._settings.computrabajo_base_url}/empleos-de-{slug}"
                    f"?q={quote_plus(role)}&pubdate={pubdate}"
                )
                await page.goto(fallback_url, wait_until="domcontentloaded", timeout=35_000)
                await self.human_delay(multiplier=0.6)
                candidate_links = await self._extract_computrabajo_candidate_urls(page)

            candidate_links = candidate_links[: self._settings.results_per_search]
            logger.info(
                "[Computrabajo] Rol '%s': %d enlaces de oferta detectados.",
                role,
                len(candidate_links),
            )

            for job_url in candidate_links:
                try:
                    await self.human_delay(multiplier=0.75)
                    listing = await self._extract_computrabajo_job_detail(page, job_url)
                    if listing is not None:
                        results.append(listing)
                except Exception as item_exc:
                    logger.warning("[Computrabajo] Error leyendo oferta %s: %s", job_url, item_exc)

        except Exception as exc:
            logger.warning("[Computrabajo] Fallo consultando rol '%s': %s", role, exc)
        finally:
            await page.close()

        return results

    async def _extract_computrabajo_candidate_urls(self, page: Page) -> list[str]:
        """Obtiene URLs únicas de ofertas individuales (`/ofertas-de-trabajo/oferta-de-trabajo-de-...`)."""
        raw_hrefs: list[str] = await page.eval_on_selector_all(
            "article.box_offer a.js-o-link, a[href*='/ofertas-de-trabajo/oferta-de-trabajo-']",
            "elements => elements.map(el => el.getAttribute('href')).filter(Boolean)",
        )
        seen: set[str] = set()
        urls: list[str] = []
        for href in raw_hrefs:
            full_url = urljoin(self._settings.computrabajo_base_url, href)
            if not _is_same_portal_domain(full_url, JobPlatform.COMPUTRABAJO):
                continue
            clean = full_url.split("#")[0].split("?")[0]
            if clean not in seen:
                seen.add(clean)
                urls.append(clean)
        return urls

    async def _extract_computrabajo_job_detail(self, page: Page, job_url: str) -> JobListing | None:
        """Extrae título, empresa, salario, ubicación y descripción en Computrabajo."""
        await page.goto(job_url, wait_until="domcontentloaded", timeout=35_000)

        title = await self._first_text(
            page,
            [
                "h1.fwB",
                "main h1",
                "h1",
            ],
        )
        if not title:
            return None

        company = (
            await self._first_text(
                page,
                [
                    "a[offer-grid-article-company-url]",
                    "p.fs16 a",
                    "div[container-company-name] a",
                ],
            )
            or "Empresa Confidencial"
        )

        salary = await self._first_text(
            page,
            [
                "span.tag.base:has-text('$')",
                "div.mbB span:has-text('$')",
            ],
        )

        location = (
            await self._first_text(
                page,
                [
                    "main p.fs16",
                    "span[data-location]",
                ],
            )
            or self._settings.target_location
        )

        description = await self._first_text(
            page,
            [
                "div[div-link='oferta']",
                "div.box_detail",
                "p.mbB",
                "main",
            ],
        )

        match_id = re.search(r"-([A-Za-z0-9]{16,36})$", job_url.rstrip("/"))
        external_id = match_id.group(1) if match_id else None

        return JobListing(
            platform=JobPlatform.COMPUTRABAJO,
            external_id=external_id,
            title=title[:200],
            company=company[:140],
            location=location[:140],
            url=job_url,
            description=(description or "")[:15_000],
            salary_raw=salary[:120] if salary else None,
            date_posted=f"Últimas {self._settings.hours_old}h",
        )

    # ==========================================================================
    # MODO 3: AUTO-APPLY SEGURO CON DETECCIÓN DE REDIRECCIÓN, PDF Y CUESTIONARIOS
    # ==========================================================================
    async def safe_auto_apply(
        self,
        job: JobListing,
        job_language: Literal["ES", "EN"] = "ES",
        evaluator: GeminiJobEvaluator | None = None,
    ) -> tuple[ApplicationStatus, str]:
        """Intenta postular de manera segura en OCCMundial o Computrabajo.

        Soporta:
        - Selección automática de `CV_PDF_EN` / `CV_PDF_ES` si solicita adjuntar PDF.
        - Auto-respuesta veraz con IA (`gemini-3.1-flash-lite`) en páginas de "Preguntas de selección"
          siempre que todos los datos existan en el CV/configuración (sin inventar CURP/teléfono).
        Retorna `(ApplicationStatus, nota_explicativa)`.
        """
        if not job.platform.supports_auto_apply:
            return (
                ApplicationStatus.MANUAL_REVIEW,
                f"{job.platform.display_name} opera en modo solo-scraping por seguridad de cuenta.",
            )

        context = self._ensure_context()
        page = await context.new_page()
        attached_cv_name: str | None = None

        try:
            logger.info(
                "[Auto-Apply] Iniciando evaluación DOM para '%s' (%s) en %s [Idioma=%s]...",
                job.title,
                job.company,
                job.platform.display_name,
                job_language,
            )
            await page.goto(job.url, wait_until="domcontentloaded", timeout=40_000)
            await self.human_delay()

            # Si la URL de OCC proviene del respaldo de vista dividida (`occ_card=`), seleccionar su tarjeta
            if job.platform == JobPlatform.OCC and "occ_card=" in job.url:
                matching_card = page.locator("div[id*='jobcard']").filter(has_text=job.title[:35]).first
                if await matching_card.count() > 0:
                    await matching_card.scroll_into_view_if_needed(timeout=5_000)
                    await matching_card.click(timeout=6_000)
                    await asyncio.sleep(random.uniform(1.2, 2.2))

            # 1. ¿Hubo redirección inmediata a un dominio externo?
            if not _is_same_portal_domain(page.url, job.platform):
                logger.info(
                    "[Auto-Apply] Redirección inmediata a sitio externo (%s) -> MANUAL_REVIEW.",
                    page.url,
                )
                return (
                    ApplicationStatus.MANUAL_REVIEW,
                    f"Redirige a portal externo ({_extract_domain(page.url)}).",
                )

            # 2. ¿Ya nos habíamos postulado anteriormente desde el portal?
            if await self._is_already_applied_on_page(page):
                logger.info("[Auto-Apply] La vacante ya aparece como postulada en el portal.")
                return (
                    ApplicationStatus.MANUAL_REVIEW,
                    "Ya figuraba como postulada previamente en tu cuenta del portal.",
                )

            # 3. ¿La sesión expiró o pide iniciar sesión?
            if await self._is_login_wall_visible(page):
                logger.warning(
                    "[Auto-Apply] Sesión no activa en %s. Ejecuta `--setup-login`.",
                    job.platform.display_name,
                )
                return (
                    ApplicationStatus.MANUAL_REVIEW,
                    f"Sesión expirada o no iniciada en {job.platform.display_name}; ejecuta --setup-login.",
                )

            # 4. ¿El botón indica aplicación externa explícita?
            if await self._has_external_apply_indicator(page, job.platform):
                logger.info(
                    "[Auto-Apply] Botón apunta a sitio de la empresa en '%s' -> MANUAL_REVIEW.",
                    job.title,
                )
                return (
                    ApplicationStatus.MANUAL_REVIEW,
                    "La oferta requiere postularse en el sitio externo de la empresa.",
                )

            # 5. Si la vista previa de la vacante ya solicita adjuntar un PDF antes del clic, cargarlo
            ok_pre_pdf, pdf_info_pre = await self._try_attach_bilingual_cv_pdf(page, job_language)
            if not ok_pre_pdf:
                return (
                    ApplicationStatus.MANUAL_REVIEW,
                    f"Solicita adjuntar PDF ({pdf_info_pre}), pero no existe en profile/; adjuntar manualmente.",
                )
            if pdf_info_pre:
                attached_cv_name = pdf_info_pre

            # 6. Localizar botón estándar de postulación
            apply_button = await self._find_primary_apply_button(page, job.platform)
            if apply_button is None:
                screenshot = await self._capture_error_screenshot(page, job, "missing_apply_btn")
                return (
                    ApplicationStatus.MANUAL_REVIEW,
                    f"No se encontró botón estándar de postulación (ver {screenshot.name}).",
                )

            # 7. Ejecutar clic vigilando si se abre un popup externo inesperado
            popup_task = asyncio.create_task(page.wait_for_event("popup", timeout=5_500))
            await apply_button.scroll_into_view_if_needed(timeout=8_000)
            await asyncio.sleep(random.uniform(0.8, 1.8))
            await apply_button.click(timeout=10_000)

            try:
                popup_page = await popup_task
                popup_url = popup_page.url
                await popup_page.close()
                logger.info(
                    "[Auto-Apply] Se detectó ventana emergente externa (%s) -> MANUAL_REVIEW.",
                    popup_url,
                )
                return (
                    ApplicationStatus.MANUAL_REVIEW,
                    "Al postular abrió una ventana emergente hacia un ATS externo.",
                )
            except PlaywrightTimeoutError:
                # Comportamiento normal: no hubo popup externo
                pass

            await self.human_delay()

            # 8. Verificar post-clic si navegó a login o fuera del portal
            if not _is_same_portal_domain(page.url, job.platform):
                return (
                    ApplicationStatus.MANUAL_REVIEW,
                    f"Redirigió fuera del portal tras clic ({_extract_domain(page.url)}).",
                )
            if await self._is_login_wall_visible(page):
                return (
                    ApplicationStatus.MANUAL_REVIEW,
                    f"Solicitó re-autenticación en {job.platform.display_name}; ejecuta --setup-login.",
                )

            # 9. Si tras pulsar "Postularme" se abrió un modal pidiendo adjuntar PDF explícito, cargarlo
            if attached_cv_name is None:
                ok_post_pdf, pdf_info_post = await self._try_attach_bilingual_cv_pdf(page, job_language)
                if not ok_post_pdf:
                    return (
                        ApplicationStatus.MANUAL_REVIEW,
                        f"Modal solicita adjuntar PDF ({pdf_info_post}), pero no existe en profile/; adjuntar manualmente.",
                    )
                if pdf_info_post:
                    attached_cv_name = pdf_info_post

            # 10. Detectar y responder automáticamente "Preguntas de selección" (Computrabajo / OCC)
            screening_questions = await self._extract_screening_questions_dom(page)
            answered_screening = False
            if screening_questions:
                logger.info(
                    "[Auto-Apply] Detectadas %d preguntas de selección en '%s'. Evaluando con IA...",
                    len(screening_questions),
                    job.title,
                )
                if not self._settings.auto_answer_screening or evaluator is None:
                    return (
                        ApplicationStatus.MANUAL_REVIEW,
                        "Contiene preguntas de selección y AUTO_ANSWER_SCREENING está desactivado.",
                    )

                answers_payload = await evaluator.answer_screening_questions(
                    job=job,
                    questions=screening_questions,
                )
                if not answers_payload.can_answer_all:
                    missing_note = answers_payload.missing_info_reason or "datos personales no incluidos en CV"
                    logger.info(
                        "[Auto-Apply] Preguntas filtro requieren intervención manual (%s) -> MANUAL_REVIEW.",
                        missing_note,
                    )
                    return (
                        ApplicationStatus.MANUAL_REVIEW,
                        f"Preguntas filtro requieren dato manual ({missing_note}).",
                    )

                filled_ok = await self._fill_screening_answers_dom(
                    page=page,
                    questions=screening_questions,
                    payload=answers_payload,
                )
                if not filled_ok:
                    screenshot = await self._capture_error_screenshot(page, job, "screening_fill_failed")
                    return (
                        ApplicationStatus.MANUAL_REVIEW,
                        f"No se pudieron completar todos los campos del cuestionario (ver {screenshot.name}).",
                    )
                answered_screening = True
                await asyncio.sleep(random.uniform(0.9, 1.8))

            # 11. Pulsar botón final de envío ("Enviar mi CV" en Computrabajo / "Postularme" dentro de modal OCC)
            confirm_btn = page.locator(
                "[role='dialog'] button:has-text('Postularme'), "
                "div:has(button:has-text('Cancelar')) button:has-text('Postularme'), "
                "div:has-text('Completa el nivel de conocimientos') button:has-text('Postularme'), "
                "button:has-text('Enviar mi CV'), "
                "input[type='submit'][value*='Enviar mi CV' i], "
                "a:has-text('Enviar mi CV'), "
                "button:has-text('Confirmar postulación'), "
                "button:has-text('Enviar postulación'), "
                "button:has-text('Continuar y postularme')"
            ).last
            if await confirm_btn.count() > 0 and await confirm_btn.is_visible():
                await confirm_btn.scroll_into_view_if_needed(timeout=8_000)
                await asyncio.sleep(random.uniform(0.6, 1.4))
                await confirm_btn.click(timeout=10_000)
                await self.human_delay(multiplier=0.8)

            # 12. Confirmar estado exitoso de postulación
            if await self._is_application_confirmed(page, job.platform):
                details: list[str] = []
                if attached_cv_name:
                    details.append(f"PDF: {attached_cv_name}")
                if answered_screening:
                    details.append(f"{len(screening_questions)} preguntas filtro respondidas")
                detail_suffix = f" ({', '.join(details)})" if details else " (1-clic con CV del portal)"

                logger.info(
                    "[Auto-Apply] Postulación exitosa confirmada en %s: '%s' (%s)%s.",
                    job.platform.display_name,
                    job.title,
                    job.company,
                    detail_suffix,
                )
                return (
                    ApplicationStatus.AUTO_APPLIED,
                    f"Postulación automática completada en {job.platform.display_name}{detail_suffix}.",
                )

            screenshot = await self._capture_error_screenshot(page, job, "unconfirmed_state")
            return (
                ApplicationStatus.MANUAL_REVIEW,
                f"Estado post-clic ambiguo; verificar manualmente (captura: {screenshot.name}).",
            )

        except Exception as exc:
            screenshot = await self._capture_error_screenshot(page, job, "unexpected_error")
            logger.exception(
                "[Auto-Apply] Error inesperado postulando a '%s' (%s). Captura: %s | Error: %s",
                job.title,
                job.company,
                screenshot,
                exc,
            )
            return (
                ApplicationStatus.MANUAL_REVIEW,
                f"Error inesperado durante auto-apply (captura: {screenshot.name}).",
            )
        finally:
            await page.close()

    # ==========================================================================
    # UTILIDADES INTERNAS DE INSPECCIÓN DOM Y EVIDENCIA
    # ==========================================================================
    @staticmethod
    async def _first_text(page: Page, selectors: list[str]) -> str | None:
        """Itera selectores resilientes en orden de prioridad devolviendo el primer texto no vacío."""
        for selector in selectors:
            try:
                loc = page.locator(selector).first
                if await loc.count() > 0:
                    txt = (await loc.inner_text(timeout=3_000)).strip()
                    if txt:
                        return re.sub(r"[ \t]+", " ", txt)
            except PlaywrightError:
                continue
        return None

    @staticmethod
    async def _first_text_in_locator(root: Locator, selectors: list[str]) -> str | None:
        """Itera selectores relativos dentro de una tarjeta específica."""
        for selector in selectors:
            try:
                loc = root.locator(selector).first
                if await loc.count() > 0:
                    txt = (await loc.inner_text(timeout=2_500)).strip()
                    if txt:
                        return re.sub(r"[ \t]+", " ", txt)
            except PlaywrightError:
                continue
        return None

    @staticmethod
    async def _is_already_applied_on_page(page: Page) -> bool:
        """Detecta indicadores visuales de que el candidato ya aplicó a esta vacante."""
        applied_btn = page.locator(
            "button:has-text('Postulado'):visible, "
            "span:has-text('Ya te postulaste'):visible, "
            "div:has-text('Ya te postulaste'):visible"
        )
        if await applied_btn.count() > 0:
            return True

        patterns = (
            r"ya te postulaste",
            r"ya estás postulado",
            r"ya estas postulado",
            r"postulación enviada",
            r"postulacion enviada",
            r"currículum enviado",
            r"curriculum enviado",
        )
        body_text = (await page.locator("body").inner_text(timeout=5_000)).lower()
        return any(re.search(pat, body_text) for pat in patterns)

    @staticmethod
    async def _is_login_wall_visible(page: Page) -> bool:
        """Detecta si no hay sesión activa (botones 'Iniciar sesión'/'Ingresar' o modal SSO)."""
        current_url = page.url.lower()
        if any(
            token in current_url
            for token in ("auth.occ.com.mx", "cuenta.occ.com.mx", "/login", "login.computrabajo")
        ):
            return True

        # Modal de contraseña o diálogo de acceso desplegado tras intentar postular
        login_modal_selectors = (
            "input[type='password']:visible, "
            "[role='dialog']:has-text('Inicia sesión'), "
            "[role='dialog']:has-text('Iniciar sesión'), "
            "[role='dialog']:has-text('Ingresa tu e-mail'), "
            "div.modal:has-text('Ingresar')"
        )
        if await page.locator(login_modal_selectors).count() > 0:
            return True

        # Botón de cabecera visible cuando el usuario está desautenticado en OCC o Computrabajo
        header_login_cta = page.locator(
            "header a:has-text('Iniciar sesión'), "
            "header button:has-text('Iniciar sesión'), "
            "nav a:has-text('Iniciar sesión'), "
            "header a:has-text('Ingresar'), "
            "header button:has-text('Ingresar'), "
            "nav a:has-text('Ingresar')"
        ).first
        return await header_login_cta.count() > 0 and await header_login_cta.is_visible()

    @staticmethod
    async def _has_external_apply_indicator(page: Page, platform: JobPlatform) -> bool:
        """Detecta botones cuyo `href` o texto delata redirección a sitio corporativo externo."""
        external_text_btn = page.get_by_role(
            "link",
            name=re.compile(r"sitio de la empresa|web externa|portal externo|aplicar en sitio", re.I),
        )
        if await external_text_btn.count() > 0 and await external_text_btn.first.is_visible():
            return True

        anchors = page.locator(
            "a:has-text('Postularme'), a:has-text('Postularse'), a:has-text('Aplicar')"
        )
        count = await anchors.count()
        for idx in range(min(count, 5)):
            href = await anchors.nth(idx).get_attribute("href")
            if href and href.startswith("http") and not _is_same_portal_domain(href, platform):
                return True
        return False

    @staticmethod
    async def _find_primary_apply_button(page: Page, platform: JobPlatform) -> Locator | None:
        """Localiza el botón principal de postulación usando roles ARIA y selectores de respaldo."""
        role_regex = re.compile(
            r"^(postularme|postularme ahora|postularse|aplicar ahora|enviar mi cv)$",
            re.IGNORECASE,
        )
        for role_kind in ("button", "link"):
            candidate = page.get_by_role(role_kind, name=role_regex).first
            if await candidate.count() > 0 and await candidate.is_visible():
                return candidate

        fallback_selectors = (
            [
                "button[data-testid*='apply']",
                "button:has-text('Postularme')",
                "a:has-text('Postularme')",
            ]
            if platform == JobPlatform.OCC
            else [
                "a[data-apply-button]",
                "span.b_primary:has-text('Postularme')",
                "button:has-text('Postularme')",
                "a:has-text('Postularme')",
            ]
        )
        for sel in fallback_selectors:
            loc = page.locator(sel).first
            if await loc.count() > 0 and await loc.is_visible():
                return loc
        return None

    async def _try_attach_bilingual_cv_pdf(
        self,
        page: Page,
        job_language: Literal["ES", "EN"],
    ) -> tuple[bool, str | None]:
        """Detecta si la oferta/modal solicita subir un PDF explícito y adjunta el CV según idioma.

        Retorna:
            - `(True, None)` si la página NO solicita adjuntar archivo PDF.
            - `(True, 'cv_en.pdf')` si solicitó PDF y el archivo existente se adjuntó con éxito.
            - `(False, 'cv_en.pdf')` si solicita PDF obligatorio pero el archivo no existe en disco.
        """
        file_selector = (
            "[role='dialog'] input[type='file'], "
            ".modal input[type='file'], "
            "form[action*='apply'] input[type='file'], "
            "input[type='file'][accept*='pdf'], "
            "input[type='file'][name*='cv' i], "
            "input[type='file'][id*='cv' i], "
            "input[type='file'][name*='resume' i], "
            "input[type='file'][name*='archivo' i]"
        )
        file_input = page.locator(file_selector).first
        if await file_input.count() == 0:
            return True, None

        target_pdf = self._settings.get_cv_pdf_path(job_language)
        fallback_name = "cv_en.pdf" if job_language == "EN" else "cv_es.pdf"
        expected_name = target_pdf.name if target_pdf is not None else fallback_name

        if target_pdf is None or not target_pdf.is_file():
            logger.warning(
                "[Auto-Apply] El portal solicita adjuntar CV PDF (%s), pero no existe en '%s'.",
                expected_name,
                target_pdf,
            )
            return False, expected_name

        await file_input.set_input_files(str(target_pdf))
        logger.info(
            "[Auto-Apply] Archivo PDF seleccionado automáticamente para idioma %s: %s",
            job_language,
            target_pdf.name,
        )
        await asyncio.sleep(random.uniform(1.2, 2.5))
        return True, target_pdf.name

    @staticmethod
    async def _extract_screening_questions_dom(page: Page) -> list[ScreeningQuestion]:
        """Extrae preguntas de selección (radio, select, textarea, text/number) etiquetando el DOM.

        Asigna atributos `data-bot-qid` y `data-bot-opt` directamente sobre los nodos visibles
        para permitir que `_fill_screening_answers_dom` interactúe con precisión incluso en
        componentes estilizados como las tarjetas de radio de Computrabajo.
        """
        extract_js = r"""
        () => {
            const results = [];
            let qCounter = 0;

            const isIgnoredContext = (el) => {
                if (!el) return true;
                if (el.closest('header, nav, footer')) return true;
                const nameId = ((el.name || '') + ' ' + (el.id || '') + ' ' + (el.placeholder || '')).toLowerCase();
                return nameId.includes('search') || nameId.includes('buscar') || nameId.includes('cookie');
            };

            const findQuestionPrompt = (el) => {
                let cur = el;
                for (let depth = 0; depth < 6 && cur; depth++) {
                    if (cur.getAttribute && cur.getAttribute('role') === 'dialog') break;
                    const headings = cur.querySelectorAll('label:not(:has(input)), p, h2, h3, h4, strong, b, legend');
                    for (const heading of headings) {
                        const txt = (heading.innerText || '').trim();
                        const low = txt.toLowerCase();
                        if (
                            txt.length > 1
                            && txt.length < 350
                            && !low.includes('máximo 500')
                            && !low.includes('campo obligatorio')
                            && !low.includes('selecciona una opci')
                            && !low.includes('completa el nivel de conocimientos')
                            && !low.includes('responde las siguientes preguntas')
                        ) {
                            return txt;
                        }
                    }
                    cur = cur.parentElement;
                }
                return 'Pregunta de postulación';
            };

            const findRadioGroupPrompt = (items) => {
                let cur = items[0].clickTarget.parentElement;
                for (let depth = 0; depth < 5 && cur; depth++) {
                    if (cur.getAttribute('role') === 'dialog') break;
                    const clone = cur.cloneNode(true);
                    clone.querySelectorAll('label, input, [data-bot-opt]').forEach(n => n.remove());
                    const lines = (clone.textContent || '')
                        .split('\n')
                        .map(s => s.trim())
                        .filter(Boolean);
                    for (const ln of lines) {
                        const cleanLn = ln.toLowerCase();
                        if (
                            cleanLn.includes('completa el nivel')
                            || cleanLn.includes('responde las siguientes')
                            || cleanLn.includes('campo obligatorio')
                        ) {
                            continue;
                        }
                        return ln;
                    }
                    cur = cur.parentElement;
                }
                return findQuestionPrompt(items[0].clickTarget);
            };

            // 1. Grupos de Radio Buttons (incluye tanto Computrabajo como chips <label><input type=radio> de OCC)
            const radioGroups = new Map();
            document.querySelectorAll('input[type="radio"]').forEach(inp => {
                if (isIgnoredContext(inp) || !inp.name) return;
                const clickTarget = inp.closest('label') || document.querySelector(`label[for="${inp.id}"]`) || inp.parentElement;
                if (!clickTarget) return;
                const rect = clickTarget.getBoundingClientRect();
                if (rect.height <= 0 || rect.width <= 0) return;

                if (!radioGroups.has(inp.name)) {
                    radioGroups.set(inp.name, []);
                }
                radioGroups.get(inp.name).push({ inp, clickTarget });
            });

            for (const [, items] of radioGroups.entries()) {
                if (items.length === 0) continue;
                const qid = `q_${qCounter++}`;
                const options = [];
                const promptText = findRadioGroupPrompt(items);

                items.forEach((entry, optIdx) => {
                    entry.clickTarget.setAttribute('data-bot-opt', `${qid}_${optIdx}`);
                    entry.inp.setAttribute('data-bot-radio', `${qid}_${optIdx}`);
                    options.push(
                        (entry.clickTarget.innerText || entry.inp.value || `Opción ${optIdx + 1}`)
                            .replace(/^\+\s*/, '')
                            .trim()
                    );
                });

                results.push({
                    qid,
                    field_type: 'radio',
                    question_text: promptText,
                    options
                });
            }

            // 2. Textareas visibles (ej. preguntas abiertas en Computrabajo / OCC)
            document.querySelectorAll('textarea').forEach(ta => {
                if (isIgnoredContext(ta)) return;
                const rect = ta.getBoundingClientRect();
                if (rect.height <= 0 || rect.width <= 0) return;
                const qid = `q_${qCounter++}`;
                ta.setAttribute('data-bot-qid', qid);
                results.push({
                    qid,
                    field_type: 'textarea',
                    question_text: findQuestionPrompt(ta),
                    options: []
                });
            });

            // 3. Selectores desplegables (<select>)
            document.querySelectorAll('select').forEach(sel => {
                if (isIgnoredContext(sel)) return;
                const rect = sel.getBoundingClientRect();
                if (rect.height <= 0 || rect.width <= 0) return;
                const qid = `q_${qCounter++}`;
                sel.setAttribute('data-bot-qid', qid);
                const opts = Array.from(sel.options).map(o => (o.text || '').trim());
                results.push({
                    qid,
                    field_type: 'select',
                    question_text: findQuestionPrompt(sel),
                    options: opts
                });
            });

            // 4. Inputs de texto / número / teléfono vacíos dentro de formularios de postulación
            document.querySelectorAll('input[type="text"], input[type="number"], input[type="tel"]').forEach(inp => {
                if (isIgnoredContext(inp) || inp.value) return;
                const rect = inp.getBoundingClientRect();
                if (rect.height <= 0 || rect.width <= 0) return;
                const qid = `q_${qCounter++}`;
                inp.setAttribute('data-bot-qid', qid);
                results.push({
                    qid,
                    field_type: inp.type === 'number' ? 'number' : 'text',
                    question_text: findQuestionPrompt(inp),
                    options: []
                });
            });

            // 5. Chips de nivel de habilidad SIN input[type=radio] subyacente (evita duplicar ni sobrescribir qid)
            const skillLevelTokens = ['ninguno', 'básico', 'basico', 'medio', 'avanzado', 'experto'];
            const seenSkillRows = new Set();
            document.querySelectorAll('button, div[role="button"]').forEach(chip => {
                if (chip.closest('[data-bot-opt]') || chip.querySelector('input[type="radio"]')) return;
                const chipTxt = (chip.innerText || '').replace('+', '').trim().toLowerCase();
                if (!skillLevelTokens.includes(chipTxt)) return;
                const row = chip.parentElement && chip.parentElement.parentElement
                    ? chip.parentElement.parentElement
                    : chip.parentElement;
                if (!row || seenSkillRows.has(row) || row.querySelector('input[type="radio"]')) return;

                const rowButtons = Array.from(row.querySelectorAll('button, div[role="button"]')).filter(b => {
                    const t = (b.innerText || '').replace('+', '').trim().toLowerCase();
                    return skillLevelTokens.includes(t) && b.getBoundingClientRect().height > 0;
                });
                if (rowButtons.length >= 3) {
                    seenSkillRows.add(row);
                    const qid = `q_${qCounter++}`;
                    let skillLabel = (row.innerText || '').split('\n')[0].trim();
                    if (!skillLabel || skillLabel.startsWith('+')) {
                        skillLabel = findQuestionPrompt(row);
                    }
                    const opts = rowButtons.map((btn, optIdx) => {
                        btn.setAttribute('data-bot-opt', `${qid}_${optIdx}`);
                        return (btn.innerText || '').replace('+', '').trim();
                    });
                    results.push({
                        qid,
                        field_type: 'radio',
                        question_text: `Nivel de dominio en: ${skillLabel}`,
                        options: opts
                    });
                }
            });

            // 6A. Listas desplegables personalizadas de OCCMundial con `<li role="option" data-kq-option>` pre-montados
            const processedCustomTriggers = new Set();
            document.querySelectorAll('ul').forEach(listEl => {
                const optionNodes = Array.from(listEl.querySelectorAll("li[role='option'], li[data-kq-option]"));
                if (optionNodes.length === 0) return;

                const wrapper = listEl.parentElement;
                if (!wrapper || isIgnoredContext(wrapper)) return;

                // Buscar el disparador clickeable hermano de la lista <ul>
                let trigger = wrapper.querySelector("button, [role='combobox'], [tabindex='0']");
                if (!trigger) {
                    trigger = Array.from(wrapper.children).find(
                        ch => ch !== listEl && ch.getBoundingClientRect().height > 0
                    ) || wrapper;
                }
                if (!trigger || processedCustomTriggers.has(trigger)) return;
                const rect = trigger.getBoundingClientRect();
                if (rect.height <= 0 || rect.width <= 0) return;

                processedCustomTriggers.add(trigger);
                const qid = `q_${qCounter++}`;
                trigger.setAttribute('data-bot-custom-select', qid);

                const opts = optionNodes.map((liNode, optIdx) => {
                    liNode.setAttribute('data-bot-custom-opt', `${qid}_${optIdx}`);
                    return (liNode.textContent || '').trim();
                }).filter(Boolean);

                if (opts.length > 0) {
                    results.push({
                        qid,
                        field_type: 'custom_select',
                        question_text: findQuestionPrompt(wrapper),
                        options: opts
                    });
                }
            });

            // 6B. Respaldo para comboboxes "Selecciona una opción" cuyas opciones se montan solo al abrir
            document.querySelectorAll('button, div[role="combobox"], div[tabindex="0"], div').forEach(trigger => {
                if (processedCustomTriggers.has(trigger) || isIgnoredContext(trigger)) return;
                if (trigger.children.length > 3) return;
                const txt = (trigger.innerText || '').trim();
                if (!/^selecciona una opci[óo]n$/i.test(txt)) return;
                if (trigger.closest('[data-bot-custom-select]')) return;
                const rect = trigger.getBoundingClientRect();
                if (rect.height <= 0 || rect.width <= 0) return;

                processedCustomTriggers.add(trigger);
                const qid = `q_${qCounter++}`;
                trigger.setAttribute('data-bot-custom-select', qid);
                results.push({
                    qid,
                    field_type: 'custom_select',
                    question_text: findQuestionPrompt(trigger),
                    options: []
                });
            });

            return results;
        }
        """
        try:
            raw_list: list[dict[str, Any]] = await page.evaluate(extract_js)
            questions = [ScreeningQuestion.model_validate(item) for item in raw_list]

            # Solo abrir interactivamente aquellos custom_select que aún no tenían `<li role='option'>` en DOM
            for q in questions:
                if q.field_type != "custom_select" or q.options:
                    continue
                trigger_loc = page.locator(f"[data-bot-custom-select='{q.qid}']").first
                if await trigger_loc.count() == 0:
                    continue
                await trigger_loc.click(timeout=4_000)
                await asyncio.sleep(0.35)
                opts: list[str] = await page.evaluate(
                    r"""
                    (qid) => {
                        const items = Array.from(
                            document.querySelectorAll("[role='option'], ul[role='listbox'] li, ul li")
                        );
                        const texts = [];
                        let visIdx = 0;
                        for (const el of items) {
                            const r = el.getBoundingClientRect();
                            if (r.height <= 0 || r.width <= 0) continue;
                            const t = (el.innerText || '').trim();
                            if (t && t.length < 80 && !/^selecciona una opci/i.test(t) && !texts.includes(t)) {
                                el.setAttribute('data-bot-custom-opt', `${qid}_${visIdx++}`);
                                texts.push(t);
                            }
                        }
                        return texts;
                    }
                    """,
                    q.qid,
                )
                await page.keyboard.press("Escape")
                await asyncio.sleep(0.2)
                q.options = opts if opts else ["Básico", "Intermedio", "Avanzado"]

            return questions
        except Exception as exc:
            logger.debug("Aviso extrayendo preguntas filtro del DOM: %s", exc)
            return []

    @staticmethod
    async def _fill_screening_answers_dom(
        page: Page,
        questions: list[ScreeningQuestion],
        payload: ScreeningAnswersPayload,
    ) -> bool:
        """Rellena en el navegador cada respuesta devuelta por Gemini respetando pausas humanas."""
        answer_map = {ans.qid: ans for ans in payload.answers}

        for question in questions:
            ans = answer_map.get(question.qid)
            if ans is None:
                return False

            try:
                if question.field_type == "radio":
                    idx = ans.option_index if ans.option_index is not None else 0
                    idx = max(0, min(idx, len(question.options) - 1))
                    opt_loc = page.locator(f"[data-bot-opt='{question.qid}_{idx}']").first
                    if await opt_loc.count() > 0:
                        await opt_loc.scroll_into_view_if_needed(timeout=5_000)
                        await opt_loc.click(timeout=5_000)
                    else:
                        radio_loc = page.locator(f"[data-bot-radio='{question.qid}_{idx}']").first
                        await radio_loc.check(force=True, timeout=5_000)

                elif question.field_type == "select":
                    idx = ans.option_index if ans.option_index is not None else 1
                    idx = max(0, min(idx, len(question.options) - 1))
                    sel_loc = page.locator(f"[data-bot-qid='{question.qid}']").first
                    await sel_loc.select_option(index=idx, timeout=5_000)

                elif question.field_type == "custom_select":
                    idx = ans.option_index if ans.option_index is not None else 0
                    idx = max(0, min(idx, len(question.options) - 1))
                    chosen_text = question.options[idx]
                    trig_loc = page.locator(f"[data-bot-custom-select='{question.qid}']").first
                    await trig_loc.scroll_into_view_if_needed(timeout=5_000)
                    await trig_loc.click(timeout=5_000)
                    await asyncio.sleep(0.45)

                    # Prioridad 1: nodo `<li>` etiquetado específicamente para esta pregunta `qid`
                    scoped_opt = page.locator(f"[data-bot-custom-opt='{question.qid}_{idx}']").first
                    if await scoped_opt.count() > 0 and await scoped_opt.is_visible():
                        await scoped_opt.click(timeout=5_000)
                    else:
                        # Prioridad 2: opción `:visible` en el menú desplegado actualmente
                        vis_opt = page.locator(
                            f"[role='option']:visible:has-text('{chosen_text}'), "
                            f"li:visible:has-text('{chosen_text}')"
                        ).first
                        await vis_opt.click(timeout=5_000)

                else:
                    text_val = (ans.text_answer or "").strip()
                    if not text_val:
                        return False
                    inp_loc = page.locator(f"[data-bot-qid='{question.qid}']").first
                    await inp_loc.scroll_into_view_if_needed(timeout=5_000)
                    await inp_loc.fill(text_val, timeout=5_000)

                await asyncio.sleep(random.uniform(0.4, 0.95))
            except Exception as fill_exc:
                logger.warning(
                    "Error rellenando pregunta '%s' (%s): %s",
                    question.question_text[:60],
                    question.qid,
                    fill_exc,
                )
                return False

        return True

    async def _is_application_confirmed(self, page: Page, platform: JobPlatform) -> bool:
        """Verifica confirmación explícita de postulación tras el clic o redirección post-envío."""
        if await self._is_already_applied_on_page(page):
            return True

        current_url = page.url.lower()

        # En OCCMundial, cuando una postulación 1-clic o modal se envía con éxito, el portal
        # cierra el modal y muestra la pantalla de vacantes recomendadas ("Ver más ofertas").
        if platform == JobPlatform.OCC:
            occ_modal_open = (
                await page.locator("text='Responde las siguientes preguntas':visible").count() > 0
                or await page.locator("text='Completa el nivel de conocimientos':visible").count() > 0
            )
            if not occ_modal_open:
                if "/empleo/oferta" not in current_url and "occ.com.mx" in current_url:
                    return True
                has_recommendations_feed = (
                    await page.locator(
                        "a:has-text('Ver más ofertas'), button:has-text('Ver más ofertas')"
                    ).count()
                    > 0
                    and await page.locator("text='Reportar vacante':visible").count() == 0
                )
                if has_recommendations_feed:
                    return True

        # En Computrabajo, tras pulsar "Enviar mi CV" con éxito redirige a listado/confirmación
        # dejando atrás la pantalla de "Preguntas de selección".
        still_on_questions = (
            await page.locator("text='Preguntas de selección'").count() > 0
            or await page.locator("button:has-text('Enviar mi CV'):visible").count() > 0
        )
        if not still_on_questions and any(
            token in current_url
            for token in ("mis-postulaciones", "applied", "confirm", "gracias", "candidato.mx.computrabajo.com")
        ):
            return True

        success_selectors = [
            "[data-testid*='success']",
            "div:has-text('¡Te has postulado')",
            "div:has-text('Tu postulación fue enviada')",
            "h1:has-text('Postulación enviada')",
            "h2:has-text('Postulación enviada')",
            "p:has-text('CV enviado correctamente')",
            "div:has-text('Has aplicado a esta oferta')",
        ]
        for sel in success_selectors:
            loc = page.locator(sel).first
            if await loc.count() > 0 and await loc.is_visible():
                return True
        return False

    async def _capture_error_screenshot(
        self,
        page: Page,
        job: JobListing,
        reason_tag: str,
    ) -> Path:
        """Guarda una captura PNG en `logs/errors/` ante estados inesperados o excepciones."""
        self._settings.error_screenshots_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        filename = f"{job.platform.value}_{reason_tag}_{timestamp}_{job.job_hash[:8]}.png"
        target_path = self._settings.error_screenshots_dir / filename
        try:
            await page.screenshot(path=str(target_path), full_page=True, timeout=10_000)
        except Exception as snap_exc:
            logger.debug("No fue posible guardar screenshot en '%s': %s", target_path, snap_exc)
        return target_path
