"""
Mark all unread emails as read in Gmail using Playwright with existing session.

Searches for is:unread, selects all, and uses Shift+I keyboard shortcut
to mark as read (keyboard shortcuts must be enabled first).
"""

import asyncio
import json
import os
import sys
import time

from playwright.async_api import async_playwright

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SESSION_DIR = os.path.join(SCRIPT_DIR, "session", "google")
STATE_FILE = os.path.join(SESSION_DIR, "browser_state.json")
SCREENSHOTS_DIR = os.path.join(SESSION_DIR, "screenshots")

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


async def screenshot(page, label):
    os.makedirs(SCREENSHOTS_DIR, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    path = os.path.join(SCREENSHOTS_DIR, f"{ts}_{label}.png")
    await page.screenshot(path=path, full_page=False)
    return path


async def wait_for_gmail(page):
    try:
        await page.wait_for_selector('div[role="main"]', timeout=15000)
    except Exception:
        pass
    await page.wait_for_timeout(3000)


async def mark_all_read(page):
    """Search for unread, select all, mark as read via toolbar button."""
    print("\n[*] Searching for is:unread ...")
    await page.goto(
        "https://mail.google.com/mail/u/0/#search/is%3Aunread",
        wait_until="domcontentloaded",
        timeout=30000,
    )
    await wait_for_gmail(page)

    rows = page.locator('tr.zA')
    count = await rows.count()
    if count == 0:
        print("[+] No unread emails found!")
        return True

    print(f"    {count} unread emails on page.")

    # Select all checkbox in toolbar
    cb = page.locator('div[gh="tm"] span[role="checkbox"]')
    if await cb.count() == 0:
        cb = page.locator('div[gh="tm"] div[role="checkbox"]')
    await cb.first.click()
    await page.wait_for_timeout(1500)
    print("    Selected all on page.")

    # Expand to ALL matching conversations if banner appears
    select_all_link = page.get_by_text("Select all conversations that match this search")
    if await select_all_link.count() > 0:
        await select_all_link.first.click()
        await page.wait_for_timeout(1500)
        print("    Expanded to ALL matching conversations.")

    await screenshot(page, "before_mark_read")

    # The toolbar has action buttons. After selecting, the "Mark as read"
    # button (open envelope icon) should appear. It has aria-label="Mark as read"
    # and data-tooltip="Mark as read". Let's find all toolbar buttons and
    # click the right one using evaluate to bypass visibility issues.
    clicked = await page.evaluate("""() => {
        // Find the toolbar
        const toolbar = document.querySelector('div[gh="tm"]');
        if (!toolbar) return 'no toolbar';

        // Find all buttons/divs with Mark as read
        const btns = toolbar.querySelectorAll('[data-tooltip="Mark as read"], [aria-label="Mark as read"]');
        for (const btn of btns) {
            // Simulate a real mousedown + mouseup + click sequence
            const events = ['mousedown', 'mouseup', 'click'];
            for (const evtType of events) {
                const evt = new MouseEvent(evtType, {
                    bubbles: true,
                    cancelable: true,
                    view: window,
                });
                btn.dispatchEvent(evt);
            }
            return 'clicked: ' + btn.getAttribute('aria-label');
        }

        // Debug: list all toolbar buttons
        const allBtns = toolbar.querySelectorAll('[role="button"]');
        const labels = [];
        for (const b of allBtns) {
            labels.push(b.getAttribute('aria-label') || b.getAttribute('data-tooltip') || b.textContent.trim().substring(0, 30));
        }
        return 'no mark-read btn. buttons: ' + labels.join(', ');
    }""")
    print(f"    JS result: {clicked}")
    await page.wait_for_timeout(2000)

    # Handle confirmation dialog
    try:
        ok_btn = page.locator('button[name="ok"]')
        await ok_btn.wait_for(timeout=3000)
        await ok_btn.click()
        await page.wait_for_timeout(2000)
        print("    Confirmed bulk action.")
    except Exception:
        pass

    await screenshot(page, "after_mark_read")

    # Check if still unread
    await page.goto(
        "https://mail.google.com/mail/u/0/#search/is%3Aunread",
        wait_until="domcontentloaded",
        timeout=30000,
    )
    await wait_for_gmail(page)
    remaining = page.locator('tr.zA')
    rem_count = await remaining.count()
    if rem_count == 0:
        print("[+] All emails marked as read!")
        return True
    else:
        print(f"    Still {rem_count} unread remaining.")
        return False


async def main():
    if not os.path.exists(STATE_FILE):
        print("[!] No browser state found. Run 'python3 auth.py google validate' first.")
        sys.exit(1)

    print("[*] Gmail mark-all-as-read")
    print(f"[*] Session: {STATE_FILE}")

    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            channel="chrome",
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = await browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1920, "height": 1080},
            storage_state=STATE_FILE,
        )
        await context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        """)

        page = await context.new_page()

        for i in range(5):
            print(f"\n--- Pass {i + 1} ---")
            done = await mark_all_read(page)
            if done:
                break

        # Final check
        print("\n[*] Final verification...")
        await page.goto(
            "https://mail.google.com/mail/u/0/#inbox",
            wait_until="domcontentloaded",
            timeout=30000,
        )
        await wait_for_gmail(page)
        await screenshot(page, "final")

        state = await context.storage_state()
        with open(STATE_FILE, "w") as f:
            json.dump(state, f)
        print("[+] Session saved.")
        await browser.close()

    print("[+] Done!")


if __name__ == "__main__":
    asyncio.run(main())
