"""Registro degli estrattori volantini digitali disponibili."""

from __future__ import annotations

from flyers.aldi import AldiFlyerExtractor
from flyers.base_flyer import BaseFlyerExtractor
from flyers.eurospin import EurospinFlyerExtractor
from flyers.ins import InsFlyerExtractor
from flyers.lidl import LidlFlyerExtractor
from flyers.md import MdFlyerExtractor
from flyers.penny import PennyFlyerExtractor

FLYERS: dict[str, type[BaseFlyerExtractor]] = {
    "lidl": LidlFlyerExtractor,
    "eurospin": EurospinFlyerExtractor,
    "penny": PennyFlyerExtractor,
    "ins": InsFlyerExtractor,
    "md": MdFlyerExtractor,
    "aldi": AldiFlyerExtractor,
}


def get_flyer_extractor(name: str) -> type[BaseFlyerExtractor] | None:
    """Ritorna la classe dell'estrattore volantini richiesto (o None se sconosciuto)."""
    return FLYERS.get((name or "").strip().lower())


def resolve_flyer_chain_ids(enabled_flyers: list[str] | tuple[str, ...]) -> list[str]:
    """Ritorna gli chain_id univoci degli estrattori volantini abilitati."""
    out: list[str] = []
    for name in enabled_flyers or []:
        cls = get_flyer_extractor(name)
        if cls is None:
            continue
        cid = str(getattr(cls, "chain_id", "") or name or "").strip().lower()
        if cid and cid not in out:
            out.append(cid)
    return out
