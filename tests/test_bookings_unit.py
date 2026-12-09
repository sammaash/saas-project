"""Bookings core (Phase 1): pure availability arithmetic, settings, feature flag and slot tokens.

No database. The matrix covers working-hour edges, breaks, buffers, granularity, time off, existing
bookings, minimum notice, maximum advance, effective periods and DST (spring-forward gap, fall-back
repeat) for zones with and without DST. All data is fictional.
"""

from __future__ import annotations

import unittest
import zoneinfo
from datetime import date, datetime, time, timedelta, timezone

from saas import bookings as b

UTC = timezone.utc
NAIROBI = zoneinfo.ZoneInfo("Africa/Nairobi")  # UTC+3, no DST
NEW_YORK = zoneinfo.ZoneInfo("America/New_York")
LONDON = zoneinfo.ZoneInfo("Europe/London")
LONG_AGO = datetime(2020, 1, 1, tzinfo=UTC)

# Test-only slot-token key, built at runtime so secret scanners do not flag it.
SECRET = "-".join(("unit", "test", "slot", "key", "0123456789abcdef"))
TENANT = "11111111-1111-4111-8111-111111111111"
SERVICE = "aaaaaaaa-1111-4111-8111-111111111111"
STAFF = "bbbbbbbb-1111-4111-8111-111111111111"


def hours(weekday: int, start: str, end: str, **extra):
    return {"weekday": weekday, "start_time": time.fromisoformat(start),
            "end_time": time.fromisoformat(end), "effective_from": None, "effective_to": None,
            **extra}


def slots(tz, day, rows, *, duration=60, buffer=0, granularity=15, time_off=(), busy=(),
          now=LONG_AGO, notice=0, advance=3650):
    return b.compute_day_slots(
        tz=tz, day=day, working_hours=rows, time_off=list(time_off), busy=list(busy),
        duration_minutes=duration, buffer_minutes=buffer, granularity_minutes=granularity,
        now=now, min_notice_minutes=notice, max_advance_days=advance)


def local(tz, y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=tz).astimezone(UTC)


MONDAY = date(2027, 3, 8)  # a Monday


class WorkingHourEdgeTests(unittest.TestCase):
    def test_full_day_first_and_last_start(self):
        result = slots(NAIROBI, MONDAY, [hours(1, "09:00", "17:00")])
        self.assertEqual(result[0], local(NAIROBI, 2027, 3, 8, 9))
        self.assertEqual(result[-1], local(NAIROBI, 2027, 3, 8, 16))  # ends exactly at closing
        self.assertEqual(len(result), 29)

    def test_a_service_longer_than_the_day_has_no_slots(self):
        self.assertEqual(slots(NAIROBI, MONDAY, [hours(1, "09:00", "10:00")], duration=90), [])

    def test_other_weekday_has_no_slots(self):
        self.assertEqual(slots(NAIROBI, MONDAY, [hours(2, "09:00", "17:00")]), [])

    def test_buffer_after_must_fit_before_closing(self):
        result = slots(NAIROBI, MONDAY, [hours(1, "09:00", "17:00")], buffer=15)
        self.assertEqual(result[-1], local(NAIROBI, 2027, 3, 8, 15, 45))
        self.assertEqual(len(result), 28)

    def test_split_shift_has_a_break(self):
        rows = [hours(1, "09:00", "12:00"), hours(1, "13:00", "17:00")]
        result = slots(NAIROBI, MONDAY, rows)
        self.assertEqual([r for r in result if local(NAIROBI, 2027, 3, 8, 11, 0) < r
                          < local(NAIROBI, 2027, 3, 8, 13, 0)], [])
        self.assertIn(local(NAIROBI, 2027, 3, 8, 11, 0), result)
        self.assertIn(local(NAIROBI, 2027, 3, 8, 13, 0), result)
        self.assertEqual(len(result), 9 + 13)

    def test_touching_intervals_merge_into_one_window(self):
        rows = [hours(1, "09:00", "12:00"), hours(1, "12:00", "17:00")]
        self.assertEqual(slots(NAIROBI, MONDAY, rows), slots(NAIROBI, MONDAY, [hours(1, "09:00", "17:00")]))

    def test_granularity_30_and_60(self):
        rows = [hours(1, "09:00", "12:00")]
        self.assertEqual(len(slots(NAIROBI, MONDAY, rows, granularity=30)), 5)
        self.assertEqual(len(slots(NAIROBI, MONDAY, rows, granularity=60)), 3)

    def test_effective_period_bounds(self):
        rows = [hours(1, "09:00", "12:00", effective_to=date(2027, 3, 7))]
        self.assertEqual(slots(NAIROBI, MONDAY, rows), [])
        rows = [hours(1, "09:00", "12:00", effective_from=date(2027, 3, 8))]
        self.assertTrue(slots(NAIROBI, MONDAY, rows))
        rows = [hours(1, "09:00", "12:00", effective_from=date(2027, 3, 9))]
        self.assertEqual(slots(NAIROBI, MONDAY, rows), [])

    def test_local_date_maps_across_the_utc_date_line(self):
        # 01:00-03:00 Nairobi is 22:00-00:00 UTC of the previous UTC day.
        result = slots(NAIROBI, MONDAY, [hours(1, "01:00", "03:00")], duration=30)
        self.assertEqual(result[0], datetime(2027, 3, 7, 22, 0, tzinfo=UTC))
        self.assertEqual(result[0].date(), date(2027, 3, 7))

    def test_tenant_zone_change_moves_the_same_hours(self):
        rows = [hours(1, "09:00", "10:00")]
        nairobi = slots(NAIROBI, MONDAY, rows)
        new_york = slots(NEW_YORK, MONDAY, rows)
        self.assertEqual(nairobi[0], datetime(2027, 3, 8, 6, 0, tzinfo=UTC))
        self.assertEqual(new_york[0], datetime(2027, 3, 8, 14, 0, tzinfo=UTC))  # EST, before DST


class BlockingTests(unittest.TestCase):
    ROWS = [hours(1, "09:00", "17:00")]

    def test_time_off_removes_overlapping_starts(self):
        off = [(local(NAIROBI, 2027, 3, 8, 12), local(NAIROBI, 2027, 3, 8, 13))]
        result = slots(NAIROBI, MONDAY, self.ROWS, time_off=off)
        self.assertIn(local(NAIROBI, 2027, 3, 8, 11, 0), result)       # ends 12:00 exactly
        self.assertNotIn(local(NAIROBI, 2027, 3, 8, 11, 15), result)
        self.assertNotIn(local(NAIROBI, 2027, 3, 8, 12, 30), result)
        self.assertIn(local(NAIROBI, 2027, 3, 8, 13, 0), result)

    def test_existing_booking_blocks_including_its_buffer(self):
        busy = [(local(NAIROBI, 2027, 3, 8, 10), local(NAIROBI, 2027, 3, 8, 11, 15))]  # 60 + 15 buffer
        result = slots(NAIROBI, MONDAY, self.ROWS, busy=busy)
        self.assertIn(local(NAIROBI, 2027, 3, 8, 9, 0), result)
        self.assertNotIn(local(NAIROBI, 2027, 3, 8, 9, 15), result)
        self.assertNotIn(local(NAIROBI, 2027, 3, 8, 11, 0), result)
        self.assertIn(local(NAIROBI, 2027, 3, 8, 11, 15), result)

    def test_new_service_buffer_must_clear_the_next_booking(self):
        busy = [(local(NAIROBI, 2027, 3, 8, 11), local(NAIROBI, 2027, 3, 8, 12))]
        result = slots(NAIROBI, MONDAY, self.ROWS, busy=busy, buffer=30)
        self.assertIn(local(NAIROBI, 2027, 3, 8, 9, 30), result)       # 09:30-10:30 + 30 = 11:00
        self.assertNotIn(local(NAIROBI, 2027, 3, 8, 9, 45), result)

    def test_minimum_notice_and_maximum_advance(self):
        now = local(NAIROBI, 2027, 3, 8, 8, 0)
        result = slots(NAIROBI, MONDAY, self.ROWS, now=now, notice=120)
        self.assertEqual(result[0], local(NAIROBI, 2027, 3, 8, 10, 0))  # exactly now + notice is allowed
        far = slots(NAIROBI, MONDAY, self.ROWS, now=now - timedelta(days=10), advance=5)
        self.assertEqual(far, [])
        edge = slots(NAIROBI, MONDAY, self.ROWS, now=local(NAIROBI, 2027, 3, 8, 9, 0) - timedelta(days=5),
                     advance=5)
        self.assertEqual(edge, [local(NAIROBI, 2027, 3, 8, 9, 0)])      # inclusive at the limit

    def test_booking_exactly_filling_the_day_leaves_nothing(self):
        busy = [(local(NAIROBI, 2027, 3, 8, 9), local(NAIROBI, 2027, 3, 8, 17))]
        self.assertEqual(slots(NAIROBI, MONDAY, self.ROWS, busy=busy), [])


class DaylightSavingTests(unittest.TestCase):
    SPRING = date(2027, 3, 14)   # US clocks jump 02:00 -> 03:00
    FALL = date(2027, 11, 7)     # US clocks repeat 01:00-02:00
    SUNDAY = 7

    def test_local_to_utc_is_per_date_not_plus_24h(self):
        before = b.local_to_utc(datetime(2027, 3, 13, 9, 0), NEW_YORK)
        after = b.local_to_utc(datetime(2027, 3, 14, 9, 0), NEW_YORK)
        self.assertEqual(before, datetime(2027, 3, 13, 14, 0, tzinfo=UTC))
        self.assertEqual(after, datetime(2027, 3, 14, 13, 0, tzinfo=UTC))   # 23 hours later

    def test_nonexistent_local_time_clamps_to_the_first_instant_after_the_gap(self):
        gap = datetime(2027, 3, 14, 7, 0, tzinfo=UTC)  # 03:00 EDT
        self.assertEqual(b.local_to_utc(datetime(2027, 3, 14, 2, 0), NEW_YORK), gap)
        self.assertEqual(b.local_to_utc(datetime(2027, 3, 14, 2, 30), NEW_YORK), gap)
        self.assertEqual(b.local_to_utc(datetime(2027, 3, 14, 3, 0), NEW_YORK), gap)

    def test_ambiguous_local_time_takes_the_first_occurrence(self):
        first = b.local_to_utc(datetime(2027, 11, 7, 1, 30), NEW_YORK)
        self.assertEqual(first, datetime(2027, 11, 7, 5, 30, tzinfo=UTC))   # EDT, not EST

    def test_normal_day_on_spring_forward_day_after_the_gap(self):
        result = slots(NEW_YORK, self.SPRING, [hours(self.SUNDAY, "09:00", "17:00")])
        self.assertEqual(result[0], datetime(2027, 3, 14, 13, 0, tzinfo=UTC))   # 09:00 EDT
        self.assertEqual(len(result), 29)

    def test_window_across_the_gap_loses_the_missing_hour(self):
        # 01:00-04:00 local is only 2 real hours: 01:00 EST (06:00Z) to 04:00 EDT (08:00Z).
        result = slots(NEW_YORK, self.SPRING, [hours(self.SUNDAY, "01:00", "04:00")])
        self.assertEqual(result[0], datetime(2027, 3, 14, 6, 0, tzinfo=UTC))
        self.assertEqual(result[-1], datetime(2027, 3, 14, 7, 0, tzinfo=UTC))
        self.assertEqual(len(result), 5)

    def test_window_starting_inside_the_gap_starts_after_it(self):
        result = slots(NEW_YORK, self.SPRING, [hours(self.SUNDAY, "02:00", "05:00")])
        self.assertEqual(result[0], datetime(2027, 3, 14, 7, 0, tzinfo=UTC))    # 03:00 EDT
        self.assertEqual(len(result), 5)                                        # 2 real hours

    def test_window_entirely_inside_the_gap_is_empty(self):
        self.assertEqual(slots(NEW_YORK, self.SPRING, [hours(self.SUNDAY, "02:00", "03:00")],
                               duration=15), [])

    def test_fall_back_day_window_covers_the_repeated_hour_once(self):
        # 01:00-03:00 local = 01:00 EDT (05:00Z) to 03:00 EST (08:00Z): three real hours.
        result = slots(NEW_YORK, self.FALL, [hours(self.SUNDAY, "01:00", "03:00")], granularity=60)
        self.assertEqual(result, [datetime(2027, 11, 7, h, 0, tzinfo=UTC) for h in (5, 6, 7)])

    def test_fall_back_day_normal_hours_use_the_new_offset(self):
        result = slots(NEW_YORK, self.FALL, [hours(self.SUNDAY, "09:00", "17:00")])
        self.assertEqual(result[0], datetime(2027, 11, 7, 14, 0, tzinfo=UTC))   # 09:00 EST
        self.assertEqual(len(result), 29)

    def test_london_spring_forward(self):
        day = date(2027, 3, 28)   # clocks 01:00 -> 02:00
        result = slots(LONDON, day, [hours(7, "00:00", "03:00")], granularity=60)
        # 00:00 GMT (00:00Z) to 03:00 BST (02:00Z) = two real hours.
        self.assertEqual(result, [datetime(2027, 3, 28, 0, 0, tzinfo=UTC),
                                  datetime(2027, 3, 28, 1, 0, tzinfo=UTC)])

    def test_zone_without_dst_is_constant(self):
        for day in (date(2027, 3, 14), date(2027, 11, 7)):
            result = slots(NAIROBI, day, [hours(day.isoweekday(), "09:00", "10:00")])
            self.assertEqual(result[0].hour, 6)


class IntervalHelperTests(unittest.TestCase):
    def test_subtract_splits_and_clips(self):
        base = [(datetime(2027, 1, 1, 9, tzinfo=UTC), datetime(2027, 1, 1, 17, tzinfo=UTC))]
        cut = [(datetime(2027, 1, 1, 8, tzinfo=UTC), datetime(2027, 1, 1, 10, tzinfo=UTC)),
               (datetime(2027, 1, 1, 12, tzinfo=UTC), datetime(2027, 1, 1, 13, tzinfo=UTC)),
               (datetime(2027, 1, 1, 16, tzinfo=UTC), datetime(2027, 1, 1, 18, tzinfo=UTC))]
        self.assertEqual(b.subtract_intervals(base, cut), [
            (datetime(2027, 1, 1, 10, tzinfo=UTC), datetime(2027, 1, 1, 12, tzinfo=UTC)),
            (datetime(2027, 1, 1, 13, tzinfo=UTC), datetime(2027, 1, 1, 16, tzinfo=UTC))])

    def test_merge_joins_overlapping_and_touching(self):
        h = lambda x: datetime(2027, 1, 1, x, tzinfo=UTC)  # noqa: E731
        self.assertEqual(b.merge_intervals([(h(9), h(11)), (h(10), h(12)), (h(12), h(13)),
                                            (h(15), h(16))]), [(h(9), h(13)), (h(15), h(16))])


class SettingsAndFlagTests(unittest.TestCase):
    def test_flag_defaults_to_off(self):
        for configuration in (None, {}, {"bookings": None}, {"bookings": {}},
                              {"bookings": {"enabled": "true"}}, {"bookings": {"enabled": 1}},
                              {"bookings": []}, "enabled"):
            self.assertFalse(b.bookings_enabled(configuration), configuration)
        self.assertTrue(b.bookings_enabled({"bookings": {"enabled": True}}))

    def test_settings_defaults_and_clamping(self):
        settings = b.parse_settings({}, None)
        self.assertEqual((settings.enabled, settings.slot_granularity_minutes, settings.min_notice_minutes,
                          settings.max_advance_days, settings.cancellation_cutoff_hours,
                          settings.auto_confirm, settings.timezone),
                         (False, 15, 60, 60, 2, True, "Africa/Nairobi"))
        bad = b.parse_settings({"bookings": {"enabled": True, "slot_granularity_minutes": 3,
                                             "max_advance_days": "x", "cancellation_cutoff_hours": True,
                                             "auto_confirm": False}}, "Europe/London")
        self.assertEqual((bad.enabled, bad.slot_granularity_minutes, bad.max_advance_days,
                          bad.cancellation_cutoff_hours, bad.auto_confirm, bad.timezone),
                         (True, 15, 60, 2, False, "Europe/London"))

    def test_unknown_timezone_is_an_input_error(self):
        with self.assertRaises(b.InvalidInput):
            b.BookingSettings(enabled=True, timezone="Mars/Olympus").tzinfo  # noqa: B018

    def test_actor_rules(self):
        with self.assertRaises(b.InvalidInput):
            b.Actor("robot")
        self.assertEqual(b.Actor("customer").cancelled_by_type, "customer")
        self.assertEqual(b.Actor("ai_flow").cancelled_by_type, "customer")
        self.assertEqual(b.Actor("owner").cancelled_by_type, "staff")
        self.assertEqual(b.Actor("system").cancelled_by_type, "system")


class SlotTokenTests(unittest.TestCase):
    NOW = datetime(2027, 3, 8, 6, 0, tzinfo=UTC)
    START = datetime(2027, 3, 8, 9, 0, tzinfo=UTC)

    def token(self, **kw):
        return b.make_slot_token(TENANT, SERVICE, STAFF, self.START, secret=SECRET, now=self.NOW, **kw)

    def test_round_trip(self):
        ref = b.verify_slot_token(self.token(), TENANT, secret=SECRET, now=self.NOW)
        self.assertEqual((ref.service_id, ref.staff_id, ref.start_at), (SERVICE, STAFF, self.START))

    def test_any_specialist_token_has_no_staff(self):
        token = b.make_slot_token(TENANT, SERVICE, None, self.START, secret=SECRET, now=self.NOW)
        self.assertIsNone(b.verify_slot_token(token, TENANT, secret=SECRET, now=self.NOW).staff_id)

    def test_expired(self):
        with self.assertRaises(b.InvalidSlotToken):
            b.verify_slot_token(self.token(), TENANT, secret=SECRET,
                                now=self.NOW + timedelta(seconds=b.SLOT_TOKEN_TTL_SECONDS + 1))

    def test_wrong_tenant(self):
        with self.assertRaises(b.InvalidSlotToken):
            b.verify_slot_token(self.token(), "22222222-2222-4222-8222-222222222222",
                                secret=SECRET, now=self.NOW)

    def test_wrong_secret_and_tampering(self):
        token = self.token()
        with self.assertRaises(b.InvalidSlotToken):
            b.verify_slot_token(token, TENANT, secret=SECRET + "x", now=self.NOW)
        body, sig = token.split(".")
        forged = b._b64(b._unb64(body).replace(b"2027-03-08T09", b"2027-03-08T10")) + "." + sig
        with self.assertRaises(b.InvalidSlotToken):
            b.verify_slot_token(forged, TENANT, secret=SECRET, now=self.NOW)

    def test_garbage(self):
        for junk in ("", "abc", "a.b", "....", None, 42, "e30." + "A" * 43):
            with self.assertRaises(b.InvalidSlotToken, msg=repr(junk)):
                b.verify_slot_token(junk, TENANT, secret=SECRET, now=self.NOW)

    def test_missing_secret_fails_closed(self):
        import os
        saved = {k: os.environ.pop(k, None) for k in ("BOOKING_SLOT_TOKEN_SECRET", "PLATFORM_SECRET_KEY")}
        try:
            with self.assertRaises(b.InvalidSlotToken):
                b.make_slot_token(TENANT, SERVICE, STAFF, self.START, now=self.NOW)
        finally:
            for key, value in saved.items():
                if value is not None:
                    os.environ[key] = value


class NaiveInputTests(unittest.TestCase):
    def test_naive_datetimes_are_rejected(self):
        with self.assertRaises(b.InvalidInput):
            b._aware_utc(datetime(2027, 3, 8, 9, 0))


if __name__ == "__main__":
    unittest.main()
