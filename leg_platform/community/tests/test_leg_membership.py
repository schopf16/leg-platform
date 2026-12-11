"""The end of a LEG membership and the end of a LEG (D-144), tested at service level: "Remove from LEG", "Take back
the end", "Take back the change", a new LEG after a gap, the last day of a LEG with the memberships it ends, the
archive rule and the period of a member. The pages are in ``management/tests/test_leg_membership_pages.py``."""

from datetime import timedelta

from django.test import TestCase, tag
from django.utils import timezone

from leg_platform.accounts.tests.helpers import create_active_user
from leg_platform.community import assignments, history, leg_list, leg_services, leg_switch, legs
from leg_platform.community.archived import Archived
from leg_platform.community.history import HistoryEvent
from leg_platform.community.models import Direction, Leg, LegAssignment
from leg_platform.community.tests.helpers import assign_leg, make_leg, make_location, make_metering_point

TODAY = timezone.localdate()


def day(offset):
    return TODAY + timedelta(days=offset)


def periods(point):
    return list(LegAssignment.objects.filter(metering_point=point).order_by("valid_from").values_list("leg__name", "valid_from", "valid_to"))


def events(subject):
    return [entry.event for entry in history.entries_for(subject)]


@tag("mariadb")
class MembershipEndTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = create_active_user("staff.person@example.org")
        cls.place = make_location()
        cls.one = make_leg("LEG One")
        cls.two = make_leg("LEG Two")

    def setUp(self):
        self.point = make_metering_point(1, Direction.CONSUMPTION, self.place)

    def code(self, call, *args, **kwargs):
        with self.assertRaises(assignments.AssignmentError) as caught:
            call(*args, **kwargs)
        return caught.exception.code

    def test_remove_from_leg_ends_the_open_membership_and_the_card_state_follows(self):
        member = assign_leg(self.point, self.one, day(-30))
        state = leg_switch.membership(self.point, TODAY)
        self.assertTrue(state.can_end)
        self.assertFalse(state.can_withdraw_end or state.can_withdraw_switch or state.after_end)
        # No past date for a LEG membership (owner 2026-12-08); before the first day of a planned one: refused.
        self.assertEqual(self.code(assignments.end, assignments.LEG, member, day(-1)), "date_in_past")
        self.assertEqual(
            self.code(assignments.end, assignments.LEG, member, day(-31), today=day(-40)), "end_before_start"
        )
        assignments.end(assignments.LEG, member, day(10), self.actor)
        self.assertEqual(periods(self.point), [("LEG One", day(-30), day(10))])
        self.assertEqual(history.entries_for(self.point).last().detail, {"leg_id": self.one.pk, "valid_to": day(10).isoformat()})
        state = leg_switch.membership(self.point, TODAY)
        self.assertFalse(state.can_end)
        self.assertTrue(state.can_withdraw_end)
        self.assertTrue(state.after_end)

    def test_an_end_is_refused_while_a_later_membership_is_planned(self):
        member = assign_leg(self.point, self.one, day(-30))
        assignments.assign(assignments.LEG, self.point, self.two, day(20))
        # The change ended the membership the day before: there is nothing open to end.
        self.assertEqual(self.code(assignments.end, assignments.LEG, member, day(5)), "already_ended")
        # Even an open one with a later membership is not ended: the change is taken back first.
        LegAssignment.objects.filter(pk=member.pk).update(valid_to=None)
        self.assertEqual(self.code(assignments.end, assignments.LEG, member, day(5)), "later_assignment")
        self.assertFalse(leg_switch.membership(self.point, TODAY).can_end)

    def test_the_end_is_taken_back_only_before_its_day_and_without_a_later_membership(self):
        member = assign_leg(self.point, self.one, day(-30), day(10))
        assignments.withdraw_leg_end(member, self.actor, today=TODAY)
        member.refresh_from_db()
        self.assertIsNone(member.valid_to)
        entry = history.entries_for(self.point).last()
        self.assertEqual(entry.event, HistoryEvent.LEG_ASSIGNMENT_END_WITHDRAWN)
        self.assertEqual(entry.detail, {"leg_id": self.one.pk, "valid_to": day(10).isoformat()})
        # No end, or its day is reached: nothing to take back.
        self.assertEqual(self.code(assignments.withdraw_leg_end, member, today=TODAY), "end_not_withdrawable")
        LegAssignment.objects.filter(pk=member.pk).update(valid_to=TODAY)
        self.assertEqual(self.code(assignments.withdraw_leg_end, member, today=TODAY), "end_not_withdrawable")
        # A later membership is taken back first.
        LegAssignment.objects.filter(pk=member.pk).update(valid_to=day(10))
        assignments.assign(assignments.LEG, self.point, self.two, day(20))
        self.assertEqual(self.code(assignments.withdraw_leg_end, member, today=TODAY), "later_assignment")
        self.assertEqual(periods(self.point)[0][2], day(10))

    def test_the_end_is_not_taken_back_in_an_ended_or_archived_leg(self):
        member = assign_leg(self.point, self.one, day(-30), day(10))
        Leg.objects.filter(pk=self.one.pk).update(valid_to=day(10))
        self.assertEqual(self.code(assignments.withdraw_leg_end, member, today=TODAY), "leg_ended")
        Leg.objects.filter(pk=self.one.pk).update(valid_to=None, is_archived=True)
        self.assertEqual(self.code(assignments.withdraw_leg_end, member, today=TODAY), "leg_archived")
        self.assertFalse(leg_switch.membership(self.point, TODAY).can_withdraw_end)
        self.assertEqual(periods(self.point)[0][2], day(10))

    def test_take_back_the_change_restores_the_former_membership(self):
        assign_leg(self.point, self.one, day(-30))
        planned = assignments.assign(assignments.LEG, self.point, self.two, day(20))
        state = leg_switch.membership(self.point, TODAY)
        self.assertEqual((state.current.leg, state.planned.leg), (self.one, self.two))
        self.assertTrue(state.can_withdraw_switch)
        self.assertFalse(state.can_end or state.can_withdraw_end)
        # Another id than the shown one is refused.
        self.assertEqual(self.code(leg_switch.withdraw_switch, self.point, planned.pk + 1000, today=TODAY), "not_deletable")
        leg_switch.withdraw_switch(self.point, planned.pk, self.actor, today=TODAY)
        self.assertEqual(periods(self.point), [("LEG One", day(-30), None)])
        entry = history.entries_for(self.point).last()
        self.assertEqual(entry.event, HistoryEvent.LEG_SWITCH_WITHDRAWN)
        self.assertEqual(entry.detail, {"leg_id": self.two.pk, "valid_from": day(20).isoformat()})
        # Nothing planned any more.
        self.assertEqual(self.code(leg_switch.withdraw_switch, self.point, planned.pk, today=TODAY), "not_deletable")

    def test_a_change_that_started_or_a_former_leg_that_ended_is_not_taken_back(self):
        assign_leg(self.point, self.one, day(-30))
        planned = assignments.assign(assignments.LEG, self.point, self.two, day(20))
        self.assertEqual(self.code(leg_switch.withdraw_switch, self.point, planned.pk, today=day(20)), "not_deletable")
        # The former LEG got its last day meanwhile: its membership is not reopened.
        Leg.objects.filter(pk=self.one.pk).update(valid_to=day(19))
        self.assertEqual(self.code(leg_switch.withdraw_switch, self.point, planned.pk, today=TODAY), "leg_ended")
        self.assertEqual(len(periods(self.point)), 2)

    def test_after_an_end_a_new_leg_is_planned_from_a_later_day_with_a_gap(self):
        member = assign_leg(self.point, self.one, day(-30), day(10))
        # On or before the last day: refused; the day after or later: assigned, the old membership keeps its end.
        for start in (day(10), day(5)):
            with self.subTest(start=start):
                self.assertEqual(
                    self.code(leg_services.assign_metering_point, self.two, self.point, start, today=TODAY),
                    "starts_not_after_end",
                )
        leg_services.assign_metering_point(self.two, self.point, day(15), self.actor, today=TODAY)
        self.assertEqual(periods(self.point), [("LEG One", day(-30), day(10)), ("LEG Two", day(15), None)])
        member.refresh_from_db()
        self.assertEqual(member.valid_to, day(10))
        state = leg_switch.membership(self.point, TODAY)
        self.assertEqual(state.planned.leg, self.two)
        self.assertTrue(state.can_withdraw_switch)
        # Taking back that change leaves the end of the old membership as it was (no change of it to undo).
        leg_switch.withdraw_switch(self.point, state.planned.pk, today=TODAY)
        self.assertEqual(periods(self.point), [("LEG One", day(-30), day(10))])

    def test_a_point_with_an_open_membership_is_not_assigned_from_the_leg_page(self):
        assign_leg(self.point, self.one, day(-30))
        self.assertEqual(
            self.code(leg_services.assign_metering_point, self.two, self.point, day(40), today=TODAY), "already_has_leg"
        )

    def test_the_change_of_leg_after_an_end_keeps_the_gap(self):
        assign_leg(self.point, self.one, day(-30), day(10))
        leg_switch.switch_leg(self.point, self.two, day(30), today=TODAY)
        self.assertEqual(periods(self.point), [("LEG One", day(-30), day(10)), ("LEG Two", day(30), None)])

    def test_a_new_leg_starts_today_or_later_never_in_the_past(self):
        # Owner 2026-12-11: no past first day, for the assignment from the LEG page and for the change of LEG.
        self.assertEqual(
            self.code(leg_services.assign_metering_point, self.one, self.point, day(-1), today=TODAY), "date_in_past"
        )
        self.assertFalse(LegAssignment.objects.filter(metering_point=self.point).exists())
        leg_services.assign_metering_point(self.one, self.point, TODAY, self.actor, today=TODAY)
        self.assertEqual(self.code(leg_switch.switch_leg, self.point, self.two, day(-1), today=TODAY), "date_in_past")
        made = leg_switch.switch_leg(self.point, self.two, day(1), actor=self.actor, today=TODAY)
        self.assertEqual([assignment.valid_from for assignment in made], [day(1)])
        other = make_metering_point(2, Direction.FEED_IN, self.place)
        leg_switch.switch_leg(other, self.one, TODAY, today=TODAY)  # today is allowed
        self.assertEqual(periods(other), [("LEG One", TODAY, None)])

    def test_an_ended_leg_takes_no_new_member_by_any_way(self):
        ended = make_leg("LEG Ended", valid_to=day(30))
        self.assertEqual(self.code(assignments.assign, assignments.LEG, self.point, ended, day(1)), "leg_ended")
        self.assertEqual(self.code(leg_switch.switch_leg, self.point, ended, day(1), today=TODAY), "leg_ended")
        self.assertEqual(self.code(leg_services.assign_metering_point, ended, self.point, day(1), today=TODAY), "leg_ended")
        self.assertFalse(LegAssignment.objects.filter(leg=ended).exists())


@tag("mariadb")
class LegEndTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = create_active_user("staff.person@example.org")
        cls.place = make_location()

    def setUp(self):
        self.leg = make_leg("LEG End")
        self.open_point = make_metering_point(1, Direction.CONSUMPTION, self.place)
        self.open = assign_leg(self.open_point, self.leg, day(-30))
        self.closed_point = make_metering_point(2, Direction.FEED_IN, self.place)
        self.closed = assign_leg(self.closed_point, self.leg, day(-30), day(5))

    def code(self, call, *args, **kwargs):
        with self.assertRaises(leg_services.LegEndError) as caught:
            call(*args, **kwargs)
        return caught.exception.code

    def test_open_memberships_need_the_tick_and_end_on_the_same_day(self):
        self.assertEqual(self.code(leg_services.end_leg, self.leg, day(20)), "members_open")
        self.leg.refresh_from_db()
        self.assertIsNone(self.leg.valid_to)
        leg_services.end_leg(
            self.leg, day(20), end_members=True, expected_points=[self.open_point.pk, self.closed_point.pk],
            actor=self.actor,
        )
        self.leg.refresh_from_db()
        self.open.refresh_from_db()
        self.closed.refresh_from_db()
        self.assertEqual((self.leg.valid_to, self.open.valid_to, self.closed.valid_to), (day(20), day(20), day(5)))
        self.assertEqual(history.entries_for(self.leg).last().event, HistoryEvent.LEG_ENDED)
        self.assertEqual(history.entries_for(self.leg).last().detail, {"valid_to": day(20).isoformat(), "members_ended": 1})
        self.assertEqual(history.entries_for(self.open_point).last().event, HistoryEvent.LEG_ASSIGNMENT_ENDED)
        self.assertEqual(events(self.closed_point), [])
        self.assertEqual(self.code(leg_services.end_leg, self.leg, day(30)), "already_ended")

    def test_the_last_day_of_a_leg_is_today_or_later(self):
        both = [self.open_point.pk, self.closed_point.pk]
        self.assertEqual(
            self.code(leg_services.end_leg, self.leg, day(-1), end_members=True, expected_points=both), "date_in_past"
        )
        leg_services.end_leg(self.leg, TODAY, end_members=True, expected_points=both)
        self.leg.refresh_from_db()
        self.assertEqual(self.leg.valid_to, TODAY)

    def test_a_membership_with_a_later_end_is_cut_to_the_last_day(self):
        LegAssignment.objects.filter(pk=self.closed.pk).update(valid_to=day(40))
        leg_services.end_leg(
            self.leg, day(20), end_members=True, expected_points=[self.open_point.pk, self.closed_point.pk]
        )
        self.closed.refresh_from_db()
        self.assertEqual(self.closed.valid_to, day(20))

    def test_a_membership_that_starts_after_the_last_day_refuses_it(self):
        late = make_metering_point(3, location=self.place)
        assign_leg(late, self.leg, day(25))
        self.assertEqual(
            self.code(leg_services.end_leg, self.leg, day(20), end_members=True, expected_points=[self.open_point.pk, self.closed_point.pk, late.pk]),
            "members_after_end",
        )
        # Planned to start on or before the day: it ends on that day.
        leg_services.end_leg(
            self.leg, day(25), end_members=True, expected_points=[self.open_point.pk, self.closed_point.pk, late.pk], actor=self.actor
        )
        self.assertEqual(LegAssignment.objects.get(metering_point=late).valid_to, day(25))

    def test_other_points_than_the_dialog_listed_are_refused(self):
        other = make_metering_point(4, location=self.place)
        assign_leg(other, self.leg, day(-3))
        for expected in ([self.open_point.pk, self.closed_point.pk], [self.open_point.pk, self.closed_point.pk, other.pk, 999999], []):
            with self.subTest(expected=expected):
                self.assertEqual(
                    self.code(leg_services.end_leg, self.leg, day(20), end_members=True, expected_points=expected),
                    "members_changed",
                )
        self.assertEqual(LegAssignment.objects.filter(leg=self.leg, valid_to__isnull=True).count(), 2)
        self.leg.refresh_from_db()
        self.assertIsNone(self.leg.valid_to)

    def test_planned_ends_and_changes_to_another_leg_are_listed_but_left_alone(self):
        # F-1: a member whose last day lies on or before the chosen day, and one with a planned change to another LEG.
        other_leg = make_leg("LEG Other")
        switching = make_metering_point(5, location=self.place)
        assign_leg(switching, self.leg, day(-30))
        assignments.assign(assignments.LEG, switching, other_leg, day(8))
        listed = set(leg_services.listed_memberships(self.leg, TODAY).values_list("metering_point_id", flat=True))
        self.assertEqual(listed, {self.open_point.pk, self.closed_point.pk, switching.pk})
        self.assertEqual(
            self.code(leg_services.end_leg, self.leg, day(20), end_members=True, expected_points=[self.open_point.pk]),
            "members_changed",
        )
        leg_services.end_leg(self.leg, day(20), end_members=True, expected_points=sorted(listed), actor=self.actor)
        self.assertEqual(
            dict(LegAssignment.objects.filter(leg=self.leg).values_list("metering_point_id", "valid_to")),
            {self.open_point.pk: day(20), self.closed_point.pk: day(5), switching.pk: day(7)},
        )
        self.assertEqual(history.entries_for(self.leg).last().detail, {"valid_to": day(20).isoformat(), "members_ended": 1})

    def test_foreign_posted_ids_are_refused_and_never_locked(self):
        from unittest.mock import patch

        from leg_platform.community.models import MeteringPoint

        foreign = make_metering_point(9, location=self.place)  # in no LEG
        locked = []
        original = MeteringPoint.objects.select_for_update

        def spy(*args, **kwargs):
            queryset = original(*args, **kwargs)
            real_filter = queryset.filter

            def recording_filter(*f_args, **f_kwargs):
                locked.extend(f_kwargs.get("pk__in", ()))
                return real_filter(*f_args, **f_kwargs)

            queryset.filter = recording_filter
            return queryset

        with patch.object(MeteringPoint.objects, "select_for_update", spy):
            self.assertEqual(
                self.code(
                    leg_services.end_leg, self.leg, day(20), end_members=True,
                    expected_points=[self.open_point.pk, self.closed_point.pk, foreign.pk, 999999],
                ),
                "members_changed",
            )
        self.assertEqual(sorted(locked), sorted([self.open_point.pk, self.closed_point.pk]))
        self.leg.refresh_from_db()
        self.assertIsNone(self.leg.valid_to)

    def test_a_leg_without_running_memberships_ends_without_the_tick_and_the_end_is_taken_back_before_its_day(self):
        LegAssignment.objects.filter(pk=self.open.pk).update(valid_to=day(3))
        # Both memberships are still listed (their ends lie ahead) though none runs past the day: no tick needed.
        leg_services.end_leg(self.leg, day(10), expected_points=[self.open_point.pk, self.closed_point.pk], actor=self.actor)
        self.leg.refresh_from_db()
        self.assertEqual(self.leg.valid_to, day(10))
        self.assertEqual(self.code(leg_services.withdraw_end, self.leg, today=day(10)), "end_not_withdrawable")
        leg_services.withdraw_end(self.leg, self.actor, today=TODAY)
        self.leg.refresh_from_db()
        self.assertIsNone(self.leg.valid_to)
        self.assertEqual(history.entries_for(self.leg).last().event, HistoryEvent.LEG_END_WITHDRAWN)
        self.assertEqual(self.code(leg_services.withdraw_end, self.leg, today=TODAY), "end_not_withdrawable")

    def test_taking_back_the_end_of_the_leg_does_not_reopen_its_members(self):
        leg_services.end_leg(self.leg, day(20), end_members=True, expected_points=[self.open_point.pk, self.closed_point.pk])
        leg_services.withdraw_end(self.leg, today=TODAY)
        self.open.refresh_from_db()
        self.assertEqual(self.open.valid_to, day(20))

    def test_an_archived_leg_is_not_ended(self):
        Leg.objects.filter(pk=self.leg.pk).update(is_archived=True)
        with self.assertRaises(Archived):
            leg_services.end_leg(self.leg, day(20), end_members=True)
        with self.assertRaises(Archived):
            leg_services.withdraw_end(self.leg)

    def test_a_leg_is_archived_only_after_its_last_day_or_without_any_member_ever(self):
        self.assertEqual(self.code(leg_services.set_archived, self.leg, True), "not_ended")
        leg_services.end_leg(self.leg, day(20), end_members=True, expected_points=[self.open_point.pk, self.closed_point.pk])
        for today in (TODAY, day(20)):
            with self.subTest(today=today):
                self.assertEqual(self.code(leg_services.set_archived, self.leg, True, today=today), "not_ended")
        self.assertTrue(leg_services.set_archived(self.leg, True, today=day(21)).is_archived)
        self.assertFalse(leg_services.set_archived(self.leg, False).is_archived)  # restoring is always possible
        empty = make_leg("LEG Empty")
        self.assertTrue(leg_services.may_archive(empty))
        self.assertTrue(leg_services.set_archived(empty, True).is_archived)

    def test_the_members_carry_the_period_of_their_membership(self):
        summary = legs.summaries([self.leg], 10, TODAY)[self.leg.pk]
        rows = {row.point.pk: (row.since, row.until) for row in leg_list.members(self.leg, summary, 10, TODAY)}
        self.assertEqual(rows, {self.open_point.pk: (day(-30), None), self.closed_point.pk: (day(-30), day(5))})
        # A membership that ended yesterday is not a member any more (as before D-144).
        self.assertNotIn(self.closed_point.pk, {row.point.pk for row in leg_list.members(self.leg, summary, 10, day(6))})
