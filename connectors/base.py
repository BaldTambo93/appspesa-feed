"""Interfaccia comune dei connettori e logger di esecuzione."""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path

from extraction import normalize_space
from models import CatalogOfferItem, utc_now_iso


class LocationNotCoveredError(Exception):
    """Sollevata da setup_location() quando il CAP non è coperto dal servizio.

    main.py la intercetta, registra l'avviso "CAP non coperto" nel log e salta il
    connettore proseguendo con i supermercati successivi.
    """

    def __init__(self, chain_label: str, cap: str, reason: str = "") -> None:
        self.chain_label = chain_label
        self.cap = str(cap)
        self.reason = (reason or "").strip()
        message = f"CAP {self.cap} non coperto da {chain_label}"
        if self.reason:
            message += f": {self.reason}"
        super().__init__(message)


class CatalogCrawlError(RuntimeError):
    """Errore temporaneo durante la scansione di una categoria (rete/timeout/pagina non caricata).

    main.py non marca la categoria come completata nel checkpoint, cosi' il run successivo
    la riprova, e interrompe la catena dopo alcuni errori consecutivi.
    """


class RunLogger:
    """Stampa a console, salva il log su file e raccoglie i problemi di selettore."""

    def __init__(self, log_path: str | Path, issues_path: str | Path | None = None) -> None:
        self.log_path = Path(log_path)
        self.issues_path = Path(issues_path) if issues_path else None
        self.lines: list[str] = []
        self.issues: list[dict] = []
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def _emit(self, level: str, message: str) -> None:
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {level:<5} {message}"
        self.lines.append(line)
        try:
            print(line, flush=True)
        except UnicodeEncodeError:
            print(line.encode("ascii", "replace").decode("ascii"), flush=True)

    def info(self, message: str) -> None:
        self._emit("INFO", message)

    def warn(self, message: str) -> None:
        self._emit("WARN", message)

    def error(self, message: str) -> None:
        self._emit("ERROR", message)

    def issue(self, chain: str, step: str, problem: str, selector: str | None = None, url: str | None = None) -> None:
        """Registra un selettore/estrattore da verificare (finito anche in output/selector_report.json)."""
        entry: dict = {"timestamp": utc_now_iso(), "chain": chain, "step": step, "problem": problem}
        if selector:
            entry["selector"] = selector
        if url:
            entry["url"] = url
        self.issues.append(entry)
        extra = f" | selettore: {selector}" if selector else ""
        self._emit("WARN", f"[{chain}] SELETTORE DA VERIFICARE [{step}]: {problem}{extra}")

    def flush(self) -> None:
        """Scrive il file di log completo con in coda il riepilogo dei selettori da aggiornare."""
        footer: list[str] = ["", "=" * 78, "RIEPILOGO SELETTORI DA AGGIORNARE", "=" * 78]
        if self.issues:
            footer.append(f"Trovati {len(self.issues)} problemi / selettori da verificare:")
            for i, item in enumerate(self.issues, 1):
                footer.append(f"{i}. [{item['chain']}] step: {item['step']}")
                footer.append(f"   problema: {item['problem']}")
                if item.get("selector"):
                    footer.append(f"   selettore: {item['selector']}")
                if item.get("url"):
                    footer.append(f"   url: {item['url']}")
            footer.extend(
                [
                    "",
                    "Come intervenire: apri connectors/<catena>.py, aggiorna i selettori indicati",
                    "(o il parsing nell'estrattore) e rilancia. Gli HTML di debug sono in output/debug/.",
                ]
            )
        else:
            footer.append("Nessun problema di selettori rilevato in questa esecuzione.")
        footer.append("=" * 78)
        self.log_path.write_text("\n".join(self.lines + footer) + "\n", encoding="utf-8")
        if self.issues_path:
            self.issues_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "generatedAt": utc_now_iso(),
                "totalIssues": len(self.issues),
                "issues": self.issues,
            }
            self.issues_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


class BaseConnector(ABC):
    """Base dei connettori supermercato.

    Ogni catena implementa:
      - setup_location(page, cap) -> bool
      - search_products(page, query, max_items=40) -> list[CatalogOfferItem]

    Attributi di classe da personalizzare:
      chain_id            es. "conad" (usato in id e supermarketId)
      chain_label         es. "Conad"
      default_name_template  nome mostrato se il punto vendita non è noto
      homepage            URL di partenza
      SELECTORS           dizionario dei selettori principali (facile da aggiornare)
    """

    chain_id: str = ""
    chain_label: str = ""
    homepage: str = ""
    default_name_template: str = "{chain_label} - CAP {cap}"
    SELECTORS: dict[str, str] = {}
    # True per catene in cui da ospite l'API non mostra i prezzi (es. Coop): main.py
    # interrompe la catena dopo 2 categorie senza prezzi invece di sprecare centinaia di richieste.
    prices_require_login: bool = False

    def __init__(
        self,
        logger: RunLogger,
        *,
        cap: str,
        headless: bool = False,
        delay_range: tuple[float, float] = (0.8, 2.2),
        debug_dir: str | Path = "output/debug",
    ) -> None:
        self.logger = logger
        self.cap = str(cap).strip()
        self.headless = bool(headless)
        self.delay_min = float(delay_range[0])
        self.delay_max = max(float(delay_range[1]), self.delay_min)
        self.debug_dir = Path(debug_dir)
        self.supermarket_name = self.default_name_template.format(chain_label=self.chain_label, cap=self.cap)
        self._store_ready = False
        self.last_crawl_stats: dict | None = None
        # True quando il CAP non è coperto dal servizio: main.py salta il connettore.
        self.cap_not_covered = False
        # True quando il fallback manuale non ha senso (es. CAP non coperto dal servizio)
        self.skip_manual = False
        # True quando main.py deve forzare la riselezione del punto vendita per il CAP
        # corrente (es. esecuzione Multi-CAP: il browser e' condiviso tra piu' CAP).
        self.force_relocation = False

    # ------------------------------------------------------------------ #
    # Comportamento "umano": pause e digitazione randomizzate
    # ------------------------------------------------------------------ #
    async def human_pause(self, low: float | None = None, high: float | None = None) -> None:
        lo = self.delay_min if low is None else float(low)
        hi = self.delay_max if high is None else float(high)
        if hi < lo:
            lo, hi = hi, lo
        await asyncio.sleep(random.uniform(lo, hi))

    async def human_type(self, locator, text: str, min_delay_ms: int = 45, max_delay_ms: int = 130) -> None:
        delay = random.randint(min_delay_ms, max_delay_ms)
        await locator.press_sequentially(str(text), delay=delay)

    # ------------------------------------------------------------------ #
    # Utility Playwright
    # ------------------------------------------------------------------ #
    async def wait_visible(self, page, selector: str, timeout_ms: int = 10000, poll_ms: int = 250):
        """Attende che almeno un elemento che matcha `selector` sia visibile."""
        deadline = time.monotonic() + timeout_ms / 1000.0
        chain = f"{selector} >> visible=true"
        while time.monotonic() < deadline:
            try:
                loc = page.locator(chain)
                if await loc.count() > 0:
                    return loc.first
            except Exception:
                pass
            await asyncio.sleep(poll_ms / 1000.0)
        return None

    async def wait_any_visible(self, page, selectors: list[str], timeout_ms: int = 10000, poll_ms: int = 250):
        """Ritorna (locator, selettore) del primo selettore visibile, oppure None."""
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline:
            for selector in selectors:
                try:
                    loc = page.locator(f"{selector} >> visible=true")
                    if await loc.count() > 0:
                        return loc.first, selector
                except Exception:
                    continue
            await asyncio.sleep(poll_ms / 1000.0)
        return None

    async def safe_click(self, locator, timeout_ms: int = 6000) -> bool:
        """Click reale; se un overlay blocca il puntatore prova il click DOM dell'elemento."""
        try:
            await locator.scroll_into_view_if_needed(timeout=timeout_ms)
        except Exception:
            pass
        try:
            await locator.click(timeout=timeout_ms)
            return True
        except Exception:
            pass
        try:
            await locator.evaluate("el => el.click()")
            return True
        except Exception:
            return False

    async def dismiss_cookie_banner(self, page) -> bool:
        """Chiude i banner cookie più comuni (OneTrust, Didomi, ecc.)."""
        candidates = [
            "#onetrust-reject-all-handler",
            "#onetrust-accept-btn-handler",
            "button:has-text('RIFIUTA TUTTI I COOKIE')",
            "button:has-text('ACCETTA TUTTI I COOKIE')",
            "button:has-text('Continua senza accettare')",
            "button:has-text('accetta tutti')",
            "button:has-text('Rifiuta tutti')",
            "button:has-text('Accetta tutti')",
            "button:has-text('Ho capito')",
        ]
        for selector in candidates:
            try:
                loc = page.locator(f"{selector} >> visible=true")
                if await loc.count() > 0:
                    clicked = await self.safe_click(loc.first, timeout_ms=3000)
                    if clicked:
                        await self.human_pause(0.5, 1.1)
                        return True
            except Exception:
                continue
        return False

    async def save_debug_html(self, page, tag: str) -> str | None:
        """Salva HTML e screenshot della pagina per capire quale selettore aggiornare."""
        try:
            self.debug_dir.mkdir(parents=True, exist_ok=True)
            safe_tag = re.sub(r"[^a-zA-Z0-9_-]+", "_", tag)[:50]
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            base = self.debug_dir / f"{self.chain_id}_{stamp}_{safe_tag}"
            html_path = base.with_suffix(".html")
            html_path.write_text(await page.content(), encoding="utf-8")
            try:
                await page.screenshot(path=str(base.with_suffix(".png")), full_page=False)
            except Exception:
                pass
            self.logger.info(f"[{self.chain_id}] Debug pagina salvato: {html_path}")
            return str(html_path)
        except Exception as exc:
            self.logger.warn(f"[{self.chain_id}] Impossibile salvare il debug HTML: {type(exc).__name__}: {exc}")
            return None

    # ------------------------------------------------------------------ #
    # Interfaccia per i connettori
    # ------------------------------------------------------------------ #
    @abstractmethod
    async def setup_location(self, page, cap: str) -> bool:
        """Imposta CAP / punto vendita sul sito. Ritorna True se il contesto è pronto."""

    @abstractmethod
    async def search_products(self, page, query: str, max_items: int = 40) -> list[CatalogOfferItem]:
        """Cerca `query` e ritorna le offerte normalizzate trovate."""

    async def check_location(self, page) -> bool:
        """Verifica se il punto vendita è già attivo nella pagina corrente."""
        return self._store_ready

    # ------------------------------------------------------------------ #
    # Full catalog: scoperta categorie e scansione completa
    # ------------------------------------------------------------------ #
    @staticmethod
    def pretty_label(text: str) -> str:
        """Rende leggibili le etichette tutte in maiuscolo dei menu ('LATTE E UOVA' -> 'Latte e Uova')."""
        raw = normalize_space(text)
        if not raw:
            return ""
        letters = [c for c in raw if c.isalpha()]
        if not letters:
            return raw
        upper_ratio = sum(1 for c in letters if c.isupper()) / len(letters)
        if upper_ratio < 0.6:
            return raw
        small = {
            "e", "ed", "di", "del", "dello", "della", "dei", "degli", "delle", "con", "per",
            "al", "allo", "alla", "ai", "agli", "alle", "in", "da", "dal", "dalla", "su", "sul",
            "sulla", "a", "o", "il", "lo", "la", "i", "gli", "le", "l", "un", "uno", "una",
        }
        out: list[str] = []
        for idx, word in enumerate(raw.split(" ")):
            core = re.sub(r"[^\w]", "", word).lower()
            if idx > 0 and core in small:
                out.append(word.lower())
            elif any(ch.isdigit() for ch in word):
                out.append(word)
            elif word.isupper():
                out.append(word[:1].upper() + word[1:].lower())
            else:
                out.append(word)
        return " ".join(out)

    @staticmethod
    def build_category_info(*, id: str, name: str, path: list[str] | None = None, url: str = "", **extra) -> dict:
        """Costruisce un nodo categoria normalizzato a partire dal menu del supermercato.

        `path` è la gerarchia letta dal menu, dal livello più alto alla foglia
        (es. ["Latte, Yogurt e Uova", "Latte"]). Nel feed:
          - `category`    = primo livello del menu (categoria del reparto)
          - `subcategory` = livelli successivi uniti con " > " ("" se categoria di primo livello)
        """
        clean_name = normalize_space(str(name or ""))
        clean_path = [normalize_space(str(p)) for p in (path or []) if normalize_space(str(p))]
        if clean_name and not clean_path:
            clean_path = [clean_name]
        category = clean_path[0] if clean_path else clean_name
        subcategory = " > ".join(clean_path[1:]) if len(clean_path) > 1 else ""
        info = {
            "id": str(id),
            "key": str(id),
            "name": clean_name or category,
            "path": clean_path,
            "category": category,
            "subcategory": subcategory,
            "url": url,
        }
        info.update(extra)
        return info

    @staticmethod
    def apply_category_context(
        item: CatalogOfferItem,
        category_info: dict,
        *,
        category: str | None = None,
        subcategory: str | None = None,
    ) -> CatalogOfferItem:
        """Applica `category`/`subcategory` dal nodo categoria (o valori espliciti)."""
        cat = normalize_space(
            str(category if category is not None else (category_info.get("category") or category_info.get("name") or ""))
        )
        sub = normalize_space(
            str(subcategory if subcategory is not None else (category_info.get("subcategory") or ""))
        )
        updates: dict = {}
        if cat:
            updates["category"] = cat
        if sub:
            updates["subcategory"] = sub
        return item.model_copy(update=updates) if updates else item

    async def discover_categories(self, page) -> list[dict]:
        """Scopre dal menu del portale tutte le categorie/sottocategorie da scansionare.

        Ritorna una lista di dict (vedi `build_category_info`) con almeno:
        `id`, `name`, `path`, `category`, `subcategory`, `url`.
        """
        raise NotImplementedError(f"{self.chain_label}: discover_categories() non implementato")

    async def crawl_category(self, page, category_info: dict) -> list[CatalogOfferItem]:
        """Scorre tutte le pagine / l'infinite scroll della categoria fino all'esaurimento.

        Non applica alcun limite `max_items`: ritorna tutti i prodotti trovati con
        `category`/`subcategory` reali letti dal menu.
        """
        raise NotImplementedError(f"{self.chain_label}: crawl_category() non implementato")

    def manual_hint(self) -> str:
        """Istruzioni mostrate all'utente quando serve completare la scelta a mano."""
        return (
            f"Nel browser aperto completa la scelta del punto vendita per il CAP {self.cap} "
            f"({self.chain_label}). Se il sito mostra una verifica, completala manualmente."
        )
