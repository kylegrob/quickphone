"""Technician screen: assigned queue and one work card per job (Workspace design).

The work card holds the quote and the repair together. Parts are not recorded one by one: marking the
job ready takes the planned parts off the store's stock (team decision, 2026-11-02).

Technicians see the customer's name only; phone and email are never sent to this
screen (NFR04). Each technician sees only their own jobs plus open jobs to claim (FR04).
"""
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from .. import models as m
from .. import services
from ..audit import viewed_passcode
from ..permissions import can_open, screen_required
from .common import attempt, picker_parts, quote_lines, to_int
from .desk import _steps, view_counts


def _visible(user, store):
    return m.RepairJob.objects.filter(store=store).filter(
        Q(assigned_tech=user) | Q(assigned_tech__isnull=True, status=m.CHECKED_IN)
    ).select_related("device")


def _used_lines(post):
    """(Part, quantity) from the completion form's used_<part id> boxes; None if the form had none."""
    keys = [k for k in post if k.startswith("used_")]
    if not keys:
        return None
    parts = m.Part.objects.in_bulk([to_int(k[5:]) for k in keys])
    return [(parts[to_int(k[5:])], to_int(post.get(k))) for k in keys if to_int(k[5:]) in parts]


# Actions whose form carries typed notes or quantities: when one is refused, the page is shown
# again with what was typed instead of reloading empty.
KEEP_INPUT = {"confirm", "quote", "unrepairable", "add_work", "complete"}


@screen_required("bench")
def bench(request, pk=None):
    user, store = request.user, request.store
    mine = _visible(user, store).filter(assigned_tech=user).exclude(status=m.CLOSED)
    open_jobs = _visible(user, store).filter(assigned_tech__isnull=True)
    queue_view = request.GET.get("view", "my")
    if queue_view == "work":
        queue_view = "my"
    if queue_view == "claim":
        mine = mine.none()
    else:
        open_jobs = open_jobs.none()
    visible_jobs = _visible(user, store)
    job = get_object_or_404(visible_jobs, pk=pk) if pk else (mine.first() or open_jobs.first())
    kept = {}

    if request.method == "POST" and job:
        action, ok = request.POST.get("action"), True
        if action == "claim":
            ok = attempt(request, services.claim, job, user, success=f"{job.ticket_number} is now in your queue.")
        elif action == "start":
            ok = attempt(request, services.start_diagnosis, job, user)
        elif action == "confirm":
            ok = attempt(request, services.confirm_repair, job, user, request.POST.get("diagnosis_notes", ""),
                         success="Repair started.")
        elif action == "quote":
            extra = job.has_approved_quote
            ok = attempt(request, services.submit_quote, job, user, request.POST.get("diagnosis_notes", ""),
                         None, quote_lines(request.POST),
                         success="Additional repair sent for approval." if extra
                         else "Quote sent. Front Desk records the customer's decision.")
        elif action in ("approve", "decline") and job.assigned_tech_id == user.pk:
            # The assigned repairer may record the customer's answer too, e.g. when they call them (2026-11-20).
            ok = attempt(request, services.record_decision, job, user, action == "approve",
                         success="Approval recorded." if action == "approve" else "Decline recorded.")
        elif action == "unrepairable":
            ok = attempt(request, services.mark_unrepairable, job, user, request.POST.get("diagnosis_notes", ""),
                         success="Marked as not repairable.")
        elif action == "add_work" and request.POST.get("charge") == "yes":
            ok = attempt(request, services.submit_quote, job, user, request.POST.get("diagnosis_notes", ""),
                         None, quote_lines(request.POST),
                         success="Additional repair sent for approval.")
        elif action == "add_work":
            ok = attempt(request, services.add_parts, job, user, quote_lines(request.POST),
                         success=lambda waits: "Parts added; the job waits in Awaiting Parts for the ones out of stock."
                         if waits else "Parts added; they come off stock when you mark the job ready.")
        elif action == "complete":
            ok = attempt(request, services.complete_repair, job, user, request.POST.get("repair_notes", ""),
                         _used_lines(request.POST), success="Ready for pickup. Parts taken off stock.")
        if ok or action not in KEEP_INPUT:
            return redirect(f"/jobs/{job.pk}/?view=work")
        job.refresh_from_db()  # refused: show the page again with what was typed (2026-11-20)
        kept = request.POST

    ctx = {"mine": mine, "open_jobs": open_jobs, "job": job, "picked": bool(pk),
           "queue_view": queue_view, "can_open_all_jobs": can_open(request, "jobs"), "can_repair": True,
           "can_checkin": can_open(request, "checkin"),
           **(view_counts(request) if can_open(request, "jobs") else {}),
           "mine_count": _visible(user, store).filter(assigned_tech=user).exclude(status=m.CLOSED).count(),
           "claim_count": _visible(user, store).filter(assigned_tech__isnull=True).count()}
    if job:
        quotes = list(job.quotes.order_by("quote_id").prefetch_related("lines__part"))
        parts_model = job.device.device_model.model if job.device.device_model_id else job.device.model
        parts = picker_parts(store, parts_model, kept or None)
        on_hand = {p.pk: p.on_hand for p in parts}
        plan = [{"part": p, "qty": to_int(kept.get(f"used_{p.pk}"), q) if kept else q, "on_hand": on_hand.get(p.pk, 0)}
                for p, q in services.planned_parts(job)]
        ctx.update({
            "steps": _steps(job), "quote": quotes[-1] if quotes else None, "quotes": quotes,
            "parts_model": parts_model,
            "has_approved": any(q.decision == m.Q_APPROVED for q in quotes), "parts": parts, "plan": plan,
            "used": job.parts.filter(part_status=m.PART_USED).select_related("part"),
            "needed": job.parts.filter(part_status=m.PART_NEEDED).select_related("part", "purchase_order"),
            "history": job.history.select_related("changed_by"),
            "passcode": viewed_passcode(user, job),
            "has_email": bool(job.customer.email),
            "kept": kept,
        })
    return render(request, "shop/bench.html", ctx)


def legacy_bench(request):
    """Keep old bookmarks working while routing everyone through Repair Jobs."""
    return redirect(f"{reverse('jobs')}?view=my")


def legacy_bench_job(request, pk):
    return redirect(f"{reverse('job_detail', args=[pk])}?view=work")
