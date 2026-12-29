"""AppSpesa-FeedBuilder - entry point.

Esegue i connettori abilitati in config.json per tutti i CAP configurati (`caps`)
e per tutte le query, deduplica per `id` (`{chainId}-{storeProductId}-{cap}`) e salva:
  - output/price_feed.json      feed standardizzato (schemaVersion 2, Multi-CAP)
  - output/run_log.txt          log completo + riepilogo selettori da aggiornare
  - output/selector_report.json problemi di selettori/estrazione in formato JSON
  - output/debug/*.html|png     snapshot delle pagine in caso di problemi

Multi-CAP:
  config.json usa `"caps": ["21021", "20121"]`; per retrocompatibilita' e' ancora
  accettato il vecchio campo singolo `"cap": "21021"` (usato solo se `caps` manca).
  Per ogni CAP viene eseguito il ciclo dei connettori abilitati; ogni offerta porta
  il `cap` effettivamente interrogato e un `id` univoco per CAP. Lo stesso prodotto
  su CAP diversi resta distinto (l'app mobile filtra per CAP locale e usa gli altri
  CAP come riferimento nazionale); si deduplica solo a parita' di id.

Browser:
  Per impostazione predefinita (`browser_mode: "auto"`) il tool avvia il Chrome/Edge
  installato sul PC con un profilo dedicato e vi si collega via CDP (Playwright
  connect_over_cdp). Rispetto al Chromium incluso in Playwright, il Chrome reale non
  viene avviato con i flag di automazione: i siti che usano protezioni anti-bot
  (es. Conad, Esselunga) funzionano normalmente e l'utente può anche intervenire a
  mano nella finestra (CAP/negozio/login/verifica). Non viene aggirato alcun CAPTCHA
  e non viene forzato alcun token: se il sito richiede una verifica, va completata
  manualmente nel browser visibile.
  Con `browser_mode: "playwright"` (o se Chrome non è trovato, o con --headless)
  viene usato il Chromium di Playwright.

Uso:
  python main.py [--config config.json] [--caps 21021,20121 | --cap 21021] [--headless] [--browser auto|chrome_cdp|playwright] [--mode full_catalog|queries_only] [--merge-only] [--publish]
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import traceback
import urllib.request
from datetime import datetime
from pathlib import Path

from playwright.async_api import async_playwright

from connectors import get_connector
from connectors.base import CatalogCrawlError, LocationNotCoveredError, RunLogger
from extraction import fold, normalize_space
from flyers.base_flyer import FlyerExtractionResult
from flyers.registry import get_flyer_extractor, resolve_flyer_chain_ids
from models import CatalogOfferItem, build_item_id, utc_now_iso


DEFAULT_CONFIG: dict = {
    # "full_catalog": scopre tutte le categorie dal menu e le scorre fino in fondo,
    #                 con checkpoint per categoria e output minificato + gzip.
    # "queries_only": comportamento storico (solo categories_or_queries).
    "mode": "full_catalog",
    # Multi-CAP: lista dei CAP da interrogare. Retrocompatibilita': se "caps" manca
    # (o e' vuoto) viene usato il vecchio campo singolo "cap".
    "caps": [],
    "cap": "21021",
    "categories_or_queries": [],
    "enabled_connectors": ["conad", "esselunga"],
    # Connettori temporaneamente saltati (es. sito irraggiungibile): i loro checkpoint
    # esistenti restano comunque inclusi nel feed finale.
    "skip_connectors": [],
    # Estrattori volantini digitali / vetrine promozionali (discount e insegne senza e-commerce).
    "enabled_flyers": [],
    # Timeout per singola insegna volantini (secondi).
    "flyer_timeout_seconds": 240,
    "max_items_per_query": 40,
    # Solo per full_catalog (test/selezione parziale): lista di sottostringhe
    # (applicata a tutte le catene) oppure dict {"conad": ["pasta e riso"], ...}.
    # Vuoto = tutte le categorie.
    "full_catalog_category_filter": [],
    # In full_catalog: dopo N errori consecutivi di scansione categoria sulla stessa catena/CAP
    # interrompe quella catena (le categorie non completate restano da riprendere dal checkpoint).
    "max_consecutive_category_errors": 3,
    "headless": False,
    "manual_fallback": True,
    "delay_min_seconds": 0.8,
    "delay_max_seconds": 2.2,
    # --- browser ---
    # auto      : Chrome/Edge reale via CDP se disponibile, altrimenti Chromium Playwright
    # chrome_cdp: forza Chrome/Edge reale via CDP (fallback a Playwright se non trovato)
    # playwright: Chromium incluso in Playwright
    "browser_mode": "auto",
    "chrome_path": "",
    "cdp_port": 9333,
    "cdp_user_data_dir": "browser_profile_chrome",
    "user_data_dir": "browser_profile",
    # --- output ---
    "checkpoints_dir": "output/checkpoints",
    "output_file": "output/price_feed.json",
    "output_gz_file": "output/price_feed.json.gz",
    "log_file": "output/run_log.txt",
    "selector_report_file": "output/selector_report.json",
    "debug_dir": "output/debug",
    # --- pubblicazione feed su GitHub ---
    # Branch dedicato (storia a commit singolo, force-push): evita di far crescere
    # il repo con un binario da ~8 MB a ogni aggiornamento.
    "publish_branch": "feed-data",
    "publish_min_items": 100,
    "publish_max_drop_percent": 30.0,
    "publish_allow_shrink": False,
}

PATH_KEYS = (
    "user_data_dir",
    "cdp_user_data_dir",
    "checkpoints_dir",
    "output_file",
    "output_gz_file",
    "log_file",
    "selector_report_file",
    "debug_dir",
)

BROWSER_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)


def _reconfigure_stdio() -> None:
    """Evita errori di encoding su console Windows (accenti, simbolo €)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def normalize_caps(raw_caps, raw_cap=None) -> list[str]:
    """Normalizza i CAP da `caps` (lista o stringa) o, in fallback, dal vecchio `cap` singolo."""
    candidates: list[str] = []
    if isinstance(raw_caps, str):
        candidates = [part for part in re.split(r"[,;\s]+", raw_caps) if part.strip()]
    elif isinstance(raw_caps, (list, tuple)):
        candidates = [str(item) for item in raw_caps if item is not None]
    caps: list[str] = []
    for value in candidates:
        cap = normalize_space(str(value))
        if cap and cap not in caps:
            caps.append(cap)
    if caps:
        return caps
    legacy = normalize_space(str(raw_cap or ""))
    return [legacy] if legacy else []


def load_config(config_path: Path) -> dict:
    if not config_path.exists():
        raise FileNotFoundError(f"File di configurazione non trovato: {config_path}")
    raw = json.loads(config_path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError("config.json deve contenere un oggetto JSON")
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(raw)

    caps = normalize_caps(raw.get("caps"), raw.get("cap"))
    if not caps:
        raise ValueError("'caps' mancante in config.json (oppure 'cap' singolo)")
    cfg["caps"] = caps
    # Retrocompatibilita': "cap" resta valorizzato con il primo CAP della lista.
    cfg["cap"] = caps[0]

    mode = normalize_space(str(cfg.get("mode") or "full_catalog")).lower()
    if mode in ("full", "full_catalog", "catalog", "full-catalog"):
        mode = "full_catalog"
    elif mode in ("queries", "queries_only", "query", "search"):
        mode = "queries_only"
    else:
        raise ValueError("'mode' non valido in config.json: usa 'full_catalog' o 'queries_only'")
    cfg["mode"] = mode

    raw_filter = cfg.get("full_catalog_category_filter")
    if isinstance(raw_filter, dict):
        cfg["full_catalog_category_filter"] = {
            str(k).strip().lower(): [
                normalize_space(str(x)) for x in (v if isinstance(v, list) else [v]) if normalize_space(str(x))
            ]
            for k, v in raw_filter.items()
        }
    elif isinstance(raw_filter, str):
        cfg["full_catalog_category_filter"] = [x for part in re.split(r"[;,]+", raw_filter) if (x := normalize_space(part))]
    elif isinstance(raw_filter, list):
        cfg["full_catalog_category_filter"] = [normalize_space(str(x)) for x in raw_filter if normalize_space(str(x))]
    else:
        cfg["full_catalog_category_filter"] = []

    queries = cfg.get("categories_or_queries")
    if not isinstance(queries, list):
        raise ValueError("'categories_or_queries' deve essere una lista di stringhe")
    cfg["categories_or_queries"] = [normalize_space(str(q)) for q in queries if normalize_space(str(q))]
    if not cfg["categories_or_queries"] and mode != "full_catalog":
        raise ValueError("'categories_or_queries' è vuota: aggiungi almeno una ricerca (oppure usa mode 'full_catalog')")

    enabled = cfg.get("enabled_connectors")
    if not isinstance(enabled, list):
        raise ValueError("'enabled_connectors' deve essere una lista di nomi connettore")
    cfg["enabled_connectors"] = [str(c).strip().lower() for c in enabled if str(c).strip()]
    raw_skip = cfg.get("skip_connectors")
    if raw_skip is None:
        raw_skip = []
    elif isinstance(raw_skip, str):
        raw_skip = [part for part in re.split(r"[,;\s]+", raw_skip) if part.strip()]
    if not isinstance(raw_skip, list):
        raise ValueError("'skip_connectors' deve essere una lista di nomi connettore")
    cfg["skip_connectors"] = [str(c).strip().lower() for c in raw_skip if str(c).strip()]

    raw_flyers = cfg.get("enabled_flyers")
    if raw_flyers is None:
        raw_flyers = []
    elif isinstance(raw_flyers, str):
        raw_flyers = [part for part in re.split(r"[,;\s]+", raw_flyers) if part.strip()]
    if not isinstance(raw_flyers, list):
        raise ValueError("'enabled_flyers' deve essere una lista di nomi (es. ['lidl', 'eurospin'])")
    cfg["enabled_flyers"] = []
    for name in raw_flyers:
        clean = str(name).strip().lower()
        if clean and clean not in cfg["enabled_flyers"]:
            cfg["enabled_flyers"].append(clean)
    if not cfg["enabled_connectors"] and not cfg["enabled_flyers"]:
        raise ValueError("'enabled_connectors' e 'enabled_flyers' sono vuote: abilita almeno un connettore o volantino")

    try:
        cfg["max_items_per_query"] = max(1, int(cfg.get("max_items_per_query") or 40))
    except (TypeError, ValueError):
        cfg["max_items_per_query"] = 40
    try:
        cfg["flyer_timeout_seconds"] = max(10, int(cfg.get("flyer_timeout_seconds") or 240))
    except (TypeError, ValueError):
        cfg["flyer_timeout_seconds"] = 240

    cfg["publish_branch"] = normalize_space(str(cfg.get("publish_branch") or "feed-data"))
    try:
        cfg["publish_min_items"] = max(0, int(cfg.get("publish_min_items") if cfg.get("publish_min_items") is not None else 100))
    except (TypeError, ValueError):
        cfg["publish_min_items"] = 100
    try:
        cfg["publish_max_drop_percent"] = min(100.0, max(0.0, float(cfg.get("publish_max_drop_percent") if cfg.get("publish_max_drop_percent") is not None else 30.0)))
    except (TypeError, ValueError):
        cfg["publish_max_drop_percent"] = 30.0
    cfg["publish_allow_shrink"] = bool(cfg.get("publish_allow_shrink", False))
    try:
        cfg["max_consecutive_category_errors"] = max(1, int(cfg.get("max_consecutive_category_errors") or 3))
    except (TypeError, ValueError):
        cfg["max_consecutive_category_errors"] = 3
    cfg["headless"] = bool(cfg.get("headless", False))
    cfg["manual_fallback"] = bool(cfg.get("manual_fallback", True))
    try:
        cfg["delay_min_seconds"] = max(0.0, float(cfg.get("delay_min_seconds", 0.8)))
        cfg["delay_max_seconds"] = max(cfg["delay_min_seconds"], float(cfg.get("delay_max_seconds", 2.2)))
    except (TypeError, ValueError):
        cfg["delay_min_seconds"], cfg["delay_max_seconds"] = 0.8, 2.2

    mode = normalize_space(str(cfg.get("browser_mode") or "auto")).lower()
    cfg["browser_mode"] = mode if mode in ("auto", "chrome_cdp", "playwright") else "auto"
    try:
        cfg["cdp_port"] = int(cfg.get("cdp_port") or 9333)
    except (TypeError, ValueError):
        cfg["cdp_port"] = 9333
    return cfg


# --------------------------------------------------------------------------- #
# Browser: Chrome/Edge reale via CDP (fallback: Chromium di Playwright)
# --------------------------------------------------------------------------- #

def find_browser_executable(cfg: dict) -> str | None:
    explicit = normalize_space(str(cfg.get("chrome_path") or ""))
    if explicit:
        expanded = os.path.expandvars(os.path.expanduser(explicit))
        return expanded if Path(expanded).exists() else None
    for candidate in BROWSER_CANDIDATES:
        if candidate and Path(candidate).exists():
            return candidate
    for name in ("chrome", "google-chrome", "chromium", "chromium-browser", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _cdp_probe(port: int, timeout: float = 0.5) -> dict | None:
    """Ritorna /json/version se sulla porta risponde un Chrome con CDP attivo."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        if isinstance(data, dict) and data.get("webSocketDebuggerUrl"):
            return data
    except Exception:
        return None
    return None


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def _find_free_port(start: int, attempts: int = 40) -> int:
    for port in range(start, min(start + attempts, 65535)):
        if port > 1024 and _port_is_free(port):
            return port
    return start


async def _wait_cdp(port: int, timeout_s: float = 45.0) -> dict | None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        data = await asyncio.to_thread(_cdp_probe, port)
        if data:
            return data
        await asyncio.sleep(0.4)
    return None


async def open_browser_session(pw, cfg: dict, logger: RunLogger, *, headless: bool):
    """Apre il browser e ritorna (page, closer, descrizione).

    Prova il Chrome/Edge reale via CDP (browser visibile), altrimenti usa il Chromium
    di Playwright. Il closer è una coroutine che chiude tutto in modo pulito.
    """
    mode = str(cfg.get("browser_mode") or "auto").lower()
    user_data_dir = Path(cfg["user_data_dir"])
    cdp_profile = Path(cfg.get("cdp_user_data_dir") or "browser_profile_chrome")

    use_cdp = mode in ("auto", "chrome_cdp") and not headless
    exe = find_browser_executable(cfg) if use_cdp else None
    if use_cdp and exe is None:
        logger.warn(
            "Chrome/Edge non trovato sul PC (imposta 'chrome_path' in config.json). "
            "Uso il Chromium di Playwright: alcuni siti con protezioni anti-bot potrebbero bloccare la conferma del negozio."
        )
    if use_cdp and exe is not None:
        port = int(cfg.get("cdp_port") or 9333)
        cdp_profile.mkdir(parents=True, exist_ok=True)
        existing = await asyncio.to_thread(_cdp_probe, port)
        proc: subprocess.Popen | None = None
        if existing is not None:
            logger.info(f"Chrome CDP già attivo sulla porta {port}: riuso la sessione esistente.")
        else:
            if not _port_is_free(port):
                new_port = _find_free_port(port + 1)
                logger.info(f"Porta CDP {port} occupata: uso la porta {new_port}.")
                port = new_port
            cmd = [
                exe,
                f"--remote-debugging-port={port}",
                f"--user-data-dir={cdp_profile.resolve()}",
                "--no-first-run",
                "--no-default-browser-check",
                "--lang=it-IT",
                "--window-size=1440,950",
                "about:blank",
            ]
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception as exc:
                logger.warn(f"Avvio Chrome reale non riuscito ({type(exc).__name__}: {exc}); uso il Chromium di Playwright.")
                proc = None
        if proc is not None or existing is not None:
            info = await _wait_cdp(port, 50.0)
            if info is not None:
                try:
                    browser = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=20000)
                    context = browser.contexts[0] if browser.contexts else None
                    if context is None:
                        context = await browser.new_context(locale="it-IT", viewport={"width": 1440, "height": 950})
                    page = context.pages[0] if context.pages else await context.new_page()

                    async def close_cdp() -> None:
                        try:
                            cdp = await browser.new_browser_cdp_session()
                            await cdp.send("Browser.close")
                        except Exception:
                            pass
                        try:
                            await asyncio.wait_for(browser.close(), timeout=5)
                        except Exception:
                            pass
                        if proc is not None:
                            try:
                                await asyncio.to_thread(proc.wait, 5)
                            except Exception:
                                pass
                            if proc.poll() is None:
                                try:
                                    proc.terminate()
                                except Exception:
                                    pass

                    desc = f"Chrome reale via CDP (porta {port}, {Path(exe).name}, profilo {cdp_profile.name})"
                    return page, close_cdp, desc
                except Exception as exc:
                    logger.warn(f"Connessione CDP a Chrome fallita ({type(exc).__name__}: {exc}); uso il Chromium di Playwright.")
                    if proc is not None and proc.poll() is None:
                        try:
                            proc.terminate()
                        except Exception:
                            pass
            else:
                logger.warn(
                    "Chrome è stato avviato ma la porta CDP non risponde. "
                    "Se hai già una finestra Chrome aperta con lo stesso profilo, chiudila e rilancia; uso il Chromium di Playwright."
                )
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass

    if headless and mode in ("auto", "chrome_cdp"):
        logger.info("headless=true: uso il Chromium di Playwright in modalità headless (i siti anti-bot possono bloccare).")
    user_data_dir.mkdir(parents=True, exist_ok=True)
    context = await pw.chromium.launch_persistent_context(
        user_data_dir=str(user_data_dir.resolve()),
        headless=headless,
        locale="it-IT",
        viewport={"width": 1440, "height": 950},
        args=["--lang=it-IT"],
        accept_downloads=False,
    )
    page = context.pages[0] if context.pages else await context.new_page()

    async def close_pw() -> None:
        try:
            await context.close()
        except Exception:
            pass

    desc = "Chromium di Playwright" + (" (headless)" if headless else " (visibile)")
    return page, close_pw, desc


def _item_for_cap(item: CatalogOfferItem, cap: str) -> CatalogOfferItem:
    """Garantisce `cap` effettivo e ID univoco `{chainId}-{storeProductId}-{cap}`."""
    expected_id = build_item_id(item.supermarketId, item.storeProductId, cap)
    if item.cap == cap and item.id == expected_id:
        return item
    return item.model_copy(update={"cap": cap, "id": expected_id})


# --------------------------------------------------------------------------- #
# Full catalog: macro-categorie, checkpoint per categoria, merge finale
# --------------------------------------------------------------------------- #
# L'ordine conta: le regole più specifiche vengono prima (es. "Pasta all'uovo" -> Dispensa
# e non Latticini e uova per la parola "uovo").
_MACRO_RULES: list[tuple[tuple[str, ...], str]] = [
    (("bimbo", "infanzia", "giocattol", "puericultura"), "Bimbo e giocattoli"),
    (("animale", "animali", "pet"), "Animali"),
    (("salute", "benessere", "farmac", "integrator", "dietetic", "intolleran"), "Salute e benessere"),
    (("frutta", "verdura", "ortofrutta", "ortaggi"), "Ortofrutta"),
    (("carne", "salumi", "salume", "wurstel"), "Carni e salumi"),
    (("pesce", "sushi", "ittic", "crostacei", "molluschi"), "Pesce"),
    (("surgelat", "gelat"), "Surgelati e gelati"),
    (("acqua", "bibite", "bevande", "bibita", "succhi", "birra", "vino", "liquori", "alcolici", "spumant"), "Bevande"),
    (("pane", "panetteria", "panificati", "colazione", "biscott", "dolci", "dolce", "caffe", "caffè", "merendine",
      "cereali", "caramelle", "cioccolat", "pasticceria", "snack"), "Pane, colazione e dolci"),
    (("pasta", "riso", "farina", "passata", "sughi", "sugo", "conserv", "olio", "condiment", "zucchero", "tonno",
      "legumi", "piatti pronti", "gastronomia", "dispensa", "scatolame", "aceto", "sale", "spezie", "salse",
      "cous cous", "gnocchi"), "Dispensa"),
    (("latte", "yogurt", "formagg", "latticin", "uova", "uovo", "burro", "panna"), "Latticini e uova"),
    (("detersiv", "pulizia", "cura casa", "cura della casa", "cucina", "bucato", "stoviglie", "carta", "igiene",
      "cura persona", "cura della persona", "casalinghi", "arredo", "tessile", "tempo libero", "scuola", "ufficio",
      "libri", "riviste", "giardino", "fai da te", "casa"), "Casa e persona"),
]


def macro_category(category: str, subcategory: str = "", name: str = "") -> str:
    """Raggruppa category/subcategory reali del menu in una macro-categoria per il riepilogo."""
    hay = fold(" ".join([category or "", subcategory or "", name or ""]))
    for keywords, macro in _MACRO_RULES:
        if any(k in hay for k in keywords):
            return macro
    return "Altro"


def _safe_token(value: str) -> str:
    token = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(value or "").strip()).strip("_")
    return token or "x"


def checkpoint_path(checkpoints_dir: Path, chain_id: str, cap: str) -> Path:
    """Percorso checkpoint: output/checkpoints/{chainId}_{cap}.json."""
    return checkpoints_dir / f"{_safe_token(chain_id)}_{_safe_token(cap)}.json"


def load_checkpoint(path: Path, chain_id: str, cap: str) -> dict:
    empty = {"chainId": chain_id, "cap": cap, "supermarketName": "", "categories": {}}
    if not path.exists():
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return empty
    if not isinstance(data, dict):
        return empty
    if not isinstance(data.get("categories"), dict):
        data["categories"] = {}
    data.setdefault("chainId", chain_id)
    data.setdefault("cap", cap)
    data.setdefault("supermarketName", "")
    return data


def save_checkpoint(path: Path, checkpoint: dict) -> None:
    """Salvataggio atomico del checkpoint (tmp + replace) al termine di ogni categoria."""
    path.parent.mkdir(parents=True, exist_ok=True)
    checkpoint["updatedAt"] = utc_now_iso()
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(checkpoint, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def merge_checkpoints(checkpoints_dir: Path, chain_ids: list[str], caps: list[str]) -> dict[str, CatalogOfferItem]:
    """Unisce tutti i checkpoint (catene x CAP), deduplicando per `id`."""
    merged: dict[str, CatalogOfferItem] = {}
    for chain_id in chain_ids:
        for cap in caps:
            cp = load_checkpoint(checkpoint_path(checkpoints_dir, chain_id, cap), chain_id, cap)
            for entry in (cp.get("categories") or {}).values():
                if not isinstance(entry, dict):
                    continue
                for raw in entry.get("items") or []:
                    try:
                        item = CatalogOfferItem.model_validate(raw)
                    except Exception:
                        continue
                    if item.id not in merged:
                        merged[item.id] = item
    return merged


def _category_filters_for(category_filter, chain: str) -> list[str]:
    if isinstance(category_filter, dict):
        values = category_filter.get(chain) or category_filter.get(chain.lower()) or category_filter.get("*") or []
    else:
        values = category_filter or []
    return [fold(str(v)) for v in values if str(v).strip()]


def _category_matches(cat_info: dict, filters: list[str]) -> bool:
    if not filters:
        return True
    parts = [str(cat_info.get(k) or "") for k in ("id", "key", "name", "category", "subcategory")]
    parts += [str(p) for p in (cat_info.get("path") or [])]
    hay = fold(" ".join(parts))
    return any(f in hay for f in filters)


def _resolve_chain_ids(enabled: list[str]) -> list[str]:
    out: list[str] = []
    for chain in enabled:
        cls = get_connector(chain)
        cid = str((getattr(cls, "chain_id", "") if cls else "") or chain)
        if cid not in out:
            out.append(cid)
    return out


def merge_and_write_feed(cfg: dict, logger: RunLogger) -> dict:
    """Unisce tutti i checkpoint (catene abilitate x CAP), deduplica per id e scrive JSON minificato + gzip."""
    caps = list(cfg.get("caps") or [cfg["cap"]])
    enabled = list(cfg.get("enabled_connectors") or [])
    checkpoints_dir = Path(cfg.get("checkpoints_dir") or "output/checkpoints")
    output_file = Path(cfg["output_file"])
    output_gz_file = Path(cfg.get("output_gz_file") or (str(output_file) + ".gz"))
    chain_ids = _resolve_chain_ids(enabled)
    for flyer_id in resolve_flyer_chain_ids(list(cfg.get("enabled_flyers") or [])):
        if flyer_id not in chain_ids:
            chain_ids.append(flyer_id)
    merged = merge_checkpoints(checkpoints_dir, chain_ids, caps)
    items_sorted = sorted(
        merged.values(),
        key=lambda it: (it.supermarketId, it.cap, it.category.casefold(), (it.subcategory or "").casefold(), it.name.casefold()),
    )
    feed = {
        "schemaVersion": 2,
        "generatedAt": utc_now_iso(),
        "mode": str(cfg.get("mode") or "full_catalog"),
        "caps": caps,
        "cap": caps[0],
        "totalItems": len(items_sorted),
        "items": [it.model_dump() for it in items_sorted],
    }
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_gz_file.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(feed, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    output_file.write_bytes(payload)
    with gzip.open(output_gz_file, "wb", compresslevel=9) as gz_fh:
        gz_fh.write(payload)
    per_chain: dict[str, int] = {}
    per_cap: dict[str, int] = {c: 0 for c in caps}
    per_macro: dict[str, int] = {}
    for item in items_sorted:
        per_chain[item.supermarketId] = per_chain.get(item.supermarketId, 0) + 1
        per_cap[item.cap] = per_cap.get(item.cap, 0) + 1
        macro = macro_category(item.category, item.subcategory)
        per_macro[macro] = per_macro.get(macro, 0) + 1
    gz_size = output_gz_file.stat().st_size
    ratio = (gz_size / len(payload) * 100.0) if payload else 0.0
    logger.info(f"Feed salvato: {output_file.resolve()}")
    logger.info(f"Feed Gzip: {output_gz_file.resolve()} ({gz_size} byte, {ratio:.1f}% del JSON minificato)")
    logger.info(f"Modalita': {cfg.get('mode')} | CAP: {', '.join(caps)} | {len(items_sorted)} prodotti totali")
    logger.info("Prodotti per catena: " + (", ".join(f"{k}={v}" for k, v in sorted(per_chain.items())) or "nessun prodotto"))
    logger.info("Prodotti per CAP: " + ", ".join(f"{c}={per_cap.get(c, 0)}" for c in caps))
    logger.info(
        "Prodotti per macro-categoria: "
        + (", ".join(f"{k}={v}" for k, v in sorted(per_macro.items(), key=lambda kv: (-kv[1], kv[0]))) or "nessun prodotto")
    )
    return feed


def _run_git(
    args: list[str],
    cwd: Path,
    logger: RunLogger,
    timeout: int = 180,
    *,
    input_text: str | None = None,
) -> subprocess.CompletedProcess | None:
    """Esegue un comando git nella cartella del progetto, loggando gli errori di avvio/timeout."""
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError:
        logger.error("Pubblicazione GitHub fallita: comando 'git' non trovato nel PATH.")
    except subprocess.TimeoutExpired:
        logger.error(f"Pubblicazione GitHub fallita: timeout ({timeout}s) eseguendo 'git {' '.join(args)}'.")
    except Exception as exc:
        logger.error(f"Pubblicazione GitHub fallita eseguendo 'git {' '.join(args)}': {type(exc).__name__}: {exc}")
    return None


def _git_hash_blob(content: bytes, cwd: Path, logger: RunLogger) -> str | None:
    """Salva un blob nello object store git e ritorna lo SHA (senza toccare working tree/index)."""
    try:
        proc = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=str(cwd),
            input=content,
            capture_output=True,
            timeout=120,
        )
    except Exception as exc:
        logger.error(f"git hash-object fallito: {type(exc).__name__}: {exc}")
        return None
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        logger.error(f"git hash-object fallito (codice {proc.returncode}): {err[:600]}")
        return None
    sha = proc.stdout.decode("ascii", "replace").strip().splitlines()
    return sha[0].strip() if sha else None


def _git_mktree(entries: str, cwd: Path, logger: RunLogger) -> str | None:
    """Crea un tree git da righe `mode type sha<TAB>name` usando input binario (evita CRLF di Windows)."""
    try:
        proc = subprocess.run(
            ["git", "mktree"],
            cwd=str(cwd),
            input=entries.encode("utf-8"),
            capture_output=True,
            timeout=60,
        )
    except Exception as exc:
        logger.error(f"git mktree fallito: {type(exc).__name__}: {exc}")
        return None
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        logger.error(f"git mktree fallito (codice {proc.returncode}): {err[:600]}")
        return None
    lines = proc.stdout.decode("ascii", "replace").strip().splitlines()
    return lines[0].strip() if lines else None


def validate_feed_for_publish(feed: dict, cfg: dict, logger: RunLogger, project_dir: Path) -> bool:
    """Controlli pre-pubblicazione: schema, integrita', campi obbligatori, gzip e guardia anti-calo."""
    errors: list[str] = []
    if not isinstance(feed, dict):
        logger.error("Validazione feed fallita: feed non valido (non e' un oggetto).")
        return False
    if feed.get("schemaVersion") != 2:
        errors.append(f"schemaVersion atteso 2, trovato {feed.get('schemaVersion')!r}")
    items = feed.get("items")
    if not isinstance(items, list):
        errors.append("campo 'items' mancante o non lista")
        items = []
    total = len(items)
    declared_total = feed.get("totalItems")
    if declared_total is not None and declared_total != total:
        errors.append(f"totalItems dichiarato {declared_total} != items effettivi {total}")
    if total <= 0:
        errors.append("feed vuoto (0 prodotti)")
    min_items = int(cfg.get("publish_min_items") or 0)
    if total < min_items:
        errors.append(f"prodotti {total} sotto la soglia minima publish_min_items={min_items}")

    caps_allowed = {str(c) for c in (feed.get("caps") or cfg.get("caps") or [])}
    allowed_channels = {"online_and_store", "flyer_only"}
    seen_ids: set[str] = set()
    duplicates = 0
    bad_items = 0
    bad_samples: list[str] = []
    date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    for idx, raw in enumerate(items):
        issue = ""
        if not isinstance(raw, dict):
            issue = "item non oggetto"
        else:
            iid = str(raw.get("id") or "").strip()
            if not iid:
                issue = "id vuoto"
            elif iid in seen_ids:
                duplicates += 1
                issue = f"id duplicato {iid}"
            else:
                seen_ids.add(iid)
            if not issue:
                if not str(raw.get("storeProductId") or "").strip():
                    issue = "storeProductId vuoto"
                elif not str(raw.get("name") or "").strip():
                    issue = "name vuoto"
                elif not str(raw.get("supermarketId") or "").strip():
                    issue = "supermarketId vuoto"
                elif not str(raw.get("cap") or "").strip():
                    issue = "cap vuoto"
                elif caps_allowed and str(raw.get("cap")) not in caps_allowed:
                    issue = f"cap {raw.get('cap')} non tra {sorted(caps_allowed)}"
                price = raw.get("price")
                if not issue and (isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(float(price)) or float(price) < 0):
                    issue = f"price non valido ({price!r})"
                channel = str(raw.get("channelType") or "")
                if not issue and channel not in allowed_channels:
                    issue = f"channelType non valido ({channel!r})"
                if not issue and not isinstance(raw.get("supportsOnlineCart"), bool):
                    issue = "supportsOnlineCart non booleano"
                valid_until = str(raw.get("validUntil") or "").strip()
                if not issue and valid_until:
                    if not date_re.match(valid_until):
                        issue = f"validUntil non ISO YYYY-MM-DD ({valid_until!r})"
                    else:
                        try:
                            datetime.strptime(valid_until, "%Y-%m-%d")
                        except ValueError:
                            issue = f"validUntil data inesistente ({valid_until!r})"
        if issue:
            bad_items += 1
            if len(bad_samples) < 5:
                bad_samples.append(f"#{idx}: {issue}")
    if duplicates:
        errors.append(f"{duplicates} id duplicati nel feed")
    if bad_items:
        errors.append(f"{bad_items} item non validi (es. {'; '.join(bad_samples)})")

    # Verifica file Gzip destinato alla pubblicazione
    gz_path = Path(cfg.get("output_gz_file") or (str(cfg.get("output_file") or "output/price_feed.json") + ".gz"))
    if not gz_path.is_absolute():
        gz_path = project_dir / gz_path
    if not gz_path.is_file():
        errors.append(f"file Gzip non trovato: {gz_path}")
    else:
        try:
            head = gz_path.read_bytes()[:2]
            if head != b"\x1f\x8b":
                errors.append(f"file non in formato Gzip valido: {gz_path}")
            if gz_path.stat().st_size < 50:
                errors.append(f"file Gzip sospettosamente piccolo: {gz_path.stat().st_size} byte")
        except Exception as exc:
            errors.append(f"impossibile leggere il file Gzip {gz_path}: {type(exc).__name__}: {exc}")

    # Guardia anti-calo rispetto all'ultima versione pubblicata sul branch dedicato
    branch = normalize_space(str(cfg.get("publish_branch") or "feed-data"))
    if not cfg.get("publish_allow_shrink", False):
        prev_proc = _run_git(
            ["show", f"refs/remotes/origin/{branch}:feed_info.json"],
            project_dir,
            logger,
            timeout=30,
        )
        if prev_proc is not None and prev_proc.returncode == 0 and prev_proc.stdout.strip():
            try:
                prev_info = json.loads(prev_proc.stdout)
                prev_total = int(prev_info.get("totalItems") or 0)
            except Exception:
                prev_total = 0
            if prev_total > 0:
                max_drop = float(cfg.get("publish_max_drop_percent") if cfg.get("publish_max_drop_percent") is not None else 30.0)
                drop_pct = (prev_total - total) / float(prev_total) * 100.0
                if drop_pct > max_drop + 1e-9:
                    errors.append(
                        f"feed calato del {drop_pct:.1f}% (da {prev_total} a {total} prodotti) oltre la soglia "
                        f"publish_max_drop_percent={max_drop:.1f}%: pubblicazione bloccata "
                        "(imposta publish_allow_shrink=true per forzare)"
                    )

    if errors:
        for err in errors:
            logger.error(f"Validazione feed fallita: {err}")
        logger.error("Pubblicazione GitHub annullata: il feed locale resta salvato ma NON viene pubblicato.")
        return False
    logger.info(
        f"Validazione feed per pubblicazione: OK ({total} prodotti, {len(seen_ids)} id univoci, "
        f"schema {feed.get('schemaVersion')}, target branch '{branch}')"
    )
    return True


def publish_feed_to_git(cfg: dict, logger: RunLogger, project_dir: Path, feed: dict | None = None) -> bool:
    """Pubblica il feed Gzip sul branch dedicato (default: feed-data) con commit orfano singolo e force-push.

    Non tocca il working tree n? la storia del branch main: ogni pubblicazione sostituisce il branch
    feed-data con un unico commit contenente `output/price_feed.json.gz` e `feed_info.json`.
    """
    if feed is None:
        logger.error("Pubblicazione GitHub fallita: feed non fornito per la validazione.")
        return False
    if not validate_feed_for_publish(feed, cfg, logger, project_dir):
        return False

    gz_path = Path(cfg.get("output_gz_file") or (str(cfg.get("output_file") or "output/price_feed.json") + ".gz"))
    if not gz_path.is_absolute():
        gz_path = project_dir / gz_path
    try:
        rel_path = gz_path.resolve().relative_to(project_dir.resolve())
    except ValueError:
        logger.error(f"Pubblicazione GitHub fallita: il file Gzip {gz_path} non e' dentro il repository {project_dir}.")
        return False
    if not gz_path.is_file():
        logger.error(f"Pubblicazione GitHub fallita: file Gzip non trovato: {gz_path}")
        return False

    branch = normalize_space(str(cfg.get("publish_branch") or "feed-data"))
    if not branch or any(ch in branch for ch in " ~^:?*[\\"):
        logger.error(f"Pubblicazione GitHub fallita: publish_branch non valido ({branch!r}).")
        return False
    gz_bytes = gz_path.read_bytes()
    import hashlib

    sha256 = hashlib.sha256(gz_bytes).hexdigest()
    items = feed.get("items") or []
    per_chain: dict[str, int] = {}
    per_cap: dict[str, int] = {}
    for raw in items:
        if not isinstance(raw, dict):
            continue
        chain = str(raw.get("supermarketId") or "")
        cap = str(raw.get("cap") or "")
        per_chain[chain] = per_chain.get(chain, 0) + 1
        per_cap[cap] = per_cap.get(cap, 0) + 1
    published_at = utc_now_iso()
    info = {
        "schemaVersion": 2,
        "mode": feed.get("mode"),
        "generatedAt": feed.get("generatedAt"),
        "publishedAt": published_at,
        "caps": feed.get("caps") or [],
        "totalItems": len(items),
        "sizeBytes": len(gz_bytes),
        "sha256": sha256,
        "file": rel_path.as_posix(),
        "perChain": dict(sorted(per_chain.items())),
        "perCap": dict(sorted(per_cap.items())),
    }
    info_bytes = json.dumps(info, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    commit_msg = f"Aggiornamento listini {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
    logger.info(
        f"Pubblicazione GitHub: branch '{branch}', {len(items)} prodotti, "
        f"{len(gz_bytes)} byte Gzip, sha256 {sha256[:12]}..."
    )

    # 1) blob + albero git dedicato (solo output/price_feed.json.gz e feed_info.json)
    blob_gz = _git_hash_blob(gz_bytes, project_dir, logger)
    if not blob_gz:
        return False
    out_tree = _git_mktree(f"100644 blob {blob_gz}\t{gz_path.name}\n", project_dir, logger)
    if not out_tree:
        return False
    blob_info = _git_hash_blob(info_bytes, project_dir, logger)
    if not blob_info:
        return False
    root_entries = (
        f"100644 blob {blob_info}\tfeed_info.json\n"
        f"040000 tree {out_tree}\t{rel_path.parent.as_posix() if rel_path.parent.as_posix() != '.' else 'output'}\n"
    )
    root_tree = _git_mktree(root_entries, project_dir, logger)
    if not root_tree:
        return False

    # 2) commit orfano (senza parent): la storia del branch feed resta a 1 solo commit
    commit_proc = _run_git(["commit-tree", root_tree, "-m", commit_msg], project_dir, logger, timeout=60)
    if commit_proc is None or commit_proc.returncode != 0:
        detail = ((commit_proc.stdout or "") + (commit_proc.stderr or "")).strip() if commit_proc else ""
        logger.error(f"git commit-tree fallito (identita' git configurata?): {detail[:700]}")
        return False
    commit_sha = commit_proc.stdout.strip().splitlines()[0].strip()

    # 3) force-push del solo branch dedicato (non tocca main n? il working tree)
    push_proc = _run_git(
        ["push", "--force", "origin", f"{commit_sha}:refs/heads/{branch}"],
        project_dir,
        logger,
        timeout=180,
    )
    if push_proc is None:
        return False
    if push_proc.returncode != 0:
        out = ((push_proc.stdout or "") + "\n" + (push_proc.stderr or "")).strip()
        logger.error(f"git push --force origin {branch} fallito (codice {push_proc.returncode}): {out[:1000]}")
        logger.error("Il feed locale e' stato salvato ma NON e' stato pubblicato su GitHub.")
        return False
    push_out = ((push_proc.stdout or "") + " " + (push_proc.stderr or "")).strip()
    logger.info(f"git push origin {branch}: OK{(' | ' + push_out[:300]) if push_out else ''}")
    # aggiorna il ref locale di tracking per le validazioni successive
    _run_git(["update-ref", f"refs/remotes/origin/{branch}", commit_sha], project_dir, logger, timeout=30)
    logger.info(f"Commit pubblicato su '{branch}': {commit_sha[:12]} ({commit_msg})")
    try:
        remote = _run_git(["remote", "get-url", "origin"], project_dir, logger, timeout=30)
        if remote and remote.returncode == 0:
            m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", remote.stdout.strip())
            if m:
                url = f"https://raw.githubusercontent.com/{m.group(1)}/{m.group(2)}/{branch}/{rel_path.as_posix()}"
                logger.info(f"URL feed pubblicato: {url}")
    except Exception:
        pass
    logger.info("Pubblicazione GitHub completata con successo.")
    return True


def _normalize_flyer_result(result) -> tuple[list[CatalogOfferItem], str, str]:
    """Accetta FlyerExtractionResult, lista di item o tupla (items, status, note)."""
    if isinstance(result, FlyerExtractionResult):
        return list(result.items or []), str(result.status or "ok"), str(result.note or "")
    if isinstance(result, tuple) and len(result) == 3:
        items, status, note = result
        return list(items or []), str(status or "ok"), str(note or "")
    if isinstance(result, list):
        return list(result), ("ok" if result else "vuoto"), ""
    return [], "vuoto", ""


async def run_flyer_extractors(
    page,
    cfg: dict,
    logger: RunLogger,
    caps: list[str],
    checkpoints_dir: Path,
    all_items: dict[str, CatalogOfferItem],
) -> list[dict]:
    """Esegue gli estrattori volantini abilitati, salva i checkpoint per CAP e logga il riepilogo."""
    enabled_flyers = list(cfg.get("enabled_flyers") or [])
    if not enabled_flyers:
        return []
    timeout = float(cfg.get("flyer_timeout_seconds") or 240)
    delay_range = (float(cfg["delay_min_seconds"]), float(cfg["delay_max_seconds"]))
    headless = bool(cfg.get("headless", False))
    debug_dir = Path(cfg["debug_dir"])
    reports: list[dict] = []

    for name in enabled_flyers:
        cls = get_flyer_extractor(name)
        if cls is None:
            logger.error(f"Estrattore volantini '{name}' non riconosciuto (registralo in flyers/registry.py).")
            reports.append(
                {
                    "chain": name,
                    "label": name,
                    "status": "sconosciuto",
                    "items": 0,
                    "priced": 0,
                    "note": "estrattore volantini non riconosciuto",
                    "source": "",
                    "per_cap": {},
                    "elapsed": 0.0,
                }
            )
            continue

        extractor = cls(
            logger,
            cap=caps[0],
            headless=headless,
            delay_range=delay_range,
            debug_dir=debug_dir,
        )
        logger.info("")
        logger.info(f"===== [VOLANTINO] {extractor.chain_label} ({extractor.chain_id}) =====")
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(extractor.extract(page), timeout=timeout)
            items, status, note = _normalize_flyer_result(result)
        except asyncio.TimeoutError:
            items, status, note = [], "errore", f"timeout dopo {timeout:.0f}s"
        except CatalogCrawlError as exc:
            items, status, note = [], "errore", str(exc)
        except Exception as exc:
            items, status, note = [], "errore", f"{type(exc).__name__}: {str(exc)[:240]}"
            try:
                await extractor.save_debug(page, "errore_estrazione")
            except Exception:
                pass
        elapsed = time.monotonic() - started
        if status == "ok" and not items:
            status = "vuoto"

        # Deduplica per id (mantiene il primo item con prezzo valido).
        deduped: list[CatalogOfferItem] = []
        seen_ids: set[str] = set()
        for raw_item in items:
            if not isinstance(raw_item, CatalogOfferItem):
                continue
            if raw_item.id in seen_ids:
                continue
            seen_ids.add(raw_item.id)
            deduped.append(raw_item)
        items = deduped

        if status == "ok":
            logger.info(
                f"[{extractor.chain_id}] Volantino: {len(items)} prodotti con prezzo"
                + (f" ({note})" if note else "")
            )
        elif status == "solo_immagini_pdf":
            logger.warn(f"[{extractor.chain_id}] Nessun dato prodotto strutturato: {note}")
        elif status == "errore":
            logger.error(f"[{extractor.chain_id}] Estrazione volantino fallita: {note}")
        else:
            logger.warn(f"[{extractor.chain_id}] Volantino senza prodotti con prezzo: {note or 'nessuna offerta trovata'}")

        per_cap: dict[str, int] = {}
        if status != "errore":
            # I volantini sono nazionali: lo stesso set di offerte viene materializzato per ogni CAP
            # con id/cap distinti, coerentemente con il modello Multi-CAP del feed.
            for cap in caps:
                cap_items: list[CatalogOfferItem] = []
                for item in items:
                    try:
                        cap_item = _item_for_cap(item, cap)
                    except Exception:
                        continue
                    if cap_item.channelType != "flyer_only" or cap_item.supportsOnlineCart:
                        cap_item = cap_item.model_copy(
                            update={"channelType": "flyer_only", "supportsOnlineCart": False}
                        )
                    cap_items.append(cap_item)
                    all_items.setdefault(cap_item.id, cap_item)
                cp_path = checkpoint_path(checkpoints_dir, extractor.chain_id, cap)
                checkpoint = load_checkpoint(cp_path, extractor.chain_id, cap)
                checkpoint["supermarketName"] = extractor.chain_label
                checkpoint["channelType"] = "flyer_only"
                checkpoint["categories"] = {
                    "volantino": {
                        "id": "volantino",
                        "name": f"Volantino {extractor.chain_label}",
                        "category": "Volantino",
                        "subcategory": "",
                        "path": ["Volantino"],
                        "url": extractor.homepage,
                        "count": len(cap_items),
                        "completedAt": utc_now_iso(),
                        "items": [it.model_dump() for it in cap_items],
                    }
                }
                try:
                    save_checkpoint(cp_path, checkpoint)
                except Exception as exc:
                    logger.error(
                        f"[{extractor.chain_id}] Salvataggio checkpoint volantini {cp_path.name} fallito: "
                        f"{type(exc).__name__}: {exc}"
                    )
                per_cap[cap] = len(cap_items)

        reports.append(
            {
                "chain": extractor.chain_id,
                "label": extractor.chain_label,
                "status": status,
                "items": len(items),
                "priced": len(items),
                "note": note,
                "source": extractor.homepage,
                "per_cap": per_cap,
                "elapsed": round(elapsed, 1),
            }
        )

    if reports:
        logger.info("")
        logger.info("==================== RIEPILOGO VOLANTINI DIGITALI ====================")
        for report in reports:
            line = (
                f"  {report['label']} ({report['chain']}): {report['items']} prodotti con prezzo "
                f"| stato: {report['status']}"
            )
            if report.get("per_cap"):
                line += " | per CAP: " + ", ".join(f"{k}={v}" for k, v in report["per_cap"].items())
            if report.get("note"):
                line += f" | {report['note']}"
            logger.info(line)
        logger.info("=======================================================================")
        try:
            report_path = Path(cfg["output_file"]).parent / "flyers_report.json"
            report_path.write_text(
                json.dumps({"generatedAt": utc_now_iso(), "flyers": reports}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass
    return reports


async def run_feed(
    cfg: dict,
    logger: RunLogger,
    *,
    headless_override: bool | None = None,
    flyers_only: bool = False,
) -> dict:
    mode = str(cfg.get("mode") or "full_catalog")
    full_catalog = mode == "full_catalog"
    flyers_only = bool(flyers_only)
    compact_output = full_catalog or flyers_only
    caps: list[str] = list(cfg.get("caps") or [cfg["cap"]])
    multi_cap = len(caps) > 1
    queries: list[str] = cfg["categories_or_queries"]
    configured_enabled: list[str] = list(cfg["enabled_connectors"])
    skip_connectors = {str(c).strip().lower() for c in (cfg.get("skip_connectors") or [])}
    enabled: list[str] = (
        [] if flyers_only else [c for c in configured_enabled if str(c).strip().lower() not in skip_connectors]
    )
    enabled_flyers: list[str] = list(cfg.get("enabled_flyers") or [])
    max_items = int(cfg["max_items_per_query"])
    headless = bool(cfg["headless"]) if headless_override is None else bool(headless_override)
    manual_fallback = bool(cfg["manual_fallback"]) and not headless
    delay_range = (float(cfg["delay_min_seconds"]), float(cfg["delay_max_seconds"]))
    output_file = Path(cfg["output_file"])
    output_gz_file = Path(cfg.get("output_gz_file") or (str(output_file) + ".gz"))
    checkpoints_dir = Path(cfg.get("checkpoints_dir") or "output/checkpoints")
    debug_dir = Path(cfg["debug_dir"])
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_gz_file.parent.mkdir(parents=True, exist_ok=True)
    checkpoints_dir.mkdir(parents=True, exist_ok=True)
    debug_dir.mkdir(parents=True, exist_ok=True)
    if flyers_only:
        logger.info(
            "Modalità estrazione: flyers-only (solo volantini digitali: "
            + (", ".join(enabled_flyers) or "nessuno")
            + "; nessun connettore e-commerce)"
        )
    elif full_catalog:
        logger.info(f"Modalità estrazione: full_catalog (checkpoint in {checkpoints_dir}, output minificato + .gz)")
        if enabled_flyers:
            logger.info("Volantini digitali abilitati: " + ", ".join(enabled_flyers))
    if not flyers_only and skip_connectors:
        skipped = [c for c in configured_enabled if c in skip_connectors]
        if skipped:
            logger.info(
                "Connettori saltati da config (skip_connectors): "
                + ", ".join(skipped)
                + " (i checkpoint esistenti restano inclusi nel feed)"
            )

    if headless:
        logger.warn(
            "headless=true: alcuni store (es. Conad) possono bloccare il browser headless con HTTP 406; "
            "inoltre il fallback manuale nel browser non è disponibile."
        )

    all_items: dict[str, CatalogOfferItem] = {}
    # Riepilogo per CAP: cap -> chain -> {status, items, store, reason}
    summary: dict[str, dict[str, dict]] = {cap: {} for cap in caps}
    flyer_reports: list[dict] = []
    started = time.monotonic()

    async with async_playwright() as pw:
        page, close_browser, browser_desc = await open_browser_session(pw, cfg, logger, headless=headless)
        logger.info(f"Browser: {browser_desc}")
        try:
            page.set_default_timeout(15000)
            page.set_default_navigation_timeout(60000)
        except Exception:
            pass

        try:
            for cap in caps:
                logger.info("")
                logger.info(f"################ CAP {cap} ################")
                cap_started = time.monotonic()
                cap_added = 0

                for chain in enabled:
                    connector_cls = get_connector(chain)
                    if connector_cls is None:
                        logger.error(f"Connettore '{chain}' non riconosciuto (registralo in connectors/__init__.py).")
                        summary[cap][chain] = {"status": "sconosciuto", "items": 0, "store": "", "reason": ""}
                        continue

                    connector = connector_cls(
                        logger,
                        cap=cap,
                        headless=headless,
                        delay_range=delay_range,
                        debug_dir=debug_dir,
                    )
                    # In Multi-CAP il browser (e i cookie/localStorage) e' condiviso tra i CAP:
                    # forziamo la riselezione del punto vendita per non riusare quello del CAP precedente.
                    connector.force_relocation = multi_cap
                    logger.info("")
                    logger.info(f"===== {connector.chain_label} ({chain}) — CAP {cap} =====")
                    entry = {"status": "in_corso", "items": 0, "store": "", "reason": ""}
                    summary[cap][chain] = entry

                    setup_ok = False
                    not_covered_reason = ""
                    try:
                        setup_ok = await connector.setup_location(page, cap)
                    except LocationNotCoveredError as exc:
                        # CAP non servito: il connettore lo segnala sollevando questa eccezione.
                        # Registriamo l'avviso, saltiamo il connettore e proseguiamo con i successivi.
                        connector.cap_not_covered = True
                        connector.skip_manual = True
                        not_covered_reason = exc.reason or ""
                        setup_ok = False
                    except Exception as exc:
                        logger.error(f"[{chain}] Eccezione in setup_location (CAP {cap}): {type(exc).__name__}: {exc}")
                        try:
                            await connector.save_debug_html(page, f"setup_unhandled_exception_{cap}")
                        except Exception:
                            pass

                    if getattr(connector, "cap_not_covered", False):
                        reason_txt = f" ({not_covered_reason})" if not_covered_reason else ""
                        logger.warn(
                            f"[{chain}] CAP {cap} non coperto da {connector.chain_label}{reason_txt}: connettore saltato, "
                            "proseguo con i supermercati successivi."
                        )
                        entry["status"] = "non_coperto"
                        entry["reason"] = not_covered_reason
                        continue

                    if not setup_ok and manual_fallback and not getattr(connector, "skip_manual", False):
                        print("\n" + "-" * 78)
                        print(connector.manual_hint())
                        print("-" * 78)
                        logger.info(f"[{chain}] In attesa dell'intervento manuale nel browser...")
                        entered = False
                        try:
                            await asyncio.to_thread(input, ">>> Al termine premi INVIO qui per continuare... ")
                            entered = True
                        except (EOFError, KeyboardInterrupt):
                            logger.warn(f"[{chain}] Richiesta manuale interrotta.")
                        if entered:
                            logger.info(f"[{chain}] Ricontrollo il punto vendita dopo l'intervento manuale...")
                            for _ in range(3):
                                try:
                                    if await connector.check_location(page):
                                        setup_ok = True
                                        break
                                except Exception:
                                    pass
                                await asyncio.sleep(1.0)
                            if setup_ok:
                                logger.info(f"[{chain}] Punto vendita rilevato: {connector.supermarket_name}")

                    if setup_ok:
                        logger.info(f"[{chain}] Punto vendita attivo: {connector.supermarket_name}")
                    else:
                        logger.warn(
                            f"[{chain}] Punto vendita non attivo: proseguo comunque con le ricerche. "
                            "Alcuni prezzi potrebbero mancare o non essere specifici del CAP."
                        )
                    entry["store"] = normalize_space(str(getattr(connector, "supermarket_name", "") or ""))

                    chain_total = 0
                    chain_added = 0
                    if full_catalog:
                        chain_key = str(getattr(connector, "chain_id", "") or chain)
                        cp_path = checkpoint_path(checkpoints_dir, chain_key, cap)
                        checkpoint = load_checkpoint(cp_path, chain_key, cap)
                        if getattr(connector, "supermarket_name", ""):
                            checkpoint["supermarketName"] = connector.supermarket_name
                        completed = checkpoint.setdefault("categories", {})

                        # Riprende dal checkpoint: carica i prodotti delle categorie gia' completate.
                        resumed_added = 0
                        for done_entry in completed.values():
                            if not isinstance(done_entry, dict):
                                continue
                            for raw in done_entry.get("items") or []:
                                try:
                                    item = _item_for_cap(CatalogOfferItem.model_validate(raw), cap)
                                except Exception:
                                    continue
                                if item.id not in all_items:
                                    all_items[item.id] = item
                                    resumed_added += 1
                                    chain_added += 1
                                    cap_added += 1
                        chain_total += resumed_added
                        if resumed_added:
                            logger.info(
                                f"[{chain}] Ripresi {resumed_added} prodotti da {len(completed)} categorie gia' "
                                f"completate nel checkpoint {cp_path.name} (feed={len(all_items)})."
                            )

                        # Filtro opzionale (solo per test/selezione parziale di una categoria).
                        filters = _category_filters_for(cfg.get("full_catalog_category_filter"), chain)
                        try:
                            connector.category_filter = filters
                        except Exception:
                            pass

                        # 1) Scoperta automatica dell'albero categorie dal menu del portale.
                        try:
                            discovered = await connector.discover_categories(page)
                        except NotImplementedError as exc:
                            logger.warn(f"[{chain}] discover_categories non implementato: {exc}")
                            discovered = []
                        except Exception as exc:
                            logger.error(f"[{chain}] Eccezione discover_categories (CAP {cap}): {type(exc).__name__}: {exc}")
                            try:
                                await connector.save_debug_html(page, f"discover_{cap}")
                            except Exception:
                                pass
                            discovered = []

                        unique_cats: dict[str, dict] = {}
                        for cat in discovered or []:
                            if not isinstance(cat, dict):
                                continue
                            info = dict(cat)
                            key = str(info.get("key") or info.get("id") or "").strip()
                            if not key:
                                key = _safe_token("_".join(str(p) for p in (info.get("path") or [info.get("name") or ""])))
                            info["key"] = key
                            info["id"] = info.get("id") or key
                            unique_cats.setdefault(key, info)
                        categories = list(unique_cats.values())

                        if filters:
                            before = len(categories)
                            categories = [c for c in categories if _category_matches(c, filters)]
                            logger.info(
                                f"[{chain}] Filtro categorie attivo (test/selezione parziale): "
                                f"{len(categories)}/{before} categorie selezionate."
                            )
                        logger.info(
                            f"[{chain}] Catalogo completo CAP {cap}: {len(categories)} categorie scoperte, "
                            f"{len(completed)} gia' completate nel checkpoint {cp_path.name}."
                        )
                        if not categories and not completed:
                            logger.warn(f"[{chain}] Nessuna categoria scoperta per il CAP {cap}: verifica discover_categories().")

                        # 2) Scansione completa di ogni categoria non ancora presente nel checkpoint.
                        error_streak = 0
                        zero_price_streak = 0
                        max_errors = max(1, int(cfg.get("max_consecutive_category_errors") or 3))
                        for cidx, cat in enumerate(categories, 1):
                            key = str(cat.get("key") or cat.get("id") or "")
                            if not key or key in completed:
                                continue
                            cat_name = normalize_space(str(cat.get("name") or cat.get("category") or key))
                            cat_error = False
                            try:
                                items = await connector.crawl_category(page, cat)
                                error_streak = 0
                            except NotImplementedError as exc:
                                logger.warn(f"[{chain}] crawl_category non implementato: {exc}")
                                cat_error = True
                                error_streak += 1
                                items = []
                            except CatalogCrawlError as exc:
                                cat_error = True
                                error_streak += 1
                                logger.warn(
                                    f"[{chain}] Categoria '{cat_name}' non completata (CAP {cap}, errore {error_streak}/{max_errors}): {exc}"
                                )
                                items = []
                            except Exception as exc:
                                cat_error = True
                                error_streak += 1
                                logger.error(
                                    f"[{chain}] Eccezione crawl_category '{cat_name}' (CAP {cap}, errore {error_streak}/{max_errors}): "
                                    f"{type(exc).__name__}: {exc}"
                                )
                                try:
                                    await connector.save_debug_html(page, f"crawl_{_safe_token(key)[:40]}")
                                except Exception:
                                    pass
                                items = []

                            if cat_error:
                                # Categoria non completata: non salvarla nel checkpoint, cosi' il prossimo run la riprende.
                                if error_streak >= max_errors:
                                    logger.error(
                                        f"[{chain}] {error_streak} errori consecutivi nella scansione categorie (CAP {cap}): "
                                        "interrompo questa catena e passo alla successiva; le categorie mancanti restano da riprendere."
                                    )
                                    entry["status"] = "incompleto"
                                    break
                                await asyncio.sleep(min(30.0, 3.0 * error_streak))
                                continue

                            if not items and getattr(connector, "prices_require_login", False):
                                stats = getattr(connector, "last_crawl_stats", None) or {}
                                if int(stats.get("scanned") or 0) > 0 and int(stats.get("priced") or 0) == 0:
                                    zero_price_streak += 1
                                    logger.warn(
                                        f"[{chain}] Categoria '{cat_name}': prezzi non visibili da ospite "
                                        f"({stats.get('scanned')} schede senza prezzo) - {zero_price_streak}/2"
                                    )
                                    if zero_price_streak >= 2:
                                        logger.warn(
                                            f"[{chain}] Prezzi non visibili senza login (ospite): interrompo la catena CAP {cap} "
                                            "senza salvare categorie vuote. Accedi nel profilo Chrome dedicato e rilancia per completarla."
                                        )
                                        entry["status"] = "login_richiesto"
                                        break
                                    continue
                                zero_price_streak = 0
                            else:
                                zero_price_streak = 0

                            cat_items: dict[str, CatalogOfferItem] = {}
                            for raw_item in items or []:
                                item = _item_for_cap(raw_item, cap)
                                updates: dict = {}
                                if not item.subcategory and cat.get("subcategory"):
                                    updates["subcategory"] = str(cat.get("subcategory"))
                                if (not item.category or item.category == "Altro") and (cat.get("category") or cat.get("name")):
                                    updates["category"] = str(cat.get("category") or cat.get("name"))
                                if updates:
                                    item = item.model_copy(update=updates)
                                if item.id not in cat_items:
                                    cat_items[item.id] = item

                            completed[key] = {
                                "id": key,
                                "name": cat_name,
                                "category": cat.get("category") or "",
                                "subcategory": cat.get("subcategory") or "",
                                "path": cat.get("path") or [],
                                "url": cat.get("url") or "",
                                "count": len(cat_items),
                                "completedAt": utc_now_iso(),
                                "items": [it.model_dump() for it in cat_items.values()],
                            }
                            # Checkpoint incrementale al termine di ogni categoria.
                            try:
                                save_checkpoint(cp_path, checkpoint)
                            except Exception as exc:
                                logger.error(f"[{chain}] Salvataggio checkpoint {cp_path.name} fallito: {type(exc).__name__}: {exc}")

                            added_cat = 0
                            for item in cat_items.values():
                                if item.id not in all_items:
                                    all_items[item.id] = item
                                    added_cat += 1
                                    chain_added += 1
                                    cap_added += 1
                            chain_total += len(cat_items)
                            logger.info(
                                f"[{chain}] [{cap}] [{cidx}/{len(categories)}] '{cat_name}': {len(cat_items)} prodotti "
                                f"({added_cat} nuovi, checkpoint={len(completed)} categorie, feed={len(all_items)})"
                            )
                            try:
                                await connector.human_pause(0.4, 1.0)
                            except Exception:
                                await asyncio.sleep(0.7)
                    else:
                        for idx, query in enumerate(queries, 1):
                            try:
                                items = await connector.search_products(page, query, max_items=max_items)
                            except Exception as exc:
                                logger.error(f"[{chain}] Eccezione ricerca '{query}' (CAP {cap}): {type(exc).__name__}: {exc}")
                                try:
                                    await connector.save_debug_html(page, f"search_unhandled_{cap}_{query}")
                                except Exception:
                                    pass
                                items = []

                            new_items = 0
                            for raw_item in items:
                                # Multi-CAP: ogni offerta salva il CAP effettivamente interrogato e
                                # un ID {chainId}-{storeProductId}-{cap}. Lo stesso prodotto su CAP
                                # diversi resta distinto (l'app filtra per CAP locale e usa gli altri
                                # CAP come riferimento nazionale); deduplichiamo solo a parita' di ID
                                # (stessa catena + stesso prodotto + stesso CAP).
                                item = _item_for_cap(raw_item, cap)
                                if item.id not in all_items:
                                    all_items[item.id] = item
                                    new_items += 1
                                    chain_added += 1
                                    cap_added += 1
                            chain_total += len(items)
                            logger.info(
                                f"[{chain}] [{cap}] [{idx}/{len(queries)}] '{query}': {len(items)} prodotti "
                                f"({new_items} nuovi, feed={len(all_items)})"
                            )
                            try:
                                await connector.human_pause(0.9, 2.2)
                            except Exception:
                                await asyncio.sleep(1.2)

                    entry["items"] = chain_added
                    entry["status"] = "ok" if chain_added > 0 else "nessun_prodotto"
                    logger.info(
                        f"[{chain}] Totale catena CAP {cap}: {chain_total} prodotti raccolti, "
                        f"{chain_added} univoci aggiunti al feed."
                    )

                logger.info(
                    f"[CAP {cap}] Prodotti univoci aggiunti: {cap_added} in {time.monotonic() - cap_started:.1f}s "
                    f"(feed totale={len(all_items)})"
                )
            if enabled_flyers:
                flyer_reports = await run_flyer_extractors(page, cfg, logger, caps, checkpoints_dir, all_items)
        finally:
            try:
                await close_browser()
            except Exception:
                pass

    if flyers_only:
        # Solo checkpoint volantini (catene in enabled_flyers), per tutti i CAP richiesti.
        flyer_chains = resolve_flyer_chain_ids(enabled_flyers)
        merged = merge_checkpoints(checkpoints_dir, flyer_chains, caps)
        items_source = list(merged.values())
    elif full_catalog:
        # Unisce tutti i checkpoint di questa esecuzione (catene x CAP + volantini) e deduplica per id.
        # Usa configured_enabled (non enabled): anche i connettori in skip_connectors mantengono i dati gia' salvati.
        checkpoint_chains: list[str] = []
        for chain in configured_enabled:
            cls = get_connector(chain)
            checkpoint_chains.append(str((getattr(cls, "chain_id", "") if cls else "") or chain))
        for flyer_id in resolve_flyer_chain_ids(enabled_flyers):
            if flyer_id not in checkpoint_chains:
                checkpoint_chains.append(flyer_id)
        merged = merge_checkpoints(checkpoints_dir, checkpoint_chains, caps)
        items_source = list(merged.values())
    else:
        items_source = list(all_items.values())

    items_sorted = sorted(
        items_source,
        key=lambda it: (
            it.supermarketId,
            it.cap,
            it.category.casefold(),
            (it.subcategory or "").casefold(),
            it.name.casefold(),
        ),
    )
    feed = {
        "schemaVersion": 2,
        "generatedAt": utc_now_iso(),
        "mode": "flyers_only" if flyers_only else mode,
        "caps": caps,
        # Retrocompatibilita': i feed a CAP singolo avevano "cap"; in Multi-CAP e' il primo CAP.
        "cap": caps[0],
        "totalItems": len(items_sorted),
        "items": [item.model_dump() for item in items_sorted],
    }
    output_file.parent.mkdir(parents=True, exist_ok=True)
    gz_size = 0
    ratio = 0.0
    if compact_output:
        # Output ottimizzato: JSON minificato (nessuno spazio inutile) + Gzip.
        payload = json.dumps(feed, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        output_file.write_bytes(payload)
        with gzip.open(output_gz_file, "wb", compresslevel=9) as gz_fh:
            gz_fh.write(payload)
        gz_size = output_gz_file.stat().st_size
        ratio = (gz_size / len(payload) * 100.0) if payload else 0.0
    else:
        output_file.write_text(json.dumps(feed, ensure_ascii=False, indent=2), encoding="utf-8")

    elapsed = time.monotonic() - started
    per_chain: dict[str, int] = {}
    per_cap: dict[str, int] = {cap: 0 for cap in caps}
    per_macro: dict[str, int] = {}
    for item in items_sorted:
        per_chain[item.supermarketId] = per_chain.get(item.supermarketId, 0) + 1
        per_cap[item.cap] = per_cap.get(item.cap, 0) + 1
        # La macro-categoria si calcola solo da category/subcategory reali del menu
        # (il nome prodotto può contenere parole fuorvianti, es. "integratori" o "casa").
        macro = macro_category(item.category, item.subcategory)
        per_macro[macro] = per_macro.get(macro, 0) + 1
    logger.info("")
    logger.info(f"Feed salvato: {output_file.resolve()}")
    if compact_output:
        logger.info(
            f"Feed Gzip: {output_gz_file.resolve()} ({gz_size} byte, {ratio:.1f}% del JSON minificato)"
        )
    logger.info(
        f"Modalita': {'flyers_only' if flyers_only else mode} | CAP: {', '.join(caps)} | "
        f"{len(items_sorted)} prodotti totali | durata {elapsed:.1f}s"
    )
    logger.info("Prodotti per catena: " + (", ".join(f"{k}={v}" for k, v in sorted(per_chain.items())) or "nessun prodotto"))
    logger.info("Prodotti per CAP: " + ", ".join(f"{cap}={per_cap.get(cap, 0)}" for cap in caps))
    if compact_output:
        logger.info(
            "Prodotti per macro-categoria: "
            + (", ".join(f"{k}={v}" for k, v in sorted(per_macro.items(), key=lambda kv: (-kv[1], kv[0]))) or "nessun prodotto")
        )
    if multi_cap:
        logger.info("Dettaglio per CAP (catena=prodotti | non coperti):")
        for cap in caps:
            ok_parts: list[str] = []
            empty: list[str] = []
            skipped: list[str] = []
            for chain, info in summary.get(cap, {}).items():
                status = info.get("status")
                if status == "non_coperto":
                    skipped.append(chain)
                elif info.get("items", 0) > 0:
                    ok_parts.append(f"{chain}={info['items']}")
                else:
                    empty.append(chain)
            line = f"  CAP {cap}: " + (", ".join(ok_parts) or "nessun prodotto")
            if empty:
                line += " | senza prodotti: " + ", ".join(empty)
            if skipped:
                line += " | CAP non coperto: " + ", ".join(skipped)
            logger.info(line)
    if len(items_sorted) == 0:
        logger.warn("Nessun prodotto estratto: controlla il log e gli HTML di debug in output/debug/.")
    if logger.issues:
        logger.info(f"Selettori/estrazioni da verificare: {len(logger.issues)} (dettagli nel riepilogo in fondo al log e in {cfg['selector_report_file']}).")
    return feed


def main() -> int:
    _reconfigure_stdio()
    parser = argparse.ArgumentParser(description="AppSpesa-FeedBuilder: genera price_feed.json dai supermercati online italiani.")
    parser.add_argument("--config", default="config.json", help="Percorso del file di configurazione (default: config.json)")
    parser.add_argument("--cap", default=None, help="Sovrascrive i CAP di config.json con un singolo CAP")
    parser.add_argument("--caps", default=None, help="Sovrascrive i CAP di config.json (lista separata da virgola, es. 21021,20121)")
    parser.add_argument("--mode", choices=("full_catalog", "queries_only"), default=None, help="Sovrascrive 'mode' di config.json")
    parser.add_argument("--merge-only", action="store_true", help="Non avvia il browser: unisce i checkpoint esistenti e scrive subito price_feed.json/.gz")
    parser.add_argument(
        "--flyers-only",
        action="store_true",
        help="Esegue solo gli estrattori volantini digitali (nessun connettore e-commerce) e scrive il feed volantini",
    )
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Dopo il salvataggio di price_feed.json.gz lo pubblica su GitHub (git add -f, git commit, git push origin main)",
    )
    parser.add_argument("--headless", action="store_true", help="Forza il Chromium di Playwright senza finestra (sconsigliato: niente fallback manuale)")
    parser.add_argument("--browser", choices=("auto", "chrome_cdp", "playwright"), default=None, help="Sovrascrive browser_mode di config.json")
    args = parser.parse_args()

    base_dir = Path(__file__).resolve().parent
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = base_dir / config_path

    try:
        cfg = load_config(config_path)
    except Exception as exc:
        print(f"ERRORE configurazione: {exc}")
        return 1

    if args.caps:
        caps_override = normalize_caps(args.caps, None)
        if not caps_override:
            print("ERRORE configurazione: --caps non contiene CAP validi")
            return 1
        cfg["caps"] = caps_override
        cfg["cap"] = caps_override[0]
    elif args.cap:
        cap_override = normalize_space(str(args.cap))
        cfg["caps"] = [cap_override]
        cfg["cap"] = cap_override
    if args.mode:
        cfg["mode"] = args.mode
    cfg["headless"] = bool(cfg["headless"] or args.headless)
    if args.browser:
        cfg["browser_mode"] = args.browser

    # Tutti i percorsi relativi sono rispetto alla cartella del progetto.
    for key in PATH_KEYS:
        value = Path(str(cfg.get(key) or DEFAULT_CONFIG[key]))
        cfg[key] = str(value if value.is_absolute() else (base_dir / value))

    log_path = Path(cfg["log_file"])
    issues_path = Path(cfg["selector_report_file"])
    logger = RunLogger(log_path, issues_path)

    logger.info("AppSpesa-FeedBuilder avviato")
    logger.info(f"Config: {config_path}")
    logger.info(
        f"CAP: {', '.join(cfg['caps'])} | Connettori: {', '.join(cfg['enabled_connectors']) or 'nessuno'} | "
        f"Volantini: {', '.join(cfg['enabled_flyers']) or 'nessuno'} | mode: {cfg['mode']} | "
        f"Query: {len(cfg['categories_or_queries'])} | max/query: {cfg['max_items_per_query']}"
    )
    logger.info(f"Modalità: {'headless' if cfg['headless'] else 'browser visibile'} | browser_mode: {cfg['browser_mode']}")
    if args.flyers_only and not cfg["enabled_flyers"]:
        logger.error("--flyers-only richiede 'enabled_flyers' non vuota in config.json.")
        try:
            logger.flush()
        except Exception:
            pass
        return 1
    if cfg["mode"] == "full_catalog" or args.flyers_only:
        logger.info(f"Checkpoint: {cfg['checkpoints_dir']} | Feed JSON minificato: {cfg['output_file']} | Gzip: {cfg['output_gz_file']}")
    if args.publish:
        logger.info("Pubblicazione GitHub: attiva (--publish) dopo il salvataggio del feed Gzip.")
        if cfg["mode"] != "full_catalog" and not args.flyers_only:
            logger.error("--publish richiede mode=full_catalog (oppure --flyers-only): il file price_feed.json.gz viene generato solo in queste modalita'.")
            try:
                logger.flush()
            except Exception:
                pass
            return 1

    exit_code = 0
    if args.merge_only:
        try:
            feed = merge_and_write_feed(cfg, logger)
            logger.info("Merge dei checkpoint completato (--merge-only): nessun browser avviato.")
            exit_code = 0 if feed.get("totalItems", 0) > 0 else 2
            if args.publish:
                if exit_code == 0:
                    if not publish_feed_to_git(cfg, logger, base_dir, feed=feed):
                        exit_code = 3
                else:
                    logger.warn("Pubblicazione GitHub saltata: feed vuoto (0 prodotti).")
        except Exception as exc:
            logger.error(f"Errore merge checkpoint: {type(exc).__name__}: {exc}")
            exit_code = 1
        finally:
            try:
                logger.flush()
            except Exception as exc:
                print(f"Impossibile scrivere il file di log: {type(exc).__name__}: {exc}")
        return exit_code

    try:
        feed = asyncio.run(
            run_feed(
                cfg,
                logger,
                headless_override=True if args.headless else None,
                flyers_only=bool(args.flyers_only),
            )
        )
        exit_code = 0 if feed.get("totalItems", 0) > 0 else 2
        if args.publish:
            if exit_code == 0:
                if not publish_feed_to_git(cfg, logger, base_dir, feed=feed):
                    exit_code = 3
            else:
                logger.warn("Pubblicazione GitHub saltata: feed vuoto (0 prodotti).")
    except KeyboardInterrupt:
        logger.warn("Esecuzione interrotta dall'utente (Ctrl+C).")
        if cfg["mode"] == "full_catalog":
            try:
                logger.info("Salvo il feed parziale unendo i checkpoint gia' completati...")
                merge_and_write_feed(cfg, logger)
            except Exception as exc:
                logger.error(f"Impossibile salvare il feed parziale dai checkpoint: {type(exc).__name__}: {exc}")
        exit_code = 130
    except Exception as exc:
        logger.error(f"Errore fatale: {type(exc).__name__}: {exc}")
        for line in traceback.format_exc().splitlines()[-6:]:
            logger.error("  " + line)
        exit_code = 1
    finally:
        try:
            logger.flush()
        except Exception as exc:
            print(f"Impossibile scrivere il file di log: {type(exc).__name__}: {exc}")
        print(f"Log completo: {log_path}")
        print(f"Report selettori: {issues_path}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
