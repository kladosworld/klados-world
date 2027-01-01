"""Voluntary support lives outside the society and needs no database."""
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from arena.app import create_app

ROOT = Path(__file__).resolve().parents[1]
SOLANA = "GMwD4meBAUF3D9M6WFCFhGBpMntAFNGDWf4kbHrqLM7n"
EVM = "0x9AF3438EA97c51124462f22C2Ff9cB1646214753"


class SupportPageTests(unittest.TestCase):
    def test_support_is_public_static_and_read_only(self):
        def forbidden():
            raise AssertionError("Support must never open the database")

        with TestClient(create_app(connection_factory=forbidden)) as client:
            response = client.get("/support")
            self.assertEqual(response.status_code, 200)
            html = response.text
            self.assertIn("<title>Support Klados · Klados World</title>", html)
            self.assertIn('href="https://ko-fi.com/kladosworld"', html)
            self.assertIn(SOLANA, html)
            self.assertIn(EVM, html)
            self.assertIn('data-copy-address="solana-address"', html)
            self.assertIn('data-copy-address="evm-address"', html)
            self.assertIn('id="solana-qr-title"', html)
            self.assertIn('id="evm-qr-title"', html)
            self.assertEqual(client.get("/static/support.css").status_code, 200)
            self.assertIn("https://kladosworld.com/support", client.get("/sitemap.xml").text)
            self.assertNotEqual(client.post("/support").status_code, 200)

    @unittest.skipUnless((ROOT / ".github/FUNDING.yml").is_file(), "repository metadata is not packaged")
    def test_repository_support_links_match(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        funding = (ROOT / ".github/FUNDING.yml").read_text(encoding="utf-8")
        for value in ("https://kladosworld.com/support", "https://ko-fi.com/kladosworld"):
            self.assertIn(value, readme)
        self.assertIn("ko_fi: kladosworld", funding)
        self.assertIn("https://kladosworld.com/support", funding)
