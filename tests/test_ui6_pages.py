"""UI-6: catalogue problems name the product (tenant-scoped); pages work without inline scripts."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from platform_admin.services import whatsapp_catalogue as wc
from tests import test_whatsapp_catalogue_t1055 as t1055
from tests.saas_test_support import SaasDatabaseTestCase, TENANT_ONE_ID, TENANT_TWO_ID

TEMPLATES = Path(__file__).resolve().parents[1] / "platform_admin" / "templates"


class ItemNamesTests(SaasDatabaseTestCase):
    setUp = t1055.CatalogueDatabaseTests.setUp
    _cleanup = t1055.CatalogueDatabaseTests._cleanup

    def test_names_are_product_and_option_for_this_business_only(self):
        names = wc.item_names(self.settings, TENANT_TWO_ID, [self.v1, self.v2])
        self.assertEqual(set(names), {self.v1, self.v2})
        self.assertRegex(names[self.v1], r"^T1055 Cake \S+ - Size a$")
        self.assertEqual(wc.item_names(self.settings, TENANT_ONE_ID, [self.v1, self.v2]), {})
        self.assertEqual(wc.item_names(self.settings, TENANT_TWO_ID, []), {})


class InlineScriptTests(unittest.TestCase):
    def test_no_template_uses_inline_handlers_or_styles(self):
        """The CSP allows no inline scripts or styles: such an attribute silently does nothing."""
        for path in TEMPLATES.rglob("*.html"):
            found = re.findall(r"\s(?:on[a-z]+|style)=[\"']", path.read_text(encoding="utf-8"))
            self.assertEqual(found, [], path.name)

    def test_the_feedback_period_has_a_real_button(self):
        source = (TEMPLATES / "tenant" / "insights_feedback.html").read_text(encoding="utf-8")
        form = source[source.index("<form method=\"get\""):source.index("</form>")]
        self.assertIn('<button type="submit"', form)
        self.assertNotIn("noscript", form)


if __name__ == "__main__":
    unittest.main()
