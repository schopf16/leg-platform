"""The pages of the end of a LEG membership and of the end of a LEG (D-144): the card "LEG" of a metering point with
its rows and buttons, the dialogs "Remove from LEG", "Take back the end", "Take back the change", the next LEG after a
gap, the period line of the members of a LEG, "End LEG" with its box, "Take back the end" of a LEG, the last day in
the list and the master data, and the refusals (no change right, forged ids, CSRF, hostile ``next``). The rules
themselves are in ``community/tests/test_leg_membership.py``."""

from datetime import timedelta

from django.test import TestCase, tag
from django.urls import reverse
from django.utils import timezone

from leg_platform.accounts.tests.helpers import VerifiedClient, create_active_user
from leg_platform.community import assignments, history
from leg_platform.community.history import HistoryEvent
from leg_platform.community.models import Direction, Leg, LegAssignment
from leg_platform.community.tests.helpers import assign_leg, make_leg, make_location, make_metering_point, staff_user

TODAY = timezone.localdate()
HOSTILE = ("https://evil.example/x", "//evil.example/x", "javascript:alert(1)")


def day(offset):
    return TODAY + timedelta(days=offset)


def shown(value):
    return value.strftime("%d.%m.%Y")


def url(name, obj):
    return reverse(f"management:{name}", args=[obj.pk])


@tag("mariadb")
class MembershipPagesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.plain = create_active_user("plain.person@example.org")
        cls.staff = staff_user("staff.person@example.org")
        cls.place = make_location("Musterweg", "12")
        cls.one = make_leg("LEG Eins")
        cls.two = make_leg("LEG Zwei")

    def setUp(self):
        self.client = VerifiedClient()
        self.client.force_login(self.staff)
        self.point = make_metering_point(1, Direction.CONSUMPTION, self.place)

    def page(self):
        return self.client.get(url("metering_points_detail", self.point)).content.decode()

    # The card "LEG" -----------------------------------------------------------------------------

    def test_an_open_membership_shows_no_end_and_offers_remove_from_leg(self):
        assign_leg(self.point, self.one, day(-30))
        page = self.page()
        for text in (
            "Zugeordnet", "LEG Eins", "Gültig ab", shown(day(-30)), "Gültig bis", "unbefristet", "Aus LEG entfernen",
            "LEG wechseln", url("metering_points_leg_end", self.point),
        ):
            self.assertIn(text, page)
        for text in ("Ende zurücknehmen", "Wechsel zurücknehmen", "geplant"):
            self.assertNotIn(text, page)

    def test_a_planned_end_shows_the_date_planned_and_offers_to_take_it_back_and_to_assign_the_next_leg(self):
        assign_leg(self.point, self.one, day(-30), day(10))
        page = self.page()
        for text in ("Gültig bis", shown(day(10)), "geplant", "Ende zurücknehmen", "LEG zuweisen"):
            self.assertIn(text, page)
        for text in ("unbefristet", "Aus LEG entfernen", "LEG wechseln"):
            self.assertNotIn(text, page)
        # On the last day itself the end is no longer planned and is not taken back.
        LegAssignment.objects.filter(metering_point=self.point).update(valid_to=TODAY)
        page = self.page()
        self.assertNotIn("geplant", page)
        self.assertNotIn("Ende zurücknehmen", page)

    def test_a_planned_change_shows_the_new_leg_and_offers_to_take_it_back(self):
        assign_leg(self.point, self.one, day(-30))
        assignments.assign(assignments.LEG, self.point, self.two, day(20))
        page = self.page()
        for text in (
            f"Ab {shown(day(20))}", "LEG Zwei", "geplant", shown(day(19)), "Wechsel zurücknehmen", "LEG wechseln",
        ):
            self.assertIn(text, page)
        for text in ("Aus LEG entfernen", "Ende zurücknehmen"):
            self.assertNotIn(text, page)

    def test_a_past_membership_is_not_in_the_card_but_in_the_history(self):
        member = assign_leg(self.point, self.one, day(-30))
        # Ended two days ago with the rules of that day (no past date then).
        assignments.end(assignments.LEG, member, day(-1), self.staff, today=day(-2))
        page = self.page()
        self.assertIn("keine LEG", page)
        self.assertIn("LEG zuweisen", page)
        self.assertNotIn("Gültig bis", page)
        # The history names the days (owner 2026-12-08): "membership", the day of the end and of the start.
        self.assertIn(f"LEG-Mitgliedschaft beendet per {shown(day(-1))}, LEG Eins", page)

    def test_the_history_names_the_first_day_of_an_assignment_and_shows_an_old_entry_without_a_date(self):
        assignments.assign(assignments.LEG, self.point, self.one, day(3), self.staff)
        history.record(self.point, HistoryEvent.LEG_ASSIGNMENT_ENDED, self.staff, {"leg_id": self.two.pk})
        page = self.page()
        self.assertIn(f"LEG zugewiesen ab {shown(day(3))}, LEG Eins", page)
        self.assertIn("LEG-Mitgliedschaft beendet, LEG Zwei", page)

    # Remove from LEG ----------------------------------------------------------------------------

    def test_remove_from_leg_ends_the_membership_on_the_chosen_day(self):
        member = assign_leg(self.point, self.one, day(-30))
        dialog = url("metering_points_leg_end", self.point)
        page = self.client.get(dialog)
        for text in (
            "Aus LEG entfernen", "Die Mitgliedschaft in LEG Eins endet.", "Letzter Tag in der LEG",
            "Bis und mit diesem Tag gehört der Messpunkt zur LEG und wird darin abgerechnet. "
            "Danach kann er einer anderen LEG zugewiesen werden.",
            f'name="assignment" value="{member.pk}"',
        ):
            self.assertContains(page, text)
        self.assertContains(page, f'value="{TODAY.isoformat()}"')  # today by default
        # No past date (owner 2026-12-08); another membership than the shown one is refused.
        for past in (day(-1), day(-31)):
            with self.subTest(past=past):
                self.assertContains(
                    self.client.post(dialog, {"valid_to": past.isoformat(), "assignment": str(member.pk)}),
                    "Das Datum darf nicht in der Vergangenheit liegen.",
                )
        for forged in (str(member.pk + 1000), "abc", ""):
            with self.subTest(forged=forged):
                self.assertEqual(
                    self.client.post(dialog, {"valid_to": day(5).isoformat(), "assignment": forged}).status_code, 200
                )
        member.refresh_from_db()
        self.assertIsNone(member.valid_to)
        done = self.client.post(dialog, {"valid_to": day(5).isoformat(), "assignment": str(member.pk)})
        self.assertRedirects(done, url("metering_points_detail", self.point), fetch_redirect_response=False)
        member.refresh_from_db()
        self.assertEqual(member.valid_to, day(5))
        # Nothing open any more: the dialog goes back with a message.
        self.assertEqual(self.client.get(dialog).status_code, 302)

    def test_a_planned_membership_does_not_end_before_its_first_day(self):
        member = assign_leg(self.point, self.one, day(10))
        refused = self.client.post(
            url("metering_points_leg_end", self.point), {"valid_to": day(5).isoformat(), "assignment": str(member.pk)}
        )
        self.assertContains(refused, "Der letzte Tag darf nicht vor dem Beginn der Mitgliedschaft liegen.")

    def test_end_leg_refuses_a_past_day_and_proposes_today(self):
        assign_leg(self.point, self.one, day(-30))
        dialog = url("legs_end", self.one)
        self.assertContains(self.client.get(dialog), f'value="{TODAY.isoformat()}"')
        refused = self.client.post(
            dialog, {"valid_to": day(-1).isoformat(), "end_members": "1", "members": str(self.point.pk)}
        )
        self.assertContains(refused, "Das Datum darf nicht in der Vergangenheit liegen.")
        self.one.refresh_from_db()
        self.assertIsNone(self.one.valid_to)
        # Today is allowed.
        done = self.client.post(dialog, {"valid_to": TODAY.isoformat(), "end_members": "1", "members": str(self.point.pk)})
        self.assertEqual(done.status_code, 302)

    def test_remove_from_leg_is_refused_while_a_change_is_planned(self):
        assign_leg(self.point, self.one, day(-30))
        assignments.assign(assignments.LEG, self.point, self.two, day(20))
        self.assertEqual(self.client.get(url("metering_points_leg_end", self.point)).status_code, 302)

    # Take back the end / the change -------------------------------------------------------------

    def test_take_back_the_end_asks_first_and_records_it(self):
        member = assign_leg(self.point, self.one, day(-30), day(10))
        dialog = url("metering_points_leg_end_withdraw", self.point)
        page = self.client.get(dialog)
        for text in (
            "Ende zurücknehmen", f"Die Mitgliedschaft in LEG Eins endet nicht mehr am {shown(day(10))}.",
            "Das wird im Verlauf festgehalten.", f'name="assignment" value="{member.pk}"',
        ):
            self.assertContains(page, text)
        refused = self.client.post(dialog, {"assignment": str(member.pk + 1000)}, follow=True)
        self.assertContains(refused, "Dieser Schritt ist im jetzigen Status des Messpunkts nicht möglich.")
        member.refresh_from_db()
        self.assertEqual(member.valid_to, day(10))
        self.client.post(dialog, {"assignment": str(member.pk)})
        member.refresh_from_db()
        self.assertIsNone(member.valid_to)
        self.assertIn("Ende der LEG-Mitgliedschaft zurückgenommen, LEG Eins", self.page())
        self.assertEqual(self.client.get(dialog).status_code, 404)  # nothing to take back

    def test_take_back_the_change_deletes_the_planned_membership(self):
        assign_leg(self.point, self.one, day(-30))
        planned = assignments.assign(assignments.LEG, self.point, self.two, day(20))
        dialog = url("metering_points_leg_switch_withdraw", self.point)
        page = self.client.get(dialog)
        self.assertContains(page, "Wechsel zurücknehmen")
        self.assertContains(page, f"Der Wechsel zu LEG Zwei ab {shown(day(20))} wird zurückgenommen.")
        self.client.post(dialog, {"assignment": str(planned.pk)})
        self.assertFalse(LegAssignment.objects.filter(pk=planned.pk).exists())
        page = self.page()
        self.assertIn("unbefristet", page)
        self.assertIn("LEG-Wechsel zurückgenommen, LEG Zwei", page)
        self.assertEqual(self.client.get(dialog).status_code, 404)

    # The next LEG after a gap -------------------------------------------------------------------

    def test_after_an_end_the_dialog_assigns_the_next_leg_from_a_later_day(self):
        assign_leg(self.point, self.one, day(-30), day(10))
        dialog = url("metering_points_leg", self.point)
        page = self.client.get(dialog)
        for text in (
            "LEG zuweisen", f"Die Mitgliedschaft in LEG Eins endet am {shown(day(10))}.",
            f"Die neue LEG beginnt nach dem letzten Tag in LEG Eins ({shown(day(10))}).",
        ):
            self.assertContains(page, text)
        self.assertContains(
            self.client.post(dialog, {"leg": str(self.two.pk), "valid_from": day(10).isoformat()}),
            "Das Datum muss nach dem letzten Tag in der bisherigen LEG liegen.",
        )
        self.client.post(dialog, {"leg": str(self.two.pk), "valid_from": day(15).isoformat()})
        self.assertEqual(
            list(LegAssignment.objects.filter(metering_point=self.point).order_by("valid_from").values_list("valid_from", "valid_to")),
            [(day(-30), day(10)), (day(15), None)],
        )
        page = self.page()
        self.assertIn(f"Ab {shown(day(15))}", page)
        self.assertIn("Wechsel zurücknehmen", page)

    def test_assign_and_change_leg_refuse_a_past_first_day(self):
        # Owner 2026-12-11: the dialogs refuse yesterday (also a forged POST) and accept today and later.
        message = "Das Datum darf nicht in der Vergangenheit liegen."
        dialog = url("metering_points_leg", self.point)
        refused = self.client.post(dialog, {"leg": str(self.one.pk), "valid_from": day(-1).isoformat()})
        self.assertContains(refused, message)
        self.assertFalse(LegAssignment.objects.filter(metering_point=self.point).exists())
        self.client.post(dialog, {"leg": str(self.one.pk), "valid_from": TODAY.isoformat()})
        self.assertTrue(LegAssignment.objects.filter(metering_point=self.point, leg=self.one, valid_from=TODAY).exists())
        # Now "Change LEG".
        refused = self.client.post(dialog, {"leg": str(self.two.pk), "valid_from": day(-1).isoformat()})
        self.assertContains(refused, message)
        self.client.post(dialog, {"leg": str(self.two.pk), "valid_from": day(5).isoformat()})
        self.assertTrue(LegAssignment.objects.filter(metering_point=self.point, leg=self.two, valid_from=day(5)).exists())
        # The LEG page: the same rule.
        loose = make_metering_point(3, Direction.FEED_IN, self.place)
        page_dialog = url("legs_metering_point_assign", self.one)
        refused = self.client.post(page_dialog, {"metering_point": str(loose.pk), "valid_from": day(-1).isoformat()})
        self.assertContains(refused, message)
        self.assertFalse(LegAssignment.objects.filter(metering_point=loose).exists())

    def test_the_forms_accept_today_and_later_and_refuse_yesterday(self):
        from leg_platform.management.metering_point_forms import LegAssignForm, LegSwitchForm

        assign_leg(self.point, self.one, day(-30))
        for form_class, extra in ((LegAssignForm, {}), (LegSwitchForm, {"metering_point": self.point})):
            for value, valid in ((day(-1), False), (TODAY, True), (day(30), True)):
                with self.subTest(form=form_class.__name__, value=value):
                    form = form_class({"leg": str(self.two.pk), "valid_from": value.isoformat()}, **extra)
                    self.assertEqual(form.is_valid(), valid, form.errors)
                    if not valid:
                        self.assertEqual(form.errors["valid_from"], ["Das Datum darf nicht in der Vergangenheit liegen."])

    def test_the_leg_page_offers_a_point_with_a_last_day_and_starts_after_it(self):
        assign_leg(self.point, self.one, day(-30), day(10))
        dialog = url("legs_metering_point_assign", self.two)
        page = self.client.get(dialog)
        self.assertContains(page, f"in LEG Eins bis {shown(day(10))}")
        self.assertContains(
            self.client.post(dialog, {"metering_point": str(self.point.pk), "valid_from": day(3).isoformat()}),
            "Das Datum muss nach dem letzten Tag in der bisherigen LEG liegen.",
        )
        self.client.post(dialog, {"metering_point": str(self.point.pk), "valid_from": day(11).isoformat()})
        self.assertTrue(LegAssignment.objects.filter(metering_point=self.point, leg=self.two, valid_from=day(11)).exists())

    # The LEG page -------------------------------------------------------------------------------

    def test_the_members_show_since_when_or_the_period(self):
        other = make_metering_point(2, Direction.FEED_IN, self.place)
        assign_leg(self.point, self.one, day(-30))
        assign_leg(other, self.one, day(-20), day(10))
        page = self.client.get(url("legs_detail", self.one)).content.decode()
        self.assertIn("Status / Mitglied", page)
        self.assertIn(f"seit {shown(day(-30))}", page)
        self.assertIn(f"{shown(day(-20))} – {shown(day(10))}", page)
        # The cards view below 1440 px shows the same line (each row is rendered in the table and in the cards).
        self.assertEqual(page.count(f"seit {shown(day(-30))}"), 2)

    def test_end_leg_needs_the_tick_for_the_running_memberships(self):
        other = make_metering_point(2, Direction.FEED_IN, self.place)
        assign_leg(self.point, self.one, day(-30))
        assign_leg(other, self.one, day(-20))
        detail = self.client.get(url("legs_detail", self.one))
        self.assertContains(detail, "LEG beenden")
        self.assertNotContains(detail, "LEG archivieren")
        dialog = url("legs_end", self.one)
        page = self.client.get(dialog)
        for text in (
            "LEG Eins endet. Bis und mit diesem Tag werden ihre Messpunkte darin abgerechnet.", "Letzter Tag der LEG",
            "Noch 2 Messpunkte in dieser LEG", "Die Mitgliedschaften, die über diesen Tag hinaus laufen, am selben Tag beenden",
            "Ohne dieses Häkchen kann die LEG nicht beendet werden. Nach dem letzten Tag kann sie archiviert werden.",
            f'name="members" value="{self.point.pk},{other.pk}"', 'name="end_members"',
        ):
            self.assertContains(page, text)
        members = f"{self.point.pk},{other.pk}"
        without = self.client.post(dialog, {"valid_to": day(20).isoformat(), "members": members})
        self.assertContains(without, "Ohne dieses Häkchen kann die LEG nicht beendet werden.", count=2)
        for forged in ("1;2", f"{self.point.pk}", "x", "9" * 20):
            with self.subTest(forged=forged):
                self.assertEqual(
                    self.client.post(dialog, {"valid_to": day(20).isoformat(), "end_members": "1", "members": forged}).status_code,
                    200,
                )
        self.one.refresh_from_db()
        self.assertIsNone(self.one.valid_to)
        done = self.client.post(dialog, {"valid_to": day(20).isoformat(), "end_members": "1", "members": members})
        self.assertRedirects(done, url("legs_detail", self.one), fetch_redirect_response=False)
        self.one.refresh_from_db()
        self.assertEqual(self.one.valid_to, day(20))
        self.assertEqual(set(LegAssignment.objects.filter(leg=self.one).values_list("valid_to", flat=True)), {day(20)})
        detail = self.client.get(url("legs_detail", self.one))
        for text in ("Letzter Tag", shown(day(20)), "Ende zurücknehmen"):
            self.assertContains(detail, text)
        for text in ("LEG beenden", "LEG archivieren", url("legs_metering_point_assign", self.one)):
            self.assertNotContains(detail, text)
        self.assertContains(self.client.get(reverse("management:legs")), f"Letzter Tag {shown(day(20))}")
        # An ended LEG takes no member: the dialogs say so, the drop-downs do not offer it.
        self.assertEqual(self.client.get(url("legs_metering_point_assign", self.one)).status_code, 302)
        self.assertEqual(self.client.get(dialog).status_code, 302)
        loose = make_metering_point(3)
        self.assertNotContains(self.client.get(url("metering_points_leg", loose)), f'<option value="{self.one.pk}"')

    def end_post(self, valid_to, tick=True):
        members = self.client.get(url("legs_end", self.one)).content.decode()
        listed = members.split('name="members" value="', 1)[1].split('"', 1)[0]
        data = {"valid_to": valid_to.isoformat(), "members": listed}
        if tick:
            data["end_members"] = "1"
        return self.client.post(url("legs_end", self.one), data)

    def test_a_member_with_a_planned_end_on_or_before_the_day_does_not_block_the_end(self):
        # F-1 (a): listed with its last day, left alone; the open member ends on the day.
        other = make_metering_point(2, Direction.FEED_IN, self.place)
        assign_leg(self.point, self.one, day(-30))
        assign_leg(other, self.one, day(-20), day(10))
        self.assertContains(self.client.get(url("legs_end", self.one)), f"bis {shown(day(10))}")
        done = self.end_post(day(10))
        self.assertRedirects(done, url("legs_detail", self.one), fetch_redirect_response=False)
        self.assertEqual(
            dict(LegAssignment.objects.filter(leg=self.one).values_list("metering_point_id", "valid_to")),
            {self.point.pk: day(10), other.pk: day(10)},
        )

    def test_a_member_with_a_planned_change_to_another_leg_does_not_block_the_end(self):
        # F-1 (b): the change stays planned; the membership in this LEG keeps its last day.
        other = make_metering_point(2, Direction.FEED_IN, self.place)
        assign_leg(self.point, self.one, day(-30))
        assign_leg(other, self.one, day(-20))
        assignments.assign(assignments.LEG, other, self.two, day(8))
        self.assertEqual(self.end_post(day(20)).status_code, 302)
        self.one.refresh_from_db()
        self.assertEqual(self.one.valid_to, day(20))
        self.assertEqual(LegAssignment.objects.get(metering_point=other, leg=self.one).valid_to, day(7))
        self.assertTrue(LegAssignment.objects.filter(metering_point=other, leg=self.two, valid_from=day(8)).exists())

    def test_only_members_with_a_planned_end_or_change_need_no_tick(self):
        # F-1 (c): none runs past the day, so the LEG ends without the tick.
        other = make_metering_point(2, Direction.FEED_IN, self.place)
        assign_leg(self.point, self.one, day(-30), day(5))
        assign_leg(other, self.one, day(-20))
        assignments.assign(assignments.LEG, other, self.two, day(8))
        self.assertEqual(self.end_post(day(20), tick=False).status_code, 302)
        self.one.refresh_from_db()
        self.assertEqual(self.one.valid_to, day(20))
        self.assertEqual(
            dict(LegAssignment.objects.filter(leg=self.one).values_list("metering_point_id", "valid_to")),
            {self.point.pk: day(5), other.pk: day(7)},
        )

    def test_a_membership_after_the_last_day_refuses_the_end(self):
        assign_leg(self.point, self.one, day(30))
        refused = self.client.post(
            url("legs_end", self.one), {"valid_to": day(20).isoformat(), "end_members": "1", "members": str(self.point.pk)}
        )
        self.assertContains(refused, "Ein Messpunkt kommt erst nach diesem Tag zur LEG.")
        self.one.refresh_from_db()
        self.assertIsNone(self.one.valid_to)

    def test_the_end_of_a_leg_is_taken_back_before_its_day_and_archived_after_it(self):
        assign_leg(self.point, self.one, day(-30), day(5))
        Leg.objects.filter(pk=self.one.pk).update(valid_to=day(5))
        dialog = url("legs_end_withdraw", self.one)
        page = self.client.get(dialog)
        for text in (
            f"LEG Eins endet nicht mehr am {shown(day(5))}.",
            "Die Messpunkte, deren Mitgliedschaft mit der LEG beendet wurde, bleiben beendet.",
            "Das wird im Verlauf festgehalten.",
        ):
            self.assertContains(page, text)
        self.client.post(dialog)
        self.one.refresh_from_db()
        self.assertIsNone(self.one.valid_to)
        self.assertEqual(history.entries_for(self.one).last().event, HistoryEvent.LEG_END_WITHDRAWN)
        self.assertEqual(self.client.get(dialog).status_code, 404)
        # After the last day: archive, never take back.
        Leg.objects.filter(pk=self.one.pk).update(valid_to=day(-1))
        LegAssignment.objects.filter(leg=self.one).update(valid_to=day(-1))
        detail = self.client.get(url("legs_detail", self.one))
        self.assertContains(detail, "LEG archivieren")
        self.assertNotContains(detail, "Ende zurücknehmen")
        refused = self.client.post(dialog, follow=True)
        self.assertContains(refused, "Das Ende kann nur vor dem letzten Tag zurückgenommen werden.")
        self.client.post(url("legs_archive", self.one))
        self.one.refresh_from_db()
        self.assertTrue(self.one.is_archived)

    # Refusals -----------------------------------------------------------------------------------

    def routes(self):
        member = assign_leg(self.point, self.one, day(-30), day(10))
        planned_point = make_metering_point(2, Direction.FEED_IN, self.place)
        assign_leg(planned_point, self.one, day(-30))
        planned = assignments.assign(assignments.LEG, planned_point, self.two, day(20))
        ending = make_leg("LEG Ende", valid_to=day(30))
        return member, planned, ending, [
            (url("metering_points_leg_end", planned_point), {"valid_to": day(5).isoformat(), "assignment": "1"}),
            (url("metering_points_leg_end_withdraw", self.point), {"assignment": str(member.pk)}),
            (url("metering_points_leg_switch_withdraw", planned_point), {"assignment": str(planned.pk)}),
            (url("legs_end", self.two), {"valid_to": day(30).isoformat(), "end_members": "1"}),
            (url("legs_end_withdraw", ending), {}),
        ]

    def test_an_account_without_staff_status_sees_nothing_and_changes_nothing(self):
        member, planned, ending, routes = self.routes()
        client = VerifiedClient()
        client.force_login(self.plain)
        for path, data in routes:
            with self.subTest(path=path):
                self.assertEqual(client.get(path).status_code, 404)
                self.assertEqual(client.post(path, data).status_code, 404)
        member.refresh_from_db()
        ending.refresh_from_db()
        self.assertEqual((member.valid_to, ending.valid_to), (day(10), day(30)))
        self.assertTrue(LegAssignment.objects.filter(pk=planned.pk).exists())
        self.two.refresh_from_db()
        self.assertIsNone(self.two.valid_to)

    def test_every_post_needs_the_csrf_token_and_unknown_ids_are_not_found(self):
        member, planned, ending, routes = self.routes()
        client = VerifiedClient(enforce_csrf_checks=True)
        client.force_login(self.staff)
        for path, data in routes:
            with self.subTest(path=path):
                self.assertEqual(client.post(path, data).status_code, 403)
        for name in (
            "metering_points_leg_end", "metering_points_leg_end_withdraw", "metering_points_leg_switch_withdraw",
            "legs_end", "legs_end_withdraw",
        ):
            with self.subTest(name=name):
                path = reverse(f"management:{name}", args=[999999])
                self.assertEqual(self.client.get(path).status_code, 404)
                self.assertEqual(self.client.post(path, {"assignment": "1"}).status_code, 404)
        member.refresh_from_db()
        ending.refresh_from_db()
        self.assertEqual((member.valid_to, ending.valid_to), (day(10), day(30)))
        self.assertTrue(LegAssignment.objects.filter(pk=planned.pk).exists())

    def test_the_dialogs_return_only_to_a_page_of_this_site(self):
        member, _planned, ending, _routes = self.routes()
        for hostile in HOSTILE:
            with self.subTest(hostile=hostile):
                page = self.client.get(url("metering_points_leg_end_withdraw", self.point), {"next": hostile})
                self.assertNotContains(page, "evil.example")
                page = self.client.get(url("legs_end", self.two), {"next": hostile})
                self.assertNotContains(page, "evil.example")
        done = self.client.post(
            url("metering_points_leg_end_withdraw", self.point), {"assignment": str(member.pk), "next": HOSTILE[0]}
        )
        self.assertRedirects(done, url("metering_points_detail", self.point), fetch_redirect_response=False)
        done = self.client.post(url("legs_end_withdraw", ending), {"next": HOSTILE[1]})
        self.assertRedirects(done, url("legs_detail", ending), fetch_redirect_response=False)
