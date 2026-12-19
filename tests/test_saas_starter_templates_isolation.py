"""Starter templates (T1042) and tenant isolation.

One business's starter template can never be created for, submitted for, approved for or assigned
to another business, whatever ids arrive in a webhook or a call. Meta is faked; nothing is sent.
"""

from __future__ import annotations

import unittest

from platform_admin.services import automations as am
from platform_admin.services import message_templates as mt
from platform_admin.services import starter_templates as st
from platform_admin.services.validation import ServiceError
import tests.test_starter_templates as base
from tests.saas_test_support import TENANT_ONE_ID, TENANT_TWO_ID


class StarterTemplateIsolationTests(base.StarterCase):
    def setUp(self):
        super().setUp()
        self.setup(TENANT_ONE_ID)
        self.setup(TENANT_TWO_ID)

    def test_each_business_gets_its_own_templates_on_its_own_account(self):
        for tenant, channel in ((TENANT_ONE_ID, self.other_channel_id), (TENANT_TWO_ID, self.channel_id)):
            rows = self.rows("select channel_id, tenant_id from public.whatsapp_templates "
                             "where tenant_id = %s and created_at >= %s", (tenant, self.started_at))
            self.assertEqual({(str(c), str(t)) for c, t in rows}, {(channel, tenant)})
            self.assertEqual(len(rows), 2)

    def test_approving_one_business_never_assigns_the_other(self):
        self.approve("quotation_follow_up", TENANT_ONE_ID, waba=self.other_waba)
        self.assertEqual(self.assigned("quotation_followup", TENANT_ONE_ID),
                         (self.template_id("quotation_follow_up", TENANT_ONE_ID), False))
        self.assertEqual(self.assigned("quotation_followup", TENANT_TWO_ID), (None, False))
        self.assertEqual(self.rows("select count(*) from public.messaging_automations where tenant_id = %s",
                                   (TENANT_TWO_ID,)), [(0,)])

    def test_another_businesss_template_id_is_never_assigned_here(self):
        foreign = self.template_id("back_in_stock", TENANT_ONE_ID)
        self.approve("back_in_stock", TENANT_ONE_ID, waba=self.other_waba)
        self.assertIsNone(st.auto_assign(self.settings, TENANT_TWO_ID, foreign))
        self.assertEqual(self.assigned("restock", TENANT_TWO_ID), (None, False))
        with self.assertRaises(ServiceError) as caught:
            am.assign_template(self.settings, TENANT_TWO_ID, base.OWNER, "restock", foreign)
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(self.assigned("restock", TENANT_TWO_ID), (None, False))

    def test_a_webhook_cannot_reach_a_template_through_another_account(self):
        own_waba_foreign_id = base.webhook(self.waba, self.meta_id("back_in_stock", TENANT_ONE_ID), "APPROVED")
        self.assertEqual(mt.handle_webhook(self.settings, own_waba_foreign_id), 0)
        foreign_waba_own_id = base.webhook(self.other_waba, self.meta_id("back_in_stock", TENANT_TWO_ID),
                                           "APPROVED")
        self.assertEqual(mt.handle_webhook(self.settings, foreign_waba_own_id), 0)
        for tenant in (TENANT_ONE_ID, TENANT_TWO_ID):
            self.assertEqual(self.assigned("restock", tenant), (None, False))
            self.assertEqual(self.state("restock", tenant)["state"], "submitted")

    def test_the_overview_and_action_only_ever_show_and_touch_own_rows(self):
        self.assertEqual(str(self.state("restock", TENANT_ONE_ID)["template"]["channel_id"]),
                         self.other_channel_id)
        self.assertEqual(str(self.state("restock", TENANT_TWO_ID)["template"]["channel_id"]), self.channel_id)
        before = len(self.meta.created)
        self.setup(TENANT_ONE_ID)
        self.setup(TENANT_TWO_ID)
        self.assertEqual(len(self.meta.created), before)


if __name__ == "__main__":
    unittest.main()
