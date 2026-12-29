"""Modulo di acquisizione volantini digitali e vetrine promozionali."""

from flyers.base_flyer import BaseFlyerExtractor, FlyerExtractionResult
from flyers.registry import FLYERS, get_flyer_extractor, resolve_flyer_chain_ids

__all__ = [
    "BaseFlyerExtractor",
    "FlyerExtractionResult",
    "FLYERS",
    "get_flyer_extractor",
    "resolve_flyer_chain_ids",
]
