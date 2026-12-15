"""WhatsApp chat-export upload parser (T1039, part 1)."""

from __future__ import annotations

import io
import secrets as _secrets
import time as _time
import unittest
import zipfile
from datetime import datetime, timedelta, timezone

from saas import chat_export as ce
from saas.chat_export import ChatExportError, parse_uploads

EAT = timezone(timedelta(hours=3))


def parse(text, name="WhatsApp Chat with Fake Customer.txt", **kw):
    return parse_uploads([(name, text.encode("utf-8"))], **kw)


def make_zip(members, compression=zipfile.ZIP_DEFLATED):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        for name, data in members:
            zf.writestr(name, data)
    return buf.getvalue()


ANDROID_24 = (
    "03/11/2025, 08:00 - Messages and calls are end-to-end encrypted. No one outside of this chat, "
    "not even WhatsApp, can read or listen to them.\n"
    "03/11/2025, 09:00 - Fake Customer: Hi, how much is a cake?\n"
    "03/11/2025, 09:02 - Biz Shop: A 2kg cake is KES 3,200\n"
    "13/11/2025, 18:30 - Fake Customer: thanks\n"
)


class LineFormats(unittest.TestCase):
    def test_android_24_hour(self):
        r = parse(ANDROID_24, business_name="Biz Shop")
        self.assertEqual((r.chats, r.skipped, r.date_order), (1, [], "dmy"))
        kinds = [(m.sender, m.kind, m.text) for m in r.messages]
        self.assertEqual(kinds, [("system", "system", ""), ("customer", "text", "Hi, how much is a cake?"),
                                 ("business", "text", "A 2kg cake is KES 3,200"),
                                 ("customer", "text", "thanks")])
        self.assertEqual(r.messages[1].sent_at, datetime(2025, 11, 3, 9, 0, tzinfo=EAT))
        self.assertEqual(r.messages[1].sent_at.utcoffset(), timedelta(hours=3))

    def test_android_12_hour_with_am_pm_and_narrow_no_break_space(self):
        text = ("13/11/2025, 9:05 am - Fake Customer: morning\n"
                "13/11/2025, 12:00 pm - Biz Shop: noon\n"
                "13/11/2025, 12:30 AM - Fake Customer: just after midnight\n"
                "13/11/2025, 11:59\u202fPM - Biz Shop: late\n")
        r = parse(text, business_name="Biz Shop")
        self.assertEqual([m.sent_at.hour * 60 + m.sent_at.minute for m in r.messages],
                         [9 * 60 + 5, 12 * 60, 30, 23 * 60 + 59])

    def test_iphone_12_hour_with_seconds_and_lrm_marks(self):
        text = ("\u200e[13/11/2025, 2:05:30 PM] Fake Customer: hello\n"
                "[13/11/2025, 2:06:45\u202fPM] Biz Shop: \u200ehi there\n"
                "[13/11/2025, 12:00:00 AM] Fake Customer: night owl\n")
        r = parse(text, business_name="Biz Shop")
        self.assertEqual(r.chats, 1)
        self.assertEqual([m.sent_at.strftime("%H:%M:%S") for m in r.messages],
                         ["14:05:30", "14:06:45", "00:00:00"])
        self.assertEqual(r.messages[1].text, "hi there")

    def test_iphone_24_hour_two_digit_year_dots_and_dashes(self):
        for sep in ("/", ".", "-"):
            text = f"[13{sep}11{sep}25, 14:05:30] Fake Customer: hi\n[13{sep}11{sep}25, 14:06:00] Biz Shop: hey\n"
            r = parse(text, business_name="Biz Shop")
            self.assertEqual(r.messages[0].sent_at, datetime(2025, 11, 13, 14, 5, 30, tzinfo=EAT), sep)

    def test_other_timezone_is_applied(self):
        r = parse(ANDROID_24, business_name="Biz Shop", timezone="UTC")
        self.assertEqual(r.messages[1].sent_at.utcoffset(), timedelta(0))

    def test_multi_line_messages_stay_one_message(self):
        text = ("03/11/2025, 09:00 - Fake Customer: line one\nline two\n\nline four\n"
                "03/11/2025, 09:05 - Biz Shop: ok\n")
        r = parse(text, business_name="Biz Shop")
        self.assertEqual(len(r.messages), 2)
        self.assertEqual(r.messages[0].text, "line one\nline two\n\nline four")

    def test_a_line_that_only_looks_like_a_date_inside_a_message_is_not_a_new_message(self):
        text = ("03/11/2025, 09:00 - Fake Customer: I will come on\n13 Nov, 10:00 - maybe\n"
                "03/11/2025, 09:05 - Biz Shop: ok\n")
        self.assertEqual(len(parse(text, business_name="Biz Shop").messages), 2)

    def test_system_lines_have_no_sender_and_are_kind_system(self):
        text = ("03/11/2025, 08:00 - Messages and calls are end-to-end encrypted.\n"
                "03/11/2025, 08:01 - Fake Customer changed their phone number to a new number.\n"
                "03/11/2025, 08:02 - You blocked this contact\n"
                "[03/11/2025, 8:03:00 AM] Biz Shop: \u200eMessages and calls are end-to-end encrypted.\n"
                "03/11/2025, 09:00 - Fake Customer: hi\n"
                "03/11/2025, 09:01 - Biz Shop: hello\n")
        r = parse(text, business_name="Biz Shop")
        self.assertEqual([m.kind for m in r.messages], ["system"] * 4 + ["text", "text"])
        self.assertEqual({m.sender for m in r.messages[:4]}, {"system"})

    def test_media_deleted_and_missed_call_markers(self):
        text = ("03/11/2025, 09:00 - Fake Customer: <Media omitted>\n"
                "03/11/2025, 09:01 - Biz Shop: image omitted\n"
                "03/11/2025, 09:02 - Fake Customer: This message was deleted\n"
                "03/11/2025, 09:03 - Biz Shop: You deleted this message\n"
                "03/11/2025, 09:04 - Missed voice call\n"
                "[03/11/2025, 9:05:00 AM] Fake Customer: \u200eMissed video call\n"
                "03/11/2025, 09:06 - Fake Customer: IMG-2025.jpg (file attached)\n"
                "03/11/2025, 09:07 - Fake Customer: <attached: 00001-PHOTO.jpg>\n")
        r = parse(text, business_name="Biz Shop")
        self.assertEqual([(m.sender, m.kind) for m in r.messages],
                         [("customer", "media"), ("business", "media"), ("customer", "deleted"),
                          ("business", "deleted"), ("customer", "missed_call"),
                          ("customer", "missed_call"), ("customer", "media"), ("customer", "media")])
        self.assertTrue(all(m.text == "" for m in r.messages if m.kind != "text"))

    def test_a_colon_in_the_text_is_part_of_the_text(self):
        r = parse("03/11/2025, 09:00 - Fake Customer: ratio 1:2 or 3: ok\n03/11/2025, 09:01 - Biz Shop: hi\n",
                  business_name="Biz Shop")
        self.assertEqual(r.messages[0].text, "ratio 1:2 or 3: ok")

    def test_utf8_bom_utf16_and_cp1252_files(self):
        for raw in (b"\xef\xbb\xbf" + ANDROID_24.encode(), ANDROID_24.encode("utf-16"),
                    ANDROID_24.replace("KES", "K\xe9S").encode("cp1252")):
            r = parse_uploads([("WhatsApp Chat with Fake Customer.txt", raw)], business_name="Biz Shop")
            self.assertEqual(r.chats, 1, raw[:8])


class DateOrder(unittest.TestCase):
    AMBIGUOUS = ("03/04/2025, 09:00 - Fake Customer: hi\n03/04/2025, 09:01 - Biz Shop: hello\n")

    def test_a_day_above_12_decides_dd_mm(self):
        r = parse(ANDROID_24, business_name="Biz Shop")
        self.assertEqual((r.date_order, r.date_order_detected), ("dmy", True))

    def test_a_second_number_above_12_decides_mm_dd(self):
        text = "11/13/2025, 09:00 - Fake Customer: hi\n11/13/2025, 09:01 - Biz Shop: hello\n"
        r = parse(text, business_name="Biz Shop")
        self.assertEqual((r.date_order, r.date_order_detected), ("mdy", True))
        self.assertEqual(r.messages[0].sent_at.date().isoformat(), "2025-11-13")

    def test_ambiguous_dates_default_to_dd_mm_and_warn(self):
        r = parse(self.AMBIGUOUS, business_name="Biz Shop")
        self.assertEqual((r.date_order, r.date_order_detected), ("dmy", False))
        self.assertEqual(r.messages[0].sent_at.date().isoformat(), "2025-04-03")
        self.assertTrue(any("dd/mm was assumed" in w for w in r.warnings))

    def test_override_wins_over_the_default(self):
        r = parse(self.AMBIGUOUS, business_name="Biz Shop", date_order="mdy")
        self.assertEqual(r.messages[0].sent_at.date().isoformat(), "2025-03-04")
        self.assertEqual(r.warnings, [])

    def test_an_override_that_cannot_be_right_skips_the_file_instead_of_failing(self):
        r = parse(ANDROID_24, business_name="Biz Shop", date_order="mdy")
        self.assertEqual(r.chats, 0)
        self.assertIn("dates do not fit", r.skipped[0]["reason"])

    def test_an_ambiguous_file_follows_the_decisive_ones_in_the_same_upload(self):
        files = [("WhatsApp Chat with Fake A.txt", ANDROID_24.encode()),
                 ("WhatsApp Chat with Fake B.txt", self.AMBIGUOUS.replace("Fake Customer", "Fake B").encode()),
                 ("WhatsApp Chat with Fake C.txt", b"11/13/2025, 09:00 - Fake C: hi\n11/13/2025, 09:01 - Biz Shop: hello\n")]
        r = parse_uploads(files, business_name="Biz Shop")
        # one dd/mm and one mm/dd vote -> tie; the first decisive vote wins, and the odd one out is skipped
        self.assertEqual(r.chats + len(r.skipped), 3)
        self.assertEqual(r.date_order, "dmy")

    def test_contradictory_dates_in_one_file_skip_it(self):
        text = "13/11/2025, 09:00 - Fake Customer: hi\n11/13/2025, 09:01 - Biz Shop: hello\n"
        r = parse(text, business_name="Biz Shop")
        self.assertEqual(r.chats, 0)
        self.assertIn("inconsistent", r.skipped[0]["reason"])

    def test_bad_override_value_is_an_error(self):
        with self.assertRaises(ChatExportError):
            parse(ANDROID_24, date_order="ymd")


class BusinessDetection(unittest.TestCase):
    def chats(self, n, business="Biz Shop"):
        out = []
        for i in range(n):
            out.append((f"WhatsApp Chat with Fake C{i}.txt",
                        (f"03/11/2025, 09:00 - Fake C{i}: hi\n03/11/2025, 09:01 - {business}: hello\n"
                         f"13/11/2025, 09:00 - Fake C{i}: bye\n").encode()))
        return out

    def test_the_name_in_most_chats_is_the_business(self):
        r = parse_uploads(self.chats(4))
        self.assertEqual((r.chats, r.business_name), (4, "Biz Shop"))
        self.assertEqual({m.sender for m in r.messages}, {"customer", "business"})

    def test_a_single_chat_uses_the_file_name_hint(self):
        r = parse_uploads(self.chats(1))
        self.assertEqual((r.chats, r.business_name), (1, "Biz Shop"))

    def test_override_names_the_business_case_insensitively(self):
        r = parse_uploads(self.chats(1, "Biz Shop"), business_name="  biz SHOP ")
        self.assertEqual(r.chats, 1)
        self.assertEqual([m.sender for m in r.messages], ["customer", "business", "customer"])

    def test_undecidable_business_is_skipped_with_a_hint_to_set_it(self):
        r = parse_uploads([("export.txt", ANDROID_24.encode())])
        self.assertEqual(r.chats, 0)
        self.assertIn("enter the business name", r.skipped[0]["reason"])

    def test_wrong_override_skips_chats_where_the_business_is_absent(self):
        r = parse_uploads(self.chats(2), business_name="Someone Else")
        self.assertEqual(r.chats, 0)
        self.assertIn("check the business name", r.skipped[0]["reason"])

    def test_a_customer_who_never_got_a_reply_is_a_customer_only_chat(self):
        files = self.chats(3) + [("WhatsApp Chat with Fake Z.txt", b"03/11/2025, 10:00 - Fake Z: anyone?\n")]
        r = parse_uploads(files)
        self.assertEqual(r.chats, 4)
        self.assertEqual({m.sender for m in r.messages if m.conversation_key == "chat-4"}, {"customer"})

    def test_group_chats_are_skipped(self):
        group = "03/11/2025, 09:00 - A: hi\n03/11/2025, 09:01 - B: hi\n03/11/2025, 09:02 - Biz Shop: hi\n"
        r = parse_uploads(self.chats(2) + [("WhatsApp Chat with Group.txt", group.encode())])
        self.assertEqual(r.chats, 2)
        self.assertIn("group chat", r.skipped[0]["reason"])

    def test_conversation_keys_never_contain_names_or_file_names(self):
        r = parse_uploads(self.chats(3))
        self.assertEqual({m.conversation_key for m in r.messages}, {"chat-1", "chat-2", "chat-3"})


class BadFiles(unittest.TestCase):
    def reasons(self, files, **kw):
        r = parse_uploads(files, **kw)
        return r, [s["reason"] for s in r.skipped]

    def test_empty_and_blank_files(self):
        r, reasons = self.reasons([("a.txt", b""), ("b.txt", b"  \n \n")])
        self.assertEqual((r.chats, reasons), (0, ["the file is empty"] * 2))

    def test_a_text_file_that_is_not_a_whatsapp_export(self):
        r, reasons = self.reasons([("notes.txt", b"Shopping list\n- milk\n- 12/11/2025 maybe\n")])
        self.assertEqual(r.chats, 0)
        self.assertIn("no WhatsApp message lines found", reasons[0])

    def test_binary_and_unsupported_files(self):
        r, reasons = self.reasons([("a.txt", b"\x00\x01\x02\x03" * 50), ("photo.jpg", b"\xff\xd8"),
                                   ("doc.pdf", b"%PDF")])
        self.assertEqual(sorted(s["file"] for s in r.skipped),
                         ["Skipped file 1", "Skipped file 2", "Skipped file 3"])
        self.assertEqual(sorted(reasons).count("not a text file"), 1)
        self.assertEqual(sum("unsupported" in x for x in reasons), 2)

    def test_one_bad_file_does_not_stop_the_good_ones(self):
        files = BusinessDetection().chats(3) + [("empty.txt", b""), ("junk.txt", b"hello")]
        r = parse_uploads(files)
        self.assertEqual((r.chats, len(r.skipped)), (3, 2))

    def test_more_than_20_files_is_an_error(self):
        with self.assertRaises(ChatExportError) as cm:
            parse_uploads([(f"c{i}.txt", b"x") for i in range(21)])
        self.assertIn("20 files", str(cm.exception))
        parse_uploads([(f"c{i}.txt", b"x") for i in range(20)])          # 20 is fine

    def test_more_than_20_chats_inside_zips_are_skipped_not_read(self):
        z = make_zip([(f"c{i}.txt", ANDROID_24) for i in range(25)])
        r = parse_uploads([("many.zip", z)], business_name="Biz Shop")
        self.assertEqual(r.chats, 20)
        self.assertEqual(sum("more than 20 chats" in s["reason"] for s in r.skipped), 5)

    def test_upload_larger_than_10_mb_is_an_error(self):
        with self.assertRaises(ChatExportError) as cm:
            parse_uploads([("a.txt", b"a" * (ce.MAX_UPLOAD_BYTES + 1))])
        self.assertIn("10 MB", str(cm.exception))

    def test_errors_and_skip_reasons_never_contain_message_text(self):
        marker = f"PRIVATE-CHAT-TEXT-{_secrets.token_hex(6)}"  # random per run: a message body that must never leak
        files = [("a.txt", f"{marker}\n".encode()), ("b.txt", f"03/11/2025, 09:00 - X: {marker}\n".encode())]
        r = parse_uploads(files)
        self.assertNotIn(marker, repr(r.skipped) + repr(r.warnings))

    def test_file_names_shown_back_are_neutral_labels(self):
        r = parse_uploads([("../../WhatsApp Chat with +254 712 345 678.txt\x07", b""),
                           ("WhatsApp Chat with Alice Smith.txt", b"hello")])
        self.assertEqual([s["file"] for s in r.skipped], ["Skipped file 1", "Skipped file 2"])
        self.assertNotIn("Alice", repr(r.skipped))


class ZipHandling(unittest.TestCase):
    def test_zip_with_underscore_chat_txt(self):
        z = make_zip([("_chat.txt", ANDROID_24)])
        r = parse_uploads([("WhatsApp Chat - Fake Customer.zip", z)])
        self.assertEqual(r.chats, 1)          # business inferred from the zip name hint

    def test_only_txt_members_are_read_other_members_are_ignored(self):
        z = make_zip([("_chat.txt", ANDROID_24), ("IMG-1.jpg", b"\xff\xd8"), ("voice.opus", b"x"),
                      ("nested.zip", make_zip([("deep.txt", ANDROID_24)]))])
        r = parse_uploads([("export.zip", z)], business_name="Biz Shop")
        self.assertEqual(r.chats, 1)
        self.assertEqual(r.skipped, [])
        self.assertTrue(any("3 non-text file(s)" in w for w in r.warnings))

    def test_zip_warning_never_contains_the_zip_filename(self):
        z = make_zip([("_chat.txt", ANDROID_24), ("IMG-1.jpg", b"\xff\xd8")])
        r = parse_uploads([("WhatsApp Chat with Alice Smith.zip", z)], business_name="Biz Shop")
        self.assertTrue(r.warnings)
        blob = " ".join(r.warnings) + repr(r.skipped)
        self.assertNotIn("Alice", blob)
        self.assertNotIn("Smith", blob)

    def test_path_traversal_members_are_skipped(self):
        z = make_zip([("../evil.txt", ANDROID_24), ("a/../../evil2.txt", ANDROID_24),
                      ("/abs/evil3.txt", ANDROID_24), ("C:\\evil4.txt", ANDROID_24),
                      ("..\\evil5.txt", ANDROID_24), ("ok/_chat.txt", ANDROID_24)])
        r = parse_uploads([("t.zip", z)], business_name="Biz Shop")
        self.assertEqual(r.chats, 1)
        self.assertEqual([s["reason"] for s in r.skipped], ["unsafe path in zip"] * 5)

    def test_a_zip_bomb_is_skipped_before_it_is_expanded(self):
        bomb = make_zip([("_chat.txt", b"0" * (45 * 1024 * 1024))])
        self.assertLess(len(bomb), 1024 * 1024)
        started = _time.monotonic()
        r = parse_uploads([("bomb.zip", bomb)], business_name="Biz Shop")
        self.assertEqual(r.chats, 0)
        self.assertIn("possible zip bomb", r.skipped[0]["reason"])
        self.assertLess(_time.monotonic() - started, 5)

    def test_many_small_members_that_add_up_past_30_mb(self):
        chunk = b"1" * (6 * 1024 * 1024)
        z = make_zip([(f"c{i}.txt", chunk) for i in range(7)])          # 42 MB of text, tiny zip
        r = parse_uploads([("t.zip", z)], business_name="X")
        self.assertTrue(any("30 MB" in s["reason"] for s in r.skipped))
        self.assertLessEqual(r.chats, 0)

    def test_corrupt_and_encrypted_zips_are_listed_not_raised(self):
        r = parse_uploads([("broken.zip", b"PK\x03\x04 not really a zip"), ("empty.zip", b"")])
        self.assertEqual([s["reason"] for s in r.skipped], ["not a valid zip file"] * 2)

    def test_too_many_zip_entries(self):
        z = make_zip([(f"m{i}.jpg", b"x") for i in range(ce.MAX_ZIP_ENTRIES + 1)], zipfile.ZIP_STORED)
        r = parse_uploads([("t.zip", z)])
        self.assertEqual(r.skipped[0]["reason"], "zip has too many entries")


if __name__ == "__main__":
    unittest.main()
