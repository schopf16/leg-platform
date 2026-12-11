"""Rules for the assignments of a metering point to a person or to a LEG (D-077); views only call them.

* A new assignment must start after the last one; the previous one ends the day before (no gap, no overlap)
  unless it had ended earlier.
* An open assignment is ended with "ends on" and stays in the history.
* Only an assignment that never took effect (starts in the future, never ended) can be deleted; that undoes
  the change of the previous one.
* An assignment with a later one is neither ended nor reopened: the later one is taken back first (D-144).
* A LEG with a last day (``Leg.valid_to``) takes no new assignment, and no membership of it is reopened (D-144).
* Every change is one transaction that locks the metering point and is written to its history. A LEG is locked
  before the metering point (the order of ``assign``, ``leg_switch.switch_leg`` and ``leg_services.end_leg``).
"""

from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from leg_platform.accounts import security_log
from leg_platform.community import history
from leg_platform.community.history import HistoryEvent
from leg_platform.community.models import Leg, LegAssignment, MeteringPoint, PersonAssignment

PERSON = "person"
LEG = "leg"

_KINDS = {
    PERSON: {
        "model": PersonAssignment,
        "subject": "person",
        "assigned": HistoryEvent.PERSON_ASSIGNED,
        "ended": HistoryEvent.PERSON_ASSIGNMENT_ENDED,
        "deleted": HistoryEvent.PERSON_ASSIGNMENT_DELETED,
    },
    LEG: {
        "model": LegAssignment,
        "subject": "leg",
        "assigned": HistoryEvent.LEG_ASSIGNED,
        "ended": HistoryEvent.LEG_ASSIGNMENT_ENDED,
        "deleted": HistoryEvent.LEG_ASSIGNMENT_DELETED,
    },
}


class AssignmentError(Exception):
    """A change that the rules refuse; ``code`` is one of: ``starts_not_after_previous``, ``end_before_start``,
    ``already_ended``, ``not_deletable``, ``not_a_person``, ``person_not_active``, ``leg_archived``, ``not_related``,
    ``point_archived``, ``already_has_leg``, ``later_assignment`` (a later assignment exists), ``leg_ended`` (the LEG
    has a last day), ``date_in_past`` (a LEG membership ends today or later, D-144), ``end_not_withdrawable`` (no end, or its day is reached), ``starts_not_after_end`` (a new LEG
    must start after the last day of the ended one)."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _kind(kind):
    try:
        return _KINDS[kind]
    except KeyError:
        raise ValueError(f"Unknown kind of assignment: {kind!r}") from None


def model_of(kind):
    return _kind(kind)["model"]


def in_force(kind, metering_point, on=None):
    """The assignment that is valid on the day, or None."""
    return model_of(kind).objects.in_force(on).filter(metering_point=metering_point).first()


def is_deletable(assignment, today=None):
    """Whether the assignment never took effect and was never ended (only then it may be deleted)."""
    today = today or timezone.localdate()
    return assignment.valid_from > today and assignment.valid_to is None


def assign(kind, metering_point, subject, valid_from, actor=None, today=None):
    """Assign a person (active account with a customer number) or a LEG from ``valid_from``; returns the assignment.

    Raises ``AssignmentError``. A person assignment in force now sets the retention obligation of the account
    (D-016; a future-dated one does not, M-1) and logs it in the security log. The person is re-read under a
    lock so a blocked or deactivated account is refused (L-1)."""
    spec = _kind(kind)
    model = spec["model"]
    today = today or timezone.localdate()
    with transaction.atomic():
        if kind == LEG:
            # Archived LEG takes no assignment (D-085); locked first, as ``switch_leg`` does (lock order).
            locked_leg = Leg.objects.select_for_update().get(pk=subject.pk)
            if locked_leg.is_archived:
                raise AssignmentError("leg_archived")
            # An ended LEG takes no new member (D-144): every membership must end on or before its last day.
            if locked_leg.valid_to is not None:
                raise AssignmentError("leg_ended")
        locked = MeteringPoint.objects.select_for_update().get(pk=metering_point.pk)
        if kind == PERSON:
            subject = _lock_person(subject)
        last = model.objects.select_for_update().filter(metering_point=locked).order_by("-valid_from").first()
        previous = None
        if last is not None:
            if valid_from <= last.valid_from:
                raise AssignmentError("starts_not_after_previous")
            if last.valid_to is None or last.valid_to >= valid_from:
                previous = last
        assignment = model(
            metering_point=locked,
            valid_from=valid_from,
            previous_assignment=previous,
            previous_valid_to=previous.valid_to if previous else None,
            **{spec["subject"]: subject},
        )
        if previous is not None:
            previous.valid_to = valid_from - timedelta(days=1)
            previous.save(update_fields=["valid_to", "updated_at"])
        assignment.save()
        if kind == PERSON and valid_from <= today and not subject.retention_obligation:
            # The person is now part of the accounting: the account is kept when closed (D-016).
            subject.set_retention_obligation()
            security_log.record(security_log.Event.RETENTION_OBLIGATION_SET, account=subject, actor=actor)
        history.record(
            locked, spec["assigned"], actor,
            {f"{spec['subject']}_id": subject.pk, "valid_from": valid_from.isoformat()},
        )
    return assignment


def _lock_person(person):
    """The account re-read under a lock: it must exist, be active and have a customer number."""
    user_model = type(person)
    try:
        fresh = user_model._base_manager.select_for_update().get(pk=person.pk)
    except user_model.DoesNotExist:
        raise AssignmentError("not_a_person") from None
    if fresh.customer_number_id is None:
        raise AssignmentError("not_a_person")
    if fresh.status != user_model.Status.ACTIVE:
        raise AssignmentError("person_not_active")
    return fresh


def has_later(assignment):
    """Whether the metering point has an assignment of the same kind that starts after this one."""
    return (
        type(assignment).objects.filter(metering_point_id=assignment.metering_point_id, valid_from__gt=assignment.valid_from)
        .exists()
    )


def end(kind, assignment, valid_to, actor=None, today=None):
    """End an open assignment on ``valid_to`` (the last day it is valid). Refused when a later assignment exists
    (``later_assignment``, D-144): that one is taken back first. A LEG membership ends today or later, never in the
    past (``date_in_past``, owner 2026-12-08); the person rule is unchanged."""
    spec = _kind(kind)
    today = today or timezone.localdate()
    if kind == LEG and valid_to < today:
        raise AssignmentError("date_in_past")
    with transaction.atomic():
        MeteringPoint.objects.select_for_update().get(pk=assignment.metering_point_id)
        fresh = spec["model"].objects.select_for_update().get(pk=assignment.pk)
        if fresh.valid_to is not None:
            raise AssignmentError("already_ended")
        if valid_to < fresh.valid_from:
            raise AssignmentError("end_before_start")
        if has_later(fresh):
            raise AssignmentError("later_assignment")
        fresh.valid_to = valid_to
        fresh.save(update_fields=["valid_to", "updated_at"])
        history.record(
            fresh.metering_point, spec["ended"], actor,
            {f"{spec['subject']}_id": getattr(fresh, f"{spec['subject']}_id"), "valid_to": valid_to.isoformat()},
        )
    assignment.valid_to = valid_to
    return fresh


def delete(kind, assignment, actor=None, today=None, event=None):
    """Delete an assignment that never took effect and undo the change of the previous one. ``event`` replaces the
    history event (``HistoryEvent.LEG_SWITCH_WITHDRAWN`` for "Take back the change", D-144). A former LEG that has a
    last day meanwhile is not reopened (``leg_ended``)."""
    spec = _kind(kind)
    model = spec["model"]
    with transaction.atomic():
        former_leg = None
        if kind == LEG and assignment.previous_assignment_id is not None:
            # The LEG before the metering point (lock order of ``assign``).
            former = model.objects.filter(pk=assignment.previous_assignment_id).values_list("leg_id", flat=True).first()
            if former is not None:
                former_leg = Leg.objects.select_for_update().get(pk=former)
        metering_point = MeteringPoint.objects.select_for_update().get(pk=assignment.metering_point_id)
        fresh = model.objects.select_for_update().get(pk=assignment.pk)
        if not is_deletable(fresh, today):
            raise AssignmentError("not_deletable")
        previous = fresh.previous_assignment
        if previous is not None:
            previous = model.objects.select_for_update().get(pk=previous.pk)
            # Undo only what this assignment changed (the previous one may have been ended on its own since).
            if previous.valid_to == fresh.valid_from - timedelta(days=1):
                restored = fresh.previous_valid_to
                if kind == LEG:
                    # ``former_leg`` is the LEG of ``previous`` (read from the same id before the locks).
                    _check_reopen(former_leg, restored)
                previous.valid_to = restored
                previous.save(update_fields=["valid_to", "updated_at"])
        detail = {f"{spec['subject']}_id": getattr(fresh, f"{spec['subject']}_id"),
                  "valid_from": fresh.valid_from.isoformat()}
        fresh.delete()
        history.record(metering_point, event or spec["deleted"], actor, detail)


def _check_reopen(leg, valid_to):
    """A LEG membership may run until ``valid_to`` (None: open) only while the LEG is live and has no earlier last day."""
    if leg.is_archived:
        raise AssignmentError("leg_archived")
    if leg.valid_to is not None and (valid_to is None or valid_to > leg.valid_to):
        raise AssignmentError("leg_ended")


def withdraw_leg_end(assignment, actor=None, today=None):
    """Take back the planned end of a LEG membership (D-144): ``valid_to`` becomes empty again. Only while the last
    day lies in the future and no later LEG assignment exists; never for a LEG that has a last day itself or is
    archived. Raises ``AssignmentError`` (``end_not_withdrawable``, ``later_assignment``, ``leg_ended``,
    ``leg_archived``)."""
    today = today or timezone.localdate()
    with transaction.atomic():
        leg = Leg.objects.select_for_update().get(pk=assignment.leg_id)
        metering_point = MeteringPoint.objects.select_for_update().get(pk=assignment.metering_point_id)
        fresh = LegAssignment.objects.select_for_update().get(pk=assignment.pk)
        if fresh.valid_to is None or fresh.valid_to <= today:
            raise AssignmentError("end_not_withdrawable")
        if has_later(fresh):
            raise AssignmentError("later_assignment")
        _check_reopen(leg, None)
        detail = {"leg_id": fresh.leg_id, "valid_to": fresh.valid_to.isoformat()}
        fresh.valid_to = None
        fresh.save(update_fields=["valid_to", "updated_at"])
        history.record(metering_point, HistoryEvent.LEG_ASSIGNMENT_END_WITHDRAWN, actor, detail)
    assignment.valid_to = None
    return fresh
