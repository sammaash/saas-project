"""Chat workspace (task T1024): the business dashboard as a messaging app.

Covers the landing rules, the shell (rail, tab bar, More), every empty state, the 24-hour
composer rule, the updates endpoint, owner-only items, bookings-off, the unread rules, the
CSP/CSRF constraints and the "no third-party brand" rule. Presentation only: no sending rule,
consent rule or webhook is exercised here, no message is sent, and every phone number is fictional
(+2547000000xx). Route tests stub the database; the DB tests at the end skip without one.
"""

from __future__ import annotations

import re
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from platform_admin.app import create_app
from platform_admin.config import Settings
from platform_admin.services import chat_view
from test_tenant_inbox import (
    CONV_A, TENANT_A, _AcceptAll, _InboxTestCase, _message, _thread,
)

REPO = Path(__file__).resolve().parent.parent
STATIC = REPO / "platform_admin" / "static"
TEMPLATES = REPO / "platform_admin" / "templates"
ROUTES = "platform_admin.routes.tenant_dashboard"
NAIROBI = ZoneInfo("Africa/Nairobi")
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


# ------------------------------------------------------------------ presentation helpers
class ChatViewTests(unittest.TestCase):
    def test_list_time_today_yesterday_and_dates(self):
        today = datetime(2026, 12, 11, 8, 5, tzinfo=timezone.utc)  # 11:05 in Nairobi
        self.assertEqual(chat_view.list_time(today, NAIROBI, NOW), "11:05")
        self.assertEqual(chat_view.list_time(today - timedelta(days=1), NAIROBI, NOW), "Yesterday")
        self.assertEqual(chat_view.list_time(today - timedelta(days=20), NAIROBI, NOW), "21 Nov")
        self.assertEqual(chat_view.list_time(today - timedelta(days=400), NAIROBI, NOW), "6 Nov 2025")
        self.assertEqual(chat_view.list_time(None, NAIROBI, NOW), "")

    def test_day_labels(self):
        self.assertEqual(chat_view.day_label(NOW, NAIROBI, NOW), "Today")
        self.assertEqual(chat_view.day_label(NOW - timedelta(days=1), NAIROBI, NOW), "Yesterday")
        self.assertEqual(chat_view.day_label(NOW - timedelta(days=9), NAIROBI, NOW), "Wednesday 2 December")

    def test_names_initials_and_masked_numbers(self):
        self.assertEqual(chat_view.display_name("Amina Test", "254700000011"), "Amina Test")
        masked = chat_view.display_name(None, "254700000011")
        self.assertNotIn("254700000011", masked)
        self.assertIn("****", masked)
        self.assertEqual(chat_view.initials("Amina Test"), "AT")
        self.assertEqual(chat_view.initials("2547****011"), "#")

    def test_sender_tags(self):
        self.assertEqual(chat_view.sender_tag({"sender_type": "assistant"}), "Samma AI")
        self.assertEqual(chat_view.sender_tag({"sender_type": "staff"}), "Staff")
        self.assertEqual(chat_view.sender_tag({"sender_type": "system"}), "Automation")
        self.assertEqual(chat_view.sender_tag({"sender_type": "customer"}), "")

    def test_delivery_states_come_from_existing_columns(self):
        out = {"direction": "outbound", "provider_message_id": "wamid.fake"}
        self.assertEqual(chat_view.delivery_state({**out})["key"], "sent")
        self.assertEqual(chat_view.delivery_state({**out, "delivery_status": "delivered"})["key"], "delivered")
        self.assertEqual(chat_view.delivery_state({**out, "delivery_status": "read"})["key"], "read")
        failed = chat_view.delivery_state({**out, "delivery_status": "failed", "error_message": "Number not on the app"})
        self.assertEqual((failed["key"], failed["reason"]), ("failed", "Number not on the app"))
        self.assertEqual(chat_view.delivery_state({"direction": "outbound", "error_code": "ai_reply_suppressed"})["key"], "suppressed")
        self.assertEqual(chat_view.delivery_state({"direction": "outbound", "error_code": "ambiguous_send"})["key"], "unknown")
        self.assertEqual(chat_view.delivery_state({"direction": "inbound"}), {})

    def test_timeline_has_day_separators_and_system_chips(self):
        zone = NAIROBI
        old = NOW - timedelta(days=1)
        messages = [
            {"id": "1", "direction": "inbound", "sender_type": "customer", "body_text": "hi", "received_at": old},
            {"id": "2", "direction": "outbound", "sender_type": "assistant", "body_text": "hello", "received_at": old + timedelta(minutes=1),
             "provider_message_id": "w1"},
            {"id": "3", "direction": "outbound", "sender_type": "staff", "body_text": "on it", "received_at": NOW},
        ]
        events = [{"event_type": "human_takeover", "created_at": NOW - timedelta(minutes=1)},
                  {"event_type": "ai_resumed", "created_at": old - timedelta(days=5)}]  # older than the page: dropped
        timeline = chat_view.build_timeline(
            messages, zone=zone, now=NOW, events=events,
            extra_chips=[{"text": "Quotation Q-1 created", "at": NOW - timedelta(minutes=30)}],
            event_labels={"human_takeover": "A person took over this chat", "ai_resumed": "Samma AI resumed"})
        kinds = [item["kind"] for item in timeline]
        self.assertEqual(kinds, ["day", "message", "message", "day", "chip", "chip", "message"])
        self.assertEqual([i["label"] for i in timeline if i["kind"] == "day"], ["Yesterday", "Today"])
        chips = [i["text"] for i in timeline if i["kind"] == "chip"]
        self.assertEqual(chips, ["Quotation Q-1 created", "A person took over this chat"])

    def test_chip_matching_keeps_old_links_working(self):
        self.assertEqual(chat_view.active_chip(None, None), "all")
        self.assertEqual(chat_view.active_chip("unread", None), "unread")
        self.assertEqual(chat_view.active_chip("needs_you", None), "needs")
        self.assertEqual(chat_view.active_chip("ai", None), "ai")
        self.assertEqual(chat_view.active_chip(None, "closed"), "closed")
        self.assertEqual(chat_view.active_chip(None, "archived"), "archived")
        self.assertEqual(chat_view.active_chip("attention", None), "")  # old link: no chip lit, still works


# ------------------------------------------------------------------ routes
class _Workspace(_InboxTestCase):
    def _inbox(self, role="staff", rows=None, query="", counts=None, connection=None, total=None):
        counts = counts if counts is not None else {"total": 1, "archived": 0, "unread": 0}
        stack = [self._member(role), self._threads(rows=rows, total=total),
                 patch(f"{ROUTES}.customers_service.inbox_counts", return_value=counts)]
        if connection is not None:  # [] is a real answer: no channel at all
            stack.append(patch(f"{ROUTES}.customers_service.channel_summary", return_value=connection))
        for item in stack:
            item.start()
            self.addCleanup(item.stop)
        return self.client.get(f"/t/{TENANT_A}/inbox{query}")


class LandingTests(_Workspace):
    def test_single_business_lands_in_chats(self):
        with patch("saas.tenant_membership.list_my_active_tenants",
                   return_value=[{"tenant_id": TENANT_A, "role": "owner"}]):
            response = self.client.get("/t/")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith(f"/t/{TENANT_A}/inbox"))

    def test_several_businesses_get_the_picker_then_chats_and_the_last_one_is_remembered(self):
        other = str(uuid.uuid4())
        memberships = [{"tenant_id": TENANT_A, "role": "owner"}, {"tenant_id": other, "role": "staff"}]
        with patch("saas.tenant_membership.list_my_active_tenants", return_value=memberships), patch(
                "platform_admin.routes.tenant_auth._with_business_names",
                return_value=[{**m, "name": "Shop", "status": "active"} for m in memberships]):
            picker = self.client.get("/t/")
        self.assertEqual(picker.status_code, 200)
        self.assertIn(other, picker.get_data(as_text=True))
        with self.client.session_transaction() as session:
            session["csrf_token"] = "tok"
        with patch("saas.tenant_membership.membership_for", return_value={"role": "owner"}):
            chosen = self.client.post("/t/select", data={"tenant_id": TENANT_A, "csrf_token": "tok"})
        self.assertTrue(chosen.headers["Location"].endswith(f"/t/{TENANT_A}/inbox"))
        # Next visit to /t/ in the same session skips the picker (the membership is re-checked).
        with patch("saas.tenant_membership.list_my_active_tenants", return_value=memberships):
            again = self.client.get("/t/")
        self.assertTrue(again.headers["Location"].endswith(f"/t/{TENANT_A}/inbox"))
        # ...but a remembered business the user no longer belongs to is never used.
        with patch("saas.tenant_membership.list_my_active_tenants", return_value=memberships[1:] * 2):
            revoked = self.client.get("/t/")
        self.assertEqual(revoked.status_code, 200)

    def test_every_old_url_keeps_working(self):
        rules = {rule.rule for rule in self.app.url_map.iter_rules()}
        for suffix in ("", "catalogue", "enquiries", "enquiries/<uuid:customer_id>", "quotations", "handovers",
                       "settings", "bot-quality", "whatsapp", "templates", "automations", "broadcasts", "inbox",
                       "inbox/<uuid:conversation_id>", "inbox/updates"):
            self.assertIn(f"/t/<uuid:tenant_id>/{suffix}", rules, suffix)
        # Overview is still its own page (it is called "Insights" in the new menu) and keeps the old URL.
        self.assertEqual(self.app.url_map.bind("x").match(f"/t/{TENANT_A}/")[0], "tenant_dashboard.tenant_home")
        # A non-chat page renders inside the new shell: rail + page area, never more than a tap from Chats.
        with self._member("owner"), patch(f"{ROUTES}.catalogue_service.list_catalogue", return_value=[]), patch(
                f"{ROUTES}.tenants_service.get_profile", return_value={"tenant": {"name": "Shop"}, "settings": {}}):
            page = self.client.get(f"/t/{TENANT_A}/catalogue").get_data(as_text=True)
        self.assertIn('<nav class="rail"', page)
        self.assertIn('class="tabbar"', page)
        self.assertIn(f'href="/t/{TENANT_A}/inbox"', page)
        self.assertNotIn("chats-page", page)


class ShellTests(_Workspace):
    def _rail(self, body):
        return body[body.index('<nav class="rail"'):body.index("</nav>", body.index('<nav class="rail"'))]

    def test_rail_items_for_owner_and_staff(self):
        owner = self._rail(self._inbox("owner").get_data(as_text=True))
        labels = re.findall(r'class="rail-label">([^<]+)<', owner)
        self.assertEqual(labels, ["Chats", "Customers", "Promote", "More"])
        with self._member("staff"):
            staff_body = self.client.get(f"/t/{TENANT_A}/inbox").get_data(as_text=True)
        self.assertEqual(re.findall(r'class="rail-label">([^<]+)<', self._rail(staff_body)),
                         ["Chats", "Customers", "More"])
        self.assertNotIn(f"/t/{TENANT_A}/promotions", self._rail(staff_body))
        self.assertIn("user-menu", self._rail(staff_body))  # business avatar + user menu at the bottom

    def test_more_panel_groups_everything_else_and_owner_items_stay_owner_only(self):
        body = self._inbox("owner").get_data(as_text=True)
        panel = body[body.index('<aside class="sidebar more-panel"'):body.index("</aside>")]
        labels = re.findall(r"<span>([^<]+)</span></a>", panel)
        # Exactly the requested order; Chats is on the rail/tab bar and not repeated here.
        labels = [label for label in labels if label != "Switch business"]
        self.assertEqual(labels, ["Catalogue", "Quotations", "Customers",
                                  "Run a promotion", "Insights", "WhatsApp connection", "Settings"])
        with self._member("staff"):
            staff = self.client.get(f"/t/{TENANT_A}/inbox").get_data(as_text=True)
        staff_panel = staff[staff.index('<aside class="sidebar more-panel"'):staff.index("</aside>")]
        for suffix in ("/promotions", "/broadcasts", "/templates", "/automations", "/bot-quality",
                       "/whatsapp", "/settings"):
            self.assertNotIn(f'/t/{TENANT_A}{suffix}"', staff_panel)
            self.assertNotIn(f'/t/{TENANT_A}{suffix}"', staff)
        for suffix in ("/promotions", "/whatsapp", "/settings"):  # and the server still refuses
            with self._member("staff"):
                self.assertEqual(self.client.get(f"/t/{TENANT_A}{suffix}").status_code, 403, suffix)

    def test_bookings_off_means_no_bookings_ui_anywhere_in_the_shell(self):
        body = self._inbox("owner").get_data(as_text=True)
        self.assertNotIn("/bookings", body)
        self.assertNotIn("Bookings", body)

    def test_bookings_on_adds_bookings_to_the_rail_and_the_phone_tabs(self):
        for model, third in (("appointments", "Bookings"), ("services", "Bookings")):
            state = {"visible": True, "model": model}
            with patch(f"{ROUTES}._bookings_state", return_value=state):
                body = self._inbox("owner").get_data(as_text=True)
            self.assertIn(f"/t/{TENANT_A}/bookings", self._rail(body))
            tabs = body[body.index('<nav class="tabbar"'):body.index("</nav>", body.index('<nav class="tabbar"'))]
            self.assertEqual(re.findall(r"<span>([^<]+)</span>", tabs)[:4], ["Chats", third, "Customers", "More"])
            self.client = self.app.test_client()
            with self.client.session_transaction() as session:
                session["t_user_id"] = str(uuid.uuid4())
                session["t_exp"] = 2**40

    def test_phone_tab_bar_has_chats_and_an_unread_badge(self):
        body = self._inbox("staff", counts={"total": 3, "archived": 0, "unread": 3},
                           rows=[_thread(unread_count=2)]).get_data(as_text=True)
        tabs = body[body.index('<nav class="tabbar"'):body.index("</nav>", body.index('<nav class="tabbar"'))]
        self.assertEqual(re.findall(r"<span>([^<]+)</span>", tabs)[:4], ["Chats", "Catalogue", "Customers", "More"])
        self.assertIn("data-unread-badge", tabs)
        self.assertRegex(body, r'data-unread="3"')

    def test_pwa_hooks_survive(self):
        body = self._inbox().get_data(as_text=True)
        for marker in ('rel="manifest"', 'name="theme-color"', 'data-sw="/sw.js"', 'id="update-banner"', "shell.js"):
            self.assertIn(marker, body)


class ListTests(_Workspace):
    def test_rows_show_name_masked_number_preview_time_unread_and_a_labelled_status(self):
        rows = [
            _thread(customer_name="Amina Test", unread_count=3, preview_text="Is it ready?"),
            _thread(id=str(uuid.uuid4()), customer_name=None, wa_id="254700000011", ai_mode="human"),
            _thread(id=str(uuid.uuid4()), customer_name="Zed", needs_attention=True),
        ]
        body = self._inbox(rows=rows).get_data(as_text=True)
        self.assertIn("Amina Test", body)
        self.assertIn("Is it ready?", body)
        self.assertNotIn("254700000011", body)  # the list never shows a full number
        self.assertIn("2547****011", body)
        self.assertIn("Samma AI replying", body)
        self.assertIn("You&#39;re handling", body.replace("You’re", "You&#39;re").replace("You&rsquo;re", "You&#39;re"))
        self.assertIn("</span>Needs you</span>", body)
        self.assertRegex(body, r'unread-badge">3<span class="sr-only"> unread messages')
        self.assertIn('role="search"', body)
        self.assertIn('aria-label="Filter chats"', body)

    def test_filter_chips_replace_the_dropdowns(self):
        body = self._inbox().get_data(as_text=True)
        for label in ("All", "Unread", "Needs you", "Samma AI", "Closed"):
            self.assertRegex(body, rf'class="chip[^"]*"[^>]*>{label}')
        self.assertNotIn("<select", body)
        for query in ("?view=unread", "?view=needs_you", "?view=ai", "?status=closed", "?status=archived", "?view=attention"):
            self.assertEqual(self.client.get(f"/t/{TENANT_A}/inbox{query}").status_code, 200, query)

    def test_archived_row_only_when_archived_chats_exist(self):
        with_archive = self._inbox(counts={"total": 5, "archived": 2, "unread": 0}).get_data(as_text=True)
        self.assertIn("archived-row", with_archive)
        self.assertIn("status=archived", with_archive)

    def test_inbox_threads_hides_archived_by_default_but_not_for_the_archived_chip(self):
        with self._member(), patch(f"{ROUTES}.customers_service.inbox_threads", return_value=([], 0)) as lookup, patch(
                f"{ROUTES}.customers_service.inbox_counts", return_value={"total": 2, "archived": 1, "unread": 0}):
            self.client.get(f"/t/{TENANT_A}/inbox")
            self.assertTrue(lookup.call_args.kwargs["exclude_archived"])
            self.client.get(f"/t/{TENANT_A}/inbox?status=archived")
            self.assertEqual(lookup.call_args.kwargs["status"], "archived")


class EmptyStateTests(_Workspace):
    NOT_CONNECTED = []

    def _empty(self, role, connection, query=""):
        return self._inbox(role, rows=[], total=0, query=query, connection=connection,
                           counts={"total": 0, "archived": 0, "unread": 0}).get_data(as_text=True)

    def test_no_messages_not_connected_owner_sees_the_connect_action(self):
        body = self._empty("owner", self.NOT_CONNECTED)
        self.assertEqual(body.count("No messages yet</h2>"), 2)  # list column AND conversation pane
        self.assertIn("Connect your WhatsApp number to start receiving messages", body)
        self.assertIn(f"/t/{TENANT_A}/whatsapp", body)
        self.assertNotIn("Ask the owner to connect WhatsApp", body)

    def test_no_messages_not_connected_staff_is_told_to_ask_the_owner(self):
        body = self._empty("staff", self.NOT_CONNECTED)
        self.assertIn("Connect your WhatsApp number to start receiving messages", body)
        self.assertIn("Ask the owner to connect WhatsApp", body)
        self.assertNotIn(f'href="/t/{TENANT_A}/whatsapp"', body.split('<aside class="sidebar more-panel"')[0].split('<main')[-1])
        self.assertNotIn("Connect WhatsApp</a>", body)

    def test_no_messages_connected_shows_the_number_with_copy_and_a_wa_me_link(self):
        connected = [{"status": "active", "display_phone_number": "+254 700 000 011"}]
        for role in ("owner", "staff"):
            body = self._empty(role, connected)
            self.assertIn("When customers message your number, their messages appear here", body)
            self.assertIn("+254 700 000 011", body)
            self.assertIn('data-copy="+254 700 000 011"', body)
            self.assertIn('href="https://wa.me/254700000011"', body)
            self.assertIn("send a test message", body)
            self.assertNotIn("Connect your WhatsApp number", body)

    def test_unknown_connection_state_never_claims_not_connected(self):
        with patch(f"{ROUTES}.customers_service.channel_summary", side_effect=RuntimeError("db down")):
            body = self._inbox("owner", rows=[], total=0, counts={"total": 0, "archived": 0, "unread": 0}).get_data(as_text=True)
        self.assertIn("No messages yet", body)
        self.assertNotIn("Connect your WhatsApp number", body)

    def test_unread_filter_with_no_results(self):
        body = self._inbox(rows=[], total=0, query="?view=unread").get_data(as_text=True)
        self.assertIn("No unread messages", body)
        self.assertNotIn("No messages yet", body)

    def test_needs_you_filter_with_no_results(self):
        body = self._inbox(rows=[], total=0, query="?view=needs_you").get_data(as_text=True)
        self.assertIn("Nobody needs you right now", body)

    def test_search_with_no_results_quotes_the_search_and_escapes_it(self):
        body = self._inbox(rows=[], total=0, query="?q=%3Cb%3Eglue%3C/b%3E").get_data(as_text=True)
        self.assertIn("No messages match", body)
        self.assertIn("&lt;b&gt;glue&lt;/b&gt;", body)
        self.assertNotIn("<b>glue</b>", body)

    def test_no_chat_selected_shows_the_branded_placeholder(self):
        body = self._inbox().get_data(as_text=True)
        self.assertIn("Select a chat to start", body)

    def test_database_down_is_the_calm_error_not_a_blank_page(self):
        from platform_admin.services.validation import ServiceError

        with self._member(), patch(f"{ROUTES}.customers_service.inbox_threads",
                                   side_effect=ServiceError("The database is temporarily unavailable.", 503)):
            response = self.client.get(f"/t/{TENANT_A}/inbox")
        self.assertEqual(response.status_code, 503)
        self.assertIn("temporarily unavailable", response.get_data(as_text=True))

    def test_an_ended_session_is_sent_to_login_and_the_page_has_a_session_banner(self):
        body = self._inbox().get_data(as_text=True)
        self.assertIn('id="session-ended"', body)
        with self.client.session_transaction() as session:
            session.pop("t_user_id")
        for path in (f"/t/{TENANT_A}/inbox", f"/t/{TENANT_A}/inbox/updates"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 302)
            self.assertTrue(response.headers["Location"].endswith("/t/login"))


class ConversationTests(_Workspace):
    def _open(self, messages=None, mode="ai_active", window=None, sending=True, needs_attention=False):
        app = create_app(Settings(secret_key="s" * 40, cookie_secure=False, whatsapp_send_enabled=sending),
                         authenticator=_AcceptAll())
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session["t_user_id"] = str(uuid.uuid4())
            session["t_email"] = "member@example.test"
            session["t_exp"] = 2**40
        conversation = {"id": CONV_A, "tenant_id": TENANT_A, "customer_id": str(uuid.uuid4()),
                        "channel_id": str(uuid.uuid4()), "status": "open", "assigned_to": None,
                        "ai_mode": mode, "needs_attention": needs_attention, "created_at": NOW}
        customer = {"id": conversation["customer_id"], "name": "Amina Test", "wa_id": "254700000011",
                    "phone_normalized": "254700000011", "email": None, "last_interaction_at": NOW}
        window = window if window is not None else {"open": True}
        # The route labels days against the real clock, so the records must be dated "now", not a fixed day.
        now = datetime.now(timezone.utc)
        patches = [
            self._member(),
            patch(f"{ROUTES}.customers_service.inbox_threads", return_value=([_thread(id=CONV_A, unread_count=2)], 1)),
            patch(f"{ROUTES}.customers_service.inbox_counts", return_value={"total": 1, "archived": 0, "unread": 1}),
            patch(f"{ROUTES}.customers_service.get_conversation", return_value=conversation),
            patch(f"{ROUTES}.customers_service.get_customer", return_value=customer),
            patch(f"{ROUTES}.customers_service.latest_messages", return_value=(messages or [], None)),
            patch(f"{ROUTES}.customers_service.conversation_events", return_value=[]),
            patch(f"{ROUTES}.customers_service.recent_records", return_value={
                "orders": [{"id": "o1", "order_number": "ORD-1", "status": "confirmed", "total": 1500, "currency": "KES", "created_at": now}],
                "quotations": [{"id": str(uuid.uuid4()), "quotation_number": "Q-7", "status": "issued", "total": 900, "currency": "KES", "created_at": now}]}),
            patch(f"{ROUTES}.identity_service.load_identifiers", return_value={"phone": "2547****011", "bsuid": None, "linked_at": None}),
            patch(f"{ROUTES}.templates_service.window_state", return_value=window),
            patch(f"{ROUTES}.templates_service.consent_state", return_value={"UTILITY": "granted", "MARKETING": None}),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        return self.client.get(f"/t/{TENANT_A}/inbox/{CONV_A}").get_data(as_text=True)

    def test_composer_is_shown_inside_the_24_hour_window(self):
        body = self._open(window={"open": True})
        self.assertIn('<form class="composer" method="post"', body)
        self.assertIn(f"/inbox/{CONV_A}/reply", body)
        self.assertIn('name="csrf_token"', body.split('class="composer"')[1])
        self.assertIn("Enter sends", body)
        self.assertIn('id="composer-zone" data-kind="form"', body)
        self.assertIn('id="archived-slot"', body)
        self.assertIn('id="thread-list"', body)
        self.assertNotIn("window-bar", body.split('<div class="composer-zone"')[1].split("</div>")[0])

    def test_composer_is_replaced_by_the_template_bar_when_the_window_is_closed(self):
        body = self._open(window={"open": False})
        zone = body.split('<div class="composer-zone"')[1].split("</aside>")[0]
        self.assertIn("This chat is older than 24 hours.", zone)
        self.assertIn('id="composer-zone" data-kind="window"', body)
        self.assertIn("Send an approved template", zone)
        self.assertIn(f"/t/{TENANT_A}/inbox/{CONV_A}/template", zone)
        self.assertNotIn("<textarea", zone)

    def test_header_status_and_controls_for_ai_replying(self):
        body = self._open(mode="ai_active")
        self.assertIn("Samma AI is replying", body)
        self.assertIn('name="mode" value="human"', body)
        self.assertIn("Take over</button>", body)
        self.assertNotIn('name="mode" value="ai_active"', body)

    def test_header_status_and_resume_confirmation_for_a_person_handling(self):
        body = self._open(mode="human")
        self.assertIn("handling this", body)
        self.assertIn('name="mode" value="ai_active"', body)
        self.assertIn('name="confirm" value="yes"', body)
        self.assertIn("Resume Samma AI</button>", body)

    def test_needs_attention_flag_and_banner(self):
        # T1104: the flag alone stores no reason, so a flag nothing else explains says so neutrally
        # (it used to claim "Customer asked for a person" for every flag, even a new order).
        body = self._open(mode="paused", needs_attention=True)
        self.assertIn("Needs your attention", body)
        self.assertNotIn("Customer asked for a person", body)
        self.assertIn('name="value" value="0"', body)  # the flag is already on: the button clears it
        self.assertIn("Remove from Needs you", body)

    def test_card_says_why_the_customer_was_passed_on(self):
        # T1104: one card per open item (services/attention.py) replaces the single orange banner; a name
        # from the catalogue or the customer is escaped.
        item = {"kind": "part", "label": "Part not available", "key": "part:r1", "at": None,
                "text": "Looking for: <b>Wedding cake</b> (not available)", "request_id": str(uuid.uuid4()),
                "actions": ("reply", "handled"), "quotation_id": None, "reason": ""}
        with patch(f"{ROUTES}.attention_service.for_conversations", return_value={CONV_A: [item]}):
            body = self._open(mode="paused", needs_attention=True)
        self.assertIn("Looking for: &lt;b&gt;Wedding cake&lt;/b&gt; (not available)", body)
        self.assertIn("Mark handled", body)
        self.assertNotIn("<b>Wedding cake</b>", body)

    def test_outgoing_bubbles_show_sender_tags_and_delivery_state_and_failure_reason(self):
        messages = [
            _message(direction="inbound", sender_type="customer", body_text="hi"),
            _message(direction="outbound", sender_type="assistant", body_text="a1", provider_message_id="w1", delivery_status="read"),
            _message(direction="outbound", sender_type="staff", body_text="s1", provider_message_id="w2", delivery_status="delivered"),
            _message(direction="outbound", sender_type="system", body_text="rem", provider_message_id="w3"),
            _message(direction="outbound", sender_type="staff", body_text="bad", delivery_status="failed", error_message="Outside the allowed window"),
        ]
        body = self._open(messages=messages)
        log = body.split('id="msg-log"')[1].split('id="new-msgs"')[0]
        for expected in ("Samma AI", "Staff", "Automation", "Read", "Delivered", "Sent", "Failed to send",
                         "Outside the allowed window", 'class="bubble-row in"', 'class="bubble-row out"', "Today"):
            self.assertIn(expected, log)
        self.assertIn('role="log"', body)
        self.assertIn('aria-live="polite"', body)

    def test_info_panel_is_read_only_masked_and_links_to_records(self):
        body = self._open()
        panel = body.split('id="info-panel"')[1]
        self.assertIn("2547****011", panel)
        self.assertNotIn("254700000011", panel)
        self.assertIn("Service messages", panel)
        self.assertIn("Granted", panel)
        self.assertIn("ORD-1", panel)
        self.assertIn("Q-7", panel)
        self.assertIn("/quotations/", panel)
        self.assertNotIn("<form", panel)
        self.assertRegex(body, r'id="info-panel"[^>]*hidden>')  # closed until asked for

    def test_opening_a_chat_clears_its_badge_on_screen_only(self):
        body = self._open()
        row = body.split('data-thread-id="' + CONV_A + '"')[1].split("</li>")[0]
        self.assertNotIn("unread-badge", row)

    def test_unavailable_extras_never_block_the_chat(self):
        body = self._open()
        with patch(f"{ROUTES}.customers_service.recent_records", side_effect=RuntimeError("x")), patch(
                f"{ROUTES}.templates_service.consent_state", side_effect=RuntimeError("x")), patch(
                f"{ROUTES}.customers_service.conversation_events", side_effect=RuntimeError("x")), patch(
                f"{ROUTES}.identity_service.load_identifiers", side_effect=RuntimeError("x")):
            response = self.client.get(f"/t/{TENANT_A}/inbox/{CONV_A}")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Samma AI is replying", response.get_data(as_text=True))
        self.assertIn("Samma AI is replying", body)

    def test_cross_tenant_conversation_is_a_404(self):
        with self._member(), patch(f"{ROUTES}.customers_service.inbox_threads", return_value=([], 0)), patch(
                f"{ROUTES}.customers_service.get_conversation", return_value=None):
            self.assertEqual(self.client.get(f"/t/{TENANT_A}/inbox/{CONV_A}").status_code, 404)


class UpdatesEndpointTests(_Workspace):
    def test_marker_only_and_not_cacheable(self):
        with self._member(), patch(f"{ROUTES}.customers_service.inbox_signature", return_value="sig9") as sig:
            response = self.client.get(f"/t/{TENANT_A}/inbox/updates?c={CONV_A}")
        self.assertEqual(response.json, {"signature": "sig9"})
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(sig.call_args.args[2], CONV_A)

    def test_page_polls_that_endpoint_every_three_seconds_and_pauses_when_hidden(self):
        script = (STATIC / "inbox.js").read_text(encoding="utf-8")
        self.assertIn("INTERVAL = 3000", script)
        self.assertIn("document.hidden", script)
        self.assertIn("visibilitychange", script)
        body = self._inbox().get_data(as_text=True)
        self.assertIn(f"/t/{TENANT_A}/inbox/updates", body)
        self.assertIn('role="alert"', body)  # "your session ended" banner exists for the stop case



class LiveRefreshRegionTests(_Workspace):
    """Structural regions that can change kind must be swapped whole, not by innerHTML."""

    def test_script_replaces_whole_regions(self):
        script = (STATIC / "inbox.js").read_text(encoding="utf-8")
        for needle in ('"thread-list"', '"archived-slot"', '"conv-placeholder"', '"composer-zone"',
                       "replaceWith", 'getAttribute("data-kind")'):
            self.assertIn(needle, script)
        # An open composer is kept (typing is never lost); only a different kind is replaced.
        self.assertIn("data-kind", script)

# ------------------------------------------------------------------ constraints
def _chat_template_text() -> str:
    """The chat page and the region templates it shares with the live-refresh fragment (T1030)."""
    return "\n".join((TEMPLATES / "tenant" / name).read_text(encoding="utf-8")
                     for name in ("inbox.html", "_inbox_regions.html"))


class ConstraintTests(unittest.TestCase):
    #: Files that belong to the business chat workspace (rail, tab bar, chats, More).
    FILES = [STATIC / "inbox.css", STATIC / "inbox.js", STATIC / "app.css", STATIC / "shell.js",
             TEMPLATES / "_layout.html", TEMPLATES / "_nav.html", TEMPLATES / "_icons.html",
             TEMPLATES / "tenant" / "inbox.html"]

    def test_no_whatsapp_brand_colours_logo_or_wallpaper(self):
        banned_hex = ("25d366", "00a884", "075e54", "128c7e", "dcf8c6", "d9fdd3", "34b7f1", "ece5dd", "efeae2",
                      "202c33", "111b21", "7,94,84", "37,211,102")
        for path in [*self.FILES, *sorted((TEMPLATES).rglob("*.html")), *sorted(STATIC.glob("*.css"))]:
            text = path.read_text(encoding="utf-8").lower()
            for code in banned_hex:
                self.assertNotIn(code, text, f"{path.name} uses a WhatsApp brand colour #{code}")
            self.assertNotIn("i-whatsapp", text, path.name)
        # The chat workspace itself (not the admin Bot Playground, which has its own preview class).
        for path in (STATIC / "inbox.css", STATIC / "inbox.js", TEMPLATES / "tenant" / "inbox.html",
                     TEMPLATES / "_layout.html", TEMPLATES / "_nav.html", TEMPLATES / "_icons.html"):
            text = path.read_text(encoding="utf-8").lower()
            for word in ("wallpaper", "doodle", "chat-bg", "whatsapp-logo", "whatsapp.svg"):
                self.assertNotIn(word, text, f"{path.name} mentions {word}")
        icons = [p.name.lower() for p in (STATIC / "icons").iterdir()]
        self.assertFalse([name for name in icons if "whatsapp" in name or "wa-" in name])

    def test_csp_friendly_no_inline_script_style_cdn_or_framework(self):
        for path in [TEMPLATES / "tenant" / "inbox.html", TEMPLATES / "tenant" / "_inbox_regions.html",
                     TEMPLATES / "tenant" / "_inbox_fragment.html", TEMPLATES / "_layout.html", TEMPLATES / "_nav.html"]:
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"<script(?![^>]*\bsrc=)[^>]*>", path.name)  # no inline <script>
            self.assertNotRegex(text, r"<style\b", path.name)
            self.assertNotRegex(text, r'\sstyle="', path.name)
            self.assertNotRegex(text, r'\son(click|change|submit|load)=', path.name)
            self.assertNotRegex(text, r"https?://(?!wa\.me)", path.name)
        for name in ("inbox.js", "shell.js"):
            text = (STATIC / name).read_text(encoding="utf-8")
            self.assertNotRegex(text, r"(import\s+.*from|require\(|https?://)", name)
            self.assertNotIn("innerHTML = \"<", text)
            self.assertNotIn("eval(", text)
        self.assertLess((STATIC / "inbox.js").stat().st_size, 16_000)  # "keep JS small"

    def test_every_post_form_in_the_chat_template_carries_a_csrf_token(self):
        text = _chat_template_text()
        forms = re.findall(r'<form[^>]*method="post"[^>]*>(.*?)</form>', text, flags=re.S)
        self.assertGreaterEqual(len(forms), 5)
        for form in forms:
            self.assertIn("csrf_field()", form)

    def test_accessibility_hooks(self):
        text = _chat_template_text()
        for marker in ('aria-live="polite"', 'role="log"', 'aria-label="Chats"', 'aria-controls="info-panel"',
                       'aria-expanded="false"', 'aria-current', 'class="sr-only"'):
            self.assertIn(marker, text)
        css = (STATIC / "inbox.css").read_text(encoding="utf-8")
        self.assertIn("prefers-reduced-motion", css)
        self.assertIn("44px", css)  # tap targets

    def test_new_database_reads_are_select_only_and_no_ddl_was_added(self):
        import inspect

        from platform_admin.services import customers

        for function in (customers.inbox_counts, customers.conversation_events, customers.recent_records,
                         customers.channel_summary):
            source = inspect.getsource(function).lower()
            if function is customers.inbox_counts:  # T1026 r4: its statement is built by a helper
                source += inspect.getsource(customers._inbox_counts_sql).lower()
            for word in ("insert ", "update ", "delete ", "alter ", "create table", "drop ", "truncate"):
                self.assertNotIn(word, source, f"{function.__name__} must stay read-only")
            self.assertIn("app.current_tenant_id()", source)  # tenant-scoped on every read
        self.assertNotIn("create ", customers._UNREAD_COUNT_SQL.lower())


# ------------------------------------------------------------------ database (real RLS)
class ChatDatabaseTests(unittest.TestCase):
    """Unread, filters, counts and events against the real schema. SKIPPED without a test database."""

    @classmethod
    def setUpClass(cls):
        try:
            from saas_test_support import (
                TENANT_ONE_ID, TENANT_TWO_ID, app_backend_test_url, require_test_database_url,
            )
        except ImportError:
            from .saas_test_support import (  # type: ignore[no-redef]
                TENANT_ONE_ID, TENANT_TWO_ID, app_backend_test_url, require_test_database_url,
            )
        try:
            cls._migration_url = require_test_database_url()
        except Exception as error:  # noqa: BLE001
            raise unittest.SkipTest(str(error))
        cls.tenant_id, cls.other_tenant = TENANT_ONE_ID, TENANT_TWO_ID
        cls.settings = Settings(secret_key="s" * 40, cookie_secure=False, app_database_url=app_backend_test_url())

    def _conversation(self, name=None):
        from platform_admin.services import customers as customer_service
        from saas.tenant_context import tenant_transaction

        with tenant_transaction(self.tenant_id, self.settings.app_database_url) as cursor:
            cursor.execute("select id from public.tenant_channels where tenant_id = app.current_tenant_id() limit 1")
            channel_id = str(cursor.fetchone()[0])
        customer = customer_service.get_or_create_customer(
            self.settings, self.tenant_id, channel_id, f"+254700{uuid.uuid4().int % 10**6:06d}", name=name)
        conversation = customer_service.get_or_create_conversation(self.settings, self.tenant_id, customer["id"], channel_id)

        def _cleanup():
            import psycopg

            with psycopg.connect(self._migration_url) as conn, conn.cursor() as cursor:
                cursor.execute("delete from public.customers where id = %s and tenant_id = %s",
                               (str(customer["id"]), str(self.tenant_id)))

        self.addCleanup(_cleanup)
        return channel_id, str(conversation["id"])

    def _message(self, channel_id, conversation_id, direction, at, text="x"):
        from saas.tenant_context import tenant_transaction

        sender = "customer" if direction == "inbound" else "staff"
        with tenant_transaction(self.tenant_id, self.settings.app_database_url) as cursor:
            cursor.execute(
                "insert into public.messages (tenant_id, channel_id, conversation_id, direction, sender_type, "
                "message_type, body_text, received_at) values (app.current_tenant_id(), %s, %s, %s, %s, 'text', %s, %s)",
                (channel_id, conversation_id, direction, sender, text, at))

    def _threads(self, **kwargs):
        from platform_admin.services import customers as customer_service

        rows, _ = customer_service.inbox_threads(self.settings, self.tenant_id, page_size=100, **kwargs)
        return {str(r["id"]): r for r in rows}

    def test_unread_is_customer_messages_after_the_last_outbound_message(self):
        channel, waiting = self._conversation()
        _, answered = self._conversation()
        base = datetime.now(timezone.utc) - timedelta(hours=2)
        for index in range(3):
            self._message(channel, waiting, "inbound", base + timedelta(minutes=index))
        self._message(channel, answered, "inbound", base)
        self._message(channel, answered, "outbound", base + timedelta(minutes=1))
        self._message(channel, answered, "inbound", base + timedelta(minutes=2))
        rows = self._threads()
        self.assertEqual(rows[waiting]["unread_count"], 3)
        self.assertEqual(rows[answered]["unread_count"], 1)
        unread = self._threads(view="unread")
        self.assertIn(waiting, unread)
        self._message(channel, answered, "outbound", base + timedelta(minutes=3))
        self.assertEqual(self._threads()[answered]["unread_count"], 0)
        self.assertNotIn(answered, self._threads(view="unread"))

    def test_needs_you_covers_attention_and_human_handling_but_not_the_ai(self):
        from platform_admin.services import conversation_control

        _, ai = self._conversation()
        _, asked = self._conversation()
        _, human = self._conversation()
        conversation_control.request_human(self.settings, tenant_id=self.tenant_id, conversation_id=asked, source="test")
        conversation_control.set_mode(self.settings, actor_user_id=str(uuid.uuid4()), tenant_id=self.tenant_id,
                                      conversation_id=human, new_mode="human")
        needs = self._threads(view="needs_you")
        self.assertIn(asked, needs)
        self.assertIn(human, needs)
        self.assertNotIn(ai, needs)
        self.assertIn(ai, self._threads(view="ai"))
        self.assertNotIn(human, self._threads(view="ai"))

    def test_archived_chats_are_hidden_by_default_and_counted(self):
        from platform_admin.services import customers as customer_service
        import psycopg

        _, kept = self._conversation()
        _, archived = self._conversation()
        with psycopg.connect(self._migration_url) as conn, conn.cursor() as cursor:
            cursor.execute("update public.conversations set status = 'archived' where id = %s", (archived,))
        self.assertNotIn(archived, self._threads(exclude_archived=True))
        self.assertIn(kept, self._threads(exclude_archived=True))
        self.assertIn(archived, self._threads(status="archived", exclude_archived=True))
        self.assertIn(archived, self._threads())  # the old behaviour (no flag) is unchanged
        counts = customer_service.inbox_counts(self.settings, self.tenant_id)
        self.assertGreaterEqual(counts["archived"], 1)
        self.assertGreaterEqual(counts["total"], counts["archived"] + 1)

    def test_counts_and_unread_total_follow_the_same_rule(self):
        from platform_admin.services import customers as customer_service

        before = customer_service.inbox_counts(self.settings, self.tenant_id)["unread"]
        channel, conversation = self._conversation()
        self._message(channel, conversation, "inbound", datetime.now(timezone.utc) - timedelta(minutes=5))
        self.assertEqual(customer_service.inbox_counts(self.settings, self.tenant_id)["unread"], before + 1)

    def test_events_are_tenant_scoped_and_oldest_first(self):
        from platform_admin.services import conversation_control, customers as customer_service

        _, conversation = self._conversation()
        conversation_control.set_mode(self.settings, actor_user_id=str(uuid.uuid4()), tenant_id=self.tenant_id,
                                      conversation_id=conversation, new_mode="human")
        conversation_control.set_mode(self.settings, actor_user_id=str(uuid.uuid4()), tenant_id=self.tenant_id,
                                      conversation_id=conversation, new_mode="ai_active")
        events = customer_service.conversation_events(self.settings, self.tenant_id, conversation)
        self.assertEqual([e["event_type"] for e in events], ["human_takeover", "ai_resumed"])
        self.assertEqual(customer_service.conversation_events(self.settings, self.other_tenant, conversation), [])

    def test_channel_summary_is_tenant_scoped_and_has_no_credentials(self):
        from platform_admin.services import customers as customer_service

        rows = customer_service.channel_summary(self.settings, self.tenant_id)
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(set(row), {"status", "display_phone_number"})

    def test_recent_records_never_cross_tenants_and_never_raise(self):
        from platform_admin.services import customers as customer_service

        self.assertEqual(customer_service.recent_records(self.settings, self.tenant_id, "254700000099"),
                         {"orders": [], "quotations": []})
        self.assertEqual(customer_service.recent_records(self.settings, self.other_tenant, "254700000099"),
                         {"orders": [], "quotations": []})


if __name__ == "__main__":
    unittest.main()
