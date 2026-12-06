"""Drop Off / Pickup and Repair Jobs screens: appointments, check-in, quote answers, pickup, job list (Workspace design)."""
from datetime import date, datetime, timedelta

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Case, Q, When
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from .. import models as m
from .. import services
from ..audit import record, viewed_passcode
from ..permissions import (EMAIL_ROLES, can_open, can_see_contact, role_required,
                           screen_required)
from .common import attempt, get_job, picker_parts, quote_lines, store_jobs, to_int

def _day(value):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return timezone.localdate()


def _customers_by_phone(phone):
    digits = "".join(c for c in phone if c.isdigit())
    if len(digits) < 4:
        return m.Customer.objects.none()
    matches = [c.pk for c in m.Customer.objects.all() if digits in "".join(ch for ch in c.phone if ch.isdigit())]
    return m.Customer.objects.filter(pk__in=matches).prefetch_related("devices")[:10]


def _looks_like_phone(text):
    return bool(text) and not any(c.isalpha() or c == "@" for c in text) and sum(c.isdigit() for c in text) >= 4


def _customer_pks(text):
    """Customers matching a phone number, name or email (Kyle, 2026-12-06)."""
    text = text.strip()
    digits = "".join(c for c in text if c.isdigit())
    pks = set()
    if len(digits) >= 4 and not any(c.isalpha() for c in text):
        pks = {c.pk for c in m.Customer.objects.only("pk", "phone") if digits in "".join(ch for ch in c.phone if ch.isdigit())}
    if any(c.isalpha() for c in text):
        by_name = m.Customer.objects.all()
        for w in text.split():
            by_name = by_name.filter(Q(first_name__icontains=w) | Q(last_name__icontains=w))
        pks |= set(m.Customer.objects.filter(email__icontains=text).values_list("pk", flat=True))
        pks |= set(by_name.values_list("pk", flat=True))
    return pks


def _find_customers(text):
    if not text.strip():
        return m.Customer.objects.none()
    return m.Customer.objects.filter(pk__in=_customer_pks(text)).order_by("last_name", "first_name").prefetch_related("devices")[:10]


def search_jobs(qs, text):
    """Jobs matching a ticket number, customer name, phone or email, device or IMEI."""
    text = text.strip()
    match = Q(ticket_number__iexact=text) | Q(ticket_number__iexact=f"QP-{text}") | Q(device__customer__in=_customer_pks(text))
    if len(text) >= 3:
        match |= Q(ticket_number__icontains=text) | Q(device__serial_or_imei__icontains=text)
    if any(c.isalpha() for c in text):
        dev = Q()
        for w in text.split():
            dev &= Q(device__brand__icontains=w) | Q(device__model__icontains=w)
        match |= dev
    return qs.filter(match)


def _new_customer(request, errors):
    first, last = request.POST.get("first_name", "").strip(), request.POST.get("last_name", "").strip()
    phone, email = request.POST.get("phone", "").strip(), request.POST.get("email", "").strip()
    if not (first and last and phone):  # phone is required, email optional
        errors.append("Enter the customer's first name, last name and phone.")
        return None
    if len([c for c in phone if c.isdigit()]) < 7:
        errors.append("Enter a full phone number.")
        return None
    if _customers_by_phone(phone).exists():
        errors.append("A customer with this phone number already exists. Search by phone and select them.")
        return None
    if email:
        try:
            validate_email(email)
            if len(email) > m.Customer._meta.get_field("email").max_length:
                raise ValidationError("too long")
        except ValidationError:  # defect D-6, 2026-11-08: a bad address only failed later, at send
            errors.append("Enter a valid email address, or leave it blank.")
            return None
    return m.Customer.objects.create(first_name=first, last_name=last, phone=phone, email=email or None)


def _chosen_device_model(post, errors):
    """The device picked from the list, or one the staff member just added (2026-10-30)."""
    if post.get("device_model_id"):
        entry = m.DeviceModel.objects.filter(pk=to_int(post["device_model_id"])).first()
        if not entry:
            errors.append("Pick the device from the list.")
        return entry
    if post.get("new_brand", "").strip() or post.get("new_model", "").strip():
        try:
            return services.add_device_model(post.get("new_type"), post.get("new_brand"), post.get("new_model"))
        except services.RuleError as exc:
            errors.append(str(exc))
            return None
    errors.append("Pick the device from the list, or add it if it is not there.")
    return None


def _model_hint(post, customer=None):
    """Resolve the selected device's model for the parts picker."""
    if post.get("device_id") and not any(post.get(k, "").strip() for k in ("device_model_id", "new_brand", "new_model")):
        device = (customer.devices.select_related("device_model").filter(pk=to_int(post.get("device_id"))).first()
                  if customer else None)
        if device:
            return device.device_model.model if device.device_model_id else device.model
    entry = m.DeviceModel.objects.filter(pk=to_int(post.get("device_model_id"))).first()
    if entry:
        return entry.model
    if post.get("new_model", "").strip():
        return post.get("new_model", "").strip()
    first_device = customer.devices.select_related("device_model").first() if customer else None
    return (first_device.device_model.model if first_device and first_device.device_model_id
            else first_device.model if first_device else "")


def _invalid_checkin_fields(post, errors, customer):
    """Fields to mark invalid after a failed check-in, so the error is tied to the field (WCAG 3.3.1)."""
    bad = set()
    if not customer:
        bad |= {f for f in ("first_name", "last_name", "phone") if not post.get(f, "").strip()}
        if any("phone number" in e for e in errors):
            bad.add("phone")
        if any("email" in e for e in errors):
            bad.add("email")
    if any(e.startswith("Pick the device") for e in errors):
        bad.add("device_model")
    if not post.get("reported_issue", "").strip():
        bad.add("reported_issue")
    return bad


# Drop Off / Pickup (UC-01, UC-12, UC-13) ---------------------------------------
# The counter: search, today's drop-offs, quotes waiting on the customer, and pickups.
# Check-in, the quote answer and checkout each open on their own screen for one customer.

WORKSHOP_STATUSES = [m.CHECKED_IN, m.DIAGNOSING, m.IN_REPAIR, m.AWAITING_PARTS]
CHECKIN_FORM_KEYS = ("customer", "appointment", "new", "phone")


def _desk_hub(request):
    store = request.store
    day = _day(request.GET.get("date"))
    desk = can_open(request, "jobs")
    here = m.RepairJob.objects.filter(store=store).select_related("device__customer", "assigned_tech")
    waiting = here.filter(status=m.AWAITING_APPROVAL).order_by("pk") if desk else here.none()
    pickup = here.filter(status__in=[m.READY, m.UNREPAIRED]).order_by("pk") if desk else here.none()
    start = timezone.make_aware(datetime.combine(day, datetime.min.time()))
    appointments = list(m.Appointment.objects.filter(
        store=store, scheduled_at__gte=start, scheduled_at__lt=start + timedelta(days=1),
        appt_status=m.APPT_BOOKED).select_related("customer", "technician", "repair_type"))
    waiting, pickup = list(waiting), list(pickup)
    # Open on the busiest queue (ties: pickup, waiting, drop-offs). A date (appointment change) or a technician opens Drop-offs.
    tab = request.GET.get("tab")
    if not tab:
        busiest = max([("pickup", len(pickup)), ("wait", len(waiting)), ("drop", len(appointments))], key=lambda t: t[1])[0]
        tab = "drop" if "date" in request.GET or not desk else busiest
    if tab not in ("drop", "wait", "pickup") or (tab != "drop" and not desk):
        tab = "drop"
    q = request.GET.get("q", "").strip()
    results, new_customers = [], []
    if q:
        tab = "search"
        results = list(search_jobs(store_jobs(request).filter(store=store), q).select_related("device__customer").order_by(
            "device__customer__last_name", "device__customer__first_name", "device__customer_id",
            Case(When(status=m.CLOSED, then=1), default=0), "-pk")[:25])
        seen = {j.device.customer_id for j in results}
        new_customers = [c for c in _find_customers(q) if c.pk not in seen]
    return render(request, "shop/desk_hub.html", {
        "tab": tab, "day": day, "days": [timezone.localdate() + timedelta(days=i) for i in range(settings.APPOINTMENT_DAYS_AHEAD)],
        "appointments": appointments, "waiting": waiting, "pickup": pickup, "desk": desk,
        "q": q, "results": results, "new_customers": new_customers, "result_count": len(results) + len(new_customers), "can_contact": can_see_contact(request.user),
    })


@screen_required("checkin")
def checkin(request):
    if request.method != "POST" and not any(k in request.GET for k in CHECKIN_FORM_KEYS):
        return _desk_hub(request)
    store = request.store
    day = _day(request.GET.get("date"))
    appointment = None
    if request.GET.get("appointment"):
        appointment = get_object_or_404(m.Appointment, pk=to_int(request.GET["appointment"]), store=store,
                                         appt_status=m.APPT_BOOKED)
    customer_id = to_int(request.POST.get("customer_id") or request.GET.get("customer"))
    customer = appointment.customer if appointment else (
        m.Customer.objects.filter(pk=customer_id).first() if customer_id else None)
    phone = request.GET.get("phone", "").strip()
    errors = []

    if request.method == "POST":
        with transaction.atomic():
            if not customer:
                customer = _new_customer(request, errors)
            device = None
            # A device picked from the list, or added, wins over the on-file radio that is ticked by default.
            picked_other = any(request.POST.get(k, "").strip() for k in ("device_model_id", "new_brand", "new_model"))
            if customer and request.POST.get("device_id") and not picked_other:
                device = customer.devices.filter(pk=to_int(request.POST["device_id"])).first()
            elif customer:
                entry = _chosen_device_model(request.POST, errors)
                if entry:
                    device = m.Device.objects.create(
                        customer=customer, device_model=entry, model=entry.model, device_type=entry.device_type, brand=entry.brand,
                        serial_or_imei=request.POST.get("serial_or_imei", "").strip() or None)
            tech = services.repairers(store).filter(pk=to_int(request.POST.get("technician_id"))).first()
            if customer and not device and not errors:  # a device_id that is not this customer's
                errors.append("Pick the device from the list, or add it if it is not there.")
            if device and not errors:
                try:
                    job = services.check_in(
                        request.user, store, device, request.POST.get("reported_issue", ""),
                        request.POST.get("intake_condition", "").strip(), request.POST.get("passcode", ""),
                        tech, appointment, quote_lines(request.POST))
                    # A staff member may explicitly add a compatibility link for the newly
                    # added model. Keep existing model tags and general-purpose parts intact.
                    if (not request.POST.get("device_model_id") and request.POST.get("new_model", "").strip()
                            and job.device.device_model_id):
                        for key in request.POST:
                            if not key.startswith("compatible_") or request.POST.get(key) != "on":
                                continue
                            part = m.Part.objects.filter(pk=to_int(key.removeprefix("compatible_")),
                                                         active_flag=True).first()
                            if (part and (part.device_model or part.compatible_models.exists()) and
                                    not part.compatible_models.filter(pk=job.device.device_model_id).exists() and
                                    (part.device_model or "").strip().casefold() != job.device.device_model.model.casefold()):
                                part.compatible_models.add(job.device.device_model)
                                record("part_compatibility_added", request.user, part, store=store,
                                       device_model=job.device.device_model.model)
                except services.RuleError as exc:
                    errors.append(str(exc))
            if errors:
                customer = m.Customer.objects.filter(pk=customer_id).first() if customer_id else (
                    appointment.customer if appointment else None)
                transaction.set_rollback(True)  # after the lookup: no queries run once it is set
            else:
                messages.success(request, f"Job {job.ticket_number} created.")
                return redirect(reverse("job_ticket", args=[job.pk]) + "?print=1")
        for e in errors:
            messages.error(request, e)
    invalid = _invalid_checkin_fields(request.POST, errors, customer) if errors else set()

    start = timezone.make_aware(datetime.combine(day, datetime.min.time()))
    appointments = m.Appointment.objects.filter(
        store=store, scheduled_at__gte=start, scheduled_at__lt=start + timedelta(days=1),
        appt_status=m.APPT_BOOKED).select_related("customer", "technician", "repair_type")
    return render(request, "shop/checkin.html", {
        "day": day, "days": [timezone.localdate() + timedelta(days=i) for i in range(settings.APPOINTMENT_DAYS_AHEAD)],
        "appointments": appointments, "appointment": appointment, "customer": customer, "phone": phone, "typed_phone": phone if _looks_like_phone(phone) else "",
        "matches": _find_customers(phone) if phone and not customer else [],
        "technicians": services.repairers(store), "device_types": m.DEVICE_TYPES, "post": request.POST,
        "device_models": m.DeviceModel.objects.all(), "brands": m.DeviceModel.objects.order_by("brand").values_list("brand", flat=True).distinct(),
        "parts": picker_parts(store, _model_hint(request.POST, customer), request.POST),
        "parts_model": _model_hint(request.POST, customer),
        "preselected_tech": appointment.technician_id if appointment else to_int(request.POST.get("technician_id")),
        "invalid": invalid,
        "awaiting_answer": m.RepairJob.objects.filter(store=store, status=m.AWAITING_APPROVAL)
        .select_related("device__customer").order_by("pk") if can_open(request, "jobs") else [],
        "can_see_quote_decisions": can_open(request, "jobs"),
        "other_device": any(request.POST.get(k, "").strip() for k in ("device_model_id", "new_brand", "new_model")),
        "unlisted_device": bool(request.POST.get("new_model", "").strip() and
                                 not request.POST.get("device_model_id")),
    })


# Appointments (UC-12, DFD 1.0) -------------------------------------------------

@screen_required("checkin")
def appointment_edit(request, pk=None):
    store = request.store
    appointment = get_object_or_404(m.Appointment, pk=pk, store=store, appt_status=m.APPT_BOOKED) if pk else None
    day = _day(request.GET.get("date") or (timezone.localdate(appointment.scheduled_at) if appointment else None))
    customer_id = to_int(request.POST.get("customer_id") or request.GET.get("customer"))
    customer = appointment.customer if appointment else (
        m.Customer.objects.filter(pk=customer_id).first() if customer_id else None)
    phone = request.GET.get("phone", "").strip()
    repair_types = m.RepairType.objects.filter(active_flag=True)
    type_id = to_int(request.POST.get("repair_type_id") or request.GET.get("type"))
    repair_type = repair_types.filter(pk=type_id).first() if type_id else (
        appointment.repair_type if appointment and appointment.repair_type in repair_types else None)

    if request.method == "POST":
        errors = []
        with transaction.atomic():
            if not customer:
                customer = _new_customer(request, errors)
            when = None
            try:
                when = datetime.fromisoformat(request.POST.get("slot", ""))
                if timezone.is_naive(when):  # the form always sends the zone; only an altered request lacks it
                    raise ValueError
            except ValueError:
                when = None
                errors.append("Pick a time.")
            if not repair_type:
                errors.append("Pick the repair type.")
            tech = services.repairers(store).filter(pk=to_int(request.POST.get("technician_id"))).first()
            if customer and when and not errors:
                ok = attempt(request, services.save_appointment, store, customer, when, tech, request.user, appointment,
                             repair_type, success=f"Appointment saved for {services.clock(when)} on {when:%a %b %d}.")
                if ok:
                    return redirect(f"/checkin/?date={when.date().isoformat()}")
                errors.append("")
            transaction.set_rollback(True)
        for e in filter(None, errors):
            messages.error(request, e)
        if not appointment:
            customer = m.Customer.objects.filter(pk=customer_id).first() if customer_id else None

    slots = []
    minutes = services.appointment_minutes(repair_type, appointment)
    for when in services.slot_times(day) if repair_type else []:
        slots.append({"when": when, "label": services.clock(when),
                      "busy": sorted(services.busy_technicians(store, when, minutes, appointment)),
                      "full": services.slot_is_full(store, when, minutes, appointment) or when < timezone.now(),
                      "selected": appointment and appointment.scheduled_at == when})
    return render(request, "shop/appointment_form.html", {
        "appointment": appointment, "customer": customer, "phone": phone, "typed_phone": phone if _looks_like_phone(phone) else "", "day": day, "slots": slots,
        "repair_types": repair_types, "repair_type": repair_type, "minutes": minutes,
        "days": [timezone.localdate() + timedelta(days=i) for i in range(settings.APPOINTMENT_DAYS_AHEAD)],
        "matches": _find_customers(phone) if phone and not customer else [],
        "technicians": services.repairers(store), "post": request.POST,
    })


@screen_required("checkin")
def appointment_cancel(request, pk):
    appointment = get_object_or_404(m.Appointment, pk=pk, store=request.store)
    if request.method == "POST":
        attempt(request, services.cancel_appointment, appointment, success="Appointment cancelled.")
    return redirect(f"/checkin/?date={timezone.localdate(appointment.scheduled_at).isoformat()}")


# Repair jobs (FR02, FR06, UC-13) ----------------------------------------------

def view_counts(request):
    """Counts shown in the Repair Jobs view pills and the status filter (active store)."""
    here = store_jobs(request).filter(store=request.store)
    by_status = {s: here.filter(status=s).count() for s in WORKSHOP_STATUSES}
    return {"counts": by_status, "open_count": sum(by_status.values())}


@screen_required("workspace")
def jobs(request):
    view = request.GET.get("view", "open")
    # The old technician queue is now a view inside Repair Jobs. Roles that only have
    # repair-work access stay within their assigned and claimable jobs.
    if view in ("my", "claim", "work") or (
            not can_open(request, "jobs") and can_open(request, "bench")):
        if can_open(request, "bench"):
            from .bench import bench
            return bench(request)
        if not can_open(request, "jobs"):
            raise PermissionDenied("Your role cannot use this page.")

    qs = store_jobs(request)
    if request.user.role == m.OWNER:
        qs = qs.filter(store=request.store)
    q = request.GET.get("q", "").strip()
    status = request.GET.get("status", "open")
    # Customer steps live on Drop Off / Pickup now.
    if view in ("answers", "pickup"):
        return redirect(f"{reverse('checkin')}?tab={'wait' if view == 'answers' else 'pickup'}")
    if view == "all":
        if status in m.JOB_STATUSES:
            qs = qs.filter(status=status)
    elif status in m.JOB_STATUSES:
        qs = qs.filter(status=status)
    else:
        qs = qs.filter(status__in=WORKSHOP_STATUSES)
    if q:
        qs = search_jobs(qs, q)
    ctx = {"jobs": qs, "q": q, "status": status, "statuses": WORKSHOP_STATUSES, "all_statuses": m.JOB_STATUSES,
           "view": view, **view_counts(request),
           "can_repair": can_open(request, "bench"), "can_open_all_jobs": True,
           "can_checkin": can_open(request, "checkin")}
    if ctx["can_repair"]:
        from .bench import _visible
        mine = _visible(request.user, request.store)
        ctx["mine_count"] = mine.filter(assigned_tech=request.user).exclude(status=m.CLOSED).count()
        ctx["claim_count"] = mine.filter(assigned_tech__isnull=True).count()
    return render(request, "shop/jobs.html", ctx)


@screen_required("workspace")
def job_detail(request, pk):
    if ((request.GET.get("view") == "work" or
         request.user.role == m.TECHNICIAN and not can_open(request, "jobs")) and can_open(request, "bench")):
        from .bench import bench
        return bench(request, pk)
    if not can_open(request, "jobs"):
        if can_open(request, "bench"):
            from .bench import bench
            return bench(request, pk)
        raise PermissionDenied("Your role cannot use this page.")
    job = get_job(request, pk)
    if request.method == "POST":
        action, user = request.POST.get("action"), request.user
        if action == "approve":
            attempt(request, services.record_decision, job, user, True, success="Approval recorded.")
        elif action == "decline":
            attempt(request, services.record_decision, job, user, False,
                    success="Decline recorded.")
        elif action == "payment":
            attempt(request, services.record_payment, job, user, request.POST.get("amount") or "0",
                    request.POST.get("method"), success="Payment recorded.")
        elif action == "void_payment":
            attempt(request, services.void_payment, job, user, to_int(request.POST.get("payment_id")),
                    request.POST.get("reason", ""), success="Payment voided.")
        elif action == "release":
            attempt(request, services.release_device, job, user, request.POST.get("id_verified") == "on",
                    request.POST.get("receipt_signed") == "on", success=f"{job.ticket_number} released and closed.")
        elif action == "assign" and user.role in (m.OWNER, m.MANAGER):
            tech = services.repairers(job.store).filter(pk=to_int(request.POST.get("technician_id"))).first()
            attempt(request, services.assign, job, tech, user, success="Technician updated.")
        mode = request.GET.get("view")
        if mode in ("answer", "checkout"):
            job.refresh_from_db()
            if mode == "answer" and job.status != m.AWAITING_APPROVAL:
                return redirect(f"{reverse('checkin')}?tab=wait")
            if mode == "checkout" and job.status == m.CLOSED:
                return redirect(f"{reverse('checkin')}?tab=pickup")
            return redirect(f"{reverse('job_detail', args=[job.pk])}?view={mode}")
        return redirect("job_detail", job.pk)
    quote = job.current_quote
    mode = request.GET.get("view")
    template = "shop/job_detail.html"
    if mode == "answer" and job.status == m.AWAITING_APPROVAL:
        template = "shop/job_answer.html"
    elif mode == "checkout" and job.status in (m.READY, m.UNREPAIRED):
        template = "shop/job_checkout.html"
    return render(request, template, {
        "job": job, "quote": quote, "quotes": job.quotes.order_by("quote_id").prefetch_related("lines__part"), "steps": _steps(job),
        "passcode": viewed_passcode(request.user, job),
        "can_email": request.user.role in EMAIL_ROLES, "can_contact": can_see_contact(request.user), "technicians": services.repairers(job.store),
        "due": max((job.final_cost or 0) - job.amount_paid, 0),
        "history": job.history.select_related("changed_by"), "past_jobs": job.device.jobs.exclude(pk=job.pk),
        "can_repair_job": can_open(request, "bench") and
                          (job.assigned_tech_id == request.user.pk or
                           (job.assigned_tech_id is None and job.status == m.CHECKED_IN)),
    })


@role_required(*EMAIL_ROLES)
def job_notify(request, pk):
    if request.user.role == m.TECHNICIAN:
        job = get_object_or_404(m.RepairJob, pk=pk, assigned_tech=request.user)
    else:
        job = get_job(request, pk)
    if request.method == "POST":
        attempt(request, services.send_pickup_notification, job, request.user,
                success="Pickup notification sent.")
    if request.POST.get("back") == "checkout" and request.user.role != m.TECHNICIAN:
        return redirect(f"{reverse('job_detail', args=[job.pk])}?view=checkout")
    to_bench = request.user.role == m.TECHNICIAN or (
        request.POST.get("back") in ("bench", "work") and services.can_repair_at(request.user, job.store))
    if to_bench:
        return redirect(f"{reverse('job_detail', args=[job.pk])}?view=work")
    return redirect("job_detail", job.pk)


@screen_required("checkin")
def job_ticket(request, pk):
    return render(request, "shop/ticket.html", {"job": get_job(request, pk)})


@screen_required("jobs")
def job_receipt(request, pk):
    """The receipt the customer signs at pickup (decision 2026-11-08). Reprintable after release."""
    job = get_job(request, pk)
    if job.status not in (m.READY, m.UNREPAIRED, m.CLOSED):
        messages.error(request, "The receipt is printed at pickup.")
        return redirect("job_detail", job.pk)
    approved = job.quotes.filter(decision=m.Q_APPROVED).prefetch_related("lines__part") if job.final_cost is not None else []
    return render(request, "shop/receipt.html", {
        "job": job, "lines": [line for quote in approved for line in quote.lines.all()],
        "labor": sum((quote.labor_amount for quote in approved), 0),
        "due": max((job.final_cost or 0) - job.amount_paid, 0),
    })


def _steps(job):
    """The status bar on the job and bench screens."""
    order = [m.CHECKED_IN, m.DIAGNOSING, m.AWAITING_APPROVAL, m.IN_REPAIR, m.READY, m.CLOSED]
    labels = ["Checked In", "Diagnosing", "Approval", "In Repair", "Ready", "Closed"]
    position = {m.AWAITING_PARTS: m.IN_REPAIR, m.UNREPAIRED: m.READY}.get(job.status, job.status)
    reached = order.index(position)
    return [{"label": label, "done": i < reached, "current": i == reached} for i, label in enumerate(labels)]
