#!/usr/bin/env python3
"""
Clothes2order – jedna barva na PDP → Add & customise → Customise → Add customisation →
Logo/Image → Print nebo Embroidery → všechny Position karty → uložení outerHTML
každého [data-testid="design"] do souborů.

Po Print: View basket → Customise → znovu Add customisation → Logo/Image → Embroidery → pozice.

Barva: první vhodná swatch; pokud na PDP není náhled („no preview“), zkusí až 4 další barvy.

  python c2o_download_design_snippets.py --products product-urls-c2o.txt --out downloads --headed --limit 1

Výstup: downloads/<slug>/design_snippets/<colour_slug>/print/<position>.html
        downloads/<slug>/design_snippets/<colour_slug>/embroidery/<position>.html
        design_snippets/_status.txt (all | partial | empty) + colour_used.txt

Používá stejné .env (C2O_EMAIL, C2O_PASSWORD) jako c2o_download_mockups.py.

Po „Add customisation“ může otevřít modal „Customisation library“ → automaticky klikne „Add new“.
Alert „garment is not suitable for print“ → OK a přeskočení produktu (bez zápisu do failed_urls).
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page
from playwright.sync_api import sync_playwright

import c2o_download_mockups as m

MAX_COLOUR_ATTEMPTS = 5


class GarmentNotSuitableForPrint(RuntimeError):
    """Po výběru Print zobrazí web window.alert – produkt se přeskočí (bez failed_urls)."""


def _dismiss_customisation_library_if_open(page: Page, wait_logo_timeout: float = 20.0) -> None:
    """
    Po „Add customisation“ může otevřít modal Customisation library (prázdná knihovna).
    Klikne „Add new“ a počká na krok Logo / Image.
    """
    time.sleep(0.45)
    lb = page.locator('[data-testid="light-box-container"]')
    if not lb.count():
        lb = page.locator('[data-testid="light-box-content"]')
    try:
        if not lb.count() or not lb.first.is_visible(timeout=2500):
            return
    except Exception:
        return

    print("    Modal „Customisation library“ – klikám Add new…")
    try:
        scoped = lb.first.get_by_role("button", name=re.compile(r"add\s*new", re.I))
        if scoped.count():
            scoped.first.click(timeout=15000)
        else:
            page.get_by_role("button", name=re.compile(r"add\s*new", re.I)).first.click(timeout=15000)
    except Exception as e:
        print(f"    Varování: Add new v knihovně selhal: {e}", file=sys.stderr)
        return

    time.sleep(0.65)
    try:
        page.locator('[data-testid="logo-option"]').first.wait_for(
            state="visible", timeout=int(wait_logo_timeout * 1000)
        )
    except Exception:
        pass


def _pdp_suggests_no_preview(page: Page) -> bool:
    """Hrubá kontrola hlavní oblasti PDP – text typu „no preview“."""
    try:
        scope = m._pdp_scope(page)
        loc = scope.get_by_text(
            re.compile(r"no preview|preview unavailable|sorry,\s*no preview", re.I)
        )
        if loc.count() and loc.first.is_visible(timeout=1500):
            return True
    except Exception:
        pass
    return False


def _pick_working_colour_on_pdp(page: Page, timeout: float) -> tuple[int, str]:
    """
    Vyzkouší až MAX_COLOUR_ATTEMPTS swatchů; vrátí (index, hint) pro první,
    kde PDP nehlásí „no preview“, jinak poslední zkusený index.
    """
    items = m._colour_swatches(page)
    n = items.count()
    if n < 1:
        raise RuntimeError("Žádné barevné swatche na PDP.")
    last_idx = 0
    last_hint = ""
    tries = min(MAX_COLOUR_ATTEMPTS, n)
    for attempt in range(tries):
        last_idx = attempt
        items = m._colour_swatches(page)
        m._click_swatch(items, attempt)
        time.sleep(0.5)
        hint = m._swatch_colour_hint(items, attempt) or f"swatch_{attempt + 1}"
        last_hint = hint
        if not _pdp_suggests_no_preview(page):
            return attempt, hint
        print(f"    PDP: „no preview“ u barvy #{attempt + 1} ({hint}) – zkouším další…")
    return last_idx, last_hint


def _click_add_customisation_card(page: Page) -> None:
    """Klikne na kartu „Add customisation“ (ne rozpracovanou úpravu)."""
    m._dismiss_guided_tour(page)
    m._dismiss_chat_widget(page)
    time.sleep(0.35)
    cards = page.locator('[data-testid="customisation-card"]')
    try:
        n = cards.count()
    except Exception:
        n = 0
    for i in range(n):
        c = cards.nth(i)
        try:
            if not c.is_visible():
                continue
            t = c.inner_text(timeout=2500).lower()
            if "add customisation" in t or "add customization" in t:
                c.scroll_into_view_if_needed(timeout=10000)
                c.click(timeout=20000)
                time.sleep(0.7)
                return
        except Exception:
            continue
    add_title = page.locator('[class*="customisation_addTitle"]').filter(
        has_text=re.compile(r"add\s+customis", re.I)
    )
    if add_title.count():
        try:
            box = add_title.first.locator("xpath=ancestor::div[contains(@class,'customisation')][1]")
            if box.count():
                box.first.click(timeout=15000)
                time.sleep(0.7)
                return
        except Exception:
            pass
    if n:
        cards.first.scroll_into_view_if_needed(timeout=10000)
        cards.first.click(timeout=20000)
        time.sleep(0.7)
        return
    raise RuntimeError('Nenašel jsem kartu „Add customisation“ ([data-testid="customisation-card"]).')


def _click_logo_image_select(page: Page) -> None:
    loc = page.locator('[data-testid="logo-option"]')
    loc.wait_for(state="visible", timeout=25000)
    loc.click(timeout=20000)
    time.sleep(0.55)


def _click_print_select(page: Page) -> None:
    pr = page.locator('[data-testid="print-option"]')
    if pr.count():
        pr.first.wait_for(state="visible", timeout=20000)
        pr.first.click(timeout=20000)
    else:
        app = page.locator('[data-testid="application-type"]')
        app.wait_for(state="visible", timeout=20000)
        btns = app.locator('[role="button"]')
        if btns.count() >= 1:
            btns.nth(0).click(timeout=20000)
        else:
            raise RuntimeError("Print: chybí [data-testid=\"print-option\"] ani tlačítka v application-type.")
    time.sleep(0.6)


def _click_print_select_with_native_dialog(page: Page) -> None:
    """
    Před klikem na Print zaregistruje window.alert („not suitable for print“) → OK,
    pak vyhodí GarmentNotSuitableForPrint.
    """
    unsuitable: list[bool] = []

    def _on_dialog(dialog) -> None:
        msg = (dialog.message or "").lower()
        if "not suitable for print" in msg or (
            "not suitable" in msg and "print" in msg and "garment" in msg
        ):
            unsuitable.append(True)
        dialog.accept()

    page.once("dialog", _on_dialog)
    _click_print_select(page)
    if unsuitable:
        raise GarmentNotSuitableForPrint(
            "Vybraný výrobek není vhodný pro print (potvrzený alert) – přecházím na další produkt."
        )


def _click_embroidery_select(page: Page) -> None:
    em = page.locator('[data-testid="emb-option"]')
    em.wait_for(state="visible", timeout=25000)
    em.first.click(timeout=20000)
    time.sleep(0.6)


def _position_name_from_card(card) -> str:
    try:
        nm = card.locator('[class*="positionName"]').first
        if nm.count():
            t = nm.inner_text(timeout=2000).strip()
            if t:
                return t
    except Exception:
        pass
    try:
        im = card.locator("img[alt]").first
        if im.count():
            alt = (im.get_attribute("alt") or "").strip()
            if alt:
                return alt
    except Exception:
        pass
    try:
        t = card.inner_text(timeout=2000).strip().splitlines()[0]
        if t and len(t) < 80:
            return t
    except Exception:
        pass
    return "unknown_position"


def _slug_pos(name: str) -> str:
    s = m._slug(name)
    return s or "position"


def _design_outer_html(page: Page) -> str | None:
    """Preferuje design uvnitř garment-preview."""
    for sel in (
        '[data-testid="garment-preview"] [data-testid="design"]',
        '[data-testid="canvas-preview"] [data-testid="design"]',
        '[data-testid="design"]',
    ):
        loc = page.locator(sel).first
        try:
            if loc.count() and loc.is_visible(timeout=3000):
                return loc.evaluate("el => el.outerHTML")
        except Exception:
            continue
    try:
        loc = page.locator('[data-testid="design"]').first
        if loc.count():
            return loc.evaluate("el => el.outerHTML")
    except Exception:
        pass
    return None


def _ensure_position_section_open(page: Page) -> None:
    """Pokud karty pozic ještě nejsou v DOM, zkusí rozbalit krok Position."""
    if page.locator('[data-testid="position-card"]').count():
        return
    for pat in (r"^\s*3\.\s*Position", r"Position"):
        try:
            h = page.get_by_text(re.compile(pat, re.I)).first
            if h.count() and h.is_visible(timeout=1500):
                h.click(timeout=8000)
                time.sleep(0.4)
                if page.locator('[data-testid="position-card"]').count():
                    return
        except Exception:
            continue


def _collect_position_cards(page: Page):
    _ensure_position_section_open(page)
    loc = page.locator('[data-testid="position-card"]')
    loc.first.wait_for(state="visible", timeout=45000)
    time.sleep(0.35)
    n = loc.count()
    return n


def _save_positions_html(page: Page, out_dir: Path, kind: str) -> tuple[int, int]:
    """
    kind = „print“ | „embroidery“ (jen pro log).
    Vrací (uloženo, celkem_karet).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    n = _collect_position_cards(page)
    if n < 1:
        print(f"    [{kind}] Žádné [data-testid=\"position-card\"] – prázdné pozice.")
        return 0, 0

    saved = 0
    for i in range(n):
        cards = page.locator('[data-testid="position-card"]')
        if i >= cards.count():
            break
        card = cards.nth(i)
        try:
            pname = _position_name_from_card(card)
            slug = _slug_pos(pname)
            card.scroll_into_view_if_needed(timeout=10000)
            card.click(timeout=15000)
            time.sleep(0.65)
            html = _design_outer_html(page)
            path = out_dir / f"{slug}.html"
            if html:
                path.write_text(html, encoding="utf-8")
                saved += 1
                print(f"    [{kind}] {pname} → {path.name}")
            else:
                print(f"    [{kind}] {pname} – chybí [data-testid=\"design\"]", file=sys.stderr)
        except Exception as e:
            print(f"    [{kind}] pozice #{i + 1} selhala: {e}", file=sys.stderr)
    return saved, n


def _click_view_basket(page: Page, timeout: float) -> None:
    rx = re.compile(r"view\s*basket", re.I)
    for _ in range(40):
        link = page.get_by_role("link", name=rx)
        if link.count():
            for j in range(min(link.count(), 5)):
                el = link.nth(j)
                try:
                    if el.is_visible():
                        el.click(timeout=15000)
                        page.wait_for_load_state("domcontentloaded", timeout=int(timeout * 1000))
                        time.sleep(0.6)
                        return
                except Exception:
                    continue
        time.sleep(0.25)
    raise RuntimeError("Nenašel jsem odkaz „View basket“.")


def _write_status(base: Path, print_saved: int, print_total: int, emb_saved: int, emb_total: int) -> None:
    base.mkdir(parents=True, exist_ok=True)
    if print_total == 0 and emb_total == 0:
        status = "empty"
    elif print_total > 0 and emb_total > 0:
        status = "all" if print_saved == print_total and emb_saved == emb_total else "partial"
    else:
        # Jedna větev neměla žádné karty (např. jen print nebo jen emb) – stále rozlišíme partial/empty
        status = "partial"

    (base / "_status.txt").write_text(
        f"status={status}\nprint_saved={print_saved}\nprint_total={print_total}\n"
        f"embroidery_saved={emb_saved}\nembroidery_total={emb_total}\n",
        encoding="utf-8",
    )


def run_design_snippet_flow(
    cust: Page,
    prod_dir: Path,
    colour_slug: str,
    timeout: float,
) -> None:
    base = prod_dir / "design_snippets" / colour_slug
    print_dir = base / "print"
    emb_dir = base / "embroidery"

    p = cust
    p.set_default_timeout(int(timeout * 1000))

    _click_add_customisation_card(p)
    _dismiss_customisation_library_if_open(p, wait_logo_timeout=min(25.0, float(timeout)))
    _click_logo_image_select(p)
    _click_print_select_with_native_dialog(p)

    print_saved, print_total = _save_positions_html(p, print_dir, "print")

    # View basket musí být na stejném Page jako běží customizer (ne pozadí PDP).
    _click_view_basket(p, timeout)
    m._dismiss_cookie_banner(p)
    time.sleep(0.4)

    try:
        cust2 = m._click_customise_minicart(p, timeout=min(90.0, float(timeout) + 20.0))
    except Exception as e:
        print(f"    Varování: Customise z košíku ({e}) – zkouším new_customise.php", file=sys.stderr)
        p.goto(f"{m.BASE}/new_customise.php", wait_until="domcontentloaded", timeout=int(timeout * 1000))
        cust2 = p
    p2 = cust2
    p2.set_default_timeout(int(timeout * 1000))
    m._dismiss_guided_tour(p2)
    m._dismiss_chat_widget(p2)
    time.sleep(0.5)

    _click_add_customisation_card(p2)
    _dismiss_customisation_library_if_open(p2, wait_logo_timeout=min(25.0, float(timeout)))
    _click_logo_image_select(p2)
    _click_embroidery_select(p2)

    emb_saved, emb_total = _save_positions_html(p2, emb_dir, "embroidery")

    (base / "colour_used.txt").write_text(colour_slug + "\n", encoding="utf-8")
    _write_status(base, print_saved, print_total, emb_saved, emb_total)

    if cust2 is not p:
        try:
            cust2.close()
        except Exception:
            pass


def design_snippets_already_complete(prod_dir: Path) -> bool:
    """True, pokud existuje _status.txt se status=all."""
    for sub in (prod_dir / "design_snippets").glob("*/_status.txt"):
        try:
            txt = sub.read_text(encoding="utf-8")
            if "status=all" in txt.replace(" ", ""):
                return True
        except Exception:
            continue
    return False


def main() -> int:
    load_dotenv()
    ap = argparse.ArgumentParser(description="C2O: uložení HTML [data-testid=design] pro Print + Embroidery.")
    ap.add_argument("--products", type=Path, default=Path("product-urls-c2o.txt"))
    ap.add_argument("--out", type=Path, default=Path("downloads"))
    ap.add_argument(
        "--errors-dir",
        type=Path,
        default=None,
        help="Výchozí: --out/_errors",
    )
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--timeout", type=float, default=90.0)
    ap.add_argument("--skip-login", action="store_true")
    ap.add_argument("--browser", choices=("chrome", "chromium"), default="chrome")
    ap.add_argument(
        "--no-skip-complete",
        action="store_true",
        help="Vždy zpracovat produkt i když design_snippets/.../_status.txt už má status=all.",
    )
    ap.add_argument(
        "--skip-basket-clear-after-product",
        action="store_true",
    )
    args = ap.parse_args()

    if not args.products.is_file():
        print(f"Chybí {args.products}", file=sys.stderr)
        return 1

    email = os.environ.get("C2O_EMAIL", "").strip()
    password = os.environ.get("C2O_PASSWORD", "").strip()
    if not args.skip_login and (not email or not password):
        print("Nastav C2O_EMAIL a C2O_PASSWORD v .env", file=sys.stderr)
        return 1

    lines = m._load_lines(args.products)
    if args.limit > 0:
        lines = lines[: args.limit]

    errors_dir = args.errors_dir if args.errors_dir is not None else (args.out / "_errors")
    args.out.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        launch_kw: dict = {"headless": not args.headed}
        if args.browser == "chrome":
            launch_kw["channel"] = "chrome"
        try:
            browser = pw.chromium.launch(**launch_kw)
        except PlaywrightError as e:
            print(f"Spuštění prohlížeče selhalo: {e}\nZkus --browser chromium", file=sys.stderr)
            return 1

        context = browser.new_context(viewport={"width": 1400, "height": 900})
        page = context.new_page()

        if not args.skip_login:
            m._login(page, email, password, args.timeout)

        ok = 0
        failed = 0
        skipped_print = 0
        for entry in lines:
            print(f"\n>>> {entry[:90]}...")
            page_url = ""
            cust = None
            try:
                slug_pre = m._slug_from_product_url(entry)
                prod_dir = args.out / (slug_pre or "product")
                if (
                    slug_pre
                    and not args.no_skip_complete
                    and design_snippets_already_complete(prod_dir)
                ):
                    print(f"  Přeskakuji {slug_pre}: design_snippets už status=all.")
                    ok += 1
                    continue

                slug = m._goto_product(page, entry, args.timeout)
                m._dismiss_cookie_banner(page)
                m._dismiss_ch2_cookie_overlay(page)
                pdp_url = page.url
                page_url = pdp_url
                prod_dir = args.out / slug
                print(f"  Produkt: {slug} | {pdp_url}")

                sw_idx, colour_hint = _pick_working_colour_on_pdp(page, args.timeout)
                colour_slug = m._slug(colour_hint) or f"colour_{sw_idx + 1}"
                print(f"  Barva (swatch #{sw_idx + 1}): {colour_hint!r} → {colour_slug}")

                m._scroll_to_options(page)
                if not m._qty_at_least_one_for_current_colour(page):
                    raise RuntimeError("Všechny velikosti Out of stock – nelze přidat do košíku.")

                m._scroll_to_options(page)
                m._click_add_customise(page)
                cust = m._click_customise_minicart(page, timeout=min(90.0, float(args.timeout) + 25.0))

                run_design_snippet_flow(cust, prod_dir, colour_slug, args.timeout)

                if cust is not page:
                    try:
                        cust.close()
                    except Exception:
                        pass
                try:
                    page.bring_to_front()
                except Exception:
                    pass

                if not args.skip_basket_clear_after_product:
                    m._clear_basket_after_product(page, args.timeout)
                m._remove_failed_url_if_present(errors_dir, entry)
                ok += 1
                print(f"  OK – hotovo ({ok}. úspěch)")
            except GarmentNotSuitableForPrint as e:
                skipped_print += 1
                print(f"  {e}")
                try:
                    if cust is not None and cust is not page:
                        cust.close()
                except Exception:
                    pass
                try:
                    page.bring_to_front()
                except Exception:
                    pass
                if not args.skip_basket_clear_after_product:
                    try:
                        m._clear_basket_after_product(page, args.timeout)
                    except Exception as ex:
                        print(f"  Varování po přeskočení (košík): {ex}", file=sys.stderr)
                # Záměrně nezapisujeme do failed_urls – očekávaná větev pro některé produkty.
            except Exception as e:
                failed += 1
                print(f"  CHYBA: {e}", file=sys.stderr)
                m._log_failed_product(errors_dir, entry, e, page_url)
                if not args.skip_basket_clear_after_product:
                    try:
                        m._clear_basket_after_product_error(page, args.timeout)
                    except Exception:
                        try:
                            page.goto(m.BASE, wait_until="domcontentloaded", timeout=60000)
                        except Exception:
                            pass
                else:
                    try:
                        page.goto(m.BASE, wait_until="domcontentloaded", timeout=60000)
                    except Exception:
                        pass

        context.close()
        browser.close()

    print(
        f"\nKonec. Úspěšně: {ok}, přeskočeno (nevhodné pro print): {skipped_print}, "
        f"chyb: {failed}. Log: {errors_dir}"
    )
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
