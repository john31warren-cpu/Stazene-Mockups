#!/usr/bin/env python3
"""
Vygeneruje seznam URL k opětovnému spuštění (products_retry.txt).

Zahrne:
  • každý řádek ze `failed_urls.txt` (shoda s products.txt),
  • produkty, kde složka v downloads nemá všechny varianty kompletní (4 pohledy),
  • řádky, které nejsou přímé URL /products/… (např. vyhledávání) – vždy.

Nepřidá produkt, kde jsou na disku jen kompletní varianty a není ve failed –
  (stejné omezení jako --skip-complete-products: nezjistí zbývající barvy na webu).

  python build_retry_list.py --products products.txt --out downloads -o products_retry.txt
"""

from __future__ import annotations

import argparse
from pathlib import Path

from c2o_download_mockups import (
    _failed_url_set,
    _load_lines,
    _normalize_product_line,
    _product_all_stems_complete_on_disk,
    _slug_from_product_url,
)


def main() -> int:
    p = argparse.ArgumentParser(description="Vygeneruje products_retry.txt z products + downloads + failed.")
    p.add_argument("--products", type=Path, default=Path("products.txt"))
    p.add_argument("--out", type=Path, default=Path("downloads"), help="Kořen se složkami produktů")
    p.add_argument(
        "--errors-dir",
        type=Path,
        default=None,
        help="Složka s failed_urls.txt (výchozí: --out/_errors)",
    )
    p.add_argument("--output", "-o", type=Path, default=Path("products_retry.txt"))
    args = p.parse_args()

    if not args.products.is_file():
        print(f"Chybí {args.products}", file=__import__("sys").stderr)
        return 1

    errors_dir = args.errors_dir if args.errors_dir is not None else (args.out / "_errors")
    failed = _failed_url_set(errors_dir)
    lines = _load_lines(args.products)
    retry: list[str] = []

    for entry in lines:
        norm = _normalize_product_line(entry)
        if norm in failed:
            retry.append(entry)
            continue
        slug = _slug_from_product_url(entry)
        if slug is None:
            retry.append(entry)
            continue
        prod_dir = args.out / slug
        if not _product_all_stems_complete_on_disk(prod_dir):
            retry.append(entry)

    header = (
        "# products_retry.txt – vygenerováno build_retry_list.py\n"
        "# Zahrnuje: failed_urls + nekompletní nebo prázdné složky (dle PNG na disku).\n"
        "\n"
    )
    args.output.write_text(header + "\n".join(retry) + ("\n" if retry else ""), encoding="utf-8")
    print(f"Zapsáno {len(retry)} URL do {args.output.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
