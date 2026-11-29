from datetime import date
from decimal import Decimal
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from apps.core.models import PurchasePriceSchedule, SettlementPeriod


class PurchasePriceScheduleTests(TestCase):
    def setUp(self):
        call_command('init_dairy_roles', seed=True)
        User = get_user_model()
        self.manager = User.objects.get(username='manager')

    def test_get_price_for_date_resolves_nov_5_and_nov_10(self):
        """
        Verify get_price_for_date() returns 1,100 UGX on Nov 5 and 1,150 UGX on Nov 10
        from the seeded mid-period price schedules (Nov 1-7 @ 1,100; Nov 8-open @ 1,150).
        """
        price_nov_5 = PurchasePriceSchedule.get_price_for_date(date(2026, 11, 5))
        self.assertEqual(price_nov_5.price_per_litre, Decimal('1100.00'))

        price_nov_10 = PurchasePriceSchedule.get_price_for_date(date(2026, 11, 10))
        self.assertEqual(price_nov_10.price_per_litre, Decimal('1150.00'))

        # Unconfigured date before Nov 1 raises ValidationError
        with self.assertRaises(ValidationError) as ctx:
            PurchasePriceSchedule.get_price_for_date(date(2026, 10, 25))
        self.assertIn("No purchase price configured for 2026-10-25", str(ctx.exception))

    def test_overlapping_purchase_price_schedules_rejected(self):
        """Overlapping PurchasePriceSchedule dates must raise ValidationError."""
        # Overlaps with Nov 1 - Nov 7 schedule
        with self.assertRaises(ValidationError):
            PurchasePriceSchedule.objects.create(
                effective_from=date(2026, 11, 5),
                effective_to=date(2026, 11, 7),
                price_per_litre=Decimal('1200.00'),
                created_by=self.manager,
            )

        # Overlaps with open-ended Nov 8+ schedule
        with self.assertRaises(ValidationError):
            PurchasePriceSchedule.objects.create(
                effective_from=date(2026, 11, 15),
                effective_to=None,
                price_per_litre=Decimal('1250.00'),
                created_by=self.manager,
            )

    def test_invalid_effective_to_and_non_positive_price_rejected(self):
        with self.assertRaises(ValidationError):
            PurchasePriceSchedule.objects.create(
                effective_from=date(2026, 10, 15),
                effective_to=date(2026, 10, 10),
                price_per_litre=Decimal('1100.00'),
                created_by=self.manager,
            )

        with self.assertRaises(ValidationError):
            PurchasePriceSchedule.objects.create(
                effective_from=date(2026, 10, 1),
                effective_to=date(2026, 10, 15),
                price_per_litre=Decimal('0.00'),
                created_by=self.manager,
            )


class SettlementPeriodTests(TestCase):
    def setUp(self):
        call_command('init_dairy_roles', seed=True)
        User = get_user_model()
        self.manager = User.objects.get(username='manager')
        self.period = SettlementPeriod.objects.get(name='Nov 2026 - Period 1 (01-15)')

    def test_overlapping_settlement_periods_rejected(self):
        """Overlapping SettlementPeriod dates must raise ValidationError."""
        with self.assertRaises(ValidationError):
            SettlementPeriod.objects.create(
                name='Nov 2026 - Overlapping Window',
                start_date=date(2026, 11, 10),
                end_date=date(2026, 11, 25),
                status=SettlementPeriod.STATUS_OPEN,
            )

        # Non-overlapping period (Nov 16 - Nov 30) succeeds
        period2 = SettlementPeriod.objects.create(
            name='Nov 2026 - Period 2 (16-30)',
            start_date=date(2026, 11, 16),
            end_date=date(2026, 11, 30),
            status=SettlementPeriod.STATUS_OPEN,
        )
        self.assertTrue(period2.is_editable)

    def test_locking_settlement_period_requires_closing_cooler_stock(self):
        """
        Locking a SettlementPeriod without closing_cooler_stock_litres raises ValidationError.
        When closing_cooler_stock_litres is provided, transition_status records locked_at and locked_by.
        """
        # Transition OPEN -> RECONCILING
        self.period.transition_status(SettlementPeriod.STATUS_RECONCILING, user=self.manager)
        self.assertEqual(self.period.status, SettlementPeriod.STATUS_RECONCILING)
        self.assertTrue(self.period.is_editable)

        # Attempting to transition RECONCILING -> LOCKED without closing_cooler_stock_litres fails
        self.period.closing_cooler_stock_litres = None
        with self.assertRaises(ValidationError):
            self.period.transition_status(SettlementPeriod.STATUS_LOCKED, user=self.manager)

        # Setting closing_cooler_stock_litres allows locking and records audit metadata
        self.period.closing_cooler_stock_litres = Decimal('512.50')
        self.period.transition_status(SettlementPeriod.STATUS_LOCKED, user=self.manager)
        self.assertEqual(self.period.status, SettlementPeriod.STATUS_LOCKED)
        self.assertFalse(self.period.is_editable)
        self.assertIsNotNone(self.period.locked_at)
        self.assertEqual(self.period.locked_by, self.manager)

        # Transition LOCKED -> SETTLED
        self.period.transition_status(SettlementPeriod.STATUS_SETTLED, user=self.manager)
        self.assertEqual(self.period.status, SettlementPeriod.STATUS_SETTLED)
        self.assertFalse(self.period.is_editable)

    def test_get_or_create_for_date_auto_creates_periods_and_carries_over_stock(self):
        """
        Verify SettlementPeriod.get_or_create_for_date() returns an existing period if covered,
        and automatically creates Period 2 (16-End) and next month's Period 1 (01-15) with
        cooler stock carry-over from the prior period's closing_cooler_stock_litres.
        """
        # 1. Existing Period 1 (Nov 1-15) is returned without creating a duplicate
        existing_p1 = SettlementPeriod.get_or_create_for_date(date(2026, 11, 5))
        self.assertEqual(existing_p1.pk, self.period.pk)

        # Record closing stock on Period 1
        self.period.closing_cooler_stock_litres = Decimal('625.75')
        self.period.save()

        # 2. Requesting Nov 20 auto-creates Period 2 (Nov 16-30) and carries over 625.75 L
        auto_p2 = SettlementPeriod.get_or_create_for_date(date(2026, 11, 20))
        self.assertEqual(auto_p2.name, 'Nov 2026 - Period 2 (16-30)')
        self.assertEqual(auto_p2.start_date, date(2026, 11, 16))
        self.assertEqual(auto_p2.end_date, date(2026, 11, 30))
        self.assertEqual(auto_p2.status, SettlementPeriod.STATUS_OPEN)
        self.assertEqual(auto_p2.opening_cooler_stock_litres, Decimal('625.75'))

        # Record closing stock on Period 2
        auto_p2.closing_cooler_stock_litres = Decimal('410.00')
        auto_p2.save()

        # 3. Requesting Dec 5 auto-creates Dec Period 1 (01-15) and carries over 410.00 L
        auto_dec_p1 = SettlementPeriod.get_or_create_for_date(date(2026, 12, 5))
        self.assertEqual(auto_dec_p1.name, 'Dec 2026 - Period 1 (01-15)')
        self.assertEqual(auto_dec_p1.start_date, date(2026, 12, 1))
        self.assertEqual(auto_dec_p1.end_date, date(2026, 12, 15))
        self.assertEqual(auto_dec_p1.opening_cooler_stock_litres, Decimal('410.00'))



class RolePermissionsAndViewsTests(TestCase):
    def setUp(self):
        call_command('init_dairy_roles', seed=True)
        User = get_user_model()
        self.manager = User.objects.get(username='manager')
        self.accountant = User.objects.get(username='accountant')
        self.clerk = User.objects.get(username='clerk')

    def test_roles_and_users_seeded_correctly(self):
        self.assertTrue(Group.objects.filter(name='Manager').exists())
        self.assertTrue(Group.objects.filter(name='Accountant').exists())
        self.assertTrue(Group.objects.filter(name='Collection Clerk').exists())

    def test_price_creation_restricted_to_manager(self):
        """
        Verify role permissions properly restrict price creation to Manager:
        - Collection Clerk and Accountant receive 403 Forbidden.
        - Manager can create a non-overlapping PurchasePriceSchedule (and auto-close open schedules).
        """
        url = reverse('core:price_create')
        payload = {
            'effective_from': '2026-10-01',
            'effective_to': '2026-10-31',
            'price_per_litre': '1050.00',
            'notes': 'October historical price',
        }

        # Clerk denied (403)
        self.client.force_login(self.clerk)
        resp_clerk = self.client.post(url, payload)
        self.assertEqual(resp_clerk.status_code, 403)

        # Accountant denied (403)
        self.client.force_login(self.accountant)
        resp_acct = self.client.post(url, payload)
        self.assertEqual(resp_acct.status_code, 403)

        # Manager allowed (200) and schedule is created
        self.client.force_login(self.manager)
        resp_mgr = self.client.post(url, payload, HTTP_HX_REQUEST='true')
        self.assertEqual(resp_mgr.status_code, 200)
        self.assertTrue(
            PurchasePriceSchedule.objects.filter(
                effective_from=date(2026, 10, 1),
                price_per_litre=Decimal('1050.00'),
            ).exists()
        )

        # Manager can also auto-close the open Nov 8+ schedule when adding a Nov 20+ schedule
        auto_close_payload = {
            'effective_from': '2026-11-20',
            'effective_to': '',
            'price_per_litre': '1200.00',
            'notes': 'Late November adjustment',
            'auto_close_previous': 'on',
        }
        resp_auto = self.client.post(url, auto_close_payload, HTTP_HX_REQUEST='true')
        self.assertEqual(resp_auto.status_code, 200)
        nov8_sched = PurchasePriceSchedule.objects.get(effective_from=date(2026, 11, 8))
        self.assertEqual(nov8_sched.effective_to, date(2026, 11, 19))
        self.assertEqual(
            PurchasePriceSchedule.get_price_for_date(date(2026, 11, 22)).price_per_litre,
            Decimal('1200.00')
        )

    def test_dashboard_and_htmx_views_render_cleanly_for_all_roles(self):
        for user in [self.manager, self.accountant, self.clerk]:
            self.client.force_login(user)
            resp = self.client.get(reverse('core:dashboard'))
            self.assertEqual(resp.status_code, 200)
            # Check smart next period suggestion (for period managers) and coverage verification (all roles)
            if user in [self.manager, self.accountant]:
                self.assertContains(resp, 'Nov 2026 - Period 2 (16-30)')
            self.assertContains(resp, '100% Period Price Coverage Verified')
            self.assertContains(resp, '+UGX 50')

            lookup_resp = self.client.get(
                reverse('core:price_lookup'),
                {'target_date': '2026-11-05', 'sample_litres': '250'}
            )
            self.assertEqual(lookup_resp.status_code, 200)
            self.assertContains(lookup_resp, '1,100.00')
            self.assertContains(lookup_resp, '275,000.00')

    def test_bidirectional_period_workflow_transitions(self):
        """Verify RECONCILING -> OPEN and LOCKED -> RECONCILING rollback transitions work via view."""
        self.client.force_login(self.manager)
        period = SettlementPeriod.objects.get(name='Nov 2026 - Period 1 (01-15)')
        url = reverse('core:period_transition', args=[period.pk])

        # OPEN -> RECONCILING
        resp1 = self.client.post(url, {'new_status': 'RECONCILING'}, HTTP_HX_REQUEST='true')
        self.assertEqual(resp1.status_code, 200)
        period.refresh_from_db()
        self.assertEqual(period.status, SettlementPeriod.STATUS_RECONCILING)

        # RECONCILING -> Reopen to OPEN
        resp2 = self.client.post(url, {'new_status': 'OPEN'}, HTTP_HX_REQUEST='true')
        self.assertEqual(resp2.status_code, 200)
        period.refresh_from_db()
        self.assertEqual(period.status, SettlementPeriod.STATUS_OPEN)

        # OPEN -> RECONCILING -> LOCKED (with closing stock) -> Unlock to RECONCILING
        self.client.post(url, {'new_status': 'RECONCILING'}, HTTP_HX_REQUEST='true')
        resp3 = self.client.post(
            url,
            {'new_status': 'LOCKED', 'closing_cooler_stock_litres': '480.25'},
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(resp3.status_code, 200)
        period.refresh_from_db()
        self.assertEqual(period.status, SettlementPeriod.STATUS_LOCKED)
        self.assertEqual(period.stock_delta, Decimal('30.25'))

        resp4 = self.client.post(url, {'new_status': 'RECONCILING'}, HTTP_HX_REQUEST='true')
        self.assertEqual(resp4.status_code, 200)
        period.refresh_from_db()
        self.assertEqual(period.status, SettlementPeriod.STATUS_RECONCILING)

    def test_purge_demo_command_and_clean_empty_state_dashboard(self):
        """
        Verify `init_dairy_roles --purge-demo` deletes all demo business records
        while preserving staff accounts, and the dashboard renders empty-state visuals without auto-inserting periods.
        """
        call_command('init_dairy_roles', purge_demo=True)
        self.assertEqual(PurchasePriceSchedule.objects.count(), 0)
        self.assertEqual(SettlementPeriod.objects.count(), 0)

        self.client.force_login(self.manager)
        resp = self.client.get(reverse('core:dashboard'))
        self.assertEqual(resp.status_code, 200)
        # Ensure visiting dashboard on an empty database does not auto-insert a period
        self.assertEqual(SettlementPeriod.objects.count(), 0)
        self.assertContains(resp, '+ Set Initial Buying Price')
        self.assertContains(resp, '+ Register First Farmer')
        self.assertContains(resp, '+ Add First Transporter')


