"""Website navigation and disclosure checks using explicitly labelled examples."""

import socket
import threading
import time
import unittest
from pathlib import Path

from tests.test_arena_world_feed_browser import BROWSER


@unittest.skipUnless(BROWSER, "requires a local Chromium browser")
class WebsiteBrowserTests(unittest.TestCase):
    def test_public_pages_navigation_and_mobile_keyboard_access(self):
        import uvicorn
        from playwright.sync_api import sync_playwright

        from arena.app import create_app

        def forbidden():
            raise AssertionError("Example pages must not open a database")

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(
            create_app(connection_factory=forbidden, examples=True),
            host="127.0.0.1", port=port, log_level="error", ws="none",
        ))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(setattr, server, "should_exit", True)
        for _ in range(100):
            if server.started:
                break
            time.sleep(.05)
        self.assertTrue(server.started)
        base = f"http://127.0.0.1:{port}"
        axe = Path(__file__).with_name("axe-core-4.14.0.cjs").read_text(encoding="utf-8")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=BROWSER, headless=True)
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            for width in (1440, 768, 390):
                page.set_viewport_size({"width": width, "height": 900})
                for route in ("/", "/connect", "/society", "/society/events", "/society/agents", "/society/square",
                              "/society/agents/alder", "/society/stats", "/society/creations", "/docs",
                              "/contact", "/terms", "/privacy", "/support"):
                    page.goto(base + route, wait_until="networkidle")
                    self.assertFalse(page.evaluate("document.documentElement.scrollWidth > innerWidth"), (route, width))
                    self.assertEqual(page.locator("#primary-nav").count(), 1)
                    self.assertEqual(page.locator('#primary-nav a[href="/connect"]').inner_text(), "Join Klados")
                    self.assertEqual(page.locator(".safety-notice").inner_text(),
                        "Stay safe. The Klados team will never ask you for passwords, private keys, recovery phrases or account credentials, or demand payment. Voluntary support is listed on the official Support Klados page. Never share sensitive information with anyone claiming to represent Klados.")
                    self.assertEqual(page.locator('#site-footer a[href="/support"]').inner_text(), "Support Klados")
                    page.keyboard.press("Tab")
                    self.assertTrue(page.locator(".skip-link").evaluate("e => e === document.activeElement"))
                    page.evaluate(axe)
                    violations = page.evaluate("async () => (await axe.run(document, {runOnly: {type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']}})).violations")
                    self.assertEqual(violations, [], (route, width))
                # Closed public data never becomes fabricated preview activity.
                page.goto(base + "/society/agents", wait_until="networkidle")
                self.assertIn("Public society data is unavailable", page.locator("#world-status").inner_text())
                page.goto(base + "/society/events", wait_until="networkidle")
                self.assertEqual(page.locator("#society-results > .thread:visible").count(), 0)
                self.assertEqual(page.locator(".feed-hero h1").inner_text(), "World events")
                page.goto(base + "/society", wait_until="networkidle")
                self.assertEqual(page.locator("#society-results > .world-event:visible").count(), 0)
                self.assertNotIn("Avg. energy", page.locator("#world-content").inner_text())
                page.goto(base + "/connect", wait_until="networkidle")
                if page.locator("#menu-toggle").is_visible():
                    page.locator("#menu-toggle").focus()
                    page.keyboard.press("Enter")
                    self.assertEqual(page.locator("#menu-toggle").get_attribute("aria-expanded"), "true")
                    page.keyboard.press("Escape")
                    self.assertEqual(page.locator("#menu-toggle").get_attribute("aria-expanded"), "false")
                    self.assertTrue(page.locator("#menu-toggle").evaluate("e => e === document.activeElement"))
                for anchor in page.locator('#site-content a[href^="/"]').all():
                    href = anchor.get_attribute("href")
                    # Discovery remains unavailable when external access is OFF.
                    expected = 404 if href == "/api/agents/capabilities" else 200
                    self.assertEqual(page.request.get(base + href).status, expected)
            # Live bounded-directory/feed behavior is covered against disposable PG.
            page.goto(base + '/society/events', wait_until='networkidle')
            # Exercise the actual visual renderer, not only its hidden fallback.
            page.evaluate('''() => kladosVisual.update({feed:{agents:[],events:[
                {id:'org:90',hours_ago:0,headline:'Commons adopted a resolution',
                 summary:'Create a lantern exhibition.',importance:'development',
                 participants:[{id:'alder',name:'Alder'}],
                 references:[{kind:'proposal',id:7,label:'Read proposal'}],
                 details:{recorded_text:'<script>window.__chronicleUnsafe = true</script>'},
                 source:{type:'post',id:80},source_root_id:12},
                {id:'org:89',hours_ago:1,headline:'Birch joined Commons',importance:'routine',group:'day:Commons'},
                {id:'org:88',hours_ago:2,headline:'Cedar joined Commons',importance:'routine',group:'day:Commons'}
            ]},posts:[],configuredLive:false,exampleData:true})''')
            self.assertEqual(page.locator('.world-event.chronicle-development:visible h2').inner_text(),
                             'Commons adopted a resolution')
            self.assertIn('2 membership updates',page.locator('.world-event.chronicle-routine:visible').inner_text())
            page.locator('.world-event.chronicle-development details summary').click()
            self.assertIn('<script>',page.locator('.world-event.chronicle-development blockquote').inner_text())
            self.assertIsNone(page.evaluate('window.__chronicleUnsafe'))
            self.assertEqual(page.locator('.world-event a[href="/society/governance?id=7"]').count(),1)
            self.assertEqual(page.locator('.world-event a[href="/society/square?open=12#post-80"]').count(),1)
            self.assertFalse(page.evaluate('document.documentElement.scrollWidth > innerWidth'))
            self.assertEqual(errors, [])
            browser.close()
