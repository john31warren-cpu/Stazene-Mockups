#!/usr/bin/env python3
"""
Statistiky stahování: products.txt vs downloads/ vs failed_urls.txt.

  python stats_downloads.py
  python stats_downloads.py --products products.txt --out downloads
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from urllib.parse import urlparse

from c2o_download_mockups import (
    _all_views_saved,
    _failed_url_set,
    _load_lines,
    _normalize_product_line,
    _stems_from_pngs,
)


def _entry_to_slug(entry: str) -> str | None:
    e = entry.strip()
    if not e or e.startswith("#"):
        return None
    if not e.lower().startswith("http"):
        return None
    p = urlparse(e)
    slug = p.path.rstrip("/").split("/")[-1] or "product"
    return re.sub(r"[^a-z0-9_]+", "_", slug.lower()).strip("_") or "product"


def _classify_product(prod_dir: Path) -> str:
    if not prod_dir.is_dir():
        return "no_folder"
    if not any(prod_dir.glob("*.png")):
        return "empty"
    stems = _stems_from_pngs(prod_dir)
    if not stems:
        return "no_named_views"
    for stem in stems:
        if not _all_views_saved(prod_dir, stem):
            return "partial"
    return "all_ok"


def main() -> int:
    p = argparse.ArgumentParser(description="Statistiky mockupů v downloads vs products.txt")
    p.add_argument("--products", type=Path, default=Path("products.txt"))
    p.add_argument("--out", type=Path, default=Path("downloads"))
    p.add_argument("--errors-dir", type=Path, default=None)
    p.add_argument("--list-partial", action="store_true", help="Vypsat slugy částečných produktů")
    args = p.parse_args()

    if not args.products.is_file():
        print(f"Chybí {args.products}", file=__import__("sys").stderr)
        return 1

    errors_dir = args.errors_dir if args.errors_dir is not None else (args.out / "_errors")
    failed_path = errors_dir / "failed_urls.txt"
    failed_set = _failed_url_set(errors_dir)

    lines = _load_lines(args.products)
    seen: set[str] = set()
    entries: list[tuple[str, str]] = []
    for line in lines:
        slug = _entry_to_slug(line)
        if not slug or slug in seen:
            continue
        seen.add(slug)
        entries.append((line, slug))

    n = len(entries)
    no_folder = empty = partial = no_named = all_ok = 0
    partial_slugs: list[str] = []
    all_ok_in_failed = 0
    all_ok_clean = 0

    for line, slug in entries:
        prod_dir = args.out / slug
        cat = _classify_product(prod_dir)
        if cat == "no_folder":
            no_folder += 1
        elif cat == "empty":
            empty += 1
        elif cat == "partial":
            partial += 1
            partial_slugs.append(slug)
        elif cat == "no_named_views":
            no_named += 1
        else:
            all_ok += 1
            if _normalize_product_line(line) in failed_set:
                all_ok_in_failed += 1
            else:
                all_ok_clean += 1

    n_failed_lines = 0
    if failed_path.is_file():
        n_failed_lines = len([x for x in failed_path.read_text(encoding="utf-8").splitlines() if x.strip()])

    print("=== PRODUCTS.TXT (unikátní slugy z URL):", n)
    print()
    print("=== STAV NA DISKU (složka {out}/<slug>)".format(out=args.out))
    print(f"  Kompletní (každá uložená varianta má 4 pohledy):     {all_ok:>5}")
    print(f"    z toho jen ve failed_urls (historický záznam):      {all_ok_in_failed:>5}")
    print(f"    z toho bez záznamu ve failed:                       {all_ok_clean:>5}")
    print(f"  Částečné (některá varianta nekompletní):               {partial:>5}")
    print(f"  PNG bez rozpoznaného *_front/back/left/right:         {no_named:>5}")
    print(f"  Prázdná složka (0 PNG):                               {empty:>5}")
    print(f"  Bez složky:                                            {no_folder:>5}")
    print()
    print("=== FAILED_URLS.TXT ({})".format(errors_dir))
    print(f"  Řádků celkem (včetně opakování):                       {n_failed_lines:>5}")
    print(f"  Unikátních URL:                                        {len(failed_set):>5}")
    print()
    print("=== POZNÁMKA")
    print("  Počet barev na webu C2O z disku nezjistíš – jen co je uložené.")
    print("  Retry seznam: python build_retry_list.py -o products_retry.txt")
    print()

    if args.list_partial and partial_slugs:
        print("=== ČÁSTEČNÉ (slug)")
        for s in sorted(partial_slugs):
            print(f"  {s}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
