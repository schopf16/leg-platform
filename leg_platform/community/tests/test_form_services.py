"""The services behind the forms of the management area (D-093, D-095): the typed digits of a metering point number,
changing the location and the plant data of a metering point, creating a location together with the transformer
circuit of a station (D-142), and assigning a metering point to a LEG from the page of the LEG. Every refusal leaves
the data as it was."""

from datetime import date
from decimal import Decimal
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase, tag

from leg_platform.community import (
    assignments,
    history,
    leg_services,
    locations,
    metering_points,
    numbers,
    transformer_circuits,
)
from leg_platform.community.history import HistoryEvent
from leg_platform.community.models import Location, MeteringPoint, TransformerCircuit
from leg_platform.community.tests.helpers import (
    assign_leg,
    day,
    make_circuit,
    make_leg,
    make_location,
    make_metering_point,
    staff_user,
)

TODAY = day()


class TypedDigitsTests(SimpleTestCase):
    """What a person types of the number: the last 20 characters as the standard allows (A-Z, 0-9, hyphen), filled up
    with zeros on the left, shortened by leading zeros only (MC-CH 2025, 4.2.3; D-102)."""

    def test_short_entries_are_filled_up_to_twenty_characters(self):
        for typed, expected in (
            ("23", "0" * 18 + "23"), ("0", "0" * 20), ("1" * 20, "1" * 20), (" 7 ", "0" * 19 + "7"),
            ("AB-12", "0" * 15 + "AB-12"), ("-5", "0" * 18 + "-5"),  # zeros in front of a hyphen, never behind it
        ):
            with self.subTest(typed=typed):
                self.assertEqual(numbers.normalise_entered_number(typed), expected)
        self.assertEqual(
            numbers.compose_metering_point_number("CH", "1A2B3C4D5E6", "23"), "CH1A2B3C4D5E6" + "0" * 18 + "23"
        )

    def test_letters_hyphens_and_small_letters_are_accepted_and_small_letters_become_capitals(self):
        self.assertEqual(numbers.normalise_entered_number("ab12cd"), "0" * 14 + "AB12CD")
        self.assertEqual(numbers.normalise_entered_number("A" * 20), "A" * 20)
        self.assertEqual(numbers.normalise_entered_number("a-b-c"), "0" * 15 + "A-B-C")
        self.assertEqual(
            numbers.compose_metering_point_number("CH", "1A2B3C4D5E6", "x-1"), "CH1A2B3C4D5E6" + "0" * 17 + "X-1"
        )

    def test_a_longer_entry_loses_leading_zeros_only_and_only_as_many_as_needed(self):
        self.assertEqual(numbers.normalise_entered_number("0" + "1" * 20), "1" * 20)  # 21 characters, one leading zero
        self.assertEqual(numbers.normalise_entered_number("00" + "1" * 20), "1" * 20)  # 22, two
        self.assertEqual(numbers.normalise_entered_number("00" + "1" * 19), "0" + "1" * 19)  # 21, only one is removed
        self.assertEqual(numbers.normalise_entered_number("0" * 25), "0" * 20)  # all zeros: valid, as before
        self.assertEqual(numbers.normalise_entered_number("0" * 25 + "5"), "0" * 19 + "5")
        self.assertEqual(numbers.normalise_entered_number("0" * 190 + "7" * 10), "0" * 10 + "7" * 10)
        self.assertEqual(numbers.normalise_entered_number("0" + "a" * 20), "A" * 20)

    def test_a_longer_entry_that_needs_more_than_leading_zeros_removed_is_invalid(self):
        for typed in ("1" * 21, "9" * 40, "0" + "1" * 21):  # the last: 22 characters, one leading zero, one too many
            with self.subTest(typed=typed[:30]):
                with self.assertRaises(ValidationError) as caught:
                    numbers.normalise_entered_number(typed)
                self.assertEqual(caught.exception.code, "too_long")
        self.assertEqual(numbers.normalise_entered_number("000" + "1" * 20), "1" * 20)  # 23 characters, three zeros: fits
        # A zero inside the entry is never removed, also not when it would help.
        with self.assertRaises(ValidationError):
            numbers.normalise_entered_number("1" + "0" * 20)
        # More than the longest entry that is looked at is too long at once, whatever its start.
        with self.assertRaises(ValidationError) as caught:
            numbers.normalise_entered_number("0" * (numbers.MAX_ENTRY_LENGTH + 1))
        self.assertEqual(caught.exception.code, "too_long")

    def test_every_wrong_entry_has_its_own_code_and_message(self):
        for typed, code in (
            ("", "empty"), ("   ", "empty"), (None, "empty"),
            ("1.5", "not_allowed"), ("+1", "not_allowed"), ("12 a!", "not_allowed"),
            ("٣", "not_allowed"), ("²", "not_allowed"), ("ß", "not_allowed"),
            ("é", "not_allowed"), ("1_2", "not_allowed"), ("1/2", "not_allowed"), ("İ", "not_allowed"),
            ("1" * 21, "too_long"), ("9" * 40, "too_long"),
        ):
            with self.subTest(typed=typed):
                with self.assertRaises(ValidationError) as caught:
                    numbers.normalise_entered_number(typed)
                self.assertEqual(caught.exception.code, code)
        with self.assertRaises(ValidationError) as caught:
            numbers.normalise_entered_number("1" * 23)
        self.assertEqual(
            caught.exception.messages,
            [
                "Die Messpunktnummer ist ungültig: Sie ist zu lang. Es sind höchstens 20 Zeichen erlaubt, und nur "
                "Nullen am Anfang können weggelassen werden (eingegeben: 23)."
            ],
        )  # the count of what was typed
        with self.assertRaises(ValidationError) as caught:
            numbers.normalise_entered_number("a!")
        self.assertEqual(
            caught.exception.messages, ["Erlaubt sind nur die Buchstaben A–Z, die Ziffern 0–9 und der Bindestrich."]
        )


@tag("mariadb")
class ChangingAMeteringPointTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = staff_user("actor.change@example.org")
        cls.place = make_location("Musterweg", "12", "3063", "Ittigen", transformer_circuit=make_circuit("TRA1", "Eins"))
        cls.other = make_location("Zielweg", "3", "3063", "Ittigen")

    def setUp(self):
        self.point = make_metering_point(1)

    def test_the_location_is_set_changed_and_removed_with_a_history_entry_of_ids(self):
        metering_points.update(self.point, location=self.place, actor=self.actor)
        metering_points.update(self.point, location=self.other, actor=self.actor)
        metering_points.update(self.point, location=None, actor=self.actor)
        self.point.refresh_from_db()
        self.assertIsNone(self.point.location)
        details = [e.detail for e in history.entries_for(self.point).filter(event=HistoryEvent.METERING_POINT_LOCATION_CHANGED)]
        self.assertEqual(
            details,
            [
                {"old_location_id": None, "new_location_id": self.place.pk},
                {"old_location_id": self.place.pk, "new_location_id": self.other.pk},
                {"old_location_id": self.other.pk, "new_location_id": None},
            ],
        )

    def test_the_plant_data_is_saved_and_the_history_names_the_fields_but_never_the_values(self):
        metering_points.update(
            self.point, location=None, actor=self.actor,
            details={"pv_power_kwp": Decimal("9.5"), "battery_kwh": None, "wallbox_kw": None, "remark": "Dach"},
        )
        self.point.refresh_from_db()
        self.assertEqual((self.point.pv_power_kwp, self.point.remark), (Decimal("9.50"), "Dach"))
        entry = history.entries_for(self.point).get(event=HistoryEvent.METERING_POINT_DATA_CHANGED)
        self.assertEqual(entry.detail, {"fields": ["pv_power_kwp", "remark"]})
        # Nothing changed: nothing is written.
        count = history.entries_for(self.point).count()
        metering_points.update(
            self.point, location=None, actor=self.actor,
            details={"pv_power_kwp": Decimal("9.5"), "battery_kwh": None, "wallbox_kw": None, "remark": "Dach"},
        )
        self.assertEqual(history.entries_for(self.point).count(), count)

    def test_refusals_leave_the_metering_point_as_it_was(self):
        archived = make_location("Altweg", "9", is_archived=True)
        with self.assertRaises(locations.Archived):
            metering_points.update(self.point, location=archived, actor=self.actor)
        with self.assertRaises(metering_points.LocationUnavailable):
            metering_points.update(self.point, location=Location(pk=999999), actor=self.actor)
        with self.assertRaises(ValidationError):
            metering_points.update(self.point, location=self.place, details={"pv_power_kwp": Decimal("-1")}, actor=self.actor)
        self.point.refresh_from_db()
        self.assertIsNone(self.point.location)
        self.assertFalse(history.entries_for(self.point).exists())
        # An archived metering point is not changed.
        self.point.is_archived = True
        self.point.save()
        with self.assertRaises(metering_points.StatusError) as caught:
            metering_points.update(self.point, location=self.place, actor=self.actor)
        self.assertEqual(caught.exception.code, "archived")

    def test_a_point_may_stay_at_an_archived_location_while_its_data_changes(self):
        archived = make_location("Altweg", "9", is_archived=True)
        self.point.location = archived
        self.point.save()
        metering_points.update(self.point, location=archived, details={"remark": "x"}, actor=self.actor)
        self.point.refresh_from_db()
        self.assertEqual((self.point.location, self.point.remark), (archived, "x"))


@tag("mariadb")
class CreatingALocationWithACircuitTests(TestCase):
    databases = {"default", "addresses"}  # creating a location asks the address directory once
    ADDRESS = {"street": "Bachweg", "house_number": "7", "postal_code": "3000", "town": "Bern"}

    def stations(self, found):
        return mock.patch.object(transformer_circuits, "directory_numbers", return_value=found)

    def test_the_circuit_of_a_station_and_the_location_are_created_in_one_transaction(self):
        with self.stations({"TRA777"}):
            location = locations.create_location(**self.ADDRESS, station="tra777")
        self.assertEqual((location.transformer_circuit.grid_number, location.circuit_manual), ("TRA777", True))
        self.assertEqual(TransformerCircuit.objects.count(), 1)

    def test_a_refused_location_creates_no_circuit_and_an_unknown_station_creates_no_location(self):
        locations.create_location(**self.ADDRESS)
        with self.stations({"TRA888"}), self.assertRaises(ValidationError):
            locations.create_location(**self.ADDRESS, station="TRA888")  # the address exists
        self.assertFalse(TransformerCircuit.objects.exists())
        for found in (set(), None, {"TRA1"}):
            with self.subTest(found=found), self.stations(found), self.assertRaises(locations.CircuitUnknown):
                locations.create_location(**{**self.ADDRESS, "street": "Anderer Weg"}, station="TRA555")
        self.assertFalse(Location.objects.filter(street="Anderer Weg").exists())
        self.assertFalse(TransformerCircuit.objects.exists())
        # A station that is stored already is used, not created a second time.
        stored = make_circuit("TRA999")
        location = locations.create_location(**{**self.ADDRESS, "street": "Dritter Weg"}, station="tra999")
        self.assertEqual((location.transformer_circuit, TransformerCircuit.objects.count()), (stored, 1))

    def test_choosing_a_station_at_a_location_is_one_step(self):
        actor = staff_user("actor.circuit@example.org")
        location = make_location("Neuweg", "1")
        with self.stations({"TRA555", "TRA556"}):
            changed = locations.set_circuit(location, None, actor, station="TRA555")
        self.assertEqual(changed.transformer_circuit.grid_number, "TRA555")
        entry = history.entries_for(location).get(event=HistoryEvent.TRANSFORMER_CIRCUIT_CHANGED)
        self.assertEqual(entry.detail, {"old": "", "new": "TRA555"})
        created = history.entries_for(changed.transformer_circuit).get()
        self.assertEqual((created.event, created.actor), (HistoryEvent.CREATED, actor))
        location.is_archived = True
        location.save()
        with self.stations({"TRA555", "TRA556"}), self.assertRaises(locations.Archived):
            locations.set_circuit(location, None, actor, station="TRA556")
        self.assertFalse(TransformerCircuit.objects.filter(grid_number="TRA556").exists())  # rolled back


@tag("mariadb")
class AssigningAMeteringPointToALegTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = staff_user("actor.leg@example.org")
        cls.leg = make_leg("LEG Eins")
        cls.other = make_leg("LEG Zwei")

    def setUp(self):
        self.point = make_metering_point(1)

    def test_a_point_without_a_leg_joins_the_leg_from_the_day(self):
        assignment = leg_services.assign_metering_point(self.leg, self.point, TODAY, self.actor, today=TODAY)
        self.assertEqual((assignment.leg, assignment.valid_from, assignment.valid_to), (self.leg, TODAY, None))
        entry = history.entries_for(self.point).get(event=HistoryEvent.LEG_ASSIGNED)
        self.assertEqual(entry.detail, {"leg_id": self.leg.pk, "valid_from": TODAY.isoformat()})

    def test_a_point_that_has_a_leg_or_is_archived_or_a_leg_that_is_archived_is_refused(self):
        assign_leg(self.point, self.other, day(-30))
        with self.assertRaises(assignments.AssignmentError) as caught:
            leg_services.assign_metering_point(self.leg, self.point, TODAY, self.actor, today=TODAY)
        self.assertEqual(caught.exception.code, "already_has_leg")
        self.assertEqual(self.point.leg_assignments.count(), 1)
        # A LEG assignment that ended in the past does not count: the point has none now.
        ended = make_metering_point(2)
        assign_leg(ended, self.other, day(-30), valid_to=day(-10))
        leg_services.assign_metering_point(self.leg, ended, TODAY, self.actor, today=TODAY)
        self.assertEqual(ended.leg_assignments.count(), 2)
        archived_point = make_metering_point(3, is_archived=True)
        with self.assertRaises(assignments.AssignmentError) as caught:
            leg_services.assign_metering_point(self.leg, archived_point, TODAY, self.actor, today=TODAY)
        self.assertEqual(caught.exception.code, "point_archived")
        self.other.is_archived = True
        self.other.save()
        with self.assertRaises(assignments.AssignmentError) as caught:
            leg_services.assign_metering_point(self.other, make_metering_point(4), TODAY, self.actor, today=TODAY)
        self.assertEqual(caught.exception.code, "leg_archived")

    def test_the_day_is_not_in_the_past_and_not_on_or_before_an_earlier_last_day(self):
        # Owner 2026-12-11: no past first day (this replaces "after the start of an earlier assignment", which a day of
        # today or later always is once the earlier one has ended).
        point = make_metering_point(5)
        assign_leg(point, self.other, date(2026, 6, 1), valid_to=date(2026, 6, 10))
        with self.assertRaises(assignments.AssignmentError) as caught:
            leg_services.assign_metering_point(self.leg, point, date(2026, 5, 1), self.actor, today=date(2026, 6, 15))
        self.assertEqual(caught.exception.code, "date_in_past")
        # Planned ahead while the earlier one still runs: only after its last day.
        with self.assertRaises(assignments.AssignmentError) as caught:
            leg_services.assign_metering_point(self.leg, point, date(2026, 6, 10), self.actor, today=date(2026, 6, 5))
        self.assertEqual(caught.exception.code, "starts_not_after_end")
        self.assertEqual(point.leg_assignments.count(), 1)
        self.assertEqual(MeteringPoint.objects.get(pk=point.pk).leg_assignments.get().leg, self.other)
