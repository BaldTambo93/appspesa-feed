"""Utility di categorizzazione per i connettori.

`extraction.guess_category` confronta le parole chiave del hint con un semplice
`in`; la parola chiave "te" (categoria Caffè) risulta così contenuta in molte
parole (es. "DETERSIVI", "LATTI PARTENZA"). Questo wrapper evita i falsi
positivi senza modificare il comportamento storico degli altri connettori.
"""

from __future__ import annotations

import re

from extraction import fold, guess_category

_COFFEE_KEYWORDS = ("caffe", "cialde", "capsule", "bevande calde", "tisane", "orzo")


def guess_category_safe(query: str = "", name: str = "", hint: str | None = None) -> str:
    raw = hint.strip() if isinstance(hint, str) else ""
    if not raw:
        return guess_category(query, name)
    folded_hint = fold(raw)
    # "LATTI PARTENZA", "LATTI CRESCITA" (latte per l'infanzia) -> Latte
    if re.search(r"\blatti\b", folded_hint):
        return guess_category(query, name, "latte")
    category = guess_category(query, name, raw)
    if category == "Caffè":
        has_coffee_word = any(k in folded_hint for k in _COFFEE_KEYWORDS)
        has_te_word = bool(re.search(r"\bte\b", folded_hint))
        if not has_coffee_word and not has_te_word:
            category = guess_category(query, name)
    return category
