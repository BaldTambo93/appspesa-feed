"""Controllo rapido di salute del feed locale (monitoraggio).

Uso:
  python controlla_feed.py [--config config.json] [--max-age-days 10] [--min-items 1000]

Esce con codice 0 se il feed e' presente, integro e aggiornato; 1 se ci sono anomalie.
"""

from __future__ import annotations

import argparse
import collections
import gzip
import json
import sys
from datetime import datetime, timezone
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description="Controlla salute e freschezza del feed AppSpesa")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--max-age-days", type=float, default=10.0)
    parser.add_argument("--min-items", type=int, default=1000)
    parser.add_argument("--file", default=None, help="Percorso feed .json.gz (default: output_gz_file di config)")
    args = parser.parse_args()

    base_dir = Path(__file__).resolve().parent
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = base_dir / config_path
    try:
        cfg = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        print(f"[ERRORE] config non leggibile: {exc}")
        return 1
    feed_path = Path(args.file or cfg.get("output_gz_file") or "output/price_feed.json.gz")
    if not feed_path.is_absolute():
        feed_path = base_dir / feed_path
    if not feed_path.is_file():
        print(f"[ERRORE] feed non trovato: {feed_path}")
        return 1
    try:
        with gzip.open(feed_path, "rb") as fh:
            feed = json.loads(fh.read())
    except Exception as exc:
        print(f"[ERRORE] feed non leggibile ({feed_path}): {type(exc).__name__}: {exc}")
        return 1

    items = feed.get("items") or []
    problems: list[str] = []
    warnings: list[str] = []
    if feed.get("schemaVersion") != 2:
        problems.append(f"schemaVersion inatteso: {feed.get('schemaVersion')!r}")
    if len(items) != feed.get("totalItems"):
        problems.append(f"totalItems {feed.get('totalItems')} != items {len(items)}")
    if len(items) < args.min_items:
        problems.append(f"prodotti {len(items)} sotto la soglia minima {args.min_items}")
    ids = {str(it.get("id") or "") for it in items}
    if len(ids) != len(items) or "" in ids:
        problems.append(f"id duplicati/vuoti: {len(items) - len(ids)} duplicati, id vuoti={int('' in ids)}")

    per_chain = collections.Counter(str(it.get("supermarketId") or "") for it in items)
    per_cap = collections.Counter(str(it.get("cap") or "") for it in items)
    per_channel = collections.Counter(str(it.get("channelType") or "") for it in items)
    expected_zero = {"ins", "md", "coop"}
    for chain in ("conad", "esselunga", "tigros", "carrefour", "coop", "bennet", "cosicomodo", "pam", "lidl", "eurospin", "penny", "ins", "md", "aldi"):
        if per_chain.get(chain, 0) == 0 and chain not in expected_zero:
            warnings.append(f"catena senza prodotti: {chain}")

    generated_at = str(feed.get("generatedAt") or "")
    age_days: float | None = None
    if generated_at:
        try:
            dt = datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_days = (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0
            if age_days > args.max_age_days:
                problems.append(f"feed vecchio: {age_days:.1f} giorni (soglia {args.max_age_days:.0f})")
        except Exception:
            warnings.append(f"generatedAt non parsabile: {generated_at!r}")
    else:
        problems.append("generatedAt mancante")

    print(f"Feed: {feed_path}")
    print(f"generato: {generated_at} ({'eta %.1f giorni' % age_days if age_days is not None else 'eta n.d.'})")
    print(f"prodotti: {len(items)} | schema: {feed.get('schemaVersion')} | mode: {feed.get('mode')}")
    print("per catena: " + ", ".join(f"{k}={v}" for k, v in sorted(per_chain.items(), key=lambda kv: -kv[1])))
    print("per CAP: " + ", ".join(f"{k}={v}" for k, v in sorted(per_cap.items())))
    print("per canale: " + ", ".join(f"{k}={v}" for k, v in sorted(per_channel.items())))
    for w in warnings:
        print(f"[WARN] {w}")
    for p in problems:
        print(f"[ERRORE] {p}")
    if problems:
        print("ESITO: ANOMALIE")
        return 1
    print("ESITO: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
