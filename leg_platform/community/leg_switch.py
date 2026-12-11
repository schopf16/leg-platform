"""Changing the LEG of a metering point together with related ones (D-079), and the state of its membership (D-144).

Shared by the metering point page and the LEG page. The other metering points of the same person at the same
location may move along (user-ticked, none preselected); the date applies to all. One transaction: if one
assignment is refused, none is made.
"""

from dataclasses import dataclass

from django.db import transaction
from django.db.models import Exists, F, OuterRef
from django.utils import timezone

from leg_platform.community import assignments
from leg_platform.community.history import HistoryEvent
from leg_platform.community.models import Leg, LegAssignment, MeteringPoint, PersonAssignment


@dataclass(frozen=True)
class Membership:
    """The LEG membership of a metering point as the card "LEG" shows it (D-144). ``current``: the membership in force
    today, else the next planned one (None: no LEG now or later); ``planned``: a later membership that starts after
    ``current`` (a planned change of LEG). Past memberships are only in the history."""

    current: LegAssignment | None
    planned: LegAssignment | None
    today: object

    @property
    def can_end(self):
        """"Remove from LEG": a membership without an end and nothing planned after it."""
        return self.current is not None and self.current.valid_to is None and self.planned is None

    @property
    def can_withdraw_end(self):
        """"Take back the end": the last day lies in the future, nothing is planned after it, the LEG has no end."""
        current = self.current
        return (
            current is not None and current.valid_to is not None and current.valid_to > self.today
            and self.planned is None and current.leg.valid_to is None and not current.leg.is_archived
        )

    @property
    def can_withdraw_switch(self):
        """"Take back the change": the planned membership has not started and was never ended."""
        return self.planned is not None and assignments.is_deletable(self.planned, self.today)

    @property
    def after_end(self):
        """The membership has a last day and nothing is planned after it: a new LEG starts after that day."""
        return self.current is not None and self.current.valid_to is not None and self.planned is None


def membership(metering_point, today=None):
    """The ``Membership`` of the metering point on the day."""
    today = today or timezone.localdate()
    found = list(
        LegAssignment.objects.not_ended(today).filter(metering_point=metering_point)
        .select_related("leg").order_by("valid_from")[:2]
    )
    return Membership(found[0] if found else None, found[1] if len(found) > 1 else None, today)


def withdraw_switch(metering_point, expected_id, actor=None, today=None):
    """Take back a planned change of LEG (D-144): the planned membership is deleted and the former one runs on as
    before. ``expected_id`` is the membership the page showed; another one is refused (``not_deletable``)."""
    today = today or timezone.localdate()
    planned = membership(metering_point, today).planned
    if planned is None or planned.pk != expected_id:
        raise assignments.AssignmentError("not_deletable")
    assignments.delete(assignments.LEG, planned, actor, today, event=HistoryEvent.LEG_SWITCH_WITHDRAWN)


def current_assignment(kind, metering_point, today=None):
    """The assignment that is valid today, else the next one that starts later, or None."""
    today = today or timezone.localdate()
    return (
        assignments.model_of(kind)
        .objects.not_ended(today)
        .filter(metering_point=metering_point)
        .select_related(*("leg",) if kind == assignments.LEG else ("person",))
        .order_by("valid_from")
        .first()
    )


def related_points(metering_point, today=None):
    """The other non-archived metering points of the same person at the same location, by number."""
    today = today or timezone.localdate()
    if metering_point.location_id is None:
        return []
    person = current_assignment(assignments.PERSON, metering_point, today)
    if person is None:
        return []
    same_person = PersonAssignment.objects.not_ended(today).filter(
        metering_point=OuterRef("pk"), person_id=person.person_id
    )
    return list(
        MeteringPoint.objects.filter(location_id=metering_point.location_id, is_archived=False)
        .exclude(pk=metering_point.pk)
        .filter(Exists(same_person))
        .select_related("location")
        .order_by(F("number").asc(nulls_last=True), "pk")
    )


def switch_leg(metering_point, leg, valid_from, also=(), actor=None, today=None):
    """Assign ``leg`` from ``valid_from`` to the metering point and ``also`` (each must be in ``related_points``);
    the previous LEG ends the day before. A point that already has this LEG is skipped. Returns the new
    assignments; raises ``AssignmentError`` (``date_in_past``: the first day is today or later, owner 2026-12-11)."""
    today = today or timezone.localdate()
    if valid_from < today:
        raise assignments.AssignmentError("date_in_past")
    with transaction.atomic():
        fresh_leg = Leg.objects.select_for_update().get(pk=leg.pk)
        if fresh_leg.is_archived:
            raise assignments.AssignmentError("leg_archived")
        allowed = {point.pk for point in related_points(metering_point, today)}
        if any(point.pk not in allowed for point in also):
            raise assignments.AssignmentError("not_related")
        # Lock in ascending id order so switches sharing points cannot deadlock.
        ids = sorted({metering_point.pk, *(point.pk for point in also)})
        list(MeteringPoint.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
        made = []
        for point in (metering_point, *also):
            current = current_assignment(assignments.LEG, point, today)
            if current is not None and current.leg_id == fresh_leg.pk and point.pk != metering_point.pk:
                continue
            made.append(assignments.assign(assignments.LEG, point, fresh_leg, valid_from, actor, today))
    return made
