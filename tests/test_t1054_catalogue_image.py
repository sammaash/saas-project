"""T1054: the catalogue editor's Image field (stored in attributes.image_url) and the Menu Builder
"Show product photos" setting."""

from __future__ import annotations

import unittest

from platform_admin.services import bot_config
from tests.test_catalogue_workspace import _WorkspaceBase

IMG = "https://img.example.com/carrot.jpg"


class CatalogueImageFieldTests(_WorkspaceBase):
    def _save(self, product_id, **extra):
        rows = self.variants(product_id)
        data = {"name": "Carrot Cake", "category": "Cakes", "shown": "1", **extra}
        for variant in rows:
            data[f"opt.{variant[0]}.present"] = "1"
            data[f"opt.{variant[0]}.name"] = variant[1]
            data[f"opt.{variant[0]}.price"] = str(variant[2])
            data[f"opt.{variant[0]}.availability"] = variant[3]
            data[f"opt.{variant[0]}.shown"] = "1"
        return self.post(f"{self.base}/products/{product_id}/save", data)

    def test_image_is_stored_in_attributes_and_other_attributes_kept(self):
        self.add()
        product_id = self.product()[0]
        self.write("update public.products set attributes = '{\"sizes\": [1, 2]}'::jsonb where id = %s",
                   (product_id,))
        self.assertIn("saved", self.message_after(self._save(product_id, image_url=IMG)).lower())
        self.assertEqual(self.product()[2], {"sizes": [1, 2], "image_url": IMG})
        self._save(product_id, image_url="")                      # cleared
        self.assertEqual(self.product()[2], {"sizes": [1, 2]})

    def test_a_save_without_the_field_leaves_the_image_alone(self):
        self.add()
        product_id = self.product()[0]
        self._save(product_id, image_url=IMG)
        self._save(product_id)
        self.assertEqual(self.product()[2], {"image_url": IMG})

    def test_only_https_without_credentials_up_to_2000_characters(self):
        self.add()
        product_id = self.product()[0]
        for bad in ("http://img.example.com/a.jpg", "https://user:pw@img.example.com/a.jpg",
                    "ftp://x.example.com/a", "https://img.example.com/" + "a" * 2000, "not a link"):
            response = self._save(product_id, image_url=bad)
            self.assertIn("https", self.message_after(response), bad[:40])
        self.assertEqual(self.product()[2], {})

    def test_the_editor_shows_the_field_and_a_thumbnail(self):
        self.add()
        product_id = self.product()[0]
        self._save(product_id, image_url=IMG)
        page = self.client.get(f"{self.base}?open={product_id}").get_data(as_text=True)
        self.assertIn('name="image_url"', page)
        self.assertIn(f'src="{IMG}"', page)

    def test_tenant_isolation(self):
        self.add(name="Other Cake", tenant=self.tenant_b)
        other = self.product("Other Cake", tenant=self.tenant_b)[0]
        response = self.post(f"{self.base}/products/{other}/save", {"name": "Hack", "image_url": IMG})
        self.assertEqual(self.product("Other Cake", tenant=self.tenant_b)[2], {})
        self.assertNotEqual(response.status_code, 500)


class MenuBuilderPhotosSettingTests(unittest.TestCase):
    def test_checkbox_writes_product_photos_and_unchecked_turns_it_off(self):
        on = bot_config._menu_patch(bot_config.SubmittedForm(  # noqa: SLF001
            {"menu_product_photos": "1", "present_menu_product_photos": "1"}))
        off = bot_config._menu_patch(bot_config.SubmittedForm({"present_menu_product_photos": "1"}))  # noqa: SLF001
        self.assertEqual(on, {"configuration": {"menu": {"product_photos": True}}})
        self.assertEqual(off, {"configuration": {"menu": {"product_photos": False}}})

    def test_forms_that_do_not_post_it_leave_it_alone(self):
        patch_ = bot_config._menu_patch(bot_config.SubmittedForm(  # noqa: SLF001
            {"menu_enabled": "1", "present_menu_enabled": "1"}))
        self.assertNotIn("product_photos", patch_["configuration"]["menu"])

    def test_fields_view_reads_it_and_defaults_off(self):
        self.assertFalse(bot_config.field_values({"configuration": {"menu": {"enabled": True}}})["menu_product_photos"])
        self.assertTrue(bot_config.field_values(
            {"configuration": {"menu": {"product_photos": True}}})["menu_product_photos"])


if __name__ == "__main__":
    unittest.main()
