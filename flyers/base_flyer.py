"""Motore base per l'acquisizione dei volantini digitali e delle vetrine promozionali.

Ogni estrattore concreto (Lidl, Eurospin, PENNY, iN's, MD, ALDI) implementa
`extract(page)` e produce esclusivamente oggetti `CatalogOfferItem` normalizzati
con:
  - channelType = "flyer_only"
  - supportsOnlineCart = False
  - validUntil = data ISO YYYY-MM-DD se il sito la espone
  - id = "{chainId}-{storeProductId}-{cap}"

Nessun prezzo viene inventato: i prodotti senza prezzo valido vengono ignorati.
Se il sito espone solo immagini/PDF sfogliabili senza dati prodotto strutturati,
l'estrattore ritorna `FlyerExtractionResult(items=[], status="solo_immagini_pdf", note=...)`.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import random
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from connectors.base import CatalogCrawlError, RunLogger
from extraction import (
    fold,
    guess_category as generic_guess_category,
    normalize_quantity_text,
    normalize_space,
    normalize_unit_price_label,
    normalize_unit_token,
    parse_price,
    parse_quantity_label,
)
from models import CatalogOfferItem, build_item_id


# Regole categoria pensate per i volantini/discount: producono direttamente nomi
# compatibili con le macro-categorie del feed (main.py) senza dipendere dai menu
# e-commerce e senza falsi positivi di substring (es. "piante" -> "te" -> Caffe).
_FLYER_CATEGORY_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    # regole piu' specifiche per nomi/ricorrenze tipiche dei volantini
    (("edamame", "friarielli", "grigliatissima", "vegetali grigliati"), "Ortofrutta"),
    (("fiocchi di avena", "avena", "focaccell", "focaccin", "girotond", "pufulet", "bretzel", "brezel", "sfogli", "sticks", "snickers", "panini", "panino", "bauletto", "crostin", "grissin", "tarall", "salatini", "patatine", "chips", "pop corn", "popcorn", "wafer", "biscott", "merendine", "cornetto", "brioche", "croissant", "muffin", "cioccolat", "caramelle", "dolci", "torta", "pandoro", "panettone", "colomba", "cereali", "muesli"), "Pane, colazione e dolci"),
    (("chino", "chinò", "cocktail", "bevanda", "bevande", "energy", "energetica", "the zero", "thè", "succhi", "nettare", "bibita", "bibite", "acqua", "birra", "vino", "spumante", "prosecco", "liquore", "aperitivo", "spritz"), "Bevande"),
    (("bacon", "polpettone", "salsiccia", "prosciutto", "salame", "salumi", "carne", "pollo", "manzo", "maiale", "tacchino"), "Carni e salumi"),
    (("giocattol", "gioco", "giochi", "bambola", "bambole", "peluche", "puzzle", "costruzioni", "torre oscillante", "creativita", "bambin", "infanzia"), "Bimbo e giocattoli"),
    (("friggitrice", "asciugamani", "telo", "caraffa", "contenitor", "sacchett", "shaker", "bilancia", "asciugacapelli", "meteorologica", "elettrodomestic", "padella", "pentola", "utensil", "casa", "arredo", "cucina", "casalingh", "bagno", "giardino", "fai da te", "decorazion", "addobb", "tessile", "moda", "abbigliamento", "accessori", "sport", "tempo libero", "elettronica", "calze", "calzini", "pantalon", "pullover", "maglia", "giacca", "vestaglia", "pantofol", "scarpon", "scarpe", "biraghini", "tappet", "yoga", "fitness", "manubr", "kettlebell", "pedana", "maschera", "crema corpo", "crema mani", "crema viso", "siero", "profumo", "carta forno", "carta da forno"), "Casa e persona"),
    (("tofu", "seitan", "tempeh", "vegano", "vegan"), "Dispensa"),
    (("bimbo", "bimba", "bambin", "infanzia", "giocattol", "giocattoli", "gioco", "giochi", "bambola", "puzzle", "peluche", "passeggino", "biberon", "ciuccio", "pannolin", "costruzioni", "action figure"), "Bimbo e giocattoli"),
    (("animale", "animali", "cane", "cani", "gatto", "gatti", "lettiera", "croccantin", "cibo per cani", "cibo per gatti", "pet "), "Animali"),
    (("integratore", "integratori", "vitamin", "proteine", "benessere", "dietetic", "senza glutine", "senza lattosio", "farmaco", "cerott", "bendaggi", "disinfettant", "termometro", "siring", "profilattic", "collirio", "pastigli", "antiossidant", "depurativ", "drenant"), "Salute e benessere"),
    (("surgelat", "gelato", "gelati", "ghiacciol", "bastoncini di pesce", "minestrone surgelato", "pizza surgelata"), "Surgelati e gelati"),
    (("latte", "yogurt", "yogurt", "formagg", "mozzarella", "ricotta", "burro", "panna", "uova", "uovo", "mascarpone", "stracchino", "scamorza", "parmigian", "grana", "pecorino", "gorgonzola", "caprino", "feta", "edamer", "emmental", "danette"), "Latticini e uova"),
    (("carne", "manzo", "vitello", "maiale", "pollo", "tacchino", "coniglio", "agnello", "salumi", "prosciutto", "salame", "salami", "mortadella", "bresaola", "wurstel", "speck", "pancetta", "cotechino", "zampone", "arrosto", "salsiccia", "hamburger", "polpette", "cotoletta", "petto di"), "Carni e salumi"),
    (("pesce", "salmone", "orata", "branzino", "gamberi", "gamberetti", "vongole", "cozze", "calamari", "seppie", "polpo", "merluzzo", "baccala", "baccalà", "acciughe", "sardine", "sgombro", "crostacei", "molluschi", "sushi"), "Pesce"),
    (("acqua", "bibita", "bibite", "cola", "aranciata", "succo", "succhi", "nettare", "birra", "birre", "vino", "vini", "spumante", "prosecco", "champagne", "liquore", "liquori", "vodka", "whisky", "gin", "rum", "tequila", "amaro", "aperitivo", "spritz", "chinotto", "gassosa", "limonata", "energy drink", "the freddo", "tè freddo", "bitter", "sambuca", "grappa", "brandy", "cognac", "sidro"), "Bevande"),
    (("pasta", "spaghetti", "penne", "fusilli", "rigatoni", "farfalle", "tagliatelle", "gnocchi", "lasagne", "riso", "risotto", "farina", "semola", "amido", "passata", "pelati", "sugo", "sughi", "ragù", "ragu", "pesto", "maionese", "ketchup", "senape", "aceto", "olio", "condiment", "sale", "spezie", "pepe", "origano", "dado", "dadi", "brodo", "conserv", "scatolame", "legumi", "fagioli", "ceci", "lenticchie", "piselli", "mais", "tonno", "alici", "polpa", "concentrato", "cous cous", "quinoa", "polenta", "pure", "zucchero", "miele", "marmellata", "confettura", "crema spalmabile", "olive", "capperi", "cetriolini", "sottaceti", "grattugiato", "pangrattato"), "Dispensa"),
    (("pane", "panetteria", "focaccia", "piadina", "grissini", "cracker", "gallette", "fette biscottate", "biscott", "wafer", "merendine", "brioche", "croissant", "cornetto", "muffin", "dolci", "dolce", "torta", "torte", "pandoro", "panettone", "colomba", "caffè", "caffe", "capsule", "cialde", "cereali", "muesli", "corn flakes", "colazione", "caramelle", "cioccolat", "snack", "patatine", "pop corn", "popcorn", "salatini", "taralli", "dessert", "budino", "budini", "mousse", "gelato", "gelati"), "Pane, colazione e dolci"),
    (("frutta", "verdura", "mela", "mele", "pera", "pere", "banana", "banane", "arancia", "arance", "mandarino", "clementine", "limone", "limoni", "pomodor", "insalata", "spinaci", "zucchin", "melanzan", "carota", "carote", "cipoll", "aglio", "patate", "patata", "funghi", "avocado", "uva", "fragol", "pesche", "albicocc", "kiwi", "ananas", "melone", "anguria", "cavolfiore", "broccoli", "cavolo", "sedano", "finocchi", "rucola", "basilico", "prezzemolo", "rosmarino", "salvia", "arachidi", "mandorle", "nocciole", "pistacchi", "noci", "frutta secca", "datteri", "prugne", "uvetta", "legna", "legumi freschi"), "Ortofrutta"),
    (("detersiv", "detergent", "ammorbident", "candeggina", "sgrassator", "lavatrice", "lavastoviglie", "pulizia", "spugna", "spugne", "panno", "panni", "scopa", "straccio", "stracci", "scovolin", "carta igienica", "fazzolett", "asciugatutto", "tovagliol", "sacchi", "pattumiera", "alluminio", "pellicola", "carta forno", "shampoo", "bagnoschiuma", "docciaschiuma", "sapone", "saponett", "dentifric", "collutor", "deodorant", "bagnodoccia", "crema corpo", "crema mani", "crema viso", "siero", "balsamo", "lacca", "gel capelli", "tint", "rasoio", "lamett", "profumo", "profumi", "make up", "trucco", "rossetto", "mascara", "smalto", "cotton fioc", "assorbenti", "salvaslip", "salviett", "intimo", "calzini", "mutande", "reggiseno", "pigiama", "maglia", "pantalone", "scarpe", "ciabatte", "candel", "candelin", "lampadin", "batteri", "pila", "torcia", "utensil", "pentol", "padell", "tegame", "bicchier", "piatto", "posat", "tovaglia", "gruccia", "appendiabit", "stendi", "termos", "borraccia", "fiori", "piante", "pianta", "bulbi", "semi", "terriccio", "vaso", "vasi", "giardin", "zanzar", "insetticid", "trapano", "cacciavite", "nastro adesivo", "colla", "silicone", "tessuto", "decorazion", "addobb", "albero di natale", "presepe", "palline"), "Casa e persona"),
)


@dataclass
class FlyerExtractionResult:
    """Esito dell'estrazione di un volantino/insegna."""

    items: list[CatalogOfferItem] = field(default_factory=list)
    status: str = "ok"  # ok | solo_immagini_pdf | vuoto | errore
    note: str = ""


def strip_html(value: Any) -> str:
    """Rimuove tag HTML, decodifica entita' e normalizza gli spazi."""
    if value is None:
        return ""
    text = str(value)
    text = re.sub(r"<script\b.*?</script>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<style\b.*?</style>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_lib.unescape(text).replace("\xa0", " ")
    return normalize_space(text)


def decode_html_attr(value: str) -> str:
    return html_lib.unescape(value or "").replace("\xa0", " ").strip()


class BaseFlyerExtractor(ABC):
    """Base comune degli estrattori volantini."""

    chain_id: str = ""
    chain_label: str = ""
    homepage: str = ""
    # Etichetta mostrata nel campo subcategory quando il sito non ne fornisce una migliore.
    default_subcategory: str = "Volantino"

    def __init__(
        self,
        logger: RunLogger,
        *,
        cap: str,
        headless: bool = False,
        delay_range: tuple[float, float] = (0.3, 0.8),
        debug_dir: str | Path = "output/debug",
    ) -> None:
        self.logger = logger
        self.cap = str(cap).strip()
        self.headless = bool(headless)
        self.delay_min = float(delay_range[0])
        self.delay_max = max(float(delay_range[1]), self.delay_min)
        self.debug_dir = Path(debug_dir)

    # ------------------------------------------------------------------ #
    # Utility
    # ------------------------------------------------------------------ #
    async def pause(self, low: float | None = None, high: float | None = None) -> None:
        lo = self.delay_min if low is None else float(low)
        hi = self.delay_max if high is None else float(high)
        if hi < lo:
            lo, hi = hi, lo
        await asyncio.sleep(random.uniform(lo, hi))

    async def try_accept_cookies(self, page) -> None:
        """Prova ad accettare un eventuale banner cookie, senza bloccare l'estrazione."""
        for label in ("Accetta tutto", "Accetta tutti", "Accetta", "Consenti tutti", "OK"):
            try:
                btn = page.get_by_role("button", name=re.compile(rf"^{re.escape(label)}$", re.I)).first
                if await btn.count() > 0 and await btn.is_visible():
                    await btn.click(timeout=2500)
                    await asyncio.sleep(0.8)
                    return
            except Exception:
                continue

    async def save_debug(self, page, tag: str) -> None:
        try:
            self.debug_dir.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", tag)[:80]
            path = self.debug_dir / f"flyer_{self.chain_id}_{safe}.html"
            path.write_text(await page.content(), encoding="utf-8")
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    # Normalizzazione dati
    # ------------------------------------------------------------------ #
    @staticmethod
    def clean_text(value: Any) -> str:
        return strip_html(value)

    @staticmethod
    def price(value: Any) -> float | None:
        val = parse_price(value)
        if val is None or val <= 0:
            return None
        return val

    @staticmethod
    def iso_date(value: Any) -> str:
        """Converte epoch / date italiane / ISO in YYYY-MM-DD (stringa vuota se non valida)."""
        if value is None or isinstance(value, bool):
            return ""
        if isinstance(value, (int, float)):
            try:
                ts = float(value)
                if ts > 1e12:  # millisecondi
                    ts /= 1000.0
                # timestamp locale del PC (Europe/Rome su Windows italiano); fallback UTC
                try:
                    dt = datetime.fromtimestamp(ts)
                except Exception:
                    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
                return dt.strftime("%Y-%m-%d")
            except Exception:
                return ""
        s = normalize_space(str(value))
        if not s:
            return ""
        # ISO YYYY-MM-DD (anche dentro datetime ISO)
        m = re.search(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)", s)
        if m:
            try:
                return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))).strftime("%Y-%m-%d")
            except ValueError:
                pass
        # Europea DD/MM/YYYY, DD.MM.YYYY, DD-MM-YYYY (anche 2 cifre anno)
        m = re.search(r"(?<!\d)(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})(?!\d)", s)
        if m:
            day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if year < 100:
                year += 2000
            try:
                return datetime(year, month, day).strftime("%Y-%m-%d")
            except ValueError:
                pass
        return ""

    @classmethod
    def valid_until_from_text(cls, text: Any) -> str:
        """Estrae la data di fine validita' da testi tipo 'da ... a ...' o 'Fino al 31/12/2026'."""
        if not text:
            return ""
        s = normalize_space(str(text))
        found: list[str] = []
        for pattern in (
            r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)",
            r"(?<!\d)(\d{1,2}[./-]\d{1,2}[./-]\d{2,4})(?!\d)",
        ):
            for m in re.finditer(pattern, s):
                iso = cls.iso_date(m.group(1))
                if iso:
                    found.append(iso)
        # In un intervallo ("da 29.12.2026 a 06.01.2027") la scadenza e' l'ultima data.
        return found[-1] if found else ""

    @staticmethod
    def unit_price_label(text: Any) -> str:
        """Normalizza prezzi unitari dei vari formati (es. '1 kg = 4.64 €', '8,90€/Kg', '1 kg 7,98 €')."""
        s = normalize_space(str(text or ""))
        if not s:
            return ""
        normalized = normalize_unit_price_label(s)
        if normalized:
            return normalized
        # Lidl: "1 kg = 4.64 €" / "1 l = 1.91" / "1 kg (sgocc.) = 2.79 €"
        m = re.search(
            r"(?<!\d)(\d+(?:[.,]\d+)?)\s*(kg|g|l|ml|cl|pz)\s*(?:\([^)]*\))?\s*=\s*(\d+(?:[.,]\d+)?)",
            s,
            re.I,
        )
        if m:
            unit = normalize_unit_token(m.group(2))
            val = parse_price(m.group(3))
            if val is not None and unit:
                return f"{val:.2f}".replace(".", ",") + f" €/{unit}"
        # PENNY / altri: "1 kg 7,98 €"
        m = re.search(r"(?<!\d)(\d+(?:[.,]\d+)?)\s*(kg|g|l|ml|cl|pz)\s+(\d+(?:[.,]\d+)?)\s*€", s, re.I)
        if m:
            unit = normalize_unit_token(m.group(2))
            val = parse_price(m.group(3))
            if val is not None and unit:
                return f"{val:.2f}".replace(".", ",") + f" €/{unit}"
        # ALDI / altri: "300 g (6,30 €/1 kg)" oppure "6,30 €/1 kg"
        m = re.search(r"(\d+(?:[.,]\d+)?)\s*€\s*/\s*(?:1\s*)?(kg|g|l|ml|cl|pz|100\s*g)\b", s, re.I)
        if m:
            unit = normalize_unit_token(m.group(2).replace(" ", ""))
            val = parse_price(m.group(1))
            if val is not None and unit:
                return f"{val:.2f}".replace(".", ",") + f" €/{unit}"
        return s

    @staticmethod
    def quantity_label(text: Any) -> str:
        s = normalize_space(str(text or ""))
        if not s:
            return ""
        parsed = parse_quantity_label(s)
        if parsed:
            return parsed
        return normalize_quantity_text(s)

    def guess_category(self, name: str, hint: str = "") -> tuple[str, str]:
        """Ritorna (category, subcategory) leggibili e coerenti con la macro-tassonomia del feed."""
        name_clean = normalize_space(name)
        hint_clean = normalize_space(hint)
        hay = fold(" ".join([name_clean, hint_clean]))
        category = ""
        for keywords, label in _FLYER_CATEGORY_RULES:
            if any(k in hay for k in keywords):
                category = label
                break
        if not category:
            category = str(generic_guess_category(name=name_clean) or "").strip()
        if not category or category == "Altro":
            # fallback prudente: usa il titolo della sezione solo se non e' un'etichetta generica
            fh = fold(hint_clean)
            if hint_clean and not any(x in fh for x in ("offert", "volantin", "lidl", "aldi", "eurospin", "penny", "speciale")):
                category = hint_clean
            else:
                category = "Altro"
        subcategory = hint_clean or self.default_subcategory
        return category, subcategory

    def build_item(
        self,
        *,
        store_product_id: Any,
        name: Any,
        price: Any,
        brand: Any = "",
        category: str = "",
        subcategory: str = "",
        quantity_label: Any = "",
        unit_price_label: Any = "",
        image_url: Any = "",
        product_url: Any = "",
        original_price: Any = None,
        promo_label: str = "",
        is_promo: bool | None = None,
        valid_until: Any = "",
        ean: Any = "",
    ) -> CatalogOfferItem | None:
        """Costruisce un CatalogOfferItem volantino; ritorna None se manca un prezzo/nome validi."""
        spid = normalize_space(str(store_product_id or ""))
        clean_name = self.clean_text(name)
        price_val = self.price(price)
        if not spid or not clean_name or price_val is None:
            return None
        original_val = self.price(original_price) if original_price not in (None, "") else None
        if original_val is not None and original_val <= price_val + 0.004:
            original_val = None
        qty = self.quantity_label(quantity_label)
        unit = self.unit_price_label(unit_price_label) if unit_price_label else ""
        if not unit and qty:
            # il prezzo unitario manca: non lo inventiamo, lasciamo vuoto
            unit = ""
        valid = self.iso_date(valid_until)
        category_val = normalize_space(category)
        if not category_val:
            category_val, _ = self.guess_category(clean_name)
        sub_val = normalize_space(subcategory) or self.default_subcategory
        if is_promo is None:
            is_promo = bool(original_val is not None) or any(
                k in fold(promo_label) for k in ("offert", "sconto", "promo", "risparmi", "family", "ribass")
            )
        if not promo_label and (original_val is not None or is_promo):
            promo_label = "Offerta volantino"
        try:
            item = CatalogOfferItem(
                id=build_item_id(self.chain_id, spid, self.cap),
                storeProductId=spid,
                ean=normalize_space(str(ean or "")),
                name=clean_name,
                brand=self.clean_text(brand),
                category=category_val,
                subcategory=sub_val,
                quantityLabel=qty,
                unitPriceLabel=unit,
                imageUrl=normalize_space(str(image_url or "")),
                supermarketId=self.chain_id,
                supermarketName=self.chain_label,
                cap=self.cap,
                price=price_val,
                originalPrice=original_val,
                isPromo=bool(is_promo),
                promoLabel=normalize_space(str(promo_label or "")),
                productUrl=normalize_space(str(product_url or "")),
                channelType="flyer_only",
                supportsOnlineCart=False,
                validUntil=valid,
            )
        except Exception as exc:
            self.logger.warn(f"[{self.chain_id}] Item volantino scartato ({clean_name[:50]}): {type(exc).__name__}: {exc}")
            return None
        return item

    # ------------------------------------------------------------------ #
    # API da implementare
    # ------------------------------------------------------------------ #
    @abstractmethod
    async def extract(self, page) -> FlyerExtractionResult:
        """Scarica il volantino/vetrina e ritorna le offerte normalizzate."""
        raise NotImplementedError
