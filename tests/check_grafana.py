"""Open the dashboard in a real browser and check what it shows.

Usage: check_grafana.py full|empty|demo
"""
import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

URL = "http://localhost:3000"
EXPECT = {
    "full": ["55%", "290 mi", "20000 mi", "Locked", "All closed", "12.6", "88%", "Parked", "Armed", "36 psi",
             "Low", "Rear right", "Brake fluid", "OVERDUE", "Mock M340i", "110 mi", "Working", "Connected",
             "WBAMOCK0000000001"],
    "empty": ["Waiting for car", "Unknown"],
    "demo": ["67%", "290 mi", "12345 mi", "Locked", "Demo data", "84"],
}

# True if the car drawing is on the page and the browser can draw it
FIND_PICTURE = """async () => {
  for (const e of document.querySelectorAll('div')) {
    const found = getComputedStyle(e).backgroundImage.match(/^url\\("(data:image\\/svg.*)"\\)$/);
    if (found && e.clientHeight > 300) {
      const image = new Image();
      image.src = found[1].replace(/\\\\"/g, '"');
      try { await image.decode(); return image.naturalWidth > 0; } catch { return false; }
    }
  }
  return false;
}"""


def main():
    state = sys.argv[1]
    for _ in range(90):  # the plugin is downloaded on first start
        try:
            urllib.request.urlopen(f"{URL}/api/health", timeout=3)
            break
        except OSError:
            time.sleep(2)
    with sync_playwright() as p:
        page = p.chromium.launch().new_page(viewport={"width": 1400, "height": 2100})
        text, missing, errors, picture = "", EXPECT[state], 0, False
        for _ in range(6):
            page.goto(f"{URL}/d/bmw-connected-drive?kiosk")
            page.wait_for_timeout(8000)
            text = page.inner_text("body").replace(",", "").replace("\xa0", " ")
            flat = " ".join(text.split())
            missing = [t for t in EXPECT[state] if t not in flat and t.replace(" ", "") not in flat.replace(" ", "")]
            errors = page.locator('[data-testid*="Panel status error"]').count()
            picture = page.evaluate(FIND_PICTURE)
            if not missing and not errors and picture:
                break
        page.screenshot(path=f"dashboard-{state}.png")
    if missing or errors or not picture:
        sys.exit(f"FAIL missing: {missing}, panels with errors: {errors}, picture: {picture}\nPage text:\n{text}")
    print(f"PASS dashboard shows the {state} state correctly")


main()
