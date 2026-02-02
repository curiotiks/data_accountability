import os
import time
import re
import argparse
from urllib.parse import urlparse, urljoin
from pathlib import Path
from playwright.sync_api import sync_playwright
import csv
from datetime import datetime

BASE_URL = "https://www.justice.gov/epstein/doj-disclosures/data-set-9-files"
OUTPUT_DIR = "epstein_pdfs"
DEFAULT_MAX_PAGES = 200  # safety cap
STORAGE_STATE_FILE = "doj_storage_state.json"
ERROR_LOG = "download_errors.csv"
RUN_ID = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
CHECKPOINT_FILE = "last_page_checkpoint.txt"

os.makedirs(OUTPUT_DIR, exist_ok=True)


def ensure_error_log(path=ERROR_LOG):
    if not os.path.exists(path):
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["run_id", "timestamp_utc", "page_url", "pdf_url", "status", "content_type", "note"])

def log_error(page_url, pdf_url, status, content_type, note="", path=ERROR_LOG):
    ensure_error_log(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([RUN_ID, datetime.utcnow().isoformat(), page_url, pdf_url, status, content_type, note])


def filename_from_url(url: str) -> str:
    return os.path.basename(urlparse(url).path)


def is_age_gate(page) -> bool:
    return (
        "age-verify" in page.url
        or page.locator("link[rel='canonical'][href*='age-verify']").count() > 0
        or page.locator("form[action*='age-verify']").count() > 0
    )


def ensure_age_verified_interactive(page):
    """
    Best-effort auto-click, then (if still gated) ask user to click once.
    This is ONLY used in headed mode fallback.
    """
    if not is_age_gate(page):
        return

    print("Age gate detected; attempting to pass automatically...")

    selectors = [
        "text=I am over 18",
        "button:has-text('I am over 18')",
        "a:has-text('I am over 18')",
        "text=Continue",
        "button:has-text('Continue')",
        "a:has-text('Continue')",
        "input[type=submit]",
        "button[type=submit]",
    ]

    for sel in selectors:
        loc = page.locator(sel)
        if loc.count() > 0:
            try:
                loc.first.click(timeout=7000)
                page.wait_for_load_state("domcontentloaded")
                if not is_age_gate(page):
                    return
            except Exception:
                continue

    # Fallback: role-based button click
    try:
        page.get_by_role("button", name=re.compile("over\\s*18|continue|enter", re.I)).first.click(timeout=7000)
        page.wait_for_load_state("domcontentloaded")
    except Exception:
        pass

    if is_age_gate(page):
        print("\nStill on the age verification page.")
        print("Please click through it in the opened browser window.")
        input("Press Enter here once you can see the dataset listing page... ")
        page.wait_for_load_state("domcontentloaded")

    if is_age_gate(page):
        raise RuntimeError("Unable to pass DOJ age verification gate (still on age-verify).")


def bootstrap_storage_state(p, storage_path=STORAGE_STATE_FILE):
    """
    One-time interactive step:
    - Launch headed Chromium
    - Let the user pass the age gate manually
    - Save cookies/localStorage to a storage_state file
    """
    print("\nBOOTSTRAP MODE")
    print("A Chromium window will open. If you see an age gate, click through it.")
    print("When you land on the dataset listing page, return here and press Enter.\n")

    browser = p.chromium.launch(
        headless=False,
        slow_mo=50,
        args=["--disable-blink-features=AutomationControlled"],
    )
    context = browser.new_context(
        accept_downloads=False,
        locale="en-US",
        timezone_id="America/New_York",
        viewport={"width": 1280, "height": 800},
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/120.0.0.0 Safari/537.36",
    )
    page = context.new_page()

    page.goto(f"{BASE_URL}?page=0", wait_until="domcontentloaded")

    input("Press Enter after you have passed the age gate and can see the dataset page... ")

    context.storage_state(path=storage_path)
    print(f"Saved Playwright storage state to: {storage_path}")

    context.close()
    browser.close()


def scrape(p, *, headed: bool, start_page: int, max_pages: int, backfill: bool, retry_404: bool) -> bool:
    """
    Returns True if completed without hitting age gate / block.
    Returns False if pagination is blocked/gated (so caller can fallback to headed).
    """
    browser = p.chromium.launch(
        headless=not headed,
        args=["--disable-blink-features=AutomationControlled"],
    )

    try:
        context = browser.new_context(
            accept_downloads=False,
            storage_state=STORAGE_STATE_FILE,
            locale="en-US",
            timezone_id="America/New_York",
            viewport={"width": 1280, "height": 800},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/120.0.0.0 Safari/537.36",
        )
        page = context.new_page()

        # Prime session on page 0
        page.goto(f"{BASE_URL}?page=0", wait_until="domcontentloaded")
        if headed:
            # In headed mode we can recover by asking for a click
            if is_age_gate(page):
                ensure_age_verified_interactive(page)

        # If still gated, caller should bootstrap again
        if is_age_gate(page):
            print("Still seeing the age gate with current session.")
            return False

        seen = set()

        for page_num in range(start_page, start_page + max_pages):
            url = f"{BASE_URL}?page={page_num}"
            print(f"Scanning {url}")
            try:
                Path(CHECKPOINT_FILE).write_text(str(page_num), encoding="utf-8")
            except Exception:
                pass

            nav = page.goto(url, wait_until="domcontentloaded")
            status = nav.status if nav is not None else None

            if status == 403 or is_age_gate(page):
                if headed:
                    # Try to recover once in headed mode
                    if is_age_gate(page):
                        ensure_age_verified_interactive(page)
                        nav2 = page.goto(url, wait_until="domcontentloaded")
                        status2 = nav2.status if nav2 is not None else None
                        if status2 == 403 or is_age_gate(page):
                            print("Blocked or redirected to age gate during pagination (even headed).")
                            return False
                    else:
                        print("403 during pagination (even headed).")
                        return False
                else:
                    # Headless blocked -> let caller fallback to headed
                    print("Blocked or redirected to age gate during pagination.")
                    return False

            links = page.locator("a[href$='.pdf']")
            count = links.count()

            if count == 0:
                print("No PDFs found. Stopping.")
                break

            new_found = 0

            for i in range(count):
                raw_href = links.nth(i).get_attribute("href")
                if not raw_href:
                    continue

                href = urljoin("https://www.justice.gov", raw_href)
                if href in seen:
                    continue

                seen.add(href)
                new_found += 1

                filename = filename_from_url(href)
                output_path = os.path.join(OUTPUT_DIR, filename)

                if os.path.exists(output_path):
                    if backfill:
                        # backfill mode is expected to skip lots of already-downloaded files
                        pass
                    continue

                # Fetch PDF directly via browser request context (inherits cookies + follows redirects)
                resp = context.request.get(
                    href,
                    headers={
                        "Accept": "application/pdf,*/*;q=0.8",
                        "Referer": url,
                    },
                )

                content_type = (resp.headers.get("content-type") or "").lower()

                if resp.status != 200 or "pdf" not in content_type:
                    # Optional retry for 404s (sometimes transient CDN misses)
                    if resp.status == 404 and retry_404:
                        time.sleep(1.0)
                        resp = context.request.get(
                            href,
                            headers={
                                "Accept": "application/pdf,*/*;q=0.8",
                                "Referer": url,
                            },
                        )
                        content_type = (resp.headers.get("content-type") or "").lower()

                    snippet = ""
                    try:
                        snippet = resp.text()[:200].replace("\n", " ")
                    except Exception:
                        pass

                    print(f"Skipped (HTTP {resp.status}, {content_type}): {href}")
                    if snippet:
                        print(f"  Snippet: {snippet}")

                    note = "not_pdf_or_non_200"
                    if resp.status == 404:
                        note = "404_not_found"
                    elif resp.status == 403:
                        note = "403_forbidden"
                    elif "pdf" not in content_type:
                        note = "content_not_pdf"

                    log_error(url, href, resp.status, content_type, note=note)

                    if is_age_gate(page):
                        # Log and force bootstrap/headed fallback
                        log_error(url, href, resp.status, content_type, note="age_gate_detected")
                        return False
                    continue

                pdf_bytes = resp.body()
                Path(output_path).write_bytes(pdf_bytes)

                print(f"Downloaded: {filename}")
                time.sleep(0.2)

            if new_found == 0:
                print("No new PDFs on this page. Stopping.")
                break

            time.sleep(1)

        return True

    finally:
        browser.close()


def main():
    parser = argparse.ArgumentParser(description="Download DOJ Epstein dataset PDFs (Playwright).")
    parser.add_argument("--bootstrap", action="store_true",
                        help="Run interactive age-gate bootstrap and save storage state.")
    parser.add_argument("--headed", action="store_true",
                        help="Run the main scrape in a visible (non-headless) browser.")
    parser.add_argument("--start-page", type=int, default=-1,
                        help="Start page index (default 0).")
    parser.add_argument("--max-pages", type=int, default=DEFAULT_MAX_PAGES,
                        help=f"Max pages to attempt (default {DEFAULT_MAX_PAGES}).")
    parser.add_argument("--backfill", action="store_true",
                        help="Rescan pages and only download missing files (skip existing).")
    parser.add_argument("--retry-404", action="store_true",
                        help="If a PDF returns 404, retry once after a short delay (still logs if failing).")
    args = parser.parse_args()

    if args.start_page < 0 and os.path.exists(CHECKPOINT_FILE):
        try:
            args.start_page = int(Path(CHECKPOINT_FILE).read_text(encoding="utf-8").strip())
            print(f"Resuming from checkpoint page: {args.start_page}")
        except Exception:
            args.start_page = 0
    elif args.start_page < 0:
        args.start_page = 0

    with sync_playwright() as p:
        # Ensure we have a stored session
        if args.bootstrap or not os.path.exists(STORAGE_STATE_FILE):
            bootstrap_storage_state(p, STORAGE_STATE_FILE)
            if not os.path.exists(STORAGE_STATE_FILE):
                print(f"Storage state file was not created: {STORAGE_STATE_FILE}")
                print("Re-run with: python uncompressed_scraper.py --bootstrap")
                return

        # First attempt (headless by default unless user asked for headed)
        ok = scrape(
            p,
            headed=args.headed,
            start_page=args.start_page,
            max_pages=args.max_pages,
            backfill=args.backfill,
            retry_404=args.retry_404,
        )

        # If headless got blocked, automatically retry headed once (this is the key fix for page=1).
        if not ok and not args.headed:
            print("\nHeadless run appears to be blocked on pagination.")
            print("Retrying once in headed mode using the same stored session...\n")
            ok2 = scrape(
                p,
                headed=True,
                start_page=args.start_page,
                max_pages=args.max_pages,
                backfill=args.backfill,
                retry_404=args.retry_404,
            )
            if not ok2:
                print("\nStill blocked in headed mode.")
                print("Run: python uncompressed_scraper.py --bootstrap")
                print("Then run: python uncompressed_scraper.py --headed")
        elif not ok and args.headed:
            print("\nBlocked even in headed mode.")
            print("Run: python uncompressed_scraper.py --bootstrap")

    print("Done.")


if __name__ == "__main__":
    main()
