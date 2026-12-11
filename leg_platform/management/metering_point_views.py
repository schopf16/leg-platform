"""Pages of the metering points: list, detail page and their dialogs.

Every view uses ``management.access``; objects come from the id in the address and status and
assignments are re-validated on the server. A dialog is a normal page that works without JavaScript."""

from dataclasses import dataclass
from types import SimpleNamespace

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext
from django.views import View

from leg_platform.accounts import rate_limits
from leg_platform.community import (
    assignments,
    grid_operator,
    history,
    labels,
    leg_services,
    leg_switch,
    location_list,
    locations,
    metering_point_list,
    metering_points,
    numbers,
    person_search,
    problems,
)
from leg_platform.community.history import HistoryEvent
from leg_platform.community.models import (
    Application,
    ApplicationMeteringPoint,
    Direction,
    Leg,
    Location,
    MeteringPoint,
    PersonAssignment,
)
from leg_platform.community.status import MeteringPointStatus
from leg_platform.management import lists, pending
from leg_platform.management.access import ManagementAccessMixin
from leg_platform.management.location_views import DialogView, LocationObjectDialog, archived_redirect, event_label
from leg_platform.management.metering_point_forms import (
    ASSIGNMENT_ERRORS,
    LEG_MEMBERSHIP_ERRORS,
    STATUS_ERRORS,
    AssignmentEndForm,
    ConfirmationForm,
    LegAssignForm,
    LegMembershipEndForm,
    LegSwitchForm,
    LocationPointForm,
    MeteringPointForm,
    NotifiedForm,
    PersonAssignForm,
    StartDateForm,
    TerminationForm,
)
from leg_platform.management.returns import created_redirect, return_url, with_next
from leg_platform.management.summaries import duplicate_summary

COLUMN_NUMBER = lists.Column(
    "number", gettext_lazy("Metering point"), width=300, keep=True,
    info=grid_operator.text(gettext_lazy(
        "Number of the smart meter at the %(operator)s, followed by the direction. Blue is consumption, green is feed-in."
    )),
)
COLUMN_LOCATION = lists.Column(
    "location", gettext_lazy("Location"), width=200, info=gettext_lazy("The address where the metering point is installed."),
)
COLUMN_LEG = lists.Column(
    "leg", gettext_lazy("LEG"), width=200,
    info=grid_operator.text(gettext_lazy(
        "The billing group the metering point belongs to. Required before the registration at the %(operator)s."
    )),
)
COLUMN_STATUS = lists.Column("status", gettext_lazy("Status"), info_placement="left")
COLUMN_NEXT = lists.Column("next_step", gettext_lazy("Next step"), sortable=False)
ALL_COLUMNS = (COLUMN_NUMBER, COLUMN_LOCATION, COLUMN_LEG, COLUMN_STATUS, COLUMN_NEXT)

STEP_ROUTES = {
    metering_points.NOTIFY: ("management:metering_points_notify", gettext_lazy("Mark as notified")),
    metering_points.CONFIRM: ("management:metering_points_confirm", gettext_lazy("Record confirmation")),
    metering_points.START: ("management:metering_points_start", gettext_lazy("Record start date")),
}


def point_title(point):
    return numbers.format_metering_point_number(point.number) or "–"


def direction_label(point):
    return str(Direction(point.direction).label)


def number_lead(point):
    """The values of the dialog leads."""
    return {"number": point_title(point), "direction": direction_label(point), "operator": grid_operator.name()}


@dataclass
class MeteringPointList:
    """The list as the address asks for it: every row of the view (filters applied, sorted), not one page."""

    state: lists.ListState
    legs: list
    step: str
    show_steps: bool
    columns: tuple
    counts: dict
    problem_count: int
    today: object
    queryset: object


def build_list(params):
    today = timezone.localdate()
    legs = list(Leg.objects.filter(is_archived=False).order_by("name"))
    state = lists.parse(
        params, path=reverse("management:metering_points"), columns=ALL_COLUMNS,
        default_sort=metering_point_list.DEFAULT_SORT,
        filters={
            "step": (metering_point_list.STEPS, metering_point_list.STEP_ALL),
            "leg": ([str(leg.pk) for leg in legs], ""),
        },
    )
    step = state.values["step"]
    leg_id = int(state.values["leg"]) if state.values["leg"] else None
    view = metering_point_list.apply_leg(metering_point_list.base_queryset(today), leg_id)
    view = metering_point_list.apply_search(view, state.query, today=today)
    # The counts of the quick filters and the problem button cover this view (search, LEG).
    counted = metering_point_list.apply_problems(view) if state.problems else view
    counts = metering_point_list.step_counts(counted, today)
    queryset = metering_point_list.apply_step(view, step, today)
    problem_count = metering_point_list.apply_problems(queryset).count()
    if state.problems:
        queryset = metering_point_list.apply_problems(queryset)
    queryset = metering_point_list.apply_sort(queryset, state.sort, state.descending, today)
    show_steps = step in (metering_point_list.STEP_NOTIFY, metering_point_list.STEP_CONFIRM, metering_point_list.STEP_START)
    columns = (*ALL_COLUMNS[:3], COLUMN_NEXT if show_steps else COLUMN_STATUS)
    return MeteringPointList(state, legs, step, show_steps, columns, counts, problem_count, today, queryset)


def pending_entries(request, state):
    """The metering points of applications in flight (no real metering point yet) as rows of the list, marked
    "in registration", at most ``pending.MAX_ROWS``; the search words apply to the number, the address and the applicant.
    Returns ``(entries, more)`` (``more``: the line to the processes for the rest, or None)."""
    places = [
        f"building__{prefix}{name}" for prefix in ("", "location__")
        for name in ("street", "house_number", "postal_code", "town")
    ]
    found = pending._search(
        ApplicationMeteringPoint.objects.filter(
            building__application__state__in=Application.CORRECTABLE_STATES, metering_point__isnull=True
        ),
        state.query, number="number", person="building__application__person__", places=(*places, "name"),
    )
    total = found.count()
    found = found.select_related("building__application__person", "building__location").order_by("number", "pk")
    folded = location_list.folded_buildings()  # a new building at a stored address links to that location (D-140)
    entries = []
    for point in found[:pending.MAX_ROWS]:
        building = point.building
        application = building.application
        address = building.current_address()
        location_id = building.location_id or folded.get(building.pk)
        entries.append(
            {
                "pending": True,
                "point": SimpleNamespace(
                    number=point.number, direction=point.direction, location=None, current_leg_id=None,
                ),
                "address": f"{address[0]} {address[1]}".strip(),
                "location_url": reverse("management:locations_detail", args=[location_id]) if location_id else "",
                "applicant": pending._applicant(application.person),
                "applicant_url": reverse("management:persons_detail", args=[application.person_id]),
                "state": labels.application_state_label(application.state),
                "edit_url": with_next(
                    reverse("management:processes_application_point", args=[application.pk, point.pk]), request
                ),
                "application_url": with_next(reverse("management:processes_application", args=[application.pk]), request),
            }
        )
    return entries, pending.more_points(total, len(entries), state.query)


def merge_pending(entries, extra, state):
    """Put the rows of applications among the stored ones: by number when the list is sorted by number, else last."""
    if not extra:
        return entries
    if state.sort != "number":
        return entries + extra
    return sorted(entries + extra, key=lambda entry: entry["point"].number or "", reverse=state.descending)


class MeteringPointListView(ManagementAccessMixin, View):
    """A table on a desktop, cards on a phone."""

    def get(self, request):
        found = build_list(request.GET)
        state, legs, step, show_steps = found.state, found.legs, found.step, found.show_steps
        columns, counts, problem_count, today = found.columns, found.counts, found.problem_count, found.today
        page = lists.paginate(found.queryset, state)

        entries = []
        for point in page.items:
            status = point.status(today)
            action = metering_points.next_step(point, point.has_leg, today)
            route = STEP_ROUTES.get(action)
            found_problems = problems.metering_point_problems(point, today)
            entries.append(
                {
                    "point": point,
                    "status": status,
                    "problem_text": " ".join(str(problems.describe(problem)) for problem in found_problems),
                    "action": action,
                    "action_label": route[1] if route else "",
                    "action_url": with_next(reverse(route[0], args=[point.pk]), request) if route else "",
                    "leg_missing": action == metering_points.LEG_MISSING,
                    "location_url": reverse("management:locations_detail", args=[point.location_id])
                    if point.location_id else "",
                    "detail_url": reverse("management:metering_points_detail", args=[point.pk]),
                }
            )
        pending_more = None
        if page.page == 1 and not state.filtered:
            # The rows of applications ignore the filters and the pages: only in the default view, on its first page.
            extra, pending_more = pending_entries(request, state)
            entries = merge_pending(entries, extra, state)
        context = lists.list_context(
            request, "metering_points", columns, state, page,
            count_text=_("%(first)d–%(last)d of %(total)d metering points") % {
                "first": page.first, "last": page.last, "total": page.total,
            },
            widths_url=reverse("management:list_widths", args=["metering_points"]),
        )
        operator = {"operator": grid_operator.name()}
        quick_filters = [
            (metering_point_list.STEP_ALL, _("All (%(count)d)") % {"count": counts["all"]}),
            (metering_point_list.STEP_NOTIFY, _("Notify the %(operator)s (%(count)d)") % {**operator, "count": counts["notify"]}),
            (metering_point_list.STEP_CONFIRM, _("Confirmation pending (%(count)d)") % {"count": counts["confirm"]}),
            (metering_point_list.STEP_START, _("Start date pending (%(count)d)") % {"count": counts["start"]}),
            (metering_point_list.STEP_ARCHIVED, _("archived (%(count)d)") % {"count": counts["archived"]}),
        ]
        context.update(
            page_title=_("Metering points"),
            page_subtitle=_("All metering points with their state. Here you see what is still to do at the %(operator)s.") % operator,
            entries=entries,
            pending_more=pending_more,
            print_url=state.url_to(reverse("management:metering_points_print")),
            show_steps=show_steps,
            quick_filters=[
                {"value": value, "label": label, "url": state.url(step=value), "active": value == step}
                for value, label in quick_filters
            ],
            problem_count=problem_count,
            problem_url=state.url(problems="" if state.problems else "1"),
            create_url=with_next(reverse("management:metering_points_new"), request),
            leg_options=[(str(leg.pk), leg.name) for leg in legs],
            current_url=request.get_full_path(),
            empty_text=_("No metering points yet. Create the first metering point."),
        )
        return render(request, "management/metering_points/list.html", context)


def assignment_rows(chain, *, single_label, name_of, url_of):
    """The rows of the card "LEG" or "Person"; with a pending change, "former" and "new" one under the other."""
    single = len(chain) == 1
    rows = []
    for index, entry in enumerate(chain):
        item = entry.assignment
        if index == 0:
            label = single_label if single else _("former")
            note = _("until %(date)s") % {"date": format_date(item.valid_to)} if item.valid_to else ""
        else:
            label = _("new")
            note = _("from %(date)s") % {"date": format_date(item.valid_from)}
        rows.append({
            "label": label, "name": name_of(item), "url": url_of(item),
            "note": note, "single": single, "valid_from": item.valid_from,
        })
    return rows


def leg_rows(state):
    """The rows of the card "LEG" (D-144): the LEG, its first and last day ("no end" when open, "planned" when the
    last day lies ahead) and a planned change to another LEG. Past memberships are only in the history."""
    current = state.current
    if current is None:
        return []
    planned_note = _("planned")
    rows = [
        {"label": _("Assigned"), "text": current.leg.name, "url": reverse("management:legs_detail", args=[current.leg_id])},
        {"label": _("Valid from"), "text": format_date(current.valid_from), "date": True},
        {
            "label": _("Valid until"),
            "text": format_date(current.valid_to) if current.valid_to else _("no end"),
            "date": current.valid_to is not None,
            "note": planned_note if current.valid_to and current.valid_to > state.today else "",
        },
    ]
    planned = state.planned
    if planned is not None:
        rows.append({
            "label": _("From %(date)s") % {"date": format_date(planned.valid_from)}, "text": planned.leg.name,
            "url": reverse("management:legs_detail", args=[planned.leg_id]), "note": planned_note,
        })
    return rows


class MeteringPointDetailView(ManagementAccessMixin, View):
    """The detail page."""

    def get(self, request, pk):
        point = get_object_or_404(MeteringPoint.objects.select_related("location__transformer_circuit"), pk=pk)
        today = timezone.localdate()
        can_change = not point.is_archived
        status = point.status(today)
        found = problems.metering_point_problems(point, today)
        leg_state = leg_switch.membership(point, today)
        person_chain = metering_points.chain(assignments.PERSON, point, today)
        show_delete = metering_points.can_delete(point)
        person_rows = assignment_rows(
            person_chain, single_label=_("Occupied by"), name_of=lambda item: person_name(item.person),
            url_of=lambda item: reverse("management:persons_detail", args=[item.person_id]),
        )
        last_person = person_chain[-1].assignment if person_chain else None
        status_action = None
        if can_change:
            if status == MeteringPointStatus.REGISTERED:
                status_action = metering_points.NOTIFY
            elif status == MeteringPointStatus.NOTIFIED:
                status_action = metering_points.CONFIRM
        location = point.location
        circuit = location.transformer_circuit if location else None
        context = {
            "page_title": point_title(point),
            "point": point,
            "direction": point.direction,
            "status": status,
            "status_note": status_note(point, status, today),
            "problems": [str(problems.describe(problem)) for problem in found],
            "location": location,
            "location_url": reverse("management:locations_detail", args=[location.pk]) if location else "",
            "circuit": circuit.grid_number if circuit else "",
            "circuit_url": reverse("management:circuits_detail", args=[circuit.pk]) if circuit else "",
            "leg_rows": leg_rows(leg_state),
            "leg_state": leg_state,
            "person_rows": person_rows,
            "has_leg": leg_state.current is not None,
            # After a last day without a planned change the next LEG is assigned, not changed (D-144).
            "leg_button": _("Change LEG") if leg_state.current is not None and not leg_state.after_end else _("Assign LEG"),
            "has_person": bool(person_chain),
            "status_action": status_action,
            "status_action_label": STEP_ROUTES[status_action][1] if status_action else "",
            "status_action_url": with_next(reverse(STEP_ROUTES[status_action][0], args=[pk]), request) if status_action else "",
            "start_missing": status == MeteringPointStatus.CONFIRMED and point.start_date is None,
            "can_change": can_change,
            "can_start": can_change and status == MeteringPointStatus.CONFIRMED and point.start_date is None,
            "can_terminate": can_change and status == MeteringPointStatus.ACTIVE and point.terminated_on is None,
            "can_end_person": can_change and last_person is not None and last_person.valid_to is None,
            "can_delete_person": can_change and last_person is not None
            and assignments.is_deletable(last_person, today),
            "show_delete": show_delete,
            "show_archive": can_change and not show_delete,
            "show_restore": point.is_archived,
            "history": history_rows(point),
            "back_url": return_url(request, reverse("management:metering_points")),
            "current_url": request.get_full_path(),
            "edit_url": with_next(reverse("management:metering_points_edit", args=[pk]), request),
        }
        return render(request, "management/metering_points/detail.html", context)


def status_note(point, status, today):
    """The line under the status: ended, or a recorded termination that lies in the future."""
    if status == MeteringPointStatus.TERMINATED:
        return _("The assignment has ended.")
    if point.terminated_on is not None and point.terminated_on > today:
        return _("Termination on %(date)s") % {"date": format_date(point.terminated_on)}
    return ""


def person_name(person):
    return location_list.person_name(person)


def history_rows(point):
    """The history, oldest first; history entries hold only ids, so LEG and person names are looked up here."""
    entries = list(history.entries_for(point))
    leg_ids = {e.detail.get("leg_id") for e in entries if e.detail.get("leg_id")}
    person_ids = {e.detail.get("person_id") for e in entries if e.detail.get("person_id")}
    legs = dict(Leg.objects.filter(pk__in=leg_ids).values_list("pk", "name")) if leg_ids else {}
    persons = {}
    if person_ids:
        persons = {p.pk: person_name(p) for p in get_user_model().objects.filter(pk__in=person_ids)}
    rows = []
    for entry in entries:
        label = str(event_label(entry.event))
        detail = entry.detail
        if entry.event == HistoryEvent.CONFIRMATION_RECORDED and detail.get("start_date"):
            label = _("%(label)s, start date %(date)s") % {"label": label, "date": format_iso(detail["start_date"])}
        # The LEG events name their day (owner 2026-12-08): "LEG assigned from 01.01.2027", "LEG membership ended
        # as of 31.12.2026"; an older entry without the date is shown without it.
        if entry.event == HistoryEvent.LEG_ASSIGNED and detail.get("valid_from"):
            label = _("%(label)s from %(date)s") % {"label": label, "date": format_iso(detail["valid_from"])}
        elif entry.event == HistoryEvent.LEG_ASSIGNMENT_ENDED and detail.get("valid_to"):
            label = _("%(label)s as of %(date)s") % {"label": label, "date": format_iso(detail["valid_to"])}
        name = legs.get(detail.get("leg_id")) or persons.get(detail.get("person_id"))
        if name:
            label = f"{label}, {name}"
        rows.append(
            {"time": entry.created_at, "label": label, "actor": entry.actor.display_name if entry.actor_id else ""}
        )
    return rows


def format_iso(value):
    year, month, day = value.split("-")
    return f"{day}.{month}.{year}"


def format_date(value):
    """DD.MM.YYYY."""
    return value.strftime("%d.%m.%Y")


class PointDialog(DialogView):
    """A dialog about one metering point. ``status`` is the status it needs (a GET in another status
    goes back with a message, a POST is refused by the service)."""

    status = None

    def point(self):
        if not hasattr(self, "_point"):
            self._point = get_object_or_404(MeteringPoint.objects.select_related("location"), pk=self.kwargs["pk"])
        return self._point

    @property
    def default_back(self):
        return reverse("management:metering_points_detail", args=[self.kwargs["pk"]])

    def back(self, request):
        return return_url(request, self.default_back)

    def applicable(self):
        point = self.point()
        if point.is_archived:
            return False
        return self.status is None or point.status() == self.status

    def get(self, request, **kwargs):
        if not self.applicable():
            messages.error(request, STATUS_ERRORS["wrong_status"])
            return redirect(self.back(request))
        return super().get(request, **kwargs)

    def post(self, request, **kwargs):
        if self.point().is_archived:
            messages.error(request, STATUS_ERRORS["archived"])
            return redirect(self.back(request))
        return super().post(request, **kwargs)

    def refuse(self, form, error):
        form.add_error(None, STATUS_ERRORS.get(error.code, STATUS_ERRORS["wrong_status"]))
        return None

    def done(self, request):
        messages.success(request, _("Saved."))
        return redirect(self.back(request))


class StepDialog(PointDialog):
    def run(self, point, data, actor):
        raise NotImplementedError

    def save(self, request, form):
        try:
            self.run(self.point(), form.cleaned_data, request.user)
        except metering_points.StatusError as error:
            return self.refuse(form, error)
        return self.done(request)


class NotifyView(StepDialog):
    status = MeteringPointStatus.REGISTERED
    title = grid_operator.text(gettext_lazy("Mark as notified to the %(operator)s"))
    submit_label = gettext_lazy("Mark as notified")
    form_class = NotifiedForm

    def get_lead(self):
        return _("Metering point %(number)s (%(direction)s). The registration at the %(operator)s has taken place.") % number_lead(self.point())

    def run(self, point, data, actor):
        metering_points.mark_notified(point, data["registered_on"], actor)


class ConfirmView(StepDialog):
    status = MeteringPointStatus.NOTIFIED
    title = gettext_lazy("Record confirmation")
    submit_label = gettext_lazy("Save confirmation")
    form_class = ConfirmationForm

    def get_lead(self):
        return _("Metering point %(number)s (%(direction)s). The %(operator)s has confirmed the registration.") % number_lead(self.point())

    def run(self, point, data, actor):
        metering_points.record_confirmation(point, data["confirmed_on"], data["start_date"], actor)


class StartDateView(StepDialog):
    """The start date of a confirmed registration on standby."""

    status = MeteringPointStatus.CONFIRMED
    title = gettext_lazy("Record confirmation")
    submit_label = gettext_lazy("Save confirmation")
    form_class = StartDateForm

    def applicable(self):
        return super().applicable() and self.point().start_date is None

    def get_lead(self):
        return _("Metering point %(number)s (%(direction)s). The %(operator)s has confirmed the registration.") % number_lead(self.point())

    def run(self, point, data, actor):
        metering_points.record_start_date(point, data["start_date"], actor)


class TerminateView(StepDialog):
    status = MeteringPointStatus.ACTIVE
    title = gettext_lazy("Record termination")
    submit_label = gettext_lazy("Save termination")
    form_class = TerminationForm

    def applicable(self):
        return super().applicable() and self.point().terminated_on is None

    def get_lead(self):
        return _("Metering point %(number)s (%(direction)s). Enter the date that the %(operator)s gives.") % number_lead(self.point())

    def run(self, point, data, actor):
        metering_points.terminate(point, data["terminated_on"], actor)


class AssignmentDialog(PointDialog):
    """A dialog that changes an assignment; refusals of ``assignments`` show on the dialog (``errors``: the texts)."""

    errors = ASSIGNMENT_ERRORS

    def assignment_error(self, form, error, field="valid_from"):
        code = error.code
        dated = ("starts_not_after_previous", "end_before_start", "starts_not_after_end", "date_in_past")
        target = field if code in dated else None
        if code in ("not_a_person", "person_not_active") and "person" in form.fields:
            target = "person"
        form.add_error(target, self.errors.get(code, _("This change is not possible.")))
        return None


class PersonView(AssignmentDialog):
    """Assign a person or, with a person, change it (the former person ends the day before "Valid from")."""

    form_class = PersonAssignForm

    def has_person(self):
        return bool(metering_points.chain(assignments.PERSON, self.point()))

    @property
    def title(self):
        return _("Change person") if self.has_person() else _("Assign person")

    def get_submit_label(self, form):
        return _("Change person") if self.has_person() else _("Assign person")

    def get_form(self, data=None):
        form = PersonAssignForm(data)
        if self.has_person():
            form.hint = _("If the metering point already has a person, the person ends on the day before \"Valid from\".")
        return form

    def get_lead(self):
        return _("Metering point %(number)s (%(direction)s).") % number_lead(self.point())

    def render_dialog(self, request, form, **extra):
        return super().render_dialog(
            request, form, new_person_url=with_next(reverse("management:persons_new"), request), **extra
        )

    def save(self, request, form):
        try:
            assignments.assign(
                assignments.PERSON, self.point(), form.cleaned_data["person"], form.cleaned_data["valid_from"], request.user
            )
        except assignments.AssignmentError as error:
            return self.assignment_error(form, error)
        return self.done(request)


class PersonEndView(AssignmentDialog):
    """The open assignment ends on a date and stays in the history."""

    title = gettext_lazy("End assignment")
    submit_label = gettext_lazy("End assignment")
    form_class = AssignmentEndForm

    def target(self):
        chain = metering_points.chain(assignments.PERSON, self.point())
        last = chain[-1].assignment if chain else None
        return last if last is not None and last.valid_to is None else None

    def applicable(self):
        return super().applicable() and self.target() is not None

    def get_lead(self):
        target = self.target()
        if target is None:
            return ""
        return _("Metering point %(number)s (%(direction)s). The assignment to %(name)s ends.") % {
            **number_lead(self.point()), "name": person_name(target.person),
        }

    def get_form(self, data=None):
        target = self.target()
        return AssignmentEndForm(data, initial={"assignment": target.pk if target is not None else ""})

    def save(self, request, form):
        target = self.target()
        if target is None or form.cleaned_data["assignment"] != str(target.pk):
            # The page showed another assignment than the open one.
            return self.refuse(form, metering_points.StatusError("wrong_status"))
        try:
            assignments.end(assignments.PERSON, target, form.cleaned_data["valid_to"], request.user)
        except assignments.AssignmentError as error:
            return self.assignment_error(form, error, "valid_to")
        return self.done(request)


class PersonDeleteView(ManagementAccessMixin, View):
    """A question first, then the deletion; only for an assignment that never took effect and was
    never ended (an entry made by mistake)."""

    def target(self, pk):
        point = get_object_or_404(MeteringPoint, pk=pk)
        if point.is_archived:
            raise Http404
        chain = metering_points.chain(assignments.PERSON, point)
        last = chain[-1].assignment if chain else None
        return point, last

    def get(self, request, pk):
        point, last = self.target(pk)
        if last is None or not assignments.is_deletable(last):
            raise Http404
        return render(
            request,
            "management/dialog_form.html",
            {
                "page_title": _("Delete assignment"),
                "dialog_lead": _("The assignment to %(name)s is deleted. This is possible only for an entry made by mistake.")
                % {"name": person_name(last.person)},
                "submit_label": _("Delete assignment"),
                "back_url": return_url(request, reverse("management:metering_points_detail", args=[pk])),
                "form": None,
                "danger": True,
                "hidden_values": [("assignment", last.pk)],
            },
        )

    def post(self, request, pk):
        point, last = self.target(pk)
        back = return_url(request, reverse("management:metering_points_detail", args=[pk]))
        if last is None or request.POST.get("assignment") != str(last.pk):
            # Nothing to delete, or the page showed another assignment.
            messages.error(request, ASSIGNMENT_ERRORS["not_deletable"])
            return redirect(back)
        try:
            assignments.delete(assignments.PERSON, last, request.user)
        except assignments.AssignmentError as error:
            messages.error(request, ASSIGNMENT_ERRORS.get(error.code, _("This change is not possible.")))
            return redirect(back)
        messages.success(request, _("Deleted."))
        return redirect(back)


class LegView(AssignmentDialog):
    """Assign a LEG or, with a LEG, change it with the move mask; the LEG pages use this dialog too. A membership with
    a last day and nothing planned after it gets the next LEG assigned from a later day (D-144)."""

    template_name = "management/metering_points/dialog_leg.html"
    errors = LEG_MEMBERSHIP_ERRORS

    def state(self):
        if not hasattr(self, "_state"):
            self._state = leg_switch.membership(self.point())
        return self._state

    def current(self):
        return self.state().current

    def switching(self):
        """With a LEG that has no last day (or a planned change): the move mask."""
        return self.current() is not None and not self.state().after_end

    def get_submit_label(self, form):
        return _("Change LEG") if self.switching() else _("Assign LEG")

    @property
    def title(self):
        return _("Change LEG") if self.switching() else _("Assign LEG")

    @property
    def form_class(self):
        return LegSwitchForm if self.switching() else LegAssignForm

    def get_form(self, data=None):
        if self.switching():
            return LegSwitchForm(data, metering_point=self.point(), current_leg_id=self.current().leg_id)
        form = LegAssignForm(data)
        if self.current() is not None:
            form.hint = _("The new LEG starts after the last day in %(leg)s (%(date)s).") % {
                "leg": self.current().leg.name, "date": format_date(self.current().valid_to),
            }
        return form

    def get_lead(self):
        point = self.point()
        current = self.current()
        if current is None:
            return _("Metering point %(number)s (%(direction)s).") % number_lead(point)
        if not self.switching():
            return _("Metering point %(number)s (%(direction)s). The membership in %(leg)s ends on %(date)s.") % {
                **number_lead(point), "leg": current.leg.name, "date": format_date(current.valid_to),
            }
        values = {**number_lead(point), "leg": current.leg.name}
        if point.location_id:
            return _("Metering point %(number)s (%(direction)s) at %(location)s changes from %(leg)s to:") % {
                **values, "location": f"{point.location.street} {point.location.house_number}",
            }
        return _("Metering point %(number)s (%(direction)s) changes from %(leg)s to:") % values

    def render_dialog(self, request, form, **extra):
        related = []
        if isinstance(form, LegSwitchForm):
            names = person_names(form.related)
            for point in form.related:
                parts = [direction_label(point)]
                if point.location_id:
                    parts.append(f"{point.location.street} {point.location.house_number}")
                if names.get(point.pk):
                    parts.append(names[point.pk])
                related.append({"point": point, "text": f"{point_title(point)} ({', '.join(parts)})"})
        checked = {str(pk) for pk in request.POST.getlist("also")} if request.method == "POST" else set()
        return super().render_dialog(
            request, form, related=related, checked=checked, related_count=len(related),
            related_title=ngettext(
                "Also related: %(count)d more metering point", "Also related: %(count)d more metering points", len(related)
            ) % {"count": len(related)},
            **extra,
        )

    def save(self, request, form):
        data = form.cleaned_data
        try:
            if self.switching() or self.current() is None:
                leg_switch.switch_leg(
                    self.point(), data["leg"], data["valid_from"], also=list(data.get("also", ())), actor=request.user
                )
            else:
                leg_services.assign_metering_point(data["leg"], self.point(), data["valid_from"], request.user)
        except assignments.AssignmentError as error:
            return self.assignment_error(form, error)
        return self.done(request)


class LegMembershipEndView(AssignmentDialog):
    """"Remove from LEG" (D-144): the membership without an end gets its last day and stays in the history."""

    title = gettext_lazy("Remove from LEG")
    submit_label = gettext_lazy("Remove from LEG")
    form_class = LegMembershipEndForm
    errors = LEG_MEMBERSHIP_ERRORS

    def target(self):
        state = leg_switch.membership(self.point())
        return state.current if state.can_end else None

    def applicable(self):
        return super().applicable() and self.target() is not None

    def get_lead(self):
        target = self.target()
        if target is None:
            return ""
        return _("Metering point %(number)s (%(direction)s). The membership in %(leg)s ends.") % {
            **number_lead(self.point()), "leg": target.leg.name,
        }

    def get_form(self, data=None):
        target = self.target()
        return LegMembershipEndForm(data, initial={"assignment": target.pk if target is not None else ""})

    def save(self, request, form):
        target = self.target()
        if target is None or form.cleaned_data["assignment"] != str(target.pk):
            # The page showed another membership than the open one.
            return self.refuse(form, metering_points.StatusError("wrong_status"))
        try:
            assignments.end(assignments.LEG, target, form.cleaned_data["valid_to"], request.user)
        except assignments.AssignmentError as error:
            return self.assignment_error(form, error, "valid_to")
        return self.done(request)


class LegWithdrawView(ManagementAccessMixin, View):
    """A question, then the change: "Take back the end" or "Take back the change" of a LEG membership (D-144). The
    hidden ``assignment`` is the membership the page showed; another one is refused."""

    title = ""

    def target(self, state):
        raise NotImplementedError

    def lead(self, point, target):
        raise NotImplementedError

    def run(self, point, target, request):
        raise NotImplementedError

    def found(self, pk):
        point = get_object_or_404(MeteringPoint.objects.select_related("location"), pk=pk)
        if point.is_archived:
            raise Http404
        return point, self.target(leg_switch.membership(point))

    def get(self, request, pk):
        point, target = self.found(pk)
        if target is None:
            raise Http404
        return render(
            request,
            "management/dialog_form.html",
            {
                "page_title": self.title,
                "dialog_lead": self.lead(point, target),
                "dialog_hint": _("This is recorded in the history."),
                "submit_label": self.title,
                "back_url": return_url(request, reverse("management:metering_points_detail", args=[pk])),
                "form": None,
                "hidden_values": [("assignment", target.pk)],
            },
        )

    def post(self, request, pk):
        point, target = self.found(pk)
        back = return_url(request, reverse("management:metering_points_detail", args=[pk]))
        if target is None or request.POST.get("assignment") != str(target.pk):
            messages.error(request, STATUS_ERRORS["wrong_status"])
            return redirect(back)
        try:
            self.run(point, target, request)
        except assignments.AssignmentError as error:
            messages.error(request, LEG_MEMBERSHIP_ERRORS.get(error.code, _("This change is not possible.")))
            return redirect(back)
        messages.success(request, _("Saved."))
        return redirect(back)


class LegEndWithdrawView(LegWithdrawView):
    """"Take back the end": the membership runs on without an end (only before its last day)."""

    title = gettext_lazy("Take back the end")

    def target(self, state):
        return state.current if state.can_withdraw_end else None

    def lead(self, point, target):
        return _("Metering point %(number)s (%(direction)s). The membership in %(leg)s no longer ends on %(date)s.") % {
            **number_lead(point), "leg": target.leg.name, "date": format_date(target.valid_to),
        }

    def run(self, point, target, request):
        assignments.withdraw_leg_end(target, request.user)


class LegSwitchWithdrawView(LegWithdrawView):
    """"Take back the change": the planned membership of another LEG is deleted (only before its first day)."""

    title = gettext_lazy("Take back the change")

    def target(self, state):
        return state.planned if state.can_withdraw_switch else None

    def lead(self, point, target):
        return _("Metering point %(number)s (%(direction)s). The change to %(leg)s from %(date)s is taken back.") % {
            **number_lead(point), "leg": target.leg.name, "date": format_date(target.valid_from),
        }

    def run(self, point, target, request):
        leg_switch.withdraw_switch(point, target.pk, request.user)


def person_names(points):
    """``{metering point id: name of its person}`` (one query)."""
    today = timezone.localdate()
    found = {}
    for assignment in (
        PersonAssignment.objects.not_ended(today)
        .filter(metering_point__in=[p.pk for p in points])
        .select_related("person")
        .order_by("-valid_from")
    ):
        found[assignment.metering_point_id] = person_name(assignment.person)
    return found


def returned_location(request, locked=None):
    """The location to choose in advance: the one of the page (locked), or the one just created when the person comes
    back from "Create a new location" (``?location=<id>``; the form checks that it can be chosen)."""
    if locked is not None:
        return locked.pk
    value = request.GET.get("location", "")
    return int(value) if value.isascii() and value.isdigit() and len(value) < 12 else None


class MeteringPointCreateMixin:
    """"Create metering point": the one form (``MeteringPointForm``) and the one template of this subject, wherever it
    is opened (D-094). A context only pre-fills and locks the location (``locked_location``, taken from the page's
    object on the server, never from the POST). The number is checked on leaving the field and again on saving; an
    existing number shows a notice with a link and blocks saving."""

    title = gettext_lazy("Create metering point")
    submit_label = gettext_lazy("Create metering point")

    def locked_location(self):
        return None

    def get_form(self, data=None):
        locked = self.locked_location()
        initial = {"location": returned_location(self.request, locked)}
        return MeteringPointForm(data, location=locked, initial=initial)

    def render_dialog(self, request, form, **extra):
        duplicate = getattr(form, "duplicate", None)
        locked = self.locked_location()
        return super().render_dialog(
            request, form, duplicate=duplicate_summary(duplicate) if duplicate is not None else None,
            new_location_url=with_next(reverse("management:locations_new"), request) if locked is None else "",
            **extra,
        )

    def save(self, request, form):
        locked = self.locked_location()
        location = locked if locked is not None else form.cleaned_data.get("location")
        try:
            point = metering_points.create_metering_point(
                direction=form.cleaned_data["direction"], number=form.number, location=location,
                leg=form.cleaned_data.get("leg"), actor=request.user, **form.metering_point_details(),
            )
        except metering_points.DuplicateNumber as duplicate:
            form.duplicate = duplicate.existing
            return None
        except locations.Archived:
            # Archived in the meantime (D-085).
            if locked is not None:
                return archived_redirect(request, locked.pk)
            form.add_error("location", _("This location is archived."))
            return None
        except Location.DoesNotExist:
            form.add_error("location", _("This location does not exist any more."))
            return None
        except assignments.AssignmentError:
            form.add_error("leg", _("This LEG is archived."))
            return None
        except ValidationError as error:
            add_model_errors(form, error)
            return None
        return created_redirect(request, "management:metering_points", self.back(request), point_url(point), _("Saved."))


def point_url(point):
    return reverse("management:metering_points_detail", args=[point.pk])


def add_model_errors(form, error):
    """The messages of a model ``ValidationError`` at the form fields (or at the form)."""
    for name, messages_ in error.message_dict.items():
        form.add_error(name if name in form.fields else None, messages_)


class MeteringPointNewView(MeteringPointCreateMixin, DialogView):
    """Create from the list (the location is chosen in the form)."""

    lead = gettext_lazy("A metering point belongs to a location. Choose the location before you enter the other details.")
    default_back = ""

    def back(self, request):
        return return_url(request, reverse("management:metering_points"))


class LocationMeteringPointNewView(MeteringPointCreateMixin, LocationObjectDialog):
    """Create at a location: the same form, with the location locked (D-094)."""

    lead = gettext_lazy("The metering point is created at this location.")

    def locked_location(self):
        if not hasattr(self, "_locked_location"):
            self._locked_location = self.location()
        return self._locked_location


class MeteringPointEditView(PointDialog):
    """Change the location, the plant data and the remark of a metering point: the form of "Create metering point" in
    change mode (D-094, D-095). The number and the direction are fixed, the LEG has its own dialog. The transformer
    circuit follows the location and is not entered."""

    title = gettext_lazy("Edit metering point")
    submit_label = gettext_lazy("Save")

    def get_form(self, data=None):
        initial = {}
        location_id = returned_location(self.request)
        if location_id is not None:
            initial["location"] = location_id
        return MeteringPointForm(data, point=self.point(), initial=initial)

    def get_lead(self):
        # No lead sentence: the locked rows of the form name the point (S-3).
        return ""

    def render_dialog(self, request, form, **extra):
        return super().render_dialog(
            request, form, new_location_url=with_next(reverse("management:locations_new"), request), **extra
        )

    def save(self, request, form):
        try:
            metering_points.update(
                self.point(), location=form.cleaned_data.get("location"), details=form.metering_point_details(),
                actor=request.user,
            )
        except metering_points.StatusError as error:
            return self.refuse(form, error)
        except locations.Archived:
            form.add_error("location", _("This location is archived."))
            return None
        except Location.DoesNotExist:
            form.add_error("location", _("This location does not exist any more."))
            return None
        except metering_points.LocationUnavailable:
            form.add_error("location", _("This location does not exist any more."))
            return None
        except ValidationError as error:
            add_model_errors(form, error)
            return None
        return self.done(request)


class LocationPointAssignView(LocationObjectDialog):
    """"Assign existing metering point" on the page of a location (D-095): chooses a metering point without a
    location, or one at another location, and moves it here. The same service as the dialog "Edit metering point"."""

    title = gettext_lazy("Assign existing metering point")
    submit_label = gettext_lazy("Assign metering point")
    template_name = "management/locations/dialog_assign.html"

    def get_form(self, data=None):
        return LocationPointForm(data, location=self.location())

    def get_lead(self):
        location = self.location()
        circuit = location.transformer_circuit.grid_number if location.transformer_circuit_id else _("none")
        return _(
            "Choose a metering point for the location %(address)s. A metering point at another location moves here. "
            "The transformer circuit of the metering point then is: %(circuit)s."
        ) % {"address": f"{location.street} {location.house_number}", "circuit": circuit}

    def render_dialog(self, request, form, **extra):
        create_url = with_next(reverse("management:locations_metering_point_new", args=[self.kwargs["pk"]]), request)
        return super().render_dialog(request, form, empty=form.empty, no_submit=form.empty, create_url=create_url, **extra)

    def save(self, request, form):
        try:
            metering_points.update(form.cleaned_data["metering_point"], location=self.location(), actor=request.user)
        except metering_points.StatusError as error:
            form.add_error("metering_point", STATUS_ERRORS.get(error.code, STATUS_ERRORS["archived"]))
            return None
        except locations.Archived:
            return archived_redirect(request, self.kwargs["pk"])
        except metering_points.LocationUnavailable:
            raise Http404 from None
        except ValidationError as error:
            add_model_errors(form, error)
            return None
        messages.success(request, _("Saved."))
        return redirect(self.back(request))


class CheckNumberView(ManagementAccessMixin, View):
    """Number check on leaving the field: ``{"message": "", "duplicate": null}``, the message, or the
    summary of the existing metering point."""

    http_method_names = ["get"]

    def get(self, request):
        digits = request.GET.get("digits", "")[: numbers.MAX_ENTRY_LENGTH + 1]
        form = MeteringPointForm({"number_digits": digits})
        form.full_clean()
        errors = form.errors.get("number_digits")
        if errors:
            return JsonResponse({"message": str(errors[0]), "duplicate": None})
        existing = metering_points.find_by_number(form.number)
        return JsonResponse(
            {"message": "", "duplicate": duplicate_summary(existing) if existing is not None else None,
             "title": str(_("This metering point number already exists.")),
             "link": str(_("Go to the existing metering point"))}
        )


class SuggestView(ManagementAccessMixin, View):
    """JSON list of at most 10 texts for an input of at least two characters."""

    http_method_names = ["get"]

    def texts(self, text):
        raise NotImplementedError

    def get(self, request):
        text = request.GET.get("q", "").strip()[:100]
        return JsonResponse({"results": self.texts(text) if len(text) >= 2 else []})


class PersonSearchView(SuggestView):
    """Active accounts with a customer number; the text holds the name and the customer number.

    Counted per staff account (``rate_limits.PERSON_SEARCH_LIMITS``, 300 per minute); beyond it the answer is 429 with
    ``Retry-After`` and no result, and the combobox waits (M-3 of the review of 2026-10-17)."""

    def get(self, request):
        text = request.GET.get("q", "").strip()[:100]
        if len(text) >= 2 and not rate_limits.consume(
            rate_limits.SCOPE_PERSON_SEARCH, str(request.user.pk), rate_limits.PERSON_SEARCH_LIMITS
        ):
            response = JsonResponse({"results": [], "limited": True}, status=429)
            response["Retry-After"] = "30"
            return response
        return super().get(request)

    def texts(self, text):
        return [person_search.label(person) for person in person_search.search(text)]


class PointPostView(ManagementAccessMixin, View):
    """A button of the detail page: POST only, then back to the page."""

    http_method_names = ["post"]

    def post(self, request, pk):
        point = get_object_or_404(MeteringPoint, pk=pk)
        self.act(request, point)
        return redirect(return_url(request, reverse("management:metering_points_detail", args=[pk])))

    def act(self, request, point):
        raise NotImplementedError


class ArchiveView(PointPostView):
    """Archive and restore."""

    def act(self, request, point):
        try:
            metering_points.set_archived(point, request.POST.get("archive") != "0", request.user)
        except metering_points.StatusError as error:
            messages.error(request, STATUS_ERRORS.get(error.code, STATUS_ERRORS["wrong_status"]))
            return
        messages.success(request, _("Saved."))


class DeleteView(ManagementAccessMixin, View):
    """A question first, then the deletion; only without a history."""

    def get(self, request, pk):
        point = get_object_or_404(MeteringPoint, pk=pk)
        if not metering_points.can_delete(point):
            raise Http404
        return render(
            request,
            "management/dialog_form.html",
            {
                "page_title": _("Delete metering point"),
                "dialog_lead": _("The metering point %(number)s is deleted for good.") % {"number": point_title(point)},
                "submit_label": _("Delete metering point"),
                "back_url": return_url(request, reverse("management:metering_points_detail", args=[pk])),
                "form": None,
                "danger": True,
            },
        )

    def post(self, request, pk):
        point = get_object_or_404(MeteringPoint, pk=pk)
        try:
            metering_points.delete(point)
        except metering_points.NotDeletable:
            messages.error(request, _("This metering point has a history and cannot be deleted. Archive it instead."))
            return redirect(reverse("management:metering_points_detail", args=[pk]))
        messages.success(request, _("Deleted."))
        return redirect(reverse("management:metering_points"))
