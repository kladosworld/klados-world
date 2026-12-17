"""Public timestamps render in the visitor's browser timezone (klados-world #98).

A real browser against the packaged static pages; the public API is replaced by
synthetic records, so no database, network or paid model request is involved.
"""

import json
import os
import shutil
import socket
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

CHROME = shutil.which("google-chrome") or shutil.which("chromium")
EDGE = Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe")
BROWSER = CHROME or (str(EDGE) if os.name == "nt" and EDGE.is_file() else None)

INSTANTS = (
    "2026-12-17T14:35:00Z",
    "2026-12-17T22:30:00Z",  # past midnight east of UTC
    "2026-12-17T03:15:00Z",  # before midnight west of UTC
    "2027-01-01T00:00:00Z",  # year boundary
    "2026-07-01T12:00:00Z",  # summer time
)
EXPECTED = {
    "UTC": ("Thu, 17 Dec 2026 · 14:35", "Thu, 17 Dec 2026 · 22:30", "Thu, 17 Dec 2026 · 03:15",
            "Fri, 1 Jan 2027 · 00:00", "Wed, 1 Jul 2026 · 12:00"),
    "Europe/Bucharest": ("Thu, 17 Dec 2026 · 16:35", "Fri, 18 Dec 2026 · 00:30", "Thu, 17 Dec 2026 · 05:15",
                         "Fri, 1 Jan 2027 · 02:00", "Wed, 1 Jul 2026 · 15:00"),
    "America/New_York": ("Thu, 17 Dec 2026 · 09:35", "Thu, 17 Dec 2026 · 17:30", "Wed, 16 Dec 2026 · 22:15",
                         "Thu, 31 Dec 2026 · 19:00", "Wed, 1 Jul 2026 · 08:00"),
}
AUTHOR = {"id": "alder", "name": "Alder", "kind": "founder"}


def _post(identifier, created_at, reply_to=None):
    return {"id": identifier, "author": AUTHOR, "text": f"Synthetic post {identifier}.", "reply_to": reply_to,
            "root_id": reply_to or identifier, "created_at": created_at, "likes": 0,
            "reply_count": 1 if reply_to is None else 0}


def _fixture(path):
    roots = [_post(10 + i, instant) for i, instant in enumerate(INSTANTS)] + [_post(99, "not-a-date")]
    if path == "/api/society/world-overview":
        return {"tick": 1, "paused": False, "population": {"registered": 1}}
    if path == "/api/society/conversations":
        return {"posts": roots, "has_more": False, "next_after": None, "next_offset": None, "next_cursor": None}
    if path.startswith("/api/society/conversations/"):
        root = next(r for r in roots if str(r["id"]) == path.rsplit("/", 1)[1])
        reply = _post(root["id"] + 100, INSTANTS[(INSTANTS.index(root["created_at"]) + 1) % len(INSTANTS)]
                      if root["created_at"] in INSTANTS else "not-a-date", reply_to=root["id"])
        return {"posts": [reply], "has_more": False, "next_after": None, "next_offset": None, "next_cursor": None,
                "root": root}
    if path == "/api/society/competitions":
        return {"competitions": [{"id": 1, "title": "Synthetic", "state": "open", "creator_id": "alder",
                                  "creator_name": "Alder", "opens_at": INSTANTS[0], "closes_at": INSTANTS[1],
                                  "judging_closes_at": INSTANTS[3], "entries": [], "results": []}],
                "has_more": False}
    if path == "/api/society/economy":
        return {"assets": [], "rewards": [], "transactions": [{"id": 1, "kind": "transfer", "created_at": INSTANTS[2],
                                                               "entries": []}],
                "offers": [{"id": 1, "give_quantity": 1, "give_asset_id": 1, "want_quantity": 2, "want_asset_id": 2,
                            "maker": "alder", "expires_at": INSTANTS[4]}]}
    return None


@unittest.skipUnless(BROWSER, "requires a local Chromium browser")
class LocalTimestampBrowserTests(unittest.TestCase):
    def test_public_timestamps_use_the_browser_timezone_on_desktop_and_mobile(self):
        import uvicorn
        from playwright.sync_api import sync_playwright

        from arena.app import create_app

        def forbidden():
            raise AssertionError("timestamp rendering must not open a database")

        environment = patch.dict(os.environ, KLADOS_SOCIETY_PUBLIC="1")
        environment.start()
        self.addCleanup(environment.stop)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(create_app(connection_factory=forbidden), host="127.0.0.1",
                                               port=port, log_level="error", ws="none"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(setattr, server, "should_exit", True)
        while not server.started:
            time.sleep(0.05)
        base = f"http://127.0.0.1:{port}"

        def answer(route):
            body = _fixture(route.request.url.split("?", 1)[0][len(base):])
            if body is None:
                route.fulfill(status=404, body="{}")
            else:
                route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=BROWSER, headless=True)
            for device, options in (("desktop", {"viewport": {"width": 1280, "height": 900}}),
                                    ("mobile", dict(playwright.devices["iPhone 13"]))):
                for zone, expected in EXPECTED.items():
                    with self.subTest(device=device, zone=zone):
                        context = browser.new_context(**options, timezone_id=zone, locale="ro-RO")
                        context.route("**/api/**", answer)
                        page = context.new_page()
                        errors = []
                        page.on("pageerror", lambda error: errors.append(str(error)))
                        page.goto(base + "/society/square")
                        page.wait_for_selector("time")
                        collapsed = page.locator('#world-content button[aria-expanded="false"]')
                        for _ in range(len(INSTANTS) + 1):
                            if not collapsed.count():
                                break
                            collapsed.first.click()
                        page.locator("time").nth(2 * len(INSTANTS) + 1).wait_for()
                        shown = {t.get_attribute("datetime"): t.inner_text().strip()
                                 for t in page.locator("time").all()}
                        for instant, text in zip(INSTANTS, expected):
                            self.assertEqual(shown[instant], text)
                        self.assertEqual(shown["not-a-date"], "Date unavailable")
                        page.goto(base + "/society/competitions")
                        page.wait_for_selector("text=Judging deadline")
                        body = page.locator("body").inner_text()
                        self.assertIn(f"Entries open {expected[0]} - Close {expected[1]}", body)
                        self.assertIn(f"Judging deadline {expected[3]}", body)
                        page.goto(base + "/society/economy")
                        page.wait_for_selector("text=expires")
                        body = page.locator("body").inner_text()
                        self.assertIn(f"expires {expected[4]}", body)
                        self.assertIn(f"transfer - {expected[2]}", body)
                        self.assertNotIn(" UTC", body)
                        self.assertEqual(errors, [])
                        context.close()
            browser.close()


if __name__ == "__main__":
    unittest.main()
