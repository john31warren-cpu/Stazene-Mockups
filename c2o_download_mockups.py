#!/usr/bin/env python3
"""
Clothes2order – fronta barev na PDP → minikošík „Customise“ → stahování pohledů v customizeru.

PDP: u každé barvy: swatch → + u první velikosti skladem (Out of stock přeskočit) → Add & customise → Continue shopping.
U poslední přidané barvy: pak minikošík „Customise“ (new_customise.php). Po produktu: Clear Basket (jeden produkt v košíku).
Customizer: projde [data-testid="product-card"], u každého uloží Front/Back/Left/Right (PNG z náhledu).
Chyba u jedné karty (no preview, HTTP…) nepřeruší ostatní karty stejného produktu.

  python c2o_download_mockups.py --products products.txt --out downloads --headed --limit 1

Výchozí: produkt s kompletními variantami na disku se na PDP vůbec nenačítá; vynutit načtení každé URL: --no-skip-complete-products.

Neúspěšné řádky: --out/_errors/failed_urls.txt (+ failed_details.txt s tracebackem). Po chybě skript pokračuje dalším produktem.

Resume: barvy už kompletní na disku (4× PNG) se na PDP nepřidávají do košíku. U rozbité sady se znovu použije stejný stem (např. red_293). --force-all-colours obnoví staré chování (všechny barvy z PDP).
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import sys
import time
import traceback
from pathlib import Path
from urllib.parse import quote_plus, unquote, urlparse

from dotenv import load_dotenv
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator
from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

BASE = "https://www.clothes2order.com"
VIEWS = ("Front", "Back", "Left", "Right")


def _log_failed_product(errors_dir: Path, entry: str, exc: BaseException, page_url: str = "") -> None:
    """Zapíše neúspěšný řádek z products.txt do _errors (URL + detail).

    Do failed_urls.txt se stejná URL (po normalizaci) nepřidá opakovaně – jen jednou.
    Po úspěšném produktu se řádek z failed_urls.txt zase odstraní (_remove_failed_url_if_present).
    failed_details.txt se dál připisuje u každé chyby (historie pokusů).
    """
    errors_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    urls_path = errors_dir / "failed_urls.txt"
    log_path = errors_dir / "failed_details.txt"
    norm = _normalize_product_line(entry)
    if norm not in _failed_url_set(errors_dir):
        with urls_path.open("a", encoding="utf-8") as f:
            f.write(f"{entry.strip()}\n")
    with log_path.open("a", encoding="utf-8") as f:
        f.write(f"\n{'=' * 60}\n{ts}\nŘádek / vyhledávání: {entry.strip()}\n")
        if page_url:
            f.write(f"URL stránky: {page_url}\n")
        f.write(f"{type(exc).__name__}: {exc}\n")
        f.write(traceback.format_exc())
        f.write("\n")


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", text.strip().lower())
    return s.strip("_") or "item"


def _stems_from_pngs(out_dir: Path) -> set[str]:
    stems: set[str] = set()
    if not out_dir.is_dir():
        return stems
    for p in out_dir.glob("*.png"):
        m = re.match(r"(.+)_(front|back|left|right)\.png$", p.name, re.I)
        if m:
            stems.add(m.group(1))
    return stems


def _stem_matches_base(stem: str, base: str) -> bool:
    """stem patří k barvě base (např. red / red_293)."""
    if stem == base:
        return True
    if not stem.startswith(base + "_"):
        return False
    suffix = stem[len(base) + 1 :]
    return bool(re.match(r"^\d+$", suffix))


def _stems_matching_base(out_dir: Path, base: str) -> list[str]:
    if not base:
        return []
    return sorted(s for s in _stems_from_pngs(out_dir) if _stem_matches_base(s, base))


def _colour_fully_saved_on_disk(out_dir: Path, colour_name: str) -> bool:
    """True, pokud existuje kompletní sada 4 PNG pro danou barvu (libovolný stem red / red_293 …)."""
    if not out_dir.is_dir():
        return False
    base = _slug(colour_name.strip())
    for stem in _stems_matching_base(out_dir, base):
        if all((out_dir / f"{stem}_{v.lower()}.png").is_file() for v in VIEWS):
            return True
    return False


def _incomplete_stem_for_colour(out_dir: Path, colour_name: str) -> str | None:
    base = _slug(colour_name.strip())
    for stem in _stems_matching_base(out_dir, base):
        if not all((out_dir / f"{stem}_{v.lower()}.png").is_file() for v in VIEWS):
            return stem
    return None


def _incomplete_stem_for_base_slug(out_dir: Path, base: str) -> str | None:
    for stem in _stems_matching_base(out_dir, base):
        if not all((out_dir / f"{stem}_{v.lower()}.png").is_file() for v in VIEWS):
            return stem
    return None


# Text karty typu "Size: 8  Colour: Black  Qty: 1" – chytí jen „Black“, ne „Black  Qty…“
_RE_COLOUR_LINE = re.compile(
    r"Colou?r\s*:\s*([A-Za-z0-9][A-Za-z0-9\s\-/&']*?)(?=\s{2,}|\s+Qty\s*:|\s+Size\s*:|\s+Colour\s*:|\s+Color\s*:|\s+Blank\s*:|\n|$)",
    re.I | re.MULTILINE,
)

# imagekit.io / c2o – název souboru často končí …_Black_1268_641.jpg nebo …_greydenim_ft_1258_815.jpg
_NOISE_STEM_TOKENS = frozenset(
    {
        "ft",
        "nt",
        "ik",
        "seo",
        "tr",
        "hd",
        "sd",
        "prd",
        "pro",
        "thumb",
        "thumbnail",
        "ikseo",
    }
)


def _strip_trailing_dims_stem(stem: str) -> str:
    """Odstraní z konce názvu souboru _123_456, _480x480, _641 atd."""
    s = stem
    while True:
        new = re.sub(r"_(\d+_\d+|\d+x\d+)$", "", s, flags=re.I)
        if new == s:
            break
        s = new
    while True:
        new = re.sub(r"_\d+$", "", s)
        if new == s:
            break
        s = new
    return s


def _pick_colour_token_from_filename_parts(parts: list[str]) -> str | None:
    """Vezme poslední smysluplný token (barva), přeskočí kódy typu ft, pr155."""
    for i in range(len(parts) - 1, -1, -1):
        raw = parts[i].strip()
        if not raw:
            continue
        low = raw.lower()
        alnum = re.sub(r"[^a-z0-9]", "", low)
        if len(alnum) < 2:
            continue
        if alnum in _NOISE_STEM_TOKENS:
            continue
        if alnum.isdigit():
            continue
        # produktové kódy pr155, gd001
        if re.match(r"^[a-z]{1,4}\d{2,}$", alnum):
            continue
        if len(alnum) >= 3 or (len(alnum) == 2 and alnum.isalpha()):
            return raw
    return None


def _colour_slug_from_thumbnail_url(src: str) -> str | None:
    """Barva z posledního segmentu URL (např. …Tunic_Black_1268_641.jpg → black)."""
    if not src or not src.startswith("http"):
        return None
    try:
        path = unquote(urlparse(src).path)
    except Exception:
        return None
    name = path.rstrip("/").rsplit("/", 1)[-1]
    if not name or "." not in name:
        return None
    stem = Path(name).stem
    stem = _strip_trailing_dims_stem(stem)
    parts = [p for p in stem.split("_") if p]
    token = _pick_colour_token_from_filename_parts(parts)
    if not token:
        return None
    out = _slug(token)
    return out if len(out) >= 2 else None


def _parse_data_uri(src: str) -> tuple[bytes, str] | None:
    m = re.match(r"^data:image/(png|jpeg|jpg|gif|webp);base64,(.+)$", src, re.DOTALL)
    if not m:
        return None
    ext = m.group(1)
    if ext == "jpeg":
        ext = "jpg"
    return base64.b64decode(m.group(2)), ext


def _save_preview_image(page: Page, src: str, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    parsed = _parse_data_uri(src)
    if parsed:
        data, ext = parsed
        if path.suffix.lower() not in (".png", ".jpg", ".jpeg"):
            path = path.with_suffix("." + ext)
        path.write_bytes(data)
        return
    if src.startswith("http"):
        r = page.request.get(src)
        path.write_bytes(r.body())
        return
    raise RuntimeError(f"Neznámý zdroj obrázku: {src[:60]}…")


def _save_preview_image_safe(page: Page, src: str, path: Path) -> bool:
    """Uloží PNG; při chybě (síť, HTTP…) vrátí False a nepřeruší celý produkt."""
    try:
        _save_preview_image(page, src, path)
        return True
    except Exception as e:
        print(f"      Varování: uložení {path.name} selhalo: {e}", file=sys.stderr)
        return False


def _load_lines(path: Path) -> list[str]:
    lines: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        lines.append(line)
    return lines


def _normalize_product_line(entry: str) -> str:
    return entry.strip().rstrip("/")


def _failed_url_set(errors_dir: Path) -> set[str]:
    p = errors_dir / "failed_urls.txt"
    if not p.is_file():
        return set()
    return {
        _normalize_product_line(line)
        for line in p.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }


def _remove_failed_url_if_present(errors_dir: Path, entry: str) -> bool:
    """Odstraní řádek z failed_urls.txt, pokud odpovídá entry (normalizovaně). Vrací True, pokud se něco smazalo."""
    p = errors_dir / "failed_urls.txt"
    if not p.is_file():
        return False
    norm = _normalize_product_line(entry)
    lines = p.read_text(encoding="utf-8").splitlines()
    kept: list[str] = []
    removed = False
    for line in lines:
        if line.strip() and not line.strip().startswith("#") and _normalize_product_line(line) == norm:
            removed = True
            continue
        kept.append(line)
    if not removed:
        return False
    new_content = "\n".join(kept)
    if new_content and not new_content.endswith("\n"):
        new_content += "\n"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(new_content, encoding="utf-8")
    tmp.replace(p)
    return True


def _slug_from_product_url(entry: str) -> str | None:
    """Slug složky pod downloads/ pro přímé URL …/products/slug (jinak None)."""
    e = entry.strip()
    if not e or e.startswith("#"):
        return None
    if not e.lower().startswith("http"):
        return None
    p = urlparse(e)
    if "/products/" not in (p.path or ""):
        return None
    slug = p.path.rstrip("/").split("/")[-1] or ""
    if not slug:
        return None
    return re.sub(r"[^a-z0-9_]+", "_", slug.lower()).strip("_") or "product"


def _dismiss_cookie_banner(page: Page) -> None:
    for name in ("Accept", "Agree", "Allow all", "Accept all"):
        btn = page.get_by_role("button", name=re.compile("^" + re.escape(name) + "$", re.I))
        if btn.count() and btn.first.is_visible():
            try:
                btn.first.click(timeout=2000)
            except Exception:
                pass
            break


def _dismiss_ch2_cookie_overlay(page: Page) -> None:
    """
    Cookiebot (div.ch2-container) často překrývá celou stránku a blokuje Sign In.
    """
    time.sleep(0.4)
    box = page.locator(".ch2-container, [class*='ch2-theme-overlay'], .ch2-block").first
    if not box.count() or not box.is_visible():
        return
    for rx in (
        r"accept\s+all",
        r"allow\s+all",
        r"^accept$",
        r"^agree$",
        r"i\s+agree",
        r"ok",
    ):
        try:
            b = box.get_by_role("button", name=re.compile(rx, re.I))
            if b.count() and b.first.is_visible():
                b.first.click(timeout=4000)
                time.sleep(0.6)
                return
        except Exception:
            pass
    try:
        for txt in ("Accept all cookies", "Accept all", "Accept", "Allow all"):
            btn = page.locator(".ch2-container button, [class*='ch2-region'] button").filter(
                has_text=re.compile(re.escape(txt), re.I)
            )
            if btn.count():
                btn.first.click(timeout=4000)
                time.sleep(0.6)
                return
    except Exception:
        pass
    try:
        page.locator(".ch2-container .ch2-btn-accept, .ch2-btn-accept").first.click(timeout=3000)
        time.sleep(0.5)
    except Exception:
        pass


def _dismiss_chat_widget(page: Page) -> None:
    for sel in ('[aria-label*="close" i]', "button:has-text('×')"):
        loc = page.locator(sel).first
        if loc.count() and loc.is_visible():
            try:
                loc.click(timeout=1500)
            except Exception:
                pass
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass


def _already_logged_in(page: Page) -> bool:
    lo = page.get_by_role("link", name=re.compile(r"log\s*out", re.I))
    return lo.count() > 0 and lo.first.is_visible()


def _login(page: Page, email: str, password: str, timeout: float) -> None:
    page.goto(BASE, wait_until="domcontentloaded", timeout=int(timeout * 1000))
    _dismiss_ch2_cookie_overlay(page)
    _dismiss_cookie_banner(page)
    if _already_logged_in(page):
        return

    login_link = page.get_by_role("link", name=re.compile(r"log\s*in", re.I))
    if login_link.count():
        login_link.first.click(timeout=15000)
        page.wait_for_load_state("domcontentloaded")
    else:
        page.goto(f"{BASE}/login.php", wait_until="domcontentloaded", timeout=int(timeout * 1000))

    _dismiss_ch2_cookie_overlay(page)
    _dismiss_cookie_banner(page)

    if not page.locator('input[type="password"]').count():
        for path in ("/login.php", "/index.php?main_page=login"):
            try:
                page.goto(f"{BASE}{path}", wait_until="domcontentloaded", timeout=20000)
                if page.locator('input[type="password"]').count():
                    break
            except PlaywrightError:
                continue

    _dismiss_ch2_cookie_overlay(page)

    email_sel = page.locator(
        'input[type="email"], input[name*="email" i], input[name="email_address"], input#email'
    ).first
    pass_sel = page.locator('input[type="password"]').first
    email_sel.wait_for(state="visible", timeout=20000)
    email_sel.fill(email)
    pass_sel.fill(password)

    _dismiss_ch2_cookie_overlay(page)

    submit = page.get_by_role("button", name=re.compile(r"sign\s*in", re.I))
    if submit.count():
        try:
            submit.first.click(timeout=15000)
        except PlaywrightTimeoutError:
            _dismiss_ch2_cookie_overlay(page)
            submit.first.click(timeout=15000, force=True)
    else:
        try:
            page.locator('button[type="submit"], input[type="submit"]').first.click(timeout=15000)
        except PlaywrightTimeoutError:
            page.locator('button[type="submit"], input[type="submit"]').first.click(
                timeout=15000, force=True
            )

    page.wait_for_load_state("domcontentloaded", timeout=int(timeout * 1000))
    try:
        page.get_by_role("link", name=re.compile(r"log\s*out", re.I)).first.wait_for(
            state="visible", timeout=60000
        )
    except PlaywrightTimeoutError:
        acc = page.get_by_role("link", name=re.compile(r"my\s*account", re.I))
        if not (acc.count() and acc.first.is_visible()):
            raise RuntimeError(
                "Přihlášení selhalo. Zkontroluj C2O_EMAIL/C2O_PASSWORD nebo spusť s --headed."
            ) from None


def _goto_product(page: Page, entry: str, timeout: float) -> str:
    entry = entry.strip()
    if entry.lower().startswith("http"):
        page.goto(entry, wait_until="domcontentloaded", timeout=int(timeout * 1000))
        path = urlparse(entry).path
        slug = path.rstrip("/").split("/")[-1] or "product"
        return re.sub(r"[^a-z0-9_]+", "_", slug.lower()).strip("_") or "product"

    q = quote_plus(entry)
    page.goto(
        f"{BASE}/advanced_search_result.php?searchwords={q}",
        wait_until="domcontentloaded",
        timeout=int(timeout * 1000),
    )
    time.sleep(0.5)
    links = page.locator('main a[href*="/products/"], a[href*="/products/"]')
    if links.count() == 0:
        raise RuntimeError(f"Vyhledávání nenašlo produkt: {entry!r}")
    href = links.first.get_attribute("href")
    if not href:
        raise RuntimeError("Odkaz na produkt nemá href.")
    if href.startswith("/"):
        href = BASE + href
    page.goto(href, wait_until="domcontentloaded", timeout=int(timeout * 1000))
    return urlparse(href).path.rstrip("/").split("/")[-1]


def _scroll_to_options(page: Page) -> None:
    for pat in (r"Select\s+sizes", r"One\s+Size", r"Select\s+colou?r"):
        loc = page.get_by_text(re.compile(pat, re.I))
        if loc.count():
            loc.first.scroll_into_view_if_needed(timeout=15000)
            time.sleep(0.2)
            return
    page.mouse.wheel(0, 1000)
    time.sleep(0.3)


def _pdp_scope(page: Page) -> Locator:
    """Jen obsah produktu – ne hlavička (vyhledávání)."""
    s = page.locator("main, #content, [role='main'], article").first
    return s if s.count() else page.locator("body")


def _qty_input_wcm(scope: Locator) -> Locator:
    """Pole množství u One Size na C2O (ne search box v headeru)."""
    return scope.locator(
        'input.wcm_product_option_size_input, input[id^="quantity"], '
        'input.wcm_numberOnly[name^="content"]'
    ).first


def _size_cell_out_of_stock(plus_el: Locator) -> bool:
    """True, pokud kontejner velikosti u tlačítka + obsahuje „Out of stock“."""
    try:
        for depth in (2, 3, 4, 5, 6):
            cell = plus_el.locator(f"xpath=ancestor::div[{depth}]").first
            if not cell.count():
                continue
            t = cell.inner_text(timeout=2000).lower()
            if "out of stock" in t and len(t) < 500:
                return True
    except Exception:
        pass
    return False


def _any_size_qty_at_least_one(scope: Locator) -> bool:
    """True, pokud je některé pole množství u velikosti ≥ 1."""
    inputs = scope.locator("input.wcm_product_option_size_input")
    try:
        for j in range(inputs.count()):
            try:
                v = int((inputs.nth(j).input_value() or "0").strip() or "0")
                if v >= 1:
                    return True
            except ValueError:
                continue
    except Exception:
        pass
    q = _qty_input_wcm(scope)
    if q.count():
        try:
            return int((q.input_value() or "0").strip() or "0") >= 1
        except ValueError:
            pass
    return False


def _qty_at_least_one_for_current_colour(page: Page) -> bool:
    """
    Po výběru barvy nastaví množství ≥1 u první velikosti, která není Out of stock.
    Vrací False, pokud jsou všechny velikosti vyprodané.
    """
    _scroll_to_options(page)
    _dismiss_chat_widget(page)
    time.sleep(0.2)

    scope = _pdp_scope(page)
    wcm_plus = scope.locator(
        "span.wcm_product_option_size_increase, "
        "span.wcm_interface_increase.wcm_product_option_size_increase"
    )
    n_plus = wcm_plus.count()
    if n_plus < 1:
        return False

    for i in range(n_plus):
        el = wcm_plus.nth(i)
        try:
            if not el.is_visible():
                continue
        except Exception:
            continue
        if _size_cell_out_of_stock(el):
            continue
        for _ in range(6):
            if _any_size_qty_at_least_one(scope):
                return True
            try:
                el.scroll_into_view_if_needed(timeout=15000)
                el.click(timeout=10000)
                time.sleep(0.4)
            except Exception:
                break
        if _any_size_qty_at_least_one(scope):
            return True

    icon = scope.locator("span.wcm_product_option_size_increase em.icon-ecom-plus").first
    if icon.count() and icon.is_visible() and not _size_cell_out_of_stock(icon):
        try:
            icon.click(timeout=8000)
            time.sleep(0.35)
            if _any_size_qty_at_least_one(scope):
                return True
        except Exception:
            pass

    return False


def _colour_swatches(page: Page) -> Locator:
    """Řádek barev – inspect: ul.wcm_product_option_colours > li.colour-option."""
    try:
        page.get_by_text(re.compile(r"Select\s+colou?r", re.I)).first.scroll_into_view_if_needed(
            timeout=15000
        )
    except Exception:
        pass
    time.sleep(0.3)

    wcm = page.locator("ul.wcm_product_option_colours > li.colour-option")
    if wcm.count() >= 1:
        return wcm

    # záloha
    candidates: list[Locator] = []
    block = page.locator("div, section").filter(has_text=re.compile(r"Select\s+colou?r", re.I)).first
    if block.count():
        candidates.append(block.locator("ul").first.locator(":scope > li"))
        candidates.append(block.locator("xpath=.//following::ul[1]/li"))
    candidates.append(
        page.locator(
            "xpath=//*[contains(translate(normalize-space(.), "
            "'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'select colour')]"
            "/following::ul[1]/li"
        )
    )
    candidates.append(
        page.locator(
            '[class*="colour"] ul > li, [class*="Colour"] ul > li, '
            '[class*="color"] ul > li, fieldset ul > li'
        )
    )

    best: Locator | None = None
    best_n = 0
    for loc in candidates:
        try:
            n = loc.count()
        except Exception:
            continue
        if 2 <= n <= 80 and n > best_n:
            best_n = n
            best = loc
    if best is not None:
        return best
    for loc in candidates:
        try:
            n = loc.count()
        except Exception:
            continue
        if n >= 1 and n > best_n:
            best_n = n
            best = loc
    if best is not None:
        return best
    raise RuntimeError("Nenašel jsem ul.wcm_product_option_colours ani záložní swatche.")


def _click_swatch(items: Locator, index: int) -> None:
    """Inspect: li.colour-option > a[href='javascript:void(0);']"""
    it = items.nth(index)
    it.scroll_into_view_if_needed(timeout=10000)
    if it.locator("a").count():
        it.locator("a").first.click(timeout=8000)
    elif it.locator("button").count():
        it.locator("button").first.click(timeout=8000)
    elif it.locator('[role="button"]').count():
        it.locator('[role="button"]').first.click(timeout=8000)
    else:
        it.click(timeout=8000)
    time.sleep(0.45)


def _swatch_colour_hint(items: Locator, index: int) -> str | None:
    """Krátký název barvy ze swatche na PDP (alt, title, data-*)."""
    it = items.nth(index)
    try:
        for attr in ("title", "data-colour", "data-colour-name", "data-color", "data-name"):
            v = it.get_attribute(attr)
            if v and len(v.strip()) > 0 and len(v.strip()) < 120:
                return v.strip()
        for sel in ("img[alt]", "a img[alt]", "button img[alt]"):
            im = it.locator(sel).first
            if im.count():
                alt = (im.get_attribute("alt") or "").strip()
                if alt and len(alt) < 120 and not re.match(r"^#?\d+$", alt):
                    return alt
        txt = it.inner_text(timeout=2000).strip()
        if txt and len(txt) < 80:
            lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
            if lines:
                return lines[0]
    except Exception:
        pass
    return None


def _click_add_customise(page: Page) -> None:
    """
    Inspect: a#add-to-cart.cta-primary uvnitř div.atb / div.wcm_price (actionbar).
    """
    page.mouse.wheel(0, 1200)
    time.sleep(0.25)
    for sel in (
        "a#add-to-cart",
        "a#add-to-cart.cta-primary",
        "div.atb a#add-to-cart",
        "div.wcm_price a#add-to-cart",
        "div.price-atb a#add-to-cart",
        "a.cta-primary#add-to-cart",
    ):
        loc = page.locator(sel).first
        if loc.count():
            try:
                if loc.is_visible():
                    loc.scroll_into_view_if_needed(timeout=15000)
                    loc.click(timeout=20000)
                    time.sleep(0.5)
                    return
            except Exception:
                continue

    text_rx = re.compile(r"add\s*&\s*customiz|add\s+&\s*customiz", re.I)
    role_rx = re.compile(r"add\s*&\s*customiz|add.*customiz", re.I)
    for sel in (
        "footer",
        "[class*='sticky']",
        "[class*='Sticky']",
        "[class*='footer']",
        "[id*='sticky']",
        "main",
        "#content",
        "[role='main']",
    ):
        box = page.locator(sel).first
        if not box.count():
            continue
        for role in ("button", "link"):
            b = box.get_by_role(role, name=role_rx)
            if b.count():
                el = b.first
                if el.is_visible():
                    el.scroll_into_view_if_needed(timeout=15000)
                    el.click(timeout=20000)
                    time.sleep(0.5)
                    return
        for tag in ("a", "button", "[role='button']"):
            ab = box.locator(tag).filter(has_text=text_rx)
            for i in range(ab.count()):
                el = ab.nth(i)
                if el.is_visible():
                    el.scroll_into_view_if_needed(timeout=15000)
                    el.click(timeout=20000)
                    time.sleep(0.5)
                    return

    for tag in ("a", "button", "span[role='button']", "div[role='button']"):
        loc = page.locator(tag).filter(has_text=text_rx)
        for i in range(loc.count()):
            el = loc.nth(i)
            try:
                if not el.is_visible():
                    continue
                box = el.bounding_box()
                if box and box["y"] < 80:
                    continue
                el.scroll_into_view_if_needed(timeout=15000)
                el.click(timeout=20000)
                time.sleep(0.5)
                return
            except Exception:
                continue

    raise RuntimeError("Nenašel jsem a#add-to-cart ani „Add & customise“.")


def _click_continue_shopping(page: Page, timeout: float) -> None:
    """
    Inspect: a.cta-secondary.close-min-cart – „Continue Shopping“ v minikošíku.
    """
    rx = re.compile(r"continue\s+shopping", re.I)
    deadline = time.time() + timeout
    while time.time() < deadline:
        # Nejdřív přesné třídy z C2O
        for sel in (
            "a.cta-secondary.close-min-cart",
            "a.close-min-cart.cta-secondary",
            "#ajax_mini_roll_cart a.close-min-cart",
            "div.mini-cart-content a.close-min-cart",
        ):
            loc = page.locator(sel).filter(has_text=rx)
            for i in range(loc.count()):
                el = loc.nth(i)
                try:
                    if el.is_visible():
                        el.scroll_into_view_if_needed(timeout=5000)
                        el.click(timeout=10000)
                        time.sleep(0.6)
                        return
                except Exception:
                    continue

        all_a = page.locator("a, button").filter(has_text=rx)
        for i in range(all_a.count()):
            el = all_a.nth(i)
            try:
                if el.is_visible():
                    el.scroll_into_view_if_needed(timeout=5000)
                    el.click(timeout=10000)
                    time.sleep(0.6)
                    return
            except Exception:
                continue
        time.sleep(0.25)
    raise RuntimeError("Nenašel jsem viditelné „Continue shopping“ (a.close-min-cart).")


def _dismiss_guided_tour(page: Page) -> None:
    for loc in (
        page.get_by_role("button", name=re.compile(r"stop\s*tour", re.I)),
        page.locator("button, a").filter(has_text=re.compile(r"stop\s*tour", re.I)),
    ):
        if loc.count():
            for i in range(min(loc.count(), 4)):
                el = loc.nth(i)
                if el.is_visible():
                    try:
                        el.click(timeout=5000)
                        time.sleep(0.4)
                        return
                    except Exception:
                        continue
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass


def _click_customise_minicart(page: Page, timeout: float) -> Page:
    """Zelený „Customise“ v minikošíku → new_customise.php (často nový tab)."""
    ctx = page.context
    deadline = time.time() + float(timeout)
    while time.time() < deadline:
        for sel in (
            'a.cta-primary[href*="new_customise"]',
            'a[href*="new_customise.php"]',
            "div.prod_buttons a.cta-primary",
            "#ajax_mini_roll_cart a.cta-primary",
            "div.mini-cart-content a[href*='new_customise']",
        ):
            loc = page.locator(sel)
            for i in range(loc.count()):
                el = loc.nth(i)
                try:
                    href = (el.get_attribute("href") or "").lower()
                    if "new_customise" not in href:
                        continue
                    if not el.is_visible():
                        continue
                    n_before = len(ctx.pages)
                    el.scroll_into_view_if_needed(timeout=10000)
                    el.click(timeout=15000)
                    time.sleep(1.0)
                    for _ in range(80):
                        if len(ctx.pages) > n_before:
                            np = ctx.pages[-1]
                            np.wait_for_load_state("domcontentloaded", timeout=20000)
                            return np
                        u = page.url or ""
                        if "new_customise" in u:
                            return page
                        time.sleep(0.15)
                    for p in ctx.pages:
                        if "new_customise" in (p.url or ""):
                            p.wait_for_load_state("domcontentloaded", timeout=15000)
                            return p
                    return page
                except Exception:
                    continue
        time.sleep(0.2)
    raise RuntimeError("Nepodařilo se kliknout na „Customise“ (odkaz na new_customise.php) v minikošíku.")


def _no_preview_message_visible(page: Page) -> bool:
    """Customizer někdy zobrazí text místo mockupu (např. boty, některé barvy)."""
    try:
        loc = page.get_by_text(re.compile(r"no preview is available", re.I))
        if loc.count() and loc.first.is_visible(timeout=2000):
            return True
    except Exception:
        pass
    return False


def _preview_unavailable(page: Page) -> bool:
    """
    True, pokud web neukáže mockup – text „Sorry, no preview…“, třída previewUnavailable,
    nebo jen text uvnitř [data-testid="garment-preview"].
    """
    if _no_preview_message_visible(page):
        return True
    try:
        loc = page.get_by_text(re.compile(r"sorry,\s*no preview|no preview.*available|preview unavailable", re.I))
        if loc.count() and loc.first.is_visible(timeout=1500):
            return True
    except Exception:
        pass
    gp = page.locator('[data-testid="garment-preview"]').first
    if gp.count():
        try:
            t = gp.inner_text(timeout=2500).lower()
            if "no preview" in t or "preview unavailable" in t:
                return True
        except Exception:
            pass
        try:
            bad = gp.locator('[class*="previewUnavailable"], [class*="preview-unavailable"], [class*="unavailable"]')
            if bad.count() and bad.first.is_visible(timeout=800):
                return True
        except Exception:
            pass
    return False


def _visible_preview_src(page: Page) -> str:
    for sel in (
        'img#preview[src]',
        'img[alt="preview"][src]',
        '[data-testid="preview"] img[src]',
        '[data-testid="garment-preview"] img[src]',
        '[data-testid="canvas-preview"] img[src]',
    ):
        im = page.locator(sel).first
        if im.count() and im.is_visible():
            src = im.get_attribute("src") or ""
            if src.startswith("data:") or src.startswith("http"):
                return src
    for root in ('[class*="garmentPreview"]', '[class*="previewCanvas"]'):
        box = page.locator(root).first
        if box.count():
            try:
                box.wait_for(state="visible", timeout=30000)
            except Exception:
                continue
            im = box.locator("img").first
            if im.count() and im.is_visible():
                src = im.get_attribute("src") or ""
                if src:
                    return src
    raise RuntimeError("Nenašel jsem náhled produktu (img#preview / garment preview).")


def _preview_src_for_save(page: Page) -> str | None:
    """
    Vrátí URL/data URI pro uložení, nebo None pokud web hlásí „no preview“ (soubor se neukládá).
    Nikdy nevyhodí výjimku – neúspěch = přeskočit pohled, ne celý produkt.
    """
    if _preview_unavailable(page):
        return None
    try:
        return _visible_preview_src(page)
    except RuntimeError:
        time.sleep(0.45)
        if _preview_unavailable(page):
            return None
        time.sleep(0.85)
        if _preview_unavailable(page):
            return None
        try:
            return _visible_preview_src(page)
        except RuntimeError:
            print(
                "      Varování: náhled se nepodařilo načíst (žádný img) – přeskakuji pohled bez pádu produktu.",
                file=sys.stderr,
            )
            return None


def _click_view_button(page: Page, view: str, settle: float) -> None:
    btn = page.get_by_role("button", name=re.compile(r"^" + re.escape(view) + r"$", re.I))
    if not btn.count():
        btn = page.get_by_text(view, exact=True)
    btn.first.click(timeout=10000)
    time.sleep(settle)


def _click_customizer_colour_swatch_index(page: Page, swatch_index: int) -> bool:
    """
    Klikne na swatch_index-tý malý náhled barvy vedle hlavního mockupu (0 = první v řádku).
    Použije se, když aktuální barva nemá žádný náhled – zkusí se další odstín.
    """
    thumbs = page.locator(
        '[data-testid="garment-preview"] ~ div button img, '
        '[data-testid="garment-preview"] ~ div a img, '
        '[data-testid="garment-preview"] ~ div img[src^="http"], '
        '[data-testid="garment-preview"]/following::div[contains(@class,"colour") or contains(@class,"Colour")][1]//img[src^="http"]'
    )
    try:
        n = thumbs.count()
        if swatch_index < 0 or swatch_index >= n:
            return False
        el = thumbs.nth(swatch_index)
        if not el.is_visible():
            return False
        el.scroll_into_view_if_needed(timeout=10000)
        el.click(timeout=10000)
        time.sleep(0.45)
        return True
    except Exception:
        return False


def _clear_shopping_basket(page: Page, timeout: float) -> None:
    """shopping_cart.php → #clear-basket → potvrdit confirm dialog."""
    page.goto(f"{BASE}/shopping_cart.php", wait_until="domcontentloaded", timeout=int(timeout * 1000))
    _dismiss_cookie_banner(page)
    clear = page.locator("#clear-basket")
    try:
        clear.wait_for(state="visible", timeout=15000)
    except Exception:
        print("  Košík: Clear Basket není k dispozici (prázdný?).")
        return
    if not clear.is_visible():
        print("  Košík: Clear Basket není viditelný – přeskakuji vyprázdnění.")
        return
    # Nativní window.confirm() není v DOM — handler musí být zaregistrován před klikem.
    def _accept_clear_dialog(dialog) -> None:
        dialog.accept()

    try:
        page.once("dialog", _accept_clear_dialog)
        clear.click(timeout=15000)
    except Exception as e:
        print(f"  Varování: potvrzovací dialog u Clear Basket: {e}", file=sys.stderr)
        try:
            page.once("dialog", _accept_clear_dialog)
            clear.click(timeout=15000)
        except Exception:
            pass
    try:
        page.wait_for_load_state("domcontentloaded", timeout=int(timeout * 1000))
    except Exception:
        pass


def _clear_basket_after_product(page: Page, timeout: float) -> None:
    """Po dokončení produktu vyprázdnit košík a vrátit se na domovskou stránku."""
    print("  Košík: vyprázdním po dokončení produktu (jeden produkt = jedna dávka v košíku).")
    _clear_shopping_basket(page, timeout)
    try:
        page.goto(BASE, wait_until="domcontentloaded", timeout=int(timeout * 1000))
        _dismiss_cookie_banner(page)
    except Exception as e:
        print(f"  Varování po vyprázdnění košíku: {e}", file=sys.stderr)


def _clear_basket_after_product_error(page: Page, timeout: float) -> None:
    """Po pádu produktu vyprázdnit košík, aby další URL nezačínaly se starými položkami."""
    print("  Košík: vyprázdním po chybě produktu (nepřenášet staré položky do dalšího běhu).")
    _clear_shopping_basket(page, timeout)
    try:
        page.goto(BASE, wait_until="domcontentloaded", timeout=int(timeout * 1000))
        _dismiss_cookie_banner(page)
    except Exception as e:
        print(f"  Varování po vyprázdnění košíku: {e}", file=sys.stderr)


def _customizer_product_cards(page: Page) -> Locator:
    loc = page.locator('[data-testid="basket-items"] [data-testid="product-card"]')
    if loc.count():
        return loc
    return page.locator('[data-testid="product-card"]')


def _card_colour_slug(card: Locator, idx: int, out_dir: Path) -> str:
    """
    Prefix souboru – barva z řádku „Colour: …“, z URL náhledu (ImageKit), nebo z alt.
    Preferuje doplnění nedokončeného stemu na disku; nové barvy ukládá jako _slug(barva) bez indexu košíku.
    """
    idx_s = f"{idx + 1:02d}"
    try:
        t = card.inner_text(timeout=4000)
        m = _RE_COLOUR_LINE.search(t)
        if m:
            name = m.group(1).strip()
            if name:
                inc = _incomplete_stem_for_colour(out_dir, name)
                if inc:
                    return inc
                return _slug(name)
    except Exception:
        pass
    try:
        imgs = card.locator("img[src]")
        for j in range(min(imgs.count(), 12)):
            src = (imgs.nth(j).get_attribute("src") or "").strip()
            if not src:
                continue
            cslug = _colour_slug_from_thumbnail_url(src)
            if cslug:
                inc = _incomplete_stem_for_base_slug(out_dir, cslug)
                if inc:
                    return inc
                return cslug
    except Exception:
        pass
    try:
        im = card.locator("img[alt]").first
        if im.count():
            alt = (im.get_attribute("alt") or "").strip()
            if alt and len(alt) < 120:
                base = _slug(alt)
                inc = _incomplete_stem_for_base_slug(out_dir, base)
                if inc:
                    return inc
                return base
    except Exception:
        pass
    try:
        t = card.inner_text(timeout=2000)
        for line in t.splitlines():
            line = line.strip()
            if line and len(line) < 80 and "apron" in line.lower():
                base = _slug(line.split("|")[0])
                inc = _incomplete_stem_for_base_slug(out_dir, base)
                if inc:
                    return inc
                return base
    except Exception:
        pass
    return f"variant_{idx_s}"


def _all_views_saved(out_dir: Path, slug: str) -> bool:
    return all((out_dir / f"{slug}_{v.lower()}.png").is_file() for v in VIEWS)


def _product_all_stems_complete_on_disk(prod_dir: Path) -> bool:
    """Každý stem z PNG má všech 4 pohledů (žádná rozbitá varianta)."""
    if not prod_dir.is_dir():
        return False
    stems = _stems_from_pngs(prod_dir)
    if not stems:
        return False
    for stem in stems:
        if not _all_views_saved(prod_dir, stem):
            return False
    return True


def download_customizer_mockups(page: Page, out_dir: Path, settle: float, colours_added_this_run: int) -> None:
    """
    Klikne na product-card pro aktuálně přidané barvy.

    colours_added_this_run = kolik barev jsme právě zařadili na PDP u tohoto produktu.
    Pokud je v košíku z předchozích URL více karet, přeskočí první (staré) položky
    a stahuje jen posledních `colours_added_this_run` karet.

    Karty, u kterých už existují všechny 4 PNG, přeskočí (pokračování po pádu skriptu).
    Selhání u jedné karty (včetně uložení PNG) se zaloguje a skript pokračuje další kartou.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        page.get_by_text(re.compile(r"How do I use the customiser", re.I)).first.scroll_into_view_if_needed(
            timeout=15000
        )
    except Exception:
        pass
    time.sleep(0.5)
    _dismiss_guided_tour(page)
    _dismiss_chat_widget(page)
    time.sleep(0.35)

    cards_loc = _customizer_product_cards(page)
    n_cards = cards_loc.count()
    if n_cards < 1:
        raise RuntimeError('V customizeru nejsou žádné prvky [data-testid="product-card"].')

    skip_first = max(0, n_cards - colours_added_this_run)
    if skip_first:
        print(
            f"  Customizer: v košíku je {n_cards} karet, u tohoto produktu přibylo {colours_added_this_run} barev "
            f"→ přeskakuji prvních {skip_first} (starší položky z předchozích produktů)"
        )
    else:
        print(f"  Customizer: {n_cards} položek → stahuji pohledy")

    def _run_all_views_for_stem(stem: str) -> int:
        n_saved = 0
        for view in VIEWS:
            try:
                _click_view_button(page, view, settle)
            except Exception as e:
                print(f"      {view}: klik na pohled selhal – přeskakuji ({e})", file=sys.stderr)
                continue
            time.sleep(0.2)
            src = _preview_src_for_save(page)
            fname = f"{stem}_{view.lower()}.png"
            out_path = out_dir / fname
            if src is None:
                print(f"      {view}: žádný náhled na webu – přeskakuji ({fname})")
                continue
            if _save_preview_image_safe(page, src, out_path):
                print(f"      uloženo {out_path}")
                n_saved += 1
        return n_saved

    i = skip_first
    while True:
        cards = _customizer_product_cards(page)
        n_cards = cards.count()
        if i >= n_cards:
            break

        try:
            card = cards.nth(i)
            card.scroll_into_view_if_needed(timeout=15000)
            slug = _card_colour_slug(card, i, out_dir)
            if _all_views_saved(out_dir, slug):
                print(f"    [{i + 1}/{n_cards}] {slug} – už kompletní na disku, přeskakuji")
                i += 1
                continue
            print(f"    [{i + 1}/{n_cards}] {slug}")
            try:
                card.click(timeout=12000)
            except Exception:
                card = _customizer_product_cards(page).nth(i)
                card.scroll_into_view_if_needed(timeout=15000)
                card.click(timeout=12000, force=True)
            time.sleep(settle + 0.2)

            n_saved = _run_all_views_for_stem(slug)
            if n_saved == 0:
                for alt in range(1, 16):
                    if not _click_customizer_colour_swatch_index(page, alt):
                        continue
                    time.sleep(settle + 0.2)
                    card = _customizer_product_cards(page).nth(i)
                    new_slug = _card_colour_slug(card, i, out_dir)
                    print(
                        f"    → žádný náhled u všech pohledů – zkouším jiný odstín ve customizeru "
                        f"(swatch #{alt + 1}) → {new_slug}"
                    )
                    n_saved = _run_all_views_for_stem(new_slug)
                    if n_saved > 0:
                        break
            if n_saved == 0:
                print(
                    f"    → „{slug}“: nelze uložit žádný náhled – pokračuji další kartou "
                    f'[data-testid="product-card"] v košíku'
                )
        except Exception as e:
            print(
                f"    Varování: karta {i + 1}/{n_cards} selhala ({type(e).__name__}: {e}) – pokračuji další kartou.",
                file=sys.stderr,
            )
        i += 1

    print("  Customizer hotovo.")


def run_pdp_colour_queue(
    page: Page,
    pdp_url: str,
    timeout: float,
    out_dir: Path | None = None,
    force_all_colours: bool = False,
) -> tuple[Page | None, int]:
    """PDP: přidá jen barvy, které ještě nejsou kompletně na disku; pak Customise → customizer."""
    items = _colour_swatches(page)
    n = items.count()
    if n < 1:
        raise RuntimeError("Žádné barevné swatche.")

    eff_dir = None if force_all_colours else out_dir
    to_add: list[int] = []
    for i in range(n):
        items = _colour_swatches(page)
        if eff_dir is not None:
            hint = _swatch_colour_hint(items, i)
            if hint and _colour_fully_saved_on_disk(eff_dir, hint):
                print(f"  [{i + 1}/{n}] barva #{i + 1} ({hint}) – přeskakuji, už kompletní na disku")
                continue
            if not hint:
                print(f"  [{i + 1}/{n}] barva #{i + 1} – nelze přečíst barvu ze swatche, přidávám do košíku")
        to_add.append(i)

    if not to_add:
        print("  Všechny barvy už kompletní na disku – customizer se nepoužije.")
        return None, 0

    skipped = n - len(to_add)
    if skipped:
        print(
            f"  Nalezeno {n} barev – na PDP přidávám {len(to_add)} (přeskočeno {skipped} kompletních); "
            f"+ → Add & customise; mezi barvami Continue shopping, na konci Customise"
        )
    else:
        print(
            f"  Nalezeno {n} barev – PDP (barva → velikost skladem → Add & customise); "
            f"mezi barvami Continue shopping, na konci Customise"
        )

    actually_added = 0
    for j, swatch_idx in enumerate(to_add):
        if j > 0:
            page.goto(pdp_url, wait_until="domcontentloaded", timeout=int(timeout * 1000))
            _dismiss_cookie_banner(page)
            time.sleep(0.4)

        hint = ""
        try:
            items_h = _colour_swatches(page)
            if items_h.count() > swatch_idx:
                hint = (_swatch_colour_hint(items_h, swatch_idx) or "").strip()
        except Exception:
            pass
        label = f" ({hint})" if hint else ""

        print(f"  [{j + 1}/{len(to_add)}] PDP barva #{swatch_idx + 1}{label}")

        items = _colour_swatches(page)
        if items.count() <= swatch_idx:
            raise RuntimeError(f"Chybí swatch #{swatch_idx + 1}")
        _click_swatch(items, swatch_idx)

        _scroll_to_options(page)
        if not _qty_at_least_one_for_current_colour(page):
            print(f"    → všechny velikosti Out of stock – barvu přeskakuji.")
            continue

        _scroll_to_options(page)
        _click_add_customise(page)
        actually_added += 1

        is_last_swatch = j == len(to_add) - 1
        if not is_last_swatch:
            _click_continue_shopping(page, timeout=min(45.0, float(timeout) + 15.0))
        else:
            if actually_added < 1:
                break
            cust = _click_customise_minicart(page, timeout)
            print("  PDP hotovo – otevřen customizer.")
            return cust, actually_added

    print("  Žádná barva s dostupnou velikostí – customizer se nepoužije.")
    return None, 0


def main() -> int:
    load_dotenv()
    p = argparse.ArgumentParser(description="C2O: PDP fronta barev + customizer + mockupy.")
    p.add_argument("--products", type=Path, default=Path("products.txt"))
    p.add_argument("--out", type=Path, default=Path("downloads"))
    p.add_argument(
        "--errors-dir",
        type=Path,
        default=None,
        help="Složka pro failed_urls.txt a failed_details.txt (výchozí: --out/_errors)",
    )
    p.add_argument("--headed", action="store_true")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--timeout", type=float, default=90.0)
    p.add_argument("--settle", type=float, default=0.85, help="Pauza po kliknutí pohledu (Front/Back/…) v customizeru")
    p.add_argument("--skip-login", action="store_true")
    p.add_argument(
        "--browser",
        choices=("chrome", "chromium"),
        default="chrome",
    )
    p.add_argument(
        "--force-all-colours",
        action="store_true",
        help="Nepřeskakovat kompletní barvy na PDP (staré chování: všechny barvy do košíku).",
    )
    p.add_argument(
        "--skip-complete-products",
        default=True,
        action=argparse.BooleanOptionalAction,
        help="Nepřecházet na PDP, pokud složka produktu má všechny uložené varianty kompletní "
        "(výchozí: zapnuto; neplatí pro řádky ve failed_urls; neověřuje zbývající barvy na webu). "
        "Pro vždy načíst každý produkt na webu: --no-skip-complete-products.",
    )
    p.add_argument(
        "--skip-basket-clear-after-product",
        action="store_true",
        help="Po úspěšném produktu nevyprázdnit košík (výchozí: vždy Clear Basket → domovská stránka).",
    )
    args = p.parse_args()

    if not args.products.is_file():
        print(f"Chybí {args.products}", file=sys.stderr)
        return 1

    email = os.environ.get("C2O_EMAIL", "").strip()
    password = os.environ.get("C2O_PASSWORD", "").strip()
    if not args.skip_login and (not email or not password):
        print("Nastav C2O_EMAIL a C2O_PASSWORD v .env", file=sys.stderr)
        return 1

    lines = _load_lines(args.products)
    if args.limit > 0:
        lines = lines[: args.limit]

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
            _login(page, email, password, args.timeout)

        args.out.mkdir(parents=True, exist_ok=True)
        errors_dir = args.errors_dir if args.errors_dir is not None else (args.out / "_errors")
        failed_set = _failed_url_set(errors_dir)

        ok = 0
        failed = 0
        for entry in lines:
            print(f"\n>>> {entry[:80]}...")
            page_url = ""
            try:
                slug_pre = _slug_from_product_url(entry)
                if (
                    args.skip_complete_products
                    and slug_pre
                    and _normalize_product_line(entry) not in failed_set
                    and _product_all_stems_complete_on_disk(args.out / slug_pre)
                ):
                    print(
                        f"  Přeskakuji PDP ({slug_pre}): všechny varianty na disku kompletní "
                        "(pro vždy načíst PDP: --no-skip-complete-products; nebo smaž řádek ze seznamu)."
                    )
                    if _remove_failed_url_if_present(errors_dir, entry):
                        print("  Odstraněno z failed_urls.txt (produkt už OK na disku).")
                    failed_set.discard(_normalize_product_line(entry))
                    ok += 1
                    print(f"  OK – hotovo ({ok}. úspěch v pořadí)")
                    continue

                slug = _goto_product(page, entry, args.timeout)
                _dismiss_cookie_banner(page)
                pdp_url = page.url
                page_url = pdp_url
                print(f"  Produkt: {slug} | {pdp_url}")

                prod_dir = args.out / slug
                cust, n_colours = run_pdp_colour_queue(
                    page,
                    pdp_url,
                    args.timeout,
                    out_dir=prod_dir,
                    force_all_colours=args.force_all_colours,
                )
                if n_colours == 0:
                    print("  OK – všechny barvy už byly na disku, přeskakuji customizer.")
                else:
                    if cust is None:
                        raise RuntimeError("Vnitřní chyba: customizer bez stránky při n_colours > 0")
                    download_customizer_mockups(cust, prod_dir, args.settle, n_colours)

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
                    _clear_basket_after_product(page, args.timeout)
                if _remove_failed_url_if_present(errors_dir, entry):
                    print("  Odstraněno z failed_urls.txt (produkt dokončen bez chyby).")
                failed_set.discard(_normalize_product_line(entry))
                ok += 1
                print(f"  OK – hotovo ({ok}. úspěch v pořadí)")
            except Exception as e:
                failed += 1
                print(f"  CHYBA: {e}", file=sys.stderr)
                _log_failed_product(errors_dir, entry, e, page_url)
                print(f"  → zapsáno do {errors_dir / 'failed_urls.txt'}")
                if not args.skip_basket_clear_after_product:
                    try:
                        _clear_basket_after_product_error(page, args.timeout)
                    except Exception as ex:
                        print(f"  Varování: košík po chybě: {ex}", file=sys.stderr)
                        try:
                            page.goto(BASE, wait_until="domcontentloaded", timeout=60000)
                            _dismiss_cookie_banner(page)
                        except Exception:
                            pass
                else:
                    try:
                        page.goto(BASE, wait_until="domcontentloaded", timeout=60000)
                        _dismiss_cookie_banner(page)
                    except Exception:
                        pass

        context.close()
        browser.close()

    print(f"\nKonec. Úspěšně: {ok}, chyb: {failed}. Neúspěšné URL: {errors_dir / 'failed_urls.txt'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
