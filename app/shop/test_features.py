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


# Quotes and customer answers ----------------------------------------------------------------------


class QuoteAndAnswerTests(Base):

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

    def test_checkout_screen_records_payment_and_stays_on_checkout(self):
        job = self.job("Will not charge")
        self.login(self.desk)
        r = self.client.post(reverse("job_detail", args=[job.pk]) + "?view=checkout",
                             {"action": "payment", "amount": "50.00", "method": "Card"})
        self.assertRedirects(r, reverse("job_detail", args=[job.pk]) + "?view=checkout", fetch_redirect_response=False)
        self.assertEqual(job.amount_paid, Decimal("50.00"))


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

    def test_owner_search_stays_in_the_active_store(self):
        """Fixed 2026-12-06: the Owner's search listed both stores' jobs while the queues showed one."""
        store2 = m.Store.objects.get(store_name="Store 2")
        stores = lambda r: {j.store for j in r.context["results"]}  # noqa: E731
        self.assertEqual(stores(self.hub("Haddad", self.owner)), {self.store1})
        self.client.post(reverse("switch_store"), {"store_id": store2.pk})
        self.assertEqual(stores(self.client.get(reverse("checkin"), {"q": "Haddad"})), {store2})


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

    def test_customer_screens_highlight_drop_off_pickup_in_the_menu(self):
        job = self.job("Will not charge")
        self.login(self.desk)
        for view, section in (("checkout", "Drop Off / Pickup"), ("answer", "Drop Off / Pickup"), ("", "Repair Jobs")):
            r = self.client.get(reverse("job_detail", args=[job.pk]), {"view": view} if view else {})
            self.assertEqual([label for _, label, on in r.context["nav_items"] if on], [section], view)
