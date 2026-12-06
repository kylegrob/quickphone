"""Feature tests for the app as it works after the Drop Off / Pickup and Repair Jobs split (December 2026).

Grouped by area: check-in, appointments, quotes and customer answers, the repair workflow, parts and
inventory, payments and void, pickup and release, roles and permissions, search, and the Drop Off /
Pickup tabs. They build on the training data set loaded by Base. Kept apart from tests.py so the two
files can be edited separately.
"""
from datetime import datetime, time, timedelta
from decimal import Decimal
from unittest import mock

from django.urls import reverse
from django.utils import timezone

from . import models as m
from . import services as s
from .tests import Base


def tomorrow_at(hour, minute=0):
    return timezone.make_aware(datetime.combine(timezone.localdate() + timedelta(days=1), time(hour, minute)))


# Check-in ------------------------------------------------------------------------------------------

class CheckInFlowTests(Base):
    def test_new_customer_walk_in_stores_contact_device_and_intake_details(self):
        self.login(self.desk)
        self.client.post(reverse("checkin"), {
            "first_name": "Riley", "last_name": "Stone", "phone": "(919) 555-7711", "email": "riley@example.com",
            "device_model_id": self.listed("Galaxy S22").pk, "serial_or_imei": "990011223344556",
            "reported_issue": "Camera blurry", "intake_condition": "Scuffed corners", "passcode": " 1357 ",
            "technician_id": self.jordan.pk})
        job = self.job("Camera blurry")
        cust = job.customer
        self.assertEqual((cust.first_name, cust.last_name, cust.phone, cust.email),
                         ("Riley", "Stone", "(919) 555-7711", "riley@example.com"))
        self.assertEqual((job.device.serial_or_imei, job.device.device_model, job.device.brand),
                         ("990011223344556", self.listed("Galaxy S22"), "Samsung"))
        self.assertEqual((job.intake_condition, job.assigned_tech, job.store), ("Scuffed corners", self.jordan, self.store1))
        from .crypto import decrypt_passcode
        self.assertEqual(decrypt_passcode(job.device_passcode), "1357")
        self.assertIn("walk-in", job.history.get().note)

    def test_missing_problem_is_refused_and_nothing_is_saved(self):
        self.login(self.desk)
        before = m.Customer.objects.count(), m.Device.objects.count(), m.RepairJob.objects.count()
        r = self.client.post(reverse("checkin"), {
            "first_name": "Empty", "last_name": "Issue", "phone": "919-555-7713",
            "device_model_id": self.listed("iPhone 11").pk, "reported_issue": "  "})
        self.assertContains(r, "Enter the reported problem.")
        self.assertEqual((m.Customer.objects.count(), m.Device.objects.count(), m.RepairJob.objects.count()), before)

    def test_focused_check_in_shows_only_the_chosen_customer(self):
        """2026-12-06: check-in opens on its own screen; other customers are not shown there."""
        maria = m.Customer.objects.get(last_name="Santos")
        self.login(self.desk)
        page = self.client.get(reverse("checkin"), {"customer": maria.pk}).content.decode()
        self.assertIn("Maria Santos", page)
        for other in m.Customer.objects.exclude(pk=maria.pk):
            self.assertNotIn(f"{other.first_name} {other.last_name}", page, other.last_name)

    def test_check_in_from_appointment_links_the_job_and_closes_the_booking(self):
        appt = m.Appointment.objects.get(customer__last_name="Okafor", appt_status=m.APPT_BOOKED)
        device = appt.customer.devices.first()
        self.login(self.desk)
        self.client.post(reverse("checkin") + f"?appointment={appt.pk}", {
            "device_id": device.pk, "reported_issue": "From the booking", "technician_id": appt.technician_id})
        job = self.job("From the booking")
        appt.refresh_from_db()
        self.assertEqual((job.appointment, job.customer, appt.appt_status), (appt, appt.customer, m.APPT_CHECKED_IN))
        self.assertIn("from appointment", job.history.get().note)
        # It leaves today's drop-offs and cannot be checked in twice.
        hub = self.client.get(reverse("checkin"), {"tab": "drop"})
        self.assertNotIn(appt, hub.context["appointments"])
        self.assertEqual(self.client.get(reverse("checkin"), {"appointment": appt.pk}).status_code, 404)


# Appointments --------------------------------------------------------------------------------------

class AppointmentScreenTests(Base):
    def test_booking_screen_saves_and_returns_to_that_day(self):
        cust = m.Customer.objects.get(last_name="Liu")
        rtype = m.RepairType.objects.filter(active_flag=True, slot_minutes=30).first()
        when = tomorrow_at(15)
        self.login(self.desk)
        r = self.client.post(reverse("appointment_new"), {
            "customer_id": cust.pk, "slot": when.isoformat(), "repair_type_id": rtype.pk, "technician_id": self.sam.pk})
        self.assertRedirects(r, f"/checkin/?date={when.date().isoformat()}", target_status_code=200)
        appt = m.Appointment.objects.get(customer=cust)
        self.assertEqual((appt.scheduled_at, appt.technician, appt.repair_type, appt.duration_minutes, appt.store),
                         (when, self.sam, rtype, 30, self.store1))

    def test_booking_screen_refuses_missing_time_and_type(self):
        cust = m.Customer.objects.get(last_name="Liu")
        self.login(self.desk)
        r = self.client.post(reverse("appointment_new"), {"customer_id": cust.pk})
        self.assertContains(r, "Pick a time.")
        self.assertContains(r, "Pick the repair type.")
        self.assertFalse(m.Appointment.objects.filter(customer=cust).exists())

    def test_cancel_screen_cancels_and_a_second_cancel_is_refused(self):
        appt = m.Appointment.objects.get(customer__last_name="Walsh")
        self.login(self.desk)
        r = self.client.post(reverse("appointment_cancel", args=[appt.pk]), follow=True)
        self.assertContains(r, "Appointment cancelled.")
        appt.refresh_from_db()
        self.assertEqual(appt.appt_status, m.APPT_CANCELLED)
        with self.assertRaises(s.RuleError):
            s.cancel_appointment(appt)
        self.assertEqual(self.client.get(reverse("appointment_edit", args=[appt.pk])).status_code, 404)


# Quotes and customer answers ----------------------------------------------------------------------

class QuoteAndAnswerTests(Base):
    def test_quote_total_is_parts_plus_labor_and_waits_for_the_customer(self):
        job = self.job("No power after rain exposure")
        s.submit_quote(job, self.sam, "Corroded port; replace battery.", None, [(self.part("QP-BAT-A54"), 2)])
        q = job.current_quote
        self.assertEqual((q.parts_amount, q.labor_amount, q.total_amount), (Decimal("60.00"), Decimal("80.00"), Decimal("140.00")))
        self.assertEqual((q.decision, job.status), (m.Q_PENDING, m.AWAITING_APPROVAL))

    def test_answer_screen_shows_only_that_job_and_customer(self):
        job = self.job("Shuts off under 20 percent")  # Grace Liu
        self.login(self.desk)
        r = self.client.get(reverse("job_detail", args=[job.pk]), {"view": "answer"})
        self.assertTemplateUsed(r, "shop/job_answer.html")
        page = r.content.decode()
        self.assertIn(job.ticket_number, page)
        self.assertIn("Customer approved", page)
        for other in m.Customer.objects.exclude(pk=job.customer.pk):
            self.assertNotIn(f"{other.first_name} {other.last_name}", page, other.last_name)

    def test_approving_on_the_answer_screen_returns_to_waiting_on_customer(self):
        job = self.job("Shuts off under 20 percent")
        self.login(self.desk)
        r = self.client.post(reverse("job_detail", args=[job.pk]) + "?view=answer", {"action": "approve"})
        self.assertRedirects(r, reverse("checkin") + "?tab=wait", fetch_redirect_response=False)
        job.refresh_from_db()
        self.assertEqual((job.status, job.final_cost), (m.IN_REPAIR, Decimal("68.00")))
        self.assertEqual(job.current_quote.decision_by, self.desk)

    def test_declining_on_the_answer_screen_returns_the_device_unrepaired(self):
        job = self.job("Shuts off under 20 percent")
        self.login(self.desk)
        self.client.post(reverse("job_detail", args=[job.pk]) + "?view=answer", {"action": "decline"})
        job.refresh_from_db()
        self.assertEqual((job.status, job.current_quote.decision), (m.UNREPAIRED, m.Q_DECLINED))
        self.assertIsNone(job.final_cost)
        self.assertIsNotNone(job.completed_at)


# Repair workflow -----------------------------------------------------------------------------------

class RepairWorkflowTests(Base):
    def test_whole_repair_on_the_work_card(self):
        """Claim, diagnose, quote, customer approves at the desk, repair, ready, all through the screens."""
        job = self.job("Joy-Con drift")  # unassigned, Checked In
        stick = m.Part.objects.filter(device_model="Switch").first()
        url = self.work(job.pk)
        self.login(self.sam)
        self.assertContains(self.client.get(reverse("jobs"), {"view": "claim"}), job.ticket_number)
        self.client.post(url, {"action": "claim"})
        self.client.post(url, {"action": "start"})
        job.refresh_from_db()
        self.assertEqual((job.assigned_tech, job.status), (self.sam, m.DIAGNOSING))
        self.client.post(url, {"action": "quote", "diagnosis_notes": "Stick worn.",
                               f"use_{stick.pk}": "on", f"qty_{stick.pk}": "1"})
        job.refresh_from_db()
        self.assertEqual(job.status, m.AWAITING_APPROVAL)
        self.login(self.desk)
        self.client.post(reverse("job_detail", args=[job.pk]) + "?view=answer", {"action": "approve"})
        job.refresh_from_db()
        self.assertEqual(job.status, m.IN_REPAIR)
        self.login(self.sam)
        r = self.client.post(url, {"action": "complete", "repair_notes": "Replaced.", f"used_{stick.pk}": "1"}, follow=True)
        self.assertContains(r, "Ready for pickup. Parts taken off stock.")
        job.refresh_from_db()
        self.assertEqual((job.status, job.repair_notes), (m.READY, "Replaced."))
        self.assertEqual(list(job.history.order_by("history_id").values_list("status", flat=True)),
                         [m.CHECKED_IN, m.CHECKED_IN, m.DIAGNOSING, m.AWAITING_APPROVAL, m.IN_REPAIR, m.READY])

    def test_manager_assigns_a_technician_and_front_desk_cannot(self):
        job = self.job("Joy-Con drift")
        self.login(self.desk)
        self.client.post(reverse("job_detail", args=[job.pk]), {"action": "assign", "technician_id": self.sam.pk})
        job.refresh_from_db()
        self.assertIsNone(job.assigned_tech)
        self.login(self.manager)
        r = self.client.post(reverse("job_detail", args=[job.pk]), {"action": "assign", "technician_id": self.sam.pk}, follow=True)
        self.assertContains(r, "Technician updated.")
        job.refresh_from_db()
        self.assertEqual(job.assigned_tech, self.sam)

    def test_front_desk_cannot_do_repair_steps(self):
        job = self.job("Shattered glass")
        self.login(self.desk)
        r = self.client.post(self.work(job.pk), {"action": "start"})
        job.refresh_from_db()
        self.assertEqual(job.status, m.CHECKED_IN)
        self.assertTemplateNotUsed(self.client.get(self.work(job.pk)), "shop/bench.html")
        self.assertEqual(r.status_code, 302)

    def test_old_bench_links_redirect_into_repair_jobs(self):
        self.login(self.sam)
        self.assertRedirects(self.client.get("/bench/"), reverse("jobs") + "?view=my")
        job = self.job("Cracked screen")
        self.assertRedirects(self.client.get(f"/bench/{job.pk}/"), self.work(job.pk))

    def test_customer_steps_in_repair_jobs_move_to_drop_off_pickup(self):
        self.login(self.desk)
        self.assertRedirects(self.client.get(reverse("jobs"), {"view": "answers"}), reverse("checkin") + "?tab=wait")
        self.assertRedirects(self.client.get(reverse("jobs"), {"view": "pickup"}), reverse("checkin") + "?tab=pickup")


# Parts and inventory -------------------------------------------------------------------------------

class InventoryTests(Base):
    def test_count_adjustment_changes_stock_and_logs_it(self):
        before = self.on_hand("QP-BAT-IP12")
        s.adjust_stock(self.store1, self.part("QP-BAT-IP12"), 3, "Found in drawer", self.manager)
        self.assertEqual(self.on_hand("QP-BAT-IP12"), before + 3)
        txn = m.InventoryTxn.objects.filter(part__sku="QP-BAT-IP12").order_by("-pk").first()
        self.assertEqual((txn.quantity_change, txn.recorded_by, txn.reason), (3, self.manager, "Found in drawer"))

    def test_parts_for_the_device_model_come_first_in_the_picker(self):
        from .views.common import picker_parts
        parts = picker_parts(self.store1, "iPhone 13")
        first = [p.sku for p in parts if p.is_model_match]
        self.assertIn("QP-SCR-IP13", first)
        self.assertTrue(all(p.is_model_match for p in parts[:len(first)]))
        self.assertTrue(parts[len(first)].is_general)  # then parts that fit any device, such as adhesive


class PurchaseOrderFlowTests(Base):
    def test_order_lifecycle_receives_stock(self):
        part = self.part("QP-BAT-IP12")
        before = self.on_hand("QP-BAT-IP12")
        po = s.add_to_po(self.store1, part, 4, self.manager)
        s.submit_po(po, self.manager)
        s.approve_po(po, self.owner)
        s.mark_ordered(po, self.manager)
        line = po.lines.get(part=part)
        s.receive_po(po, self.manager, {line.pk: 4})
        po.refresh_from_db()
        self.assertEqual(self.on_hand("QP-BAT-IP12"), before + 4)
        self.assertEqual(po.approved_by, self.owner)

    def test_receiving_parts_resumes_the_waiting_job(self):
        job = self.job("Green line on display")  # waits on QP-SCR-IP14 (seeded PO is pending)
        po = m.PurchaseOrder.objects.get(po_status=m.PO_PENDING)
        s.approve_po(po, self.owner)
        s.mark_ordered(po, self.manager)
        s.receive_po(po, self.manager, {line.pk: line.outstanding for line in po.lines.all()})
        job.refresh_from_db()
        self.assertEqual(job.status, m.IN_REPAIR)


# Payments and void --------------------------------------------------------------------------------

class PaymentTests(Base):
    def test_partial_payments_add_up_before_release(self):
        job = self.job("Will not charge")  # $50.00
        s.record_payment(job, self.desk, "20.00", "Cash")
        with self.assertRaises(s.RuleError) as err:
            s.release_device(job, self.desk, True, True)
        self.assertIn("$30.00 still due", str(err.exception))
        s.record_payment(job, self.desk, "30.00", "Card")
        self.assertEqual(job.amount_paid, job.final_cost)
        s.release_device(job, self.desk, True, True)
        self.assertEqual(job.status, m.CLOSED)

    def test_payments_at_another_store_are_refused(self):
        desk2 = m.Employee.objects.get(email="desk2@quickphone.test")
        with self.assertRaises(s.RuleError):
            s.record_payment(self.job("Will not charge"), desk2, "10.00", "Cash")

    def test_checkout_screen_records_payment_and_stays_on_checkout(self):
        job = self.job("Will not charge")
        self.login(self.desk)
        r = self.client.post(reverse("job_detail", args=[job.pk]) + "?view=checkout",
                             {"action": "payment", "amount": "50.00", "method": "Card"})
        self.assertRedirects(r, reverse("job_detail", args=[job.pk]) + "?view=checkout", fetch_redirect_response=False)
        self.assertEqual(job.amount_paid, Decimal("50.00"))

    def test_void_on_checkout_keeps_the_payment_in_history(self):
        job = self.job("Will not charge")
        s.record_payment(job, self.desk, "5.00", "Cash")
        self.login(self.desk)
        r = self.client.post(reverse("job_detail", args=[job.pk]) + "?view=checkout",
                             {"action": "void_payment", "payment_id": job.payments.get().pk, "reason": "Wrong card"},
                             follow=True)
        self.assertTemplateUsed(r, "shop/job_checkout.html")
        self.assertContains(r, "Wrong card")
        self.assertEqual(job.payments.count(), 1)


# Pickup and release -------------------------------------------------------------------------------

class PickupAndReleaseTests(Base):
    def test_checkout_screen_shows_only_that_job_and_customer(self):
        job = self.job("Will not charge")  # Nina Kowalski
        self.login(self.desk)
        r = self.client.get(reverse("job_detail", args=[job.pk]), {"view": "checkout"})
        self.assertTemplateUsed(r, "shop/job_checkout.html")
        page = r.content.decode()
        self.assertIn(job.ticket_number, page)
        for other in m.Customer.objects.exclude(pk=job.customer.pk):
            self.assertNotIn(f"{other.first_name} {other.last_name}", page, other.last_name)

    def test_release_on_checkout_closes_the_job_and_returns_to_pickup(self):
        job = self.job("Will not charge")
        s.record_payment(job, self.desk, job.final_cost, "Card")
        self.login(self.desk)
        r = self.client.post(reverse("job_detail", args=[job.pk]) + "?view=checkout",
                             {"action": "release", "id_verified": "on", "receipt_signed": "on"})
        self.assertRedirects(r, reverse("checkin") + "?tab=pickup", fetch_redirect_response=False)
        job.refresh_from_db()
        self.assertEqual(job.status, m.CLOSED)
        self.assertIsNotNone(job.picked_up_at)
        hub = self.client.get(reverse("checkin"), {"tab": "pickup"})
        self.assertNotIn(job, hub.context["pickup"])

    def test_refused_release_stays_on_checkout_with_the_reason(self):
        job = self.job("Will not charge")
        self.login(self.desk)
        r = self.client.post(reverse("job_detail", args=[job.pk]) + "?view=checkout",
                             {"action": "release", "id_verified": "on", "receipt_signed": "on"}, follow=True)
        self.assertTemplateUsed(r, "shop/job_checkout.html")
        self.assertContains(r, "Record payment first")

    def test_failed_email_is_recorded_and_reported(self):
        job = self.job("Will not charge")
        with mock.patch.object(s, "send_mail", side_effect=OSError("smtp down")):
            with self.assertRaises(s.RuleError):
                s.send_pickup_notification(job, self.desk)
        job.refresh_from_db()
        self.assertEqual((job.email_status, job.email_sent_by), ("Failed", self.desk))
        self.assertIn("Pickup notification failed", job.history.order_by("-pk").first().note)


# Roles and permissions ----------------------------------------------------------------------------

class RoleTests(Base):
    def test_home_opens_each_roles_usual_screen(self):
        expected = {self.owner: "dashboard", self.manager: "inventory", self.desk: "checkin"}
        for user, name in expected.items():
            self.login(user)
            self.assertRedirects(self.client.get(reverse("home")), reverse(name), fetch_redirect_response=False,
                                 msg_prefix=user.role)

    def test_home_opens_repair_jobs_for_a_technician(self):
        """Fixed 2026-12-06: home() compared the screen key "workspace" with URL names and never matched."""
        self.login(self.sam)
        self.assertRedirects(self.client.get(reverse("home")), reverse("jobs"), fetch_redirect_response=False)

    def test_menu_matches_each_role(self):
        menus = {
            self.owner: ["Store Overview", "Drop Off / Pickup", "Repair Jobs", "Inventory", "Purchase orders",
                         "Staff and suppliers", "Access", "Audit records"],
            self.manager: ["Drop Off / Pickup", "Repair Jobs", "Inventory", "Purchase orders", "Staff and suppliers"],
            self.desk: ["Drop Off / Pickup", "Repair Jobs"],
            self.sam: ["Drop Off / Pickup", "Repair Jobs"],
        }
        for user, labels in menus.items():
            self.login(user)
            r = self.client.get(reverse("checkin"))
            self.assertEqual([label for _, label, _ in r.context["nav_items"]], labels, user.role)

    def test_closed_screens_by_role(self):
        closed = {
            self.desk: ["inventory", "po_list", "staff", "dashboard", "access", "audit_events"],
            self.sam: ["inventory", "po_list", "staff", "dashboard", "access", "audit_events"],
            self.manager: ["dashboard", "access", "audit_events"],
        }
        for user, names in closed.items():
            self.login(user)
            for name in names:
                self.assertEqual(self.client.get(reverse(name)).status_code, 403, f"{user.role} {name}")


class AccessMatrixSaveTests(Base):
    """Fixed 2026-12-06: since "Unify repair jobs" (4c84b2b) the Access page saved only the Repair Jobs row;
    every other screen's boxes were ignored though the page said "Access saved."."""

    def matrix(self, **changes):
        from .permissions import SCREENS, screen_default
        data = {f"{screen}|{role}": "on" for screen, (_, roles) in SCREENS.items()
                if screen not in ("jobs", "bench") for role in roles}
        data.update({f"workspace|{role}": "on" for role in m.ROLES if screen_default(role, "workspace")})
        for key, on in changes.items():
            data.pop(key, None)
            if on:
                data[key] = "on"
        return data

    def test_repair_jobs_row_is_saved(self):
        """This part works: unticking Repair Jobs closes the job list and the bench for that role."""
        self.login(self.owner)
        self.client.post(reverse("access"), self.matrix(**{"workspace|Front Desk": False}))
        self.login(self.desk)
        self.assertEqual(self.client.get(reverse("jobs")).status_code, 403)
        self.login(self.owner)
        self.client.post(reverse("access"), self.matrix())
        self.assertEqual(m.ScreenAccess.objects.count(), 0)

    def test_store_overview_row_is_saved(self):
        self.login(self.owner)
        r = self.client.post(reverse("access"), self.matrix(**{"dashboard|Manager": True}), follow=True)
        self.assertContains(r, "Access saved.")
        self.login(self.manager)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

    def test_drop_off_pickup_row_is_saved(self):
        self.login(self.owner)
        self.client.post(reverse("access"), self.matrix(**{"checkin|Technician": False}))
        self.login(self.sam)
        self.assertEqual(self.client.get(reverse("checkin")).status_code, 403)


# Search -------------------------------------------------------------------------------------------

class SearchFeatureTests(Base):
    def hub(self, q, user=None):
        self.login(user or self.desk)
        return self.client.get(reverse("checkin"), {"q": q})

    def test_hub_finds_by_imei_and_device(self):
        maria_phone = self.job("Cracked screen")
        self.assertIn(maria_phone, self.hub("45123").context["results"])  # part of the IMEI
        self.assertIn(self.job("Will not charge"), self.hub("Pixel").context["results"])

    def test_customer_without_jobs_is_offered_for_check_in(self):
        new = m.Customer.objects.create(first_name="Quinn", last_name="Fresh", phone="(919) 555-8080")
        r = self.hub("Quinn Fresh")
        self.assertEqual(r.context["results"], [])
        self.assertEqual(list(r.context["new_customers"]), [new])
        self.assertContains(r, f"?customer={new.pk}")

    def test_short_digit_strings_do_not_match_every_phone(self):
        self.assertEqual(self.hub("55").context["result_count"], 0)

    def test_owner_search_stays_in_the_active_store(self):
        """Fixed 2026-12-06: the Owner's search listed both stores' jobs while the queues showed one."""
        store2 = m.Store.objects.get(store_name="Store 2")
        stores = lambda r: {j.store for j in r.context["results"]}  # noqa: E731
        self.assertEqual(stores(self.hub("Haddad", self.owner)), {self.store1})
        self.client.post(reverse("switch_store"), {"store_id": store2.pk})
        self.assertEqual(stores(self.client.get(reverse("checkin"), {"q": "Haddad"})), {store2})

    def test_result_buttons_match_the_job_status(self):
        r = self.hub("Grace Liu")  # Awaiting approval
        self.assertContains(r, "Record answer")
        r = self.hub("Kowalski")  # Ready
        self.assertContains(r, "Take payment")
        r = self.hub("Walsh")  # Returned unrepaired
        self.assertContains(r, "Release device")


# Drop Off / Pickup tabs ---------------------------------------------------------------------------

class DropOffPickupTabTests(Base):
    def hub(self, user=None, **params):
        self.login(user or self.desk)
        return self.client.get(reverse("checkin"), params)

    def test_queues_hold_the_right_jobs(self):
        r = self.hub()
        self.assertEqual(sorted(j.reported_issue for j in r.context["pickup"]), ["Keyboard not responding", "Will not charge"])
        self.assertEqual([j.reported_issue for j in r.context["waiting"]], ["Shuts off under 20 percent"])
        self.assertEqual([a.customer.last_name for a in r.context["appointments"]], ["Santos", "Okafor", "Bello"])

    def test_busiest_tab_opens_and_ties_go_to_pickup(self):
        self.assertEqual(self.hub().context["tab"], "drop")  # 3 drop-offs, 2 pickups, 1 waiting
        m.Appointment.objects.filter(customer__last_name="Bello").update(appt_status=m.APPT_CANCELLED)
        self.assertEqual(self.hub().context["tab"], "pickup")  # 2 and 2: pickup wins

    def test_technician_sees_only_drop_offs(self):
        r = self.hub(self.sam, tab="pickup")
        self.assertEqual(r.context["tab"], "drop")
        self.assertEqual((r.context["pickup"], r.context["waiting"]), ([], []))
        self.assertNotContains(r, "Ready for pickup")

    def test_search_results_are_a_tab_in_the_same_card(self):
        r = self.hub(q="Santos")
        self.assertEqual(r.context["tab"], "search")
        page = r.content.decode()
        self.assertEqual(page.count('class="card queues"'), 1)
        self.assertLess(page.index("Results"), page.index("Ready for pickup"))

    def test_customer_screens_highlight_drop_off_pickup_in_the_menu(self):
        job = self.job("Will not charge")
        self.login(self.desk)
        for view, section in (("checkout", "Drop Off / Pickup"), ("answer", "Drop Off / Pickup"), ("", "Repair Jobs")):
            r = self.client.get(reverse("job_detail", args=[job.pk]), {"view": view} if view else {})
            self.assertEqual([label for _, label, on in r.context["nav_items"] if on], [section], view)
