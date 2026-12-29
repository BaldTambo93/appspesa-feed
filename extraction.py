"""Utility condivise per normalizzare prezzi, formati, marche e categorie."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import urljoin


# --------------------------------------------------------------------------- #
# Testo
# --------------------------------------------------------------------------- #

def normalize_space(text) -> str:
    """Collassa spazi, newline e tab in un unico spazio."""
    if text is None:
        return ""
    return re.sub(r"\s+", " ", str(text).replace("\u00a0", " ")).strip()


def fold(text) -> str:
    """Minuscolo senza accenti, per confronti tra query e nomi prodotto."""
    s = unicodedata.normalize("NFKD", normalize_space(text))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return s.lower()


def absolute_url(base_url: str, href: str) -> str:
    href = (href or "").strip()
    if not href:
        return ""
    return urljoin(base_url, href)


def slugify(text: str) -> str:
    s = fold(text)
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-")


# --------------------------------------------------------------------------- #
# Prezzi
# --------------------------------------------------------------------------- #

def parse_price(value) -> float | None:
    """Converte prezzi italiani ('1,78 €', '0.79€', 1.78) in float."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            f = float(value)
        except (TypeError, ValueError):
            return None
        if f != f:  # NaN
            return None
        return round(f, 2)
    s = str(value).replace("\u00a0", " ").strip()
    if not s:
        return None
    s = re.sub(r"[^\d,.\-]", "", s)
    if not s or not re.search(r"\d", s):
        return None
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            # 1.234,56 -> 1234.56
            s = s.replace(".", "").replace(",", ".")
        else:
            # 1,234.56 -> 1234.56
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    else:
        # Solo punti: 1.234 / 12.345 sono migliaia, 1.78 / 0.79 sono decimali.
        if re.fullmatch(r"-?\d{1,3}(?:\.\d{3})+", s):
            s = s.replace(".", "")
    try:
        return round(float(s), 2)
    except (TypeError, ValueError):
        return None


def format_price_it(value: float, decimals: int = 2) -> str:
    """Formatta un numero in stile italiano (1,78)."""
    return f"{float(value):.{decimals}f}".replace(".", ",")


def _fmt_num(value: float, decimals: int | None = None) -> str:
    if decimals is not None:
        s = f"{float(value):.{decimals}f}"
    else:
        s = f"{float(value):.4f}".rstrip("0").rstrip(".")
    if s in ("", "-0"):
        s = "0"
    return s.replace(".", ",")


# --------------------------------------------------------------------------- #
# Formati / quantità (es. "500 g", "1 L", "6 x 1,5 L")
# --------------------------------------------------------------------------- #

_UNIT_FACTORS = {
    "kg": ("mass", 1.0),
    "g": ("mass", 0.001),
    "gr": ("mass", 0.001),
    "ml": ("volume", 0.001),
    "cl": ("volume", 0.01),
    "l": ("volume", 1.0),
    "lt": ("volume", 1.0),
    "litro": ("volume", 1.0),
    "litri": ("volume", 1.0),
}

_UNIT_ALT = r"kg|g|gr|ml|cl|lt|litri|litro|l"
_PACK_RE = re.compile(
    rf"(?<![\d.,])(\d{{1,2}})\s*[xX×]\s*(\d+(?:[.,]\d+)?)\s*({_UNIT_ALT})\b",
    re.IGNORECASE,
)
_UNIT_RE = re.compile(
    rf"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*({_UNIT_ALT})\b",
    re.IGNORECASE,
)
_COUNT_UNITS = {
    "pz": "pz",
    "pezzo": "pz",
    "pezzi": "pz",
    "conf": "conf",
    "confezione": "conf",
    "confezioni": "conf",
    "rotolo": "rotolo",
    "rotoli": "rotolo",
    "busta": "busta",
    "buste": "busta",
    "capsule": "capsule",
    "cialde": "cialde",
    "lavaggi": "lavaggi",
}
_COUNT_RE = re.compile(
    r"(?<![\d.,])(\d{1,3})\s*(pz|pezzo|pezzi|conf|confezione|confezioni|rotolo|rotoli|busta|buste|capsule|cialde|lavaggi)\b",
    re.IGNORECASE,
)


def _to_float(s: str) -> float | None:
    try:
        return float(str(s).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _display_single(value: float, unit: str, family: str) -> str:
    unit = unit.lower()
    if family == "mass":
        if unit == "kg":
            return f"{_fmt_num(value)} kg"
        if value >= 1000:
            return f"{_fmt_num(value / 1000.0)} kg"
        return f"{_fmt_num(value)} g"
    # volume
    if unit in ("l", "lt", "litro", "litri"):
        return f"{_fmt_num(value)} L"
    ml = value * (10.0 if unit == "cl" else 1.0)
    if ml >= 1000:
        return f"{_fmt_num(ml / 1000.0)} L"
    return f"{_fmt_num(ml)} ml"


def parse_quantity(text: str) -> dict | None:
    """Estrae la quantità da un nome/etichetta.

    Ritorna un dict con:
      label       -> formato leggibile ("6 x 1 L", "500 g", "1,5 L")
      pack        -> numero di pezzi del multipack (1 se singolo)
      family      -> "mass" | "volume" | "count"
      unit        -> unità normalizzata (kg, g, L, ml, pz, conf, ...)
      total_base  -> kg totali (mass), litri totali (volume), pezzi (count)
    """
    s = normalize_space(text)
    if not s:
        return None

    pack_match = None
    for m in _PACK_RE.finditer(s):
        pack_match = m
    if pack_match:
        pack = int(pack_match.group(1))
        value = _to_float(pack_match.group(2))
        unit = pack_match.group(3).lower()
        if value and pack and unit in _UNIT_FACTORS:
            family, factor = _UNIT_FACTORS[unit]
            single_label = _display_single(value, unit, family)
            total = pack * value * factor
            return {
                "label": f"{pack} x {single_label}",
                "pack": pack,
                "value": value,
                "unit": unit,
                "family": family,
                "total_base": round(total, 6),
            }

    unit_match = None
    for m in _UNIT_RE.finditer(s):
        unit_match = m
    if unit_match:
        value = _to_float(unit_match.group(1))
        unit = unit_match.group(2).lower()
        if value and unit in _UNIT_FACTORS:
            family, factor = _UNIT_FACTORS[unit]
            label = _display_single(value, unit, family)
            return {
                "label": label,
                "pack": 1,
                "value": value,
                "unit": unit,
                "family": family,
                "total_base": round(value * factor, 6),
            }

    count_match = None
    for m in _COUNT_RE.finditer(s):
        count_match = m
    if count_match:
        n = int(count_match.group(1))
        raw_unit = count_match.group(2).lower()
        unit_norm = _COUNT_UNITS.get(raw_unit, raw_unit)
        # Mantiene il plurale naturale nell'etichetta ("12 rotoli", "6 pz", "1 conf").
        label_unit = {"pezzo": "pz", "pezzi": "pz"}.get(raw_unit, raw_unit)
        return {
            "label": f"{n} {label_unit}",
            "pack": n,
            "value": 1.0,
            "unit": unit_norm,
            "family": "count",
            "total_base": float(n),
        }
    return None


def parse_quantity_label(text: str) -> str:
    """Solo l'etichetta leggibile della quantità, oppure stringa vuota."""
    q = parse_quantity(text)
    return q["label"] if q else ""


def normalize_quantity_text(text: str) -> str:
    """Normalizza l'etichetta quantità già fornita dal sito (es. '1 l' -> '1 L')."""
    s = normalize_space(text)
    if not s:
        return ""

    def repl(m: re.Match) -> str:
        value, unit = m.group(1), m.group(2).lower()
        mapping = {
            "l": "L",
            "lt": "L",
            "litro": "L",
            "litri": "L",
            "ml": "ml",
            "cl": "cl",
            "g": "g",
            "gr": "g",
            "kg": "kg",
            "pz": "pz",
            "conf": "conf",
            "cf": "conf",
        }
        return f"{value} {mapping.get(unit, unit)}"

    pattern = re.compile(
        r"(\d+(?:[.,]\d+)?)\s*(kg|g|gr|ml|cl|lt|litri|litro|l|pz|conf|cf)\b",
        re.IGNORECASE,
    )
    s = re.sub(r"\s*[xX×]\s*", " x ", s)
    s = pattern.sub(repl, s)
    return normalize_space(s)


def normalize_unit_token(unit: str) -> str:
    u = normalize_space(unit).lower().rstrip(".")
    return {
        "l": "L",
        "lt": "L",
        "litro": "L",
        "litri": "L",
        "kg": "kg",
        "g": "g",
        "gr": "g",
        "hg": "hg",
        "ml": "ml",
        "cl": "cl",
        "pz": "pz",
        "pezzo": "pz",
        "pezzi": "pz",
        "conf": "conf",
        "rotolo": "rotolo",
        "rotoli": "rotolo",
    }.get(u, u)


def normalize_unit_price_label(text: str) -> str:
    """Normalizza prezzi unitari tipo '0,20 € / L' o 'Euro 1,78 / kg' -> '0,20 €/L'."""
    s = normalize_space(text)
    if not s:
        return ""
    s = re.sub(r"\bEuro\b", "€", s, flags=re.IGNORECASE)
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*€?\s*/\s*([A-Za-z]+)", s)
    if not m:
        m = re.search(r"€\s*(\d+(?:[.,]\d+)?)\s*/\s*([A-Za-z]+)", s)
    if not m:
        return ""
    num = parse_price(m.group(1))
    unit = normalize_unit_token(m.group(2))
    if num is None or not unit:
        return ""
    return f"{_fmt_num(num, 2)} €/{unit}"


def compute_unit_price(price: float | None, quantity_label: str) -> str:
    """Calcola il prezzo unitario (€/kg, €/L, €/pz) se il sito non lo fornisce."""
    if price is None or price <= 0 or not quantity_label:
        return ""
    q = parse_quantity(quantity_label)
    if not q:
        return ""
    total = q.get("total_base") or 0
    if total <= 0:
        return ""
    if q["family"] == "mass":
        return f"{_fmt_num(price / total, 2)} €/kg"
    if q["family"] == "volume":
        return f"{_fmt_num(price / total, 2)} €/L"
    if q["family"] == "count" and q.get("unit") == "pz":
        return f"{_fmt_num(price / total, 2)} €/pz"
    return ""


def discount_percent(original_price: float | None, current_price: float | None) -> int:
    """Sconto percentuale arrotondato (es. 30 per -30%)."""
    if not original_price or not current_price or original_price <= 0:
        return 0
    if original_price <= current_price + 0.004:
        return 0
    return int(round((1 - (current_price / original_price)) * 100))


# --------------------------------------------------------------------------- #
# Marche
# --------------------------------------------------------------------------- #

STORE_BRANDS = (
    "Conad",
    "Sapori & Dintorni",
    "Verso Natura",
    "Alimentum",
    "Piacersi",
    "Bassi e Fissi",
    "Esselunga",
    "Le Naturelle",
    "Naturama",
    "Biotipo",
    "Fìdaty",
)

KNOWN_BRANDS = (
    "Parmalat", "Granarolo", "Mila", "Zymil", "Arborea", "Sterilgarda", "Mukki", "Polenghi",
    "Santa Lucia", "Galbani", "Inalpi", "Parmigiano Reggiano", "Grana Padano", "Barilla",
    "De Cecco", "Agnesi", "Divella", "La Molisana", "Garofalo", "Rummo", "Buitoni", "Giovanni Rana",
    "Rana", "Findus", "Bofrost", "Orogel", "Arena", "Rio Mare", "Star", "Mutti", "La Valle",
    "Cirio", "Ponti", "Heinz", "Calvé", "Kraft", "Ferrero", "Nutella", "Kinder", "Mulino Bianco",
    "Pavesi", "Balocco", "Motta", "Algida", "Sammontana", "Lavazza", "Illy", "Kimbo", "Segafredo",
    "Vergnano", "Borbone", "Pellini", "Nespresso", "Nescafé", "San Benedetto", "Levissima",
    "Ferrarelle", "Sant'Anna", "Lete", "Rocchetta", "Uliveto", "Vera", "Plose", "Coca-Cola",
    "Pepsi", "Fanta", "Sprite", "Sanpellegrino", "Peroni", "Heineken", "Moretti", "Corona",
    "Budweiser", "Ichnusa", "Messina", "Tennent's", "Cesari", "Ruffino", "Antinori", "Zonin",
    "Masi", "Banfi", "Dash", "Ariel", "Tide", "Dixan", "Omo", "Chanteclair", "Lysoform", "Cif",
    "Svelto", "Nelsen", "Fairy", "Finish", "Scottex", "Regina", "Foxy", "Colgate", "Oral-B",
    "Gillette", "Pampers", "Huggies", "Lines", "Chiari",
)


def clean_brand(raw_brand: str | None, product_name: str = "", *, title_case_upper: bool = False) -> str:
    """Marca dal sito se presente, altrimenti riconosciuta dal nome o generica."""
    brand = normalize_space(raw_brand)
    if brand:
        if title_case_upper and brand.isupper() and len(brand) > 3:
            brand = brand.title()
        return brand
    folded_name = fold(product_name)
    for candidate in (*STORE_BRANDS, *KNOWN_BRANDS):
        if fold(candidate) in folded_name:
            return candidate
    return "Marca del supermercato"


# --------------------------------------------------------------------------- #
# Categorie
# --------------------------------------------------------------------------- #

CATEGORY_RULES: list[tuple[tuple[str, ...], str]] = [
    (("carta igienica", "carta casa", "carta cucina", "fazzoletti", "tovaglioli", "cotone"), "Carta e igiene"),
    (("detersivo", "detergente", "ammorbidente", "anticalcare", "sgrassatore", "candeggina", "lavastoviglie", "pulizia"), "Detersivi e pulizia"),
    (("sapone", "shampoo", "bagnoschiuma", "dentifricio", "deodorante", "igiene personale"), "Cura persona"),
    (("latte", "latticini"), "Latte"),
    (("yogurt", "yogurticini"), "Yogurt"),
    (("mozzarella", "ricotta", "mascarpone", "burro", "panna", "stracchino", "philadelphia"), "Latticini"),
    (("formagg", "parmigiano", "grana", "pecorino", "gorgonzola", "provolone", "scamorza"), "Formaggi"),
    (("uova", "uovo"), "Uova"),
    (("pasta", "spaghetti", "penne", "fusilli", "rigatoni", "farfalle", "tagliatelle", "gnocchi", "lasagne"), "Pasta"),
    (("riso", "carnaroli", "arborio", "basmati"), "Riso"),
    (("farina", "semola", "amido"), "Farina"),
    (("zucchero", "dolcificante", "miele"), "Zucchero"),
    (("passata", "pomodoro", "pelati", "sugo", "concentrato"), "Passata e sughi"),
    (("olio", "aceto", "condiment"), "Olio e condimenti"),
    (("sale", "spezie", "aromi", "pepe"), "Sale e spezie"),
    (("caffe", "caffè", "capsule", "cialde", "nespresso"), "Caffè"),
    (("biscott", "fette biscottate", "cookie", "wafer"), "Biscotti"),
    (("merendine", "cioccolat", "caramelle", "dolci", "dessert", "gelato", "gelati"), "Dolci"),
    (("tonno", "sgombro", "acciughe", "salmone in scatola", "pesce conservato"), "Pesce in scatola"),
    (("prosciutto", "salame", "mortadella", "bresaola", "wurstel", "salumi", "speck", "pancetta"), "Salumi"),
    (("pane", "grissini", "crackers", "gallette", "focaccia", "piadina"), "Pane"),
    (("birra", "birre"), "Birra"),
    (("vino", "vini", "spumante", "prosecco", "champagne", "liquor", "vodka", "whisky", "gin"), "Vino"),
    (("acqua", "minerale"), "Acqua"),
    (("bibita", "bibite", "succo", "cola", "aranciata", "the freddo", "energy drink"), "Bibite"),
    (("surgelat", "minestrone", "piselli", "verdure surgelate"), "Surgelati"),
    (("pizza", "piatti pronti", "lasagna pronta", "insalata"), "Piatti pronti"),
    (("pollo", "manzo", "vitello", "maiale", "carne", "macinato"), "Carne"),
    (("mela", "mele", "banana", "banane", "insalata", "pomodori freschi", "patate", "frutta", "verdura"), "Ortofrutta"),
    (("cereali", "colazione", "corn flakes", "muesli"), "Colazione"),
    (("legumi", "fagioli", "ceci", "lenticchie"), "Legumi"),
    (("pellet", "cibo per cani", "cibo per gatti", "animali"), "Animali"),
]

CATEGORY_HINT_MAP: list[tuple[tuple[str, ...], str]] = [
    (("latte",), "Latte"),
    (("yogurt", "probiotic"), "Yogurt"),
    (("uova", "uovo"), "Uova"),
    (("pasta", "gnocchi", "cous"), "Pasta"),
    (("riso",), "Riso"),
    (("farina",), "Farina"),
    (("zucchero", "dolcific"), "Zucchero"),
    (("passata", "pomodoro", "sughi", "pelati", "conserve"), "Passata e sughi"),
    (("olio", "aceto", "condiment"), "Olio e condimenti"),
    (("caffe", "caffè", "cialde", "capsule", "bevande calde", "te", "tisane"), "Caffè"),
    (("biscott", "fette biscottate"), "Biscotti"),
    (("tonno", "pesce conservato", "ittici"), "Pesce in scatola"),
    (("formagg",), "Formaggi"),
    (("latticini", "mozzarella", "ricotta", "burro"), "Latticini"),
    (("salumi", "prosciutto", "wurstel"), "Salumi"),
    (("pane", "panetteria", "prodotti da forno", "grissini", "crackers"), "Pane"),
    (("birr",), "Birra"),
    (("vini", "vino", "alcolici", "spumant"), "Vino"),
    (("acqua",), "Acqua"),
    (("bibite", "bevande", "succo", "gassat"), "Bibite"),
    (("detersiv", "detergent", "bucato", "stoviglie", "pulizia"), "Detersivi e pulizia"),
    (("carta igienica", "fazzoletti", "cotone", "carta"), "Carta e igiene"),
    (("cura persona", "igiene", "capelli", "viso", "corpo"), "Cura persona"),
    (("surgelat", "gelat"), "Surgelati"),
    (("carne", "salumi"), "Carne"),
    (("frutta", "verdura"), "Ortofrutta"),
    (("dolci", "colazione", "merendine", "caramelle", "cioccolat"), "Dolci"),
    (("piatti pronti", "pizze", "pizza"), "Piatti pronti"),
    (("legumi", "cereali"), "Legumi"),
]


def guess_category(query: str = "", name: str = "", hint: str | None = None) -> str:
    """Categoria normalizzata: prima hint del sito, poi query, poi nome prodotto."""
    if hint:
        folded_hint = fold(hint)
        for keywords, category in CATEGORY_HINT_MAP:
            if any(k in folded_hint for k in keywords):
                return category
    for source in (query, name):
        folded_source = fold(source)
        if not folded_source:
            continue
        for keywords, category in CATEGORY_RULES:
            if any(k in folded_source for k in keywords):
                return category
    if hint:
        return normalize_space(hint).capitalize()
    return "Altro"


def category_from_hint(hint: str | None) -> str | None:
    """Mappa un hint categoria del sito (es. 'Latte') in categoria standard."""
    if not hint:
        return None
    folded_hint = fold(hint)
    for keywords, category in CATEGORY_HINT_MAP:
        if any(k in folded_hint for k in keywords):
            return category
    cleaned = normalize_space(hint)
    return cleaned[:1].upper() + cleaned[1:] if cleaned else None
