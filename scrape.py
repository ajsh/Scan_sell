"""
HiBid Auction Catalog Scraper v2
=================================
Scrapes auction listing data from HiBid catalog pages using Playwright.
Extracts lot data, descriptions from detail pages, retail prices, and profit margins.
Outputs to SQLite database + sorted CSV.

Usage:
    python scrape.py <catalog_url>                  # Full scrape (catalog + detail pages)
    python scrape.py <catalog_url> --quick           # Catalog only (skip detail pages)
    python scrape.py <catalog_url> --pages 3         # Limit to first N catalog pages

Examples:
    python scrape.py "https://hibid.com/catalog/733323/a2z-bids-nobody-leaves-empty-handed-auction---sun-04-19"
    python scrape.py "https://hibid.com/catalog/733323/..." --quick
    python scrape.py "https://hibid.com/catalog/733323/..." --pages 2
"""

import sys
import csv
import re
import os
import io
import sqlite3
import argparse
import time
from datetime import datetime
from urllib.parse import urlparse, urlencode, urlunparse, parse_qs

# Fix Windows console encoding for Unicode output
if sys.stdout.encoding != "utf-8":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
if sys.stderr.encoding != "utf-8":
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

try:
    from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
except ImportError:
    print("ERROR: Playwright is not installed.")
    print("Run:  pip install playwright && playwright install chromium")
    sys.exit(1)


# ──────────────────────────────────────────────
# Constants
# ──────────────────────────────────────────────

ALL_FIELDS = [
    "lot_number",
    "title",
    "description",
    "condition",
    "brand",
    "model",
    "high_bid_usd",
    "next_bid_usd",
    "bid_count",
    "time_remaining",
    "retail_price",
    "profit_margin",
    "retailer_url",
    "image_url",
    "lot_url",
]


# ──────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────

def build_page_url(base_url: str, page: int) -> str:
    """Append or update the ?apage=N query parameter."""
    parsed = urlparse(base_url)
    params = parse_qs(parsed.query)
    params["apage"] = [str(page)]
    new_query = urlencode(params, doseq=True)
    return urlunparse(parsed._replace(query=new_query))


def safe_text(element):
    """Return stripped inner text of an element, or empty string."""
    if element is None:
        return ""
    try:
        txt = element.inner_text()
        return txt.strip() if txt else ""
    except Exception:
        return ""


def safe_attr(element, attr: str):
    """Return an attribute value from an element, or empty string."""
    if element is None:
        return ""
    try:
        val = element.get_attribute(attr)
        return val.strip() if val else ""
    except Exception:
        return ""


def parse_bid_amount(text: str) -> float:
    """Extract a numeric bid value from text like 'High Bid: 27.00 USD'."""
    if not text:
        return 0.0
    cleaned = text.replace(",", "")
    match = re.search(r"(\d+\.?\d*)", cleaned)
    return float(match.group(1)) if match else 0.0


def extract_retail_price_from_title(title: str) -> float:
    """Extract retail price from titles like '$319 KENWOOD ProTalk...'."""
    match = re.search(r"\$\s*([\d,]+(?:\.\d{2})?)", title)
    if match:
        return float(match.group(1).replace(",", ""))
    return 0.0


def make_absolute(href: str) -> str:
    """Turn a relative HiBid URL into an absolute one."""
    if href and not href.startswith("http"):
        return f"https://hibid.com{href}"
    return href


def build_slug(catalog_url: str) -> str:
    """Build a filename slug from a catalog URL."""
    path_parts = urlparse(catalog_url).path.strip("/").split("/")
    slug = path_parts[-1] if path_parts else "catalog"
    return re.sub(r"[^\w\-]", "_", slug)[:60]


# ──────────────────────────────────────────────
# Catalog Scraper (listing pages)
# ──────────────────────────────────────────────

def scrape_catalog_page(page) -> list[dict]:
    """Extract all lot items from the currently loaded catalog page."""
    items = []

    try:
        page.wait_for_selector(".lot-tile, .lot-row, [class*='lot']", timeout=15000)
    except PlaywrightTimeout:
        print("  [WARN] No lot items detected on this page.")
        return items

    lot_elements = page.query_selector_all(".lot-tile")
    if not lot_elements:
        lot_elements = page.query_selector_all("[class*='lot-row']")
    if not lot_elements:
        lot_elements = page.query_selector_all(".lot-link")

    for lot in lot_elements:
        try:
            # Lot Number
            lot_num_el = lot.query_selector("[class*='lot-number'], .lot-number-lead, strong")
            lot_number = safe_text(lot_num_el)
            lot_number = re.sub(r"^Lot\s*", "", lot_number, flags=re.IGNORECASE).strip()

            # Title
            title_el = lot.query_selector("h2, h3, [class*='title'], [class*='name']")
            title = safe_text(title_el)

            # High Bid
            high_bid_el = lot.query_selector("[class*='high-bid'], [class*='highbid']")
            high_bid_text = safe_text(high_bid_el)
            if not high_bid_text:
                all_text = safe_text(lot)
                hb_match = re.search(r"High Bid[:\s]*([\d,]+\.?\d*)\s*USD", all_text, re.IGNORECASE)
                high_bid_text = hb_match.group(0) if hb_match else ""
            high_bid = parse_bid_amount(high_bid_text)

            # Next Bid
            next_bid_el = lot.query_selector(
                ".lot-bid-button-bid-amount, [class*='bid-amount'], [class*='next-bid']"
            )
            next_bid = parse_bid_amount(safe_text(next_bid_el))

            # Bid Count
            bid_count_el = lot.query_selector(
                ".lot-bid-history, [class*='bid-count'], [class*='bid-history']"
            )
            bid_count_text = safe_text(bid_count_el)
            bid_count_match = re.search(r"(\d+)\s*Bid", bid_count_text, re.IGNORECASE)
            bid_count = int(bid_count_match.group(1)) if bid_count_match else 0

            # Time Remaining
            time_el = lot.query_selector(
                "[class*='time-remain'], [class*='countdown'], [class*='timer'], [class*='time-left']"
            )
            time_remaining = safe_text(time_el)
            if not time_remaining:
                time_match = re.search(r"\d+[hHmMsS]\s*\d*[hHmMsS]?", safe_text(lot))
                time_remaining = time_match.group(0) if time_match else ""

            # Image URL
            img_el = lot.query_selector("img")
            image_url = safe_attr(img_el, "src") or safe_attr(img_el, "data-src")

            # Lot Link
            link_el = lot.query_selector("a.lot-link, a[href*='/lot/']")
            if not link_el:
                link_el = lot.query_selector("a[href]")
            lot_link = make_absolute(safe_attr(link_el, "href"))

            # Retail price from title (Strategy A)
            retail_price = extract_retail_price_from_title(title)
            profit_margin = round(retail_price - high_bid, 2) if retail_price > 0 else 0.0

            if title or lot_number:
                items.append({
                    "lot_number": lot_number,
                    "title": title,
                    "description": "",       # filled later from detail page
                    "condition": "",          # filled later
                    "brand": "",              # filled later
                    "model": "",              # filled later
                    "high_bid_usd": high_bid,
                    "next_bid_usd": next_bid,
                    "bid_count": bid_count,
                    "time_remaining": time_remaining,
                    "retail_price": retail_price,
                    "profit_margin": profit_margin,
                    "retailer_url": "",       # filled later
                    "image_url": image_url,
                    "lot_url": lot_link,
                })
        except Exception as e:
            print(f"  [WARN] Error parsing a lot element: {e}")
            continue

    return items


# ──────────────────────────────────────────────
# Detail Page Scraper (per-lot)
# ──────────────────────────────────────────────

def scrape_lot_detail(page, lot_url: str) -> dict:
    """
    Visit a lot detail page and extract description, condition, brand,
    model, and retailer URL.

    Returns a dict with the extracted fields.
    """
    result = {
        "description": "",
        "condition": "",
        "brand": "",
        "model": "",
        "retailer_url": "",
        "detail_retail_price": 0.0,
    }

    if not lot_url:
        return result

    try:
        page.goto(lot_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2500)

        # Step 1: Expand the Information accordion if it's collapsed
        info_header = page.query_selector(
            ".collapse-header[aria-label='Information']"
        )
        if info_header:
            aria_expanded = safe_attr(info_header, "aria-expanded")
            if aria_expanded != "true":
                info_header.click()
                page.wait_for_timeout(1500)

        # Step 2: Find the information panel
        info_panel = page.query_selector("#panel-auction-detail-lot-information")

        if not info_panel:
            # Fallback selectors
            info_panel = page.query_selector(
                "[class*='lot-information'], [class*='lot-detail']"
            )

        if info_panel:
            # Step 3: Parse from the table rows using exact selector
            rows = info_panel.query_selector_all("tr[app-row-detail]")
            if not rows:
                rows = info_panel.query_selector_all("tr")

            desc_parts = []

            for row in rows:
                th = safe_text(row.query_selector("th"))
                label = th.lower().strip().rstrip(":")

                if label == "description" or label == "desc":
                    # Get description specifically from div.text-pre-line
                    desc_div = row.query_selector("td div.text-pre-line")
                    td_text = safe_text(desc_div) if desc_div else safe_text(row.query_selector("td"))

                    if td_text:
                        result["description"] = td_text

                        # Extract structured Key: Value fields
                        lines = td_text.split("\n")
                        for line in lines:
                            line_stripped = line.strip()
                            if ":" in line_stripped:
                                key, _, val = line_stripped.partition(":")
                                key = key.strip().lower()
                                val = val.strip()

                                if key == "condition":
                                    result["condition"] = val
                                elif key == "brand":
                                    result["brand"] = val
                                elif key == "model":
                                    result["model"] = val
                                elif key in ("retailer product url", "retailer url", "product url"):
                                    url_match = re.search(r"https?://\S+", val)
                                    if url_match:
                                        result["retailer_url"] = url_match.group(0)

                        # Fallback: regex for retailer URL anywhere in text
                        if not result["retailer_url"]:
                            url_match = re.search(
                                r"https?://(?:www\.)?(?:amazon|walmart|ebay|target|homedepot|lowes)\S+",
                                td_text,
                            )
                            if url_match:
                                result["retailer_url"] = url_match.group(0)

                elif label == "lead":
                    td_text = safe_text(row.query_selector("td"))
                    if td_text and not result["description"]:
                        desc_parts.append(td_text)

            # Use Lead text if no Description row found
            if not result["description"] and desc_parts:
                result["description"] = "\n".join(desc_parts)

        # Fallback: meta description
        if not result["description"]:
            meta_desc = page.query_selector("meta[name='description']")
            if meta_desc:
                result["description"] = safe_attr(meta_desc, "content")

    except PlaywrightTimeout:
        print(f"    [WARN] Timeout loading detail page: {lot_url}")
    except Exception as e:
        print(f"    [WARN] Error scraping detail page: {e}")

    return result


def scrape_retail_price_from_url(page, retailer_url: str) -> float:
    """
    Visit a retailer URL (Amazon/Walmart) and attempt to extract the price.

    Returns the price as a float, or 0.0 if unable to extract.
    """
    if not retailer_url:
        return 0.0

    try:
        page.goto(retailer_url, wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(2000)

        price = 0.0

        # Amazon price selectors
        if "amazon.com" in retailer_url:
            price_selectors = [
                "#priceblock_ourprice", "#priceblock_dealprice",
                ".a-price .a-offscreen", "#corePrice_feature_div .a-offscreen",
                "#price_inside_buybox", ".apexPriceToPay .a-offscreen",
                "#newBuyBoxPrice",
            ]
            for sel in price_selectors:
                el = page.query_selector(sel)
                if el:
                    txt = safe_text(el)
                    amt = parse_bid_amount(txt)
                    if amt > 0:
                        price = amt
                        break

        # Walmart price selectors
        elif "walmart.com" in retailer_url:
            price_selectors = [
                "[itemprop='price']", "[data-testid='price-wrap'] span",
                ".price-characteristic", ".prod-PriceHero",
            ]
            for sel in price_selectors:
                el = page.query_selector(sel)
                if el:
                    txt = safe_text(el) or safe_attr(el, "content")
                    amt = parse_bid_amount(txt)
                    if amt > 0:
                        price = amt
                        break

        # Generic: try to find any price-like element
        if price == 0.0:
            all_text = safe_text(page.query_selector("body"))
            # Look for a prominent price pattern
            price_matches = re.findall(r"\$([\d,]+\.?\d{0,2})", all_text[:3000])
            if price_matches:
                # Take the first reasonable price (usually the main one)
                for pm in price_matches:
                    val = float(pm.replace(",", ""))
                    if 1.0 < val < 50000:  # reasonable price range
                        price = val
                        break

        return price

    except Exception as e:
        print(f"    [WARN] Error fetching retailer price: {e}")
        return 0.0


# ──────────────────────────────────────────────
# Main Orchestrator
# ──────────────────────────────────────────────

def scrape_catalog(url: str, headless: bool = True, max_pages: int = 0,
                   quick: bool = False) -> list[dict]:
    """
    Scrape all pages of a HiBid catalog.

    Args:
        url:        The HiBid catalog URL.
        headless:   Run browser in headless mode.
        max_pages:  Max catalog pages to scrape (0 = all).
        quick:      If True, skip detail page scraping.

    Returns:
        List of dicts, one per auction lot.
    """
    all_items = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        context = browser.new_context(
            viewport={"width": 1920, "height": 1080},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/125.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()

        # ── Phase 1: Scrape catalog listings ──
        print("\n" + "=" * 60)
        print("  PHASE 1: Scraping catalog listings")
        print("=" * 60)

        current_page = 1
        while True:
            if max_pages and current_page > max_pages:
                print(f"\n[DONE] Reached page limit ({max_pages}).")
                break

            page_url = build_page_url(url, current_page)
            print(f"\n[PAGE {current_page}] {page_url}")
            page.goto(page_url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(4000)

            # On first page, try Full/List view
            if current_page == 1:
                try:
                    list_btn = page.query_selector(
                        "button[title='Full View'], button[aria-label*='list'], "
                        "[class*='view-list'], [class*='full-view']"
                    )
                    if list_btn:
                        list_btn.click()
                        page.wait_for_timeout(3000)
                        print("  [OK] Switched to Full/List view")
                except Exception:
                    pass

            items = scrape_catalog_page(page)
            print(f"  -> Found {len(items)} items")

            if not items:
                if current_page == 1:
                    print("  [ERROR] No items on first page. Page may not have loaded.")
                break

            all_items.extend(items)

            # Check for next page
            next_btn = page.query_selector(
                "a[aria-label='Next'], a:has-text('Next'), "
                "li.next a, [class*='pagination'] a:has-text('>'), "
                "[class*='page-next']"
            )
            if next_btn:
                parent_li = next_btn.query_selector("xpath=..")
                if parent_li and "disabled" in (safe_attr(parent_li, "class") or ""):
                    print("\n[DONE] Reached last page.")
                    break
                current_page += 1
            else:
                print("\n[DONE] No more pages.")
                break

        print(f"\n  Total catalog items: {len(all_items)}")

        # ── Phase 2: Scrape detail pages (unless --quick) ──
        if not quick and all_items:
            print("\n" + "=" * 60)
            print("  PHASE 2: Scraping lot detail pages")
            print(f"  ({len(all_items)} lots -- this will take a while)")
            print("=" * 60)

            detail_page = context.new_page()

            for i, item in enumerate(all_items):
                lot_url = item.get("lot_url", "")
                progress = f"[{i+1}/{len(all_items)}]"

                if not lot_url:
                    print(f"  {progress} Skipped (no URL)")
                    continue

                print(f"  {progress} Lot {item['lot_number']}: {item['title'][:50]}...", end="")

                detail = scrape_lot_detail(detail_page, lot_url)

                # Update item with detail data
                item["description"] = detail["description"]
                item["condition"] = detail["condition"]
                item["brand"] = detail["brand"]
                item["model"] = detail["model"]
                item["retailer_url"] = detail["retailer_url"]

                # If we got a retailer URL and no retail price from title, try to get it
                if item["retail_price"] == 0.0 and detail["retailer_url"]:
                    price = scrape_retail_price_from_url(detail_page, detail["retailer_url"])
                    if price > 0:
                        item["retail_price"] = price
                        item["profit_margin"] = round(price - item["high_bid_usd"], 2)

                status_parts = []
                if detail["description"]:
                    status_parts.append("desc")
                if detail["brand"]:
                    status_parts.append(f"brand={detail['brand']}")
                if detail["retailer_url"]:
                    status_parts.append("retailer_url")
                if item["retail_price"] > 0:
                    status_parts.append(f"retail=${item['retail_price']:.0f}")

                print(f" [{', '.join(status_parts) or 'minimal data'}]")

            detail_page.close()

        elif quick:
            print("\n[QUICK MODE] Skipping detail pages.")
            # Still extract retail prices from titles
            prices_found = sum(1 for it in all_items if it["retail_price"] > 0)
            print(f"  Retail prices extracted from titles: {prices_found}/{len(all_items)}")

        browser.close()

    # Sort by retail price descending (highest value first)
    all_items.sort(key=lambda x: x.get("retail_price", 0), reverse=True)

    return all_items


# ──────────────────────────────────────────────
# SQLite Export
# ──────────────────────────────────────────────

def export_sqlite(items: list[dict], slug: str) -> str:
    """Write items to a SQLite database and return the filename."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    db_file = f"hibid_{slug}_{timestamp}.db"

    conn = sqlite3.connect(db_file)
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS lots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lot_number TEXT,
            title TEXT,
            description TEXT,
            condition TEXT,
            brand TEXT,
            model TEXT,
            high_bid_usd REAL,
            next_bid_usd REAL,
            bid_count INTEGER,
            time_remaining TEXT,
            retail_price REAL,
            profit_margin REAL,
            retailer_url TEXT,
            image_url TEXT,
            lot_url TEXT,
            scraped_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
    """)

    for item in items:
        cursor.execute("""
            INSERT INTO lots (
                lot_number, title, description, condition, brand, model,
                high_bid_usd, next_bid_usd, bid_count, time_remaining,
                retail_price, profit_margin, retailer_url, image_url, lot_url
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            item.get("lot_number", ""),
            item.get("title", ""),
            item.get("description", ""),
            item.get("condition", ""),
            item.get("brand", ""),
            item.get("model", ""),
            item.get("high_bid_usd", 0),
            item.get("next_bid_usd", 0),
            item.get("bid_count", 0),
            item.get("time_remaining", ""),
            item.get("retail_price", 0),
            item.get("profit_margin", 0),
            item.get("retailer_url", ""),
            item.get("image_url", ""),
            item.get("lot_url", ""),
        ))

    conn.commit()

    # Create useful indexes
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_retail_price ON lots(retail_price DESC)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_profit_margin ON lots(profit_margin DESC)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_brand ON lots(brand)")
    conn.commit()
    conn.close()

    return db_file


# ──────────────────────────────────────────────
# CSV Export (sorted by retail_price descending)
# ──────────────────────────────────────────────

def export_csv(items: list[dict], slug: str) -> str:
    """Write items to a sorted CSV file and return the filename."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"hibid_{slug}_{timestamp}.csv"

    with open(filename, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=ALL_FIELDS)
        writer.writeheader()
        writer.writerows(items)

    return filename


# ──────────────────────────────────────────────
# CLI Entry Point
# ──────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="HiBid Auction Catalog Scraper v2",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python scrape.py "https://hibid.com/catalog/733323/..."
  python scrape.py "https://hibid.com/catalog/733323/..." --quick
  python scrape.py "https://hibid.com/catalog/733323/..." --pages 2

Useful SQLite queries after scraping:
  -- Top 20 deals by profit margin:
  sqlite3 hibid_*.db "SELECT lot_number, title, high_bid_usd, retail_price, profit_margin FROM lots ORDER BY profit_margin DESC LIMIT 20"

  -- All items by brand:
  sqlite3 hibid_*.db "SELECT brand, COUNT(*), AVG(profit_margin) FROM lots GROUP BY brand ORDER BY AVG(profit_margin) DESC"
        """,
    )
    parser.add_argument("url", help="HiBid catalog URL to scrape")
    parser.add_argument("--quick", action="store_true",
                        help="Quick mode: catalog only, skip lot detail pages")
    parser.add_argument("--pages", type=int, default=0,
                        help="Limit to first N catalog pages (0 = all)")
    parser.add_argument("--csv-only", action="store_true",
                        help="Export CSV only (no SQLite)")
    parser.add_argument("--visible", action="store_true",
                        help="Run browser in visible (non-headless) mode for debugging")

    args = parser.parse_args()

    if "hibid.com" not in args.url:
        print("[WARN] URL does not appear to be a HiBid link. Proceeding anyway...")

    print("=" * 60)
    print("  HiBid Auction Catalog Scraper v2")
    print("=" * 60)
    print(f"  Target: {args.url}")
    print(f"  Mode:   {'Quick (catalog only)' if args.quick else 'Full (catalog + detail pages)'}")
    if args.pages:
        print(f"  Pages:  {args.pages}")
    print()

    start_time = time.time()
    items = scrape_catalog(
        args.url,
        headless=not args.visible,
        max_pages=args.pages,
        quick=args.quick,
    )

    if not items:
        print("\n[ERROR] No items were scraped. Try --visible flag to debug.")
        sys.exit(1)

    slug = build_slug(args.url)

    # Export
    csv_file = export_csv(items, slug)

    db_file = None
    if not args.csv_only:
        db_file = export_sqlite(items, slug)

    elapsed = time.time() - start_time

    # Summary stats
    with_retail = sum(1 for it in items if it["retail_price"] > 0)
    with_desc = sum(1 for it in items if it["description"])
    avg_margin = 0
    if with_retail:
        avg_margin = sum(it["profit_margin"] for it in items if it["retail_price"] > 0) / with_retail

    print()
    print("=" * 60)
    print("  RESULTS")
    print("=" * 60)
    print(f"  Total lots scraped:     {len(items)}")
    print(f"  With descriptions:      {with_desc}/{len(items)}")
    print(f"  With retail price:      {with_retail}/{len(items)}")
    print(f"  Avg profit margin:      ${avg_margin:.2f}")
    print(f"  Time elapsed:           {elapsed:.1f}s")
    print()
    print(f"  CSV (sorted by price):  {csv_file}")
    if db_file:
        print(f"  SQLite database:        {db_file}")
    print()

    # Show top 5 deals
    top_deals = [it for it in items if it["profit_margin"] > 0][:5]
    if top_deals:
        print("  TOP 5 DEALS (by profit margin):")
        print("  " + "-" * 56)
        for it in top_deals:
            print(f"  Lot {it['lot_number']:6s} | "
                  f"Bid: ${it['high_bid_usd']:<8.2f} | "
                  f"Retail: ${it['retail_price']:<8.0f} | "
                  f"Margin: ${it['profit_margin']:.2f}")
        print()

    print("=" * 60)


if __name__ == "__main__":
    main()
