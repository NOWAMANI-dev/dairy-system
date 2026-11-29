from datetime import date
from decimal import Decimal
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.core.models import PurchasePriceSchedule, SettlementPeriod
from apps.core.permissions import ROLE_MANAGER
from apps.finance.models import FarmerPayment, FarmerSettlement
from apps.finance.services import generate_period_settlements
from apps.partners.models import Farmer, ReceivingCompany, Transporter
from .models import MilkCollection, MilkLoading, PeriodReconciliation


class InventoryPhase3Tests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='manager_test',
            password='TestPassword123!',
            is_staff=True,
        )
        manager_group, _ = Group.objects.get_or_create(name=ROLE_MANAGER)
        self.user.groups.add(manager_group)
        self.client.force_login(self.user)

        # Two price schedules inside the 15-day period: Nov 1–7 @ 1,100 UGX/L, Nov 8+ @ 1,150 UGX/L
        self.rate_early = PurchasePriceSchedule.objects.create(
            effective_from=date(2026, 11, 1),
            effective_to=date(2026, 11, 7),
            price_per_litre=Decimal('1100.00'),
            notes='Early Nov rate',
            created_by=self.user,
        )
        self.rate_late = PurchasePriceSchedule.objects.create(
            effective_from=date(2026, 11, 8),
            effective_to=None,
            price_per_litre=Decimal('1150.00'),
            notes='Mid-period dry season rate',
            created_by=self.user,
        )

        # Open 15-day settlement period (Nov 1 – Nov 15, 2026)
        self.period = SettlementPeriod.objects.create(
            name='2026-Nov-P1 (1st–15th)',
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 15),
            status=SettlementPeriod.STATUS_OPEN,
            opening_cooler_stock_litres=Decimal('120.00'),
            closing_cooler_stock_litres=Decimal('110.00'),
        )

        self.transporter = Transporter.objects.create(
            full_name='Mugisha Bosco',
            phone_number='0772111222',
            route_or_zone='Nyakabingo North Route',
            commission_per_litre=Decimal('50.00'),
            is_active=True,
        )

        self.farmer = Farmer.objects.create(
            full_name='KatureebeSteven',
            phone_number='0772333444',
            location_village='Nyakabingo',
            default_transporter=self.transporter,
            payment_preference=Farmer.PAYMENT_MOBILE_MONEY,
            status=Farmer.STATUS_ACTIVE,
        )

        self.company = ReceivingCompany.objects.create(
            company_name='Pearl Dairy Farms Ltd',
            contact_person='Eng. Rajesh',
            phone_number='0752999888',
            default_selling_price_per_litre=Decimal('1450.00'),
            is_active=True,
        )

    def test_mid_period_price_snapshot_and_gross_amount(self):
        """Deliveries on Nov 5 snapshot 1,100 UGX/L; deliveries on Nov 10 snapshot 1,150 UGX/L."""
        col_early = MilkCollection.objects.create(
            collection_date=date(2026, 11, 5),
            shift=MilkCollection.SHIFT_MORNING,
            farmer=self.farmer,
            litres_collected=Decimal('40.00'),
            recorded_by=self.user,
        )
        self.assertEqual(col_early.unit_price_snapshot, Decimal('1100.00'))
        self.assertEqual(col_early.gross_amount, Decimal('44000.00'))
        self.assertEqual(col_early.transporter, self.transporter)

        col_late = MilkCollection.objects.create(
            collection_date=date(2026, 11, 10),
            shift=MilkCollection.SHIFT_EVENING,
            farmer=self.farmer,
            litres_collected=Decimal('40.00'),
            recorded_by=self.user,
        )
        self.assertEqual(col_late.unit_price_snapshot, Decimal('1150.00'))
        self.assertEqual(col_late.gross_amount, Decimal('46000.00'))

    def test_duplicate_farmer_date_shift_collection_rejected(self):
        """A farmer cannot have two deliveries recorded in the same date and shift."""
        MilkCollection.objects.create(
            collection_date=date(2026, 11, 3),
            shift=MilkCollection.SHIFT_MORNING,
            farmer=self.farmer,
            litres_collected=Decimal('30.00'),
        )
        dup = MilkCollection(
            collection_date=date(2026, 11, 3),
            shift=MilkCollection.SHIFT_MORNING,
            farmer=self.farmer,
            litres_collected=Decimal('25.00'),
        )
        with self.assertRaises(ValidationError):
            dup.save()

    def test_inactive_or_suspended_farmer_cannot_deliver_milk(self):
        """Suspended or inactive farmers must be blocked from recording milk collections."""
        self.farmer.status = Farmer.STATUS_SUSPENDED
        self.farmer.save()

        col = MilkCollection(
            collection_date=date(2026, 11, 4),
            shift=MilkCollection.SHIFT_MORNING,
            farmer=self.farmer,
            litres_collected=Decimal('50.00'),
        )
        with self.assertRaises(ValidationError):
            col.save()

    def test_locked_or_settled_period_rejects_collections_and_loadings(self):
        """Backdated collections or loadings into a LOCKED or SETTLED period must fail."""
        self.period.status = SettlementPeriod.STATUS_LOCKED
        self.period.save()

        col = MilkCollection(
            collection_date=date(2026, 11, 6),
            shift=MilkCollection.SHIFT_MORNING,
            farmer=self.farmer,
            litres_collected=Decimal('35.00'),
        )
        with self.assertRaises(ValidationError):
            col.save()

        ldg = MilkLoading(
            loading_date=date(2026, 11, 6),
            receiving_company=self.company,
            vehicle_reg_no='UBD 441K',
            company_attendant='Peter O.',
            litres_loaded=Decimal('100.00'),
        )
        with self.assertRaises(ValidationError):
            ldg.save()

    def test_period_reconciliation_mass_balance_and_variance_flagging(self):
        """
        PeriodReconciliation computes Expected = Opening + Collected - Loaded,
        flags non-zero variance as FLAGGED_FOR_INVESTIGATION, and transitions to
        INVESTIGATED_RESOLVED once cause + investigation notes are saved.
        """
        recon = PeriodReconciliation.objects.create(settlement_period=self.period)

        MilkCollection.objects.create(
            collection_date=date(2026, 11, 2),
            shift=MilkCollection.SHIFT_MORNING,
            farmer=self.farmer,
            litres_collected=Decimal('500.00'),
        )
        MilkLoading.objects.create(
            loading_date=date(2026, 11, 5),
            receiving_company=self.company,
            vehicle_reg_no='UBG 912T',
            company_attendant='Samuel K.',
            litres_loaded=Decimal('495.00'),
            litres_accepted=Decimal('490.00'),
        )

        # Opening (120) + Collected (500) - Loaded (495) = Expected (125.00 L)
        # Physical closing dipstick is 110.00 L -> Variance = -15.00 L (-3.00% shrinkage)
        recon.refresh_from_db()
        self.assertEqual(recon.expected_closing_stock_litres, Decimal('125.00'))
        self.assertEqual(recon.variance_litres, Decimal('-15.00'))
        self.assertEqual(recon.shrinkage_pct, Decimal('-3.00'))
        self.assertTrue(recon.is_high_shrinkage)
        self.assertEqual(recon.status, PeriodReconciliation.STATUS_FLAGGED)

        # Provide root cause & investigation notes + 5L approved adjustment -> status becomes INVESTIGATED_RESOLVED
        recon.approved_adjustment_litres = Decimal('-5.00')
        recon.variance_cause = PeriodReconciliation.CAUSE_SPILLAGE_HANDLING
        recon.investigation_notes = 'Verified 15L valve seal loss during evening transfer.'
        recon.recalculate_from_period(save=True)
        self.assertEqual(recon.status, PeriodReconciliation.STATUS_RESOLVED)
        self.assertEqual(recon.net_unexplained_variance_litres, Decimal('-10.00'))

    def test_cooler_over_dispatch_validation_and_weighbridge_return_update(self):
        """
        1) Dispatches exceeding available cooler tank stock raise ValidationError.
        2) Updating processor weighbridge acceptance recalculates total_sales_revenue and transit loss.
        """
        # Available stock initially = 120.00 L (opening) + 80.00 L (collected) = 200.00 L
        MilkCollection.objects.create(
            collection_date=date(2026, 11, 3),
            shift=MilkCollection.SHIFT_MORNING,
            farmer=self.farmer,
            litres_collected=Decimal('80.00'),
        )

        over_ldg = MilkLoading(
            loading_date=date(2026, 11, 4),
            receiving_company=self.company,
            vehicle_reg_no='UBD 780Q',
            company_attendant='Eng. Rajesh',
            litres_loaded=Decimal('250.00'),
        )
        with self.assertRaises(ValidationError):
            over_ldg.save()

        # Valid dispatch of 180.00 L
        ldg = MilkLoading.objects.create(
            loading_date=date(2026, 11, 4),
            receiving_company=self.company,
            vehicle_reg_no='UBD 780Q',
            company_attendant='Eng. Rajesh',
            litres_loaded=Decimal('180.00'),
            litres_accepted=Decimal('180.00'),
        )
        self.assertEqual(ldg.total_sales_revenue, Decimal('261000.00'))

        # Processor weighbridge return update: 175.00 L accepted @ 1,500 UGX/L
        resp = self.client.post(
            reverse('inventory:loading_update_acceptance', args=[ldg.pk]),
            {
                'litres_accepted': '175.00',
                'selling_price_per_litre': '1500.00',
                'notes': 'Weighbridge ticket #WB-204',
            },
        )
        self.assertEqual(resp.status_code, 200)
        ldg.refresh_from_db()
        self.assertEqual(ldg.litres_accepted, Decimal('175.00'))
        self.assertEqual(ldg.transit_loss_litres, Decimal('5.00'))
        self.assertEqual(ldg.total_sales_revenue, Decimal('262500.00'))

    def test_collection_edit_delete_guards_and_thermal_receipt(self):
        """
        Verifies:
        1) Thermal 80mm receipt view renders cleanly.
        2) Open-period collection can be edited and updates draft settlement & reconciliation.
        3) Once a FarmerSettlement has amount_paid > 0, editing or deleting the collection is blocked.
        """
        col = MilkCollection.objects.create(
            collection_date=date(2026, 11, 4),
            shift=MilkCollection.SHIFT_MORNING,
            farmer=self.farmer,
            litres_collected=Decimal('40.00'),
            recorded_by=self.user,
        )
        receipt_resp = self.client.get(reverse('inventory:collection_receipt', args=[col.pk]))
        self.assertEqual(receipt_resp.status_code, 200)
        self.assertContains(receipt_resp, col.collection_no)

        # Edit collection from 40.00 L to 50.00 L while period is open & unpaid
        edit_resp = self.client.post(
            reverse('inventory:collection_update', args=[col.pk]),
            {
                'collection_date': '2026-11-04',
                'shift': 'MORNING',
                'litres_collected': '50.00',
                'rejected_litres': '0.00',
            },
        )
        self.assertEqual(edit_resp.status_code, 200)
        col.refresh_from_db()
        self.assertEqual(col.litres_collected, Decimal('50.00'))
        self.assertEqual(col.gross_amount, Decimal('55000.00'))

        # Generate settlement and record a payment -> edit and delete must now be blocked!
        generate_period_settlements(self.period, user=self.user)
        stl = FarmerSettlement.objects.get(settlement_period=self.period, farmer=self.farmer)
        FarmerPayment.objects.create(
            settlement=stl,
            payment_date=date(2026, 11, 15),
            amount_paid=Decimal('10000.00'),
            payment_method=FarmerPayment.METHOD_CASH,
            paid_by=self.user,
        )

        self.client.post(
            reverse('inventory:collection_update', args=[col.pk]),
            {'litres_collected': '99.00'},
        )
        col.refresh_from_db()
        self.assertEqual(col.litres_collected, Decimal('50.00'))

        self.client.post(reverse('inventory:collection_delete', args=[col.pk]))
        self.assertTrue(MilkCollection.objects.filter(pk=col.pk).exists())

    def test_one_click_save_and_lock_settlement_period(self):
        """
        Saving reconciliation with lock_period=1 refuses to lock when FLAGGED_FOR_INVESTIGATION,
        and transitions OPEN -> RECONCILING -> LOCKED once variance is INVESTIGATED_RESOLVED.
        """
        MilkCollection.objects.create(
            collection_date=date(2026, 11, 3),
            shift=MilkCollection.SHIFT_MORNING,
            farmer=self.farmer,
            litres_collected=Decimal('100.00'),
        )
        # Expected closing = 120 + 100 = 220.00 L; Dipstick = 210.00 L (-10.00 L variance)
        # 1) Attempt lock without cause/notes -> stays OPEN
        self.client.post(
            reverse('inventory:reconciliation_save', args=[self.period.pk]),
            {
                'physical_closing_stock_litres': '210.00',
                'approved_adjustment_litres': '0.00',
                'variance_cause': PeriodReconciliation.CAUSE_NONE,
                'investigation_notes': '',
                'lock_period': '1',
            },
        )
        self.period.refresh_from_db()
        self.assertEqual(self.period.status, SettlementPeriod.STATUS_OPEN)

        # 2) Provide cause + investigation notes with lock_period=1 -> transitions to LOCKED!
        resp = self.client.post(
            reverse('inventory:reconciliation_save', args=[self.period.pk]),
            {
                'physical_closing_stock_litres': '210.00',
                'approved_adjustment_litres': '-10.00',
                'variance_cause': PeriodReconciliation.CAUSE_MEASUREMENT_CALIBRATION,
                'investigation_notes': 'Calibrated dipstick gauge and signed off.',
                'lock_period': '1',
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.period.refresh_from_db()
        self.assertEqual(self.period.status, SettlementPeriod.STATUS_LOCKED)
        self.assertContains(resp, 'Proceed to 15-Day Farmer Settlements')

    def test_inventory_views_render_cleanly(self):
        """Verify collection list, loading list, and reconciliation views return HTTP 200."""
        for url_name in (
            'inventory:collection_list',
            'inventory:loading_list',
            'inventory:reconciliation_detail',
        ):
            response = self.client.get(reverse(url_name))
            self.assertEqual(response.status_code, 200)

    def test_transporter_commission_per_litre_entered_on_milk_collection(self):
        """
        Verify that when recording a milk collection for a farmer assigned to a transporter,
        the clerk can enter a specific transporter_commission_rate (UGX/L) right on the collection form,
        and it snapshots that commission rate and calculates transporter_commission_amount.
        """
        resp = self.client.post(
            reverse('inventory:collection_create'),
            {
                'collection_date': '2026-11-05',
                'shift': MilkCollection.SHIFT_MORNING,
                'farmer': self.farmer.pk,
                'transporter': self.transporter.pk,
                'transporter_commission_rate': '75.00',
                'litres_collected': '80.00',
                'rejected_litres': '0.00',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(resp.status_code, 200)
        col = MilkCollection.objects.get(farmer=self.farmer, collection_date=date(2026, 11, 5))
        self.assertEqual(col.transporter, self.transporter)
        self.assertEqual(col.transporter_commission_rate, Decimal('75.00'))
        self.assertEqual(col.transporter_commission_amount, Decimal('6000.00'))

        # Also verify updating the transporter commission rate via collection_update
        edit_resp = self.client.post(
            reverse('inventory:collection_update', args=[col.pk]),
            {
                'collection_date': '2026-11-05',
                'shift': 'MORNING',
                'litres_collected': '80.00',
                'transporter': str(self.transporter.pk),
                'transporter_commission_rate': '90.00',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(edit_resp.status_code, 200)
        col.refresh_from_db()
        self.assertEqual(col.transporter_commission_rate, Decimal('90.00'))
        self.assertEqual(col.transporter_commission_amount, Decimal('7200.00'))

    def test_loading_selling_price_set_after_period_for_owner_profit_balancing(self):
        """
        Verify:
        1) Tanker dispatches can be recorded during the period with selling_price_per_litre left blank (0.00).
        2) After the period is LOCKED or SETTLED, the owner can apply the processor selling price via
           loading_apply_selling_price and see the exact period sales revenue, gross spread, and net profit.
        """
        # 1) Farmer delivers 100 L @ 1,100/L = 110,000 UGX farmer cost (+ 50/L * 100 = 5,000 UGX transporter comm)
        MilkCollection.objects.create(
            collection_date=date(2026, 11, 4),
            shift=MilkCollection.SHIFT_MORNING,
            farmer=self.farmer,
            transporter=self.transporter,
            transporter_commission_rate=Decimal('50.00'),
            litres_collected=Decimal('100.00'),
        )
        # 2) Dispatch 150 L without a selling price (selling_price_per_litre left blank)
        res_dispatch = self.client.post(
            reverse('inventory:loading_create'),
            {
                'loading_date': '2026-11-05',
                'receiving_company': self.company.pk,
                'vehicle_reg_no': 'UBB 900Z',
                'company_attendant': 'Denis',
                'litres_loaded': '150.00',
                'litres_accepted': '150.00',
                'selling_price_per_litre': '',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(res_dispatch.status_code, 200)
        ldg = MilkLoading.objects.get(vehicle_reg_no='UBB 900Z')
        self.assertEqual(ldg.selling_price_per_litre, Decimal('0.00'))
        self.assertEqual(ldg.total_sales_revenue, Decimal('0.00'))

        # 3) Lock/Settle the period, then apply the after-period selling price (1,600 UGX/L)
        self.period.status = SettlementPeriod.STATUS_LOCKED
        self.period.save()

        res_price = self.client.post(
            reverse('inventory:loading_apply_selling_price', args=[self.period.pk]),
            {
                'selling_price_per_litre': '1600.00',
                'date_from': '2026-11-01',
                'date_to': '2026-11-15',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(res_price.status_code, 200)
        ldg.refresh_from_db()
        self.assertEqual(ldg.selling_price_per_litre, Decimal('1600.00'))
        self.assertEqual(ldg.total_sales_revenue, Decimal('240000.00'))
        # Sales revenue = 240,000; Farmer milk cost = 110,000; Gross spread = 130,000; Transporter comm = 5,000 -> Net profit = 125,000
        self.assertContains(res_price, '240,000')
        self.assertContains(res_price, '125,000')


