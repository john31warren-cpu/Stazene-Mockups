# Clothes2order – fronta barev + mockupy z customizeru

1. **PDP** – u každé barvy: **swatch barvy** → **+ u první velikosti skladem** (řádky „Out of stock“ se přeskakují; celá barva bez skladu se nepřidá) → **Add & customise** → **Continue shopping**.  
   U **poslední** přidávané barvy: pak v minikošíku **Customise** (`a` → `new_customise.php`). Po dokončení produktu se **vyprázdní košík** (jeden běh = jeden produkt v košíku), pokud nepoužiješ `--skip-basket-clear-after-product`.

2. **Customizer** – projde `[data-testid="product-card"]`, u každé uloží **Front / Back / Left / Right**. Názvy souborů obsahují **barvu** – nejdřív z textu „Colour: …“ (bez zbytečného „Qty/Size“), pak z **názvu souboru v URL** náhledu (ImageKit často má `…_Black_1268_641.jpg`), nakonec z `alt`; vždy **pořadové číslo** kvůli kolizím.

## Požadavky

- Python 3.10+, `pip install -r requirements.txt`, `playwright install chromium`
- `.env`: `C2O_EMAIL`, `C2O_PASSWORD`

## Spuštění

```bash
cd c2o-mockup-downloader
source .venv/bin/activate
python c2o_download_mockups.py --products products.txt --out downloads --headed --limit 1
```

Produkty, u kterých už ve složce pod `--out` leží **kompletní** mockupy (každý stem má všechny 4 pohledy), se **výchozí chování vůbec nenačítají na PDP** – šetří to čas. Chceš vždy otevřít každou URL jako dřív: **`--no-skip-complete-products`**.

| Volba | Význam |
|--------|--------|
| `--out downloads` | Složka pro PNG |
| `--settle 1.0` | Delší čekání po změně pohledu |
| `--headed` | Viditelné okno |
| `--no-skip-complete-products` | Vždy načíst PDP i u už hotových produktů na disku |
| `--skip-basket-clear-after-product` | Po produktu nevyprázdnit košík (výchozí je vždy Clear Basket) |
| `--errors-dir cesta` | Kam zapsat chyby (výchozí `downloads/_errors`) |

Některé produkty zobrazí **„no preview“** – pohled se přeskočí **bez pádu celého produktu**; pokud u karty nejde uložit žádný pohled, zkusí se **další odstín** (swatch vedle náhledu). Po **chybě** produktu se košík také vyprázdní (stejně jako po úspěchu), pokud nepoužiješ `--skip-basket-clear-after-product`.

V customizeru se **přeskakují** karty odpovídající starým položkám v košíku (z předchozích produktů ve stejné session): stahují se jen **poslední N** karet, kde N = počet barev u aktuálního produktu. Karty, u kterých už na disku jsou všechny 4 pohledy, se také přeskočí.

Při chybě u jednoho produktu skript **pokračuje** dál. Do **`downloads/_errors/`** se přidá:

- **`failed_urls.txt`** – unikátní neúspěšné řádky (stejná URL se nepřidá znovu); po **úspěšném** dokončení produktu se odpovídající řádek zase **odstraní**
- **`failed_details.txt`** – čas, URL stránky, výjimka, traceback

Selektory PDP: `ul.wcm_product_option_colours`, `a#add-to-cart`, `a.close-min-cart`, odkaz na `new_customise.php`.
