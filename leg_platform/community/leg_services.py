"""Creating, changing, ending, archiving and deleting a LEG (D-080, D-144).

Every change is one transaction with its history entry (old/new quota and changed field names, never remark
text). The name is unique ignoring case and accents, stored with collapsed white space; a quota needs its
date; a LEG is deleted only if no metering point was ever assigned to it, otherwise it is ended and, after its
last day, archived (D-144).
"""

from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from leg_platform.community import addressing, archived, assignments, history, legs
from leg_platform.community.history import HistoryEvent
from leg_platform.community.models import HistoryEntry, Leg, LegAssignment, MeteringPoint

Archived = archived.Archived


class DuplicateName(Exception):
    """A LEG with this name exists."""


class NotDeletable(Exception):
    """A metering point was assigned to the LEG at some time: it is archived, not deleted."""


class LegEndError(Exception):
    """Ending, taking back the end or archiving refused (D-144); ``code``: ``already_ended``, ``members_after_end``
    (a membership starts after the last day), ``date_in_past`` (the last day lies before today), ``members_open`` (memberships run past the day and the box was not
    ticked), ``members_changed`` (other memberships than the dialog showed), ``end_not_withdrawable`` (no end, or
    its day is reached), ``not_ended`` (archiving before the day after the last day)."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def normalise_name(name):
    return addressing.collapse(name)


def name_in_use(name, exclude_pk=None):
    """Whether another LEG has this name (case and accents ignored)."""
    queryset = Leg.objects.filter(name__iexact=normalise_name(name))
    if exclude_pk is not None:
        queryset = queryset.exclude(pk=exclude_pk)
    return queryset.exists()


def _quota_pair(quota_percent, checked_on):
    """No quota, no date (the date belongs to the value)."""
    if quota_percent is None:
        return None, None
    if checked_on is None:
        raise ValueError("A quota needs the day it was checked.")
    return quota_percent, checked_on


def _text(value):
    """A history detail value: quota without trailing zeros, a day as ISO text."""
    if value is None:
        return None
    return legs.quota_number(value) if isinstance(value, Decimal) else str(value)


def create_leg(name, quota_percent=None, checked_on=None, remark="", actor=None):
    quota_percent, checked_on = _quota_pair(quota_percent, checked_on)
    name = normalise_name(name)
    if name_in_use(name):
        raise DuplicateName
    try:
        with transaction.atomic():
            leg = Leg.objects.create(
                name=name, production_quota_percent=quota_percent, quota_checked_on=checked_on,
                remark=(remark or "").strip(),
            )
            history.record(leg, HistoryEvent.CREATED, actor)
    except IntegrityError as error:
        # Concurrent requests with the same name: the unique column decides.
        if name_in_use(name):
            raise DuplicateName from error
        raise
    return leg


def update_quota(leg, quota_percent, checked_on, actor=None):
    """Quota and date are saved together; nothing is written if both are unchanged."""
    quota_percent, checked_on = _quota_pair(quota_percent, checked_on)
    with transaction.atomic():
        fresh = Leg.objects.select_for_update().get(pk=leg.pk)
        archived.ensure_open(fresh, archived.LEG)
        if fresh.production_quota_percent == quota_percent and fresh.quota_checked_on == checked_on:
            return fresh
        detail = {
            "old": _text(fresh.production_quota_percent), "new": _text(quota_percent),
            "old_checked_on": _text(fresh.quota_checked_on), "new_checked_on": _text(checked_on),
        }
        fresh.production_quota_percent, fresh.quota_checked_on = quota_percent, checked_on
        fresh.save(update_fields=["production_quota_percent", "quota_checked_on", "updated_at"])
        history.record(fresh, HistoryEvent.QUOTA_CHANGED, actor, detail)
    return fresh


def update_master_data(leg, name, remark, actor=None):
    """Name and remark; the history entry names the changed fields, not their text."""
    name = normalise_name(name)
    remark = (remark or "").strip()
    if name_in_use(name, exclude_pk=leg.pk):
        raise DuplicateName
    try:
        with transaction.atomic():
            fresh = Leg.objects.select_for_update().get(pk=leg.pk)
            archived.ensure_open(fresh, archived.LEG)
            changed = [field for field, value in (("name", name), ("remark", remark)) if getattr(fresh, field) != value]
            if not changed:
                return fresh
            fresh.name, fresh.remark = name, remark
            fresh.save(update_fields=["name", "remark", "updated_at"])
            history.record(fresh, HistoryEvent.MASTER_DATA_CHANGED, actor, {"fields": changed})
    except IntegrityError as error:
        if name_in_use(name, exclude_pk=leg.pk):
            raise DuplicateName from error
        raise
    return fresh


def may_archive(leg, today=None):
    """A LEG is archived only after its last day, or when no metering point was ever assigned to it (D-144)."""
    today = today or timezone.localdate()
    return (leg.valid_to is not None and leg.valid_to < today) or can_delete(leg)


def set_archived(leg, archived, actor=None, today=None):
    """Archive or restore; archiving raises ``LegEndError("not_ended")`` unless ``may_archive``."""
    with transaction.atomic():
        fresh = Leg.objects.select_for_update().get(pk=leg.pk)
        if archived and not fresh.is_archived and not may_archive(fresh, today):
            raise LegEndError("not_ended")
        if fresh.is_archived != archived:
            fresh.is_archived = archived
            fresh.save(update_fields=["is_archived", "updated_at"])
            history.record(fresh, HistoryEvent.ARCHIVED if archived else HistoryEvent.UNARCHIVED, actor)
    return fresh


def can_delete(leg):
    """No metering point was ever assigned to the LEG (also none that moved on)."""
    return not LegAssignment.objects.filter(leg=leg).exists()


def assign_metering_point(leg, metering_point, valid_from, actor=None, today=None):
    """Assign a metering point that has no LEG membership without an end (none in force, none planned) to the LEG from
    ``valid_from`` (the LEG page, D-095). A membership with a last day may still run: the new one then starts after
    that day, a gap is allowed (D-144). Locks the LEG, then the point (the order of ``assignments.assign``); refuses
    an archived or ended LEG, an archived point and a point that has a LEG meanwhile (``AssignmentError``:
    ``leg_archived``, ``leg_ended``, ``point_archived``, ``already_has_leg``, ``starts_not_after_end``,
    ``date_in_past`` (the first day is today or later, owner 2026-12-11);
    ``leg_missing`` and ``point_missing`` when one was deleted meanwhile, L-7). A move from another LEG is
    ``leg_switch.switch_leg``."""
    today = today or timezone.localdate()
    if valid_from < today:
        raise assignments.AssignmentError("date_in_past")
    with transaction.atomic():
        try:
            locked_leg = Leg.objects.select_for_update().get(pk=leg.pk)
        except Leg.DoesNotExist:
            raise assignments.AssignmentError("leg_missing") from None
        if locked_leg.is_archived:
            raise assignments.AssignmentError("leg_archived")
        if locked_leg.valid_to is not None:
            raise assignments.AssignmentError("leg_ended")
        try:
            point = MeteringPoint.objects.select_for_update().get(pk=metering_point.pk)
        except MeteringPoint.DoesNotExist:
            # Deleted between the form and the save: the normal refusal, not an error page (L-7).
            raise assignments.AssignmentError("point_missing") from None
        if point.is_archived:
            raise assignments.AssignmentError("point_archived")
        running = list(LegAssignment.objects.not_ended(today).filter(metering_point=point))
        if any(assignment.valid_to is None for assignment in running):
            raise assignments.AssignmentError("already_has_leg")
        if running and valid_from <= max(assignment.valid_to for assignment in running):
            raise assignments.AssignmentError("starts_not_after_end")
        return assignments.assign(assignments.LEG, point, leg, valid_from, actor, today)


def open_memberships(leg, valid_to):
    """The memberships of the LEG that start on or before ``valid_to`` and run past it (no end or a later end)."""
    return LegAssignment.objects.filter(leg=leg, valid_from__lte=valid_to).filter(
        Q(valid_to__isnull=True) | Q(valid_to__gt=valid_to)
    )


def late_memberships(leg, valid_to):
    """The memberships of the LEG that start after ``valid_to`` (they refuse that day as the last one)."""
    return LegAssignment.objects.filter(leg=leg, valid_from__gt=valid_to)


def listed_memberships(leg, today=None):
    """The memberships of the LEG that have not ended today (in force or planned, with or without a last day): the
    list of the dialog "End LEG" and the set its posted list is compared with (D-144)."""
    today = today or timezone.localdate()
    return LegAssignment.objects.not_ended(today).filter(leg=leg)


def end_leg(leg, valid_to, end_members=False, expected_points=None, actor=None, today=None):
    """Give the LEG its last day ``valid_to`` (D-144). Every membership must end on or before it: with
    ``end_members`` the ones that run past it end on that day in the same transaction; the others (a planned end on or
    before the day, a planned change to another LEG) stay as they are. ``expected_points``: the ids of the metering
    points the dialog listed (``listed_memberships``); another set is refused. Locks the LEG, then the listed metering
    points in ascending id order, then the memberships. Raises ``Archived`` or ``LegEndError``."""
    today = today or timezone.localdate()
    with transaction.atomic():
        fresh = Leg.objects.select_for_update().get(pk=leg.pk)
        archived.ensure_open(fresh, archived.LEG)
        if fresh.valid_to is not None:
            raise LegEndError("already_ended")
        # No past dates (owner 2026-12-08): the last day is today or later.
        if valid_to < today:
            raise LegEndError("date_in_past")
        if late_memberships(fresh, valid_to).exists():
            raise LegEndError("members_after_end")
        # A change of LEG or an end of a member locks only its point: read the memberships again under the point locks.
        listed = set(listed_memberships(fresh, today).values_list("metering_point_id", flat=True))
        # Only the listed points are locked; a posted id is compared, never locked (L-1).
        list(MeteringPoint.objects.select_for_update().filter(pk__in=sorted(listed)).order_by("pk"))
        found = set(listed_memberships(fresh, today).values_list("metering_point_id", flat=True))
        if found != listed or (expected_points is not None and set(expected_points) != found):
            raise LegEndError("members_changed")
        rows = list(open_memberships(fresh, valid_to).select_for_update().order_by("metering_point_id", "pk"))
        if rows and not end_members:
            raise LegEndError("members_open")
        for row in rows:
            row.valid_to = valid_to
            row.save(update_fields=["valid_to", "updated_at"])
            history.record(
                ("metering_point", row.metering_point_id), HistoryEvent.LEG_ASSIGNMENT_ENDED, actor,
                {"leg_id": fresh.pk, "valid_to": valid_to.isoformat()},
            )
        fresh.valid_to = valid_to
        fresh.save(update_fields=["valid_to", "updated_at"])
        history.record(fresh, HistoryEvent.LEG_ENDED, actor, {"valid_to": valid_to.isoformat(), "members_ended": len(rows)})
    return fresh


def withdraw_end(leg, actor=None, today=None):
    """Take back the last day of the LEG while it lies in the future (D-144). The memberships ended with it stay
    ended. Raises ``Archived`` or ``LegEndError("end_not_withdrawable")``."""
    today = today or timezone.localdate()
    with transaction.atomic():
        fresh = Leg.objects.select_for_update().get(pk=leg.pk)
        archived.ensure_open(fresh, archived.LEG)
        if fresh.valid_to is None or fresh.valid_to <= today:
            raise LegEndError("end_not_withdrawable")
        detail = {"valid_to": fresh.valid_to.isoformat()}
        fresh.valid_to = None
        fresh.save(update_fields=["valid_to", "updated_at"])
        history.record(fresh, HistoryEvent.LEG_END_WITHDRAWN, actor, detail)
    return fresh


def delete(leg):
    """Delete a LEG without a history. Raises ``NotDeletable`` or ``Archived`` (D-085, D-086)."""
    with transaction.atomic():
        fresh = Leg.objects.select_for_update().get(pk=leg.pk)
        archived.ensure_open(fresh, archived.LEG)
        if not can_delete(fresh):
            raise NotDeletable
        HistoryEntry.objects.filter(subject_type=history.LEG, subject_id=fresh.pk).delete()
        fresh.delete()


__all__ = [
    "Archived", "DuplicateName", "LegEndError", "NotDeletable", "assign_metering_point", "can_delete", "create_leg",
    "delete", "end_leg", "late_memberships", "listed_memberships", "may_archive", "name_in_use", "normalise_name", "open_memberships",
    "set_archived", "update_master_data", "update_quota", "withdraw_end",
]
