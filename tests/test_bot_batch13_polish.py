"""T13 polish tests — synthetic fixtures only (no client data)."""
from __future__ import annotations

import sys
import unittest
import uuid
from pathlib import Path

import psycopg2
from psycopg2.extras import RealDictCursor

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.custom import adapter as custom_adapter
from worker.bot import agent, composer, repo


class PriceAndPromptPolishTests(unittest.TestCase):
    def test_extract_prices_keeps_magnitude_suffixes_and_strips_punctuation(self):
        self.assertEqual(
            repo.extract_prices("For the brands we run — about EGP 300K more every day."),
            ["EGP 300K"],
        )
        self.assertEqual(repo.extract_prices("Growth plan $1.5M yearly"), ["$1.5M"])
        self.assertEqual(repo.extract_prices("Budget 50k USD"), ["50k USD"])
        self.assertEqual(repo.extract_prices("Plan costs EGP 60,000."), ["EGP 60,000"])
        self.assertEqual(repo.extract_prices("الاشتراك 10 آلاف جنيه سنوياً"), ["10 آلاف جنيه"])
        self.assertEqual(repo.extract_prices("الخطة 2 مليون جنيه"), ["2 مليون جنيه"])

    def test_price_snippet_helper_and_claim_magnitude_normalization(self):
        snippet = repo._extract_price_snippet(
            "Intro text before the offer. For the brands we run — about EGP 300K more every day. Trailing context after the amount."
        )
        self.assertIn("EGP 300K", snippet)
        self.assertLessEqual(len(snippet), 120)
        self.assertIn("For the brands", snippet)

        self.assertEqual(agent._extract_typed_claims("EGP 300K")["prices"], {"300000"})
        self.assertEqual(agent._extract_typed_claims("EGP 1.5M")["prices"], {"1500000"})
        self.assertEqual(agent._extract_typed_claims("EGP 300")["prices"], {"300"})
        self.assertEqual(agent._extract_typed_claims("EGP 2B")["prices"], {"2000000000"})
        self.assertEqual(agent._extract_typed_claims("50k USD")["prices"], {"50000"})
        self.assertEqual(agent._extract_typed_claims("10 آلاف جنيه")["prices"], {"10000"})

    def test_composer_renders_context_snippet_with_escaping(self):
        ctx = {
            "pricing_items": [
                {
                    "title": "Plans and pricing",
                    "prices": ["EGP 60,000"],
                    "url": "https://alpha.example/plans",
                    "snippet": "Starter plan costs EGP 60,000 & includes setup.",
                }
            ]
        }
        out = "\n".join(composer._render_prices(ctx, {"platform_adapter": "custom"}, "en"))
        self.assertIn("Starter plan costs EGP 60,000 &amp; includes setup.", out)

    def test_system_prompt_anti_sycophancy_and_snippet_citation_rules(self):
        prompt = agent._system_prompt([], None, language="en")
        low = prompt.lower()
        for needle in (
            "anti-sycophancy",
            "never agree",
            "unverified",
            "flip",
            "fetched",
            "http",
            "authentication",
            "login",
            "url-encoding",
            "cms-permission",
            "header",
            "footer",
            "test price",
            "snippet",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, low)

    def test_custom_adapter_bare_blog_index_is_page_not_blog_post(self):
        for index_url in (
            "https://alpha.example/blog",
            "https://alpha.example/blog/",
            "https://alpha.example/en/blog",
            "https://alpha.example/ar/blog/",
            "https://alpha.example/articles",
            "https://alpha.example/articles/",
        ):
            with self.subTest(url=index_url):
                self.assertEqual(custom_adapter._classify_asset_type(index_url, []), "page")
        self.assertEqual(
            custom_adapter._classify_asset_type("https://alpha.example/blog/my-post", []),
            "blog_post",
        )
        self.assertEqual(
            custom_adapter._classify_asset_type("https://alpha.example/my-post", [{"@type": "Article"}]),
            "blog_post",
        )
        self.assertEqual(
            custom_adapter._classify_asset_type("https://alpha.example/pricing", []),
            "page",
        )


class PriceDbPolishTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.suffix = uuid.uuid4().hex[:8]
        cls.conn = psycopg2.connect("")
        cls.conn.autocommit = True
        cls.domain = f"t13-{cls.suffix}.example"
        with cls.conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("INSERT INTO tenants (name) VALUES (%s) RETURNING tenant_id", (f"t13-{cls.suffix}",))
            cls.tenant_id = str(cur.fetchone()["tenant_id"])
            cur.execute(
                """
                INSERT INTO sites (tenant_id, domain, platform_adapter, telegram_approval_chat_id, niche, market_json, is_active)
                VALUES (%s, %s, 'custom', %s, 'fixture niche', '{}'::jsonb, true)
                RETURNING site_id
                """,
                (cls.tenant_id, cls.domain, 9911000000401),
            )
            cls.site_id = str(cur.fetchone()["site_id"])
            rows = [
                ("page", "home", "", "Marketing Agency", "Digital marketing",
                 "For the brands we run — about EGP 300K more every day."),
                ("page", "plans", "plans", "Plans and pricing", "pricing plans",
                 "Starter plan costs EGP 60,000."),
                ("page", "الأسعار والباقات", "packages-ar", "الأسعار والباقات", "باقات",
                 "باقة EGP 200"),
                ("page", "offers", "offers", "Packages", "باقات وخطط",
                 "Package EGP 300"),
                ("page", "about", "about", "About", "company",
                 "We spend $500 monthly."),
                ("page", "plans-en", "plans-en", "Plans", "",
                 "Starter $10"),
                ("page", "pricing", "pricing", "Pricing", "",
                 "From EGP 100"),
                ("blog_post", "plans-blog", "blog/plans-blog", "Plans and pricing blog", "pricing",
                 "EGP 777"),
            ]
            for asset_type, slug, path, title, meta, body in rows:
                url = f"https://{cls.domain}/{path}" if path else f"https://{cls.domain}/"
                cur.execute(
                    "INSERT INTO site_brain_items (site_id, asset_type, language, url, slug, title, meta_description, body_text) "
                    "VALUES (%s, %s, 'en', %s, %s, %s, %s, %s)",
                    (cls.site_id, asset_type, url, slug, title, meta, body),
                )

    @classmethod
    def tearDownClass(cls):
        with cls.conn.cursor() as cur:
            cur.execute("DELETE FROM tenants WHERE tenant_id=%s::uuid", (cls.tenant_id,))
        cls.conn.close()

    def test_pricing_drops_body_only_currency_pages_and_keeps_pricing_intent_with_snippet(self):
        ctx = repo.get_site_context(self.site_id, conn=self.conn)
        items = ctx.get("pricing_items") or []
        titles = {str(item.get("title") or "") for item in items}
        self.assertEqual(
            titles,
            {"Plans and pricing", "الأسعار والباقات", "Packages", "Plans", "Pricing"},
        )
        self.assertNotIn("Marketing Agency", titles)
        self.assertNotIn("About", titles)
        self.assertNotIn("Plans and pricing blog", titles)
        by_title = {str(item.get("title")): item for item in items}
        plans = by_title["Plans and pricing"]
        self.assertEqual(plans["prices"], ["EGP 60,000"])
        self.assertIn("Starter plan costs EGP 60,000", plans.get("snippet") or "")
        self.assertLessEqual(len(plans.get("snippet") or ""), 120)
        for item in items:
            self.assertTrue(str(item.get("snippet") or "").strip(), item)
            self.assertLessEqual(len(str(item.get("snippet") or "")), 120)


if __name__ == "__main__":
    unittest.main(verbosity=2)
