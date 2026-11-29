from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.core.models import Branch, PurchasePriceSchedule, SettlementPeriod
from apps.core.permissions import ROLE_MANAGER
from apps.inventory.models import MilkCollection, TransporterCoolerDelivery
from apps.partners.models import Farmer, RouteCommissionTier, Transporter
from .models import (
    AdvanceRepayment,
    FarmerAdvance,
    FarmerPayment,
    FarmerSettlement,
    OperationalExpense,
    StaffAdvance,
    StaffMember,
    StaffSalarySettlement,
    TransporterSettlement,
)
from .services import (
    apply_batch_farmer_pricing,
    generate_period_settlements,
    generate_staff_salary_settlements,
    generate_transporter_settlements,
    preview_period_settlements,
)


class FinancePhase4Tests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='finance_manager',
            password='TestPassword123!',
            is_staff=True,
        )
        manager_group, _ = Group.objects.get_or_create(name=ROLE_MANAGER)
        self.user.groups.add(manager_group)
        self.client.force_login(self.user)

        # Mid-period buying rate change: Nov 1–7 @ 1,100 UGX/L, Nov 8+ @ 1,150 UGX/L
        self.sched_early = PurchasePriceSchedule.objects.create(
            effective_from=date(2026, 11, 1),
            effective_to=date(2026, 11, 7),
            price_per_litre=Decimal('1100.00'),
            notes='Early Nov buying rate',
            created_by=self.user,
        )
        self.sched_late = PurchasePriceSchedule.objects.create(
            effective_from=date(2026, 11, 8),
            effective_to=None,
            price_per_litre=Decimal('1150.00'),
            notes='Mid-period buying rate',
            created_by=self.user,
        )

        self.period = SettlementPeriod.objects.create(
            name='Nov 2026 - Period 1 (01-15)',
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 15),
            status=SettlementPeriod.STATUS_OPEN,
            opening_cooler_stock_litres=Decimal('100.00'),
        )

        self.transporter = Transporter.objects.create(
            full_name='Mugisha Samuel',
            phone_number='0772100999',
            route_or_zone='Rushere Route',
            commission_per_litre=Decimal('50.00'),
            is_active=True,
        )

        self.farmer_1 = Farmer.objects.create(
            full_name='Tumwine Gonzaga',
            phone_number='0774200101',
            location_village='Rwenkuba',
            default_transporter=self.transporter,
            payment_preference=Farmer.PAYMENT_MOBILE_MONEY,
            mobile_money_number='0774200101',
            status=Farmer.STATUS_ACTIVE,
        )
        self.farmer_2 = Farmer.objects.create(
            full_name='Kyomuhendo Beatrice',
            phone_number='0702200104',
            location_village='Akaku',
            default_transporter=self.transporter,
            payment_preference=Farmer.PAYMENT_CASH,
            status=Farmer.STATUS_ACTIVE,
        )

    def test_advance_issuance_and_direct_repayment_transitions_and_overpay_guard(self):
        """
        Issuing an advance sets outstanding_balance == principal_amount and status == 'ACTIVE'.
        Direct cash repayments transition status to PARTIALLY_RECOVERED and FULLY_RECOVERED,
        and over-repaying beyond outstanding_balance raises ValidationError.
        """
        adv = FarmerAdvance.objects.create(
            farmer=self.farmer_1,
            issue_date=date(2026, 11, 2),
            principal_amount=Decimal('100000.00'),
            payment_method=FarmerAdvance.METHOD_CASH,
            issued_by=self.user,
        )
        self.assertEqual(adv.outstanding_balance, Decimal('100000.00'))
        self.assertEqual(adv.amount_recovered, Decimal('0.00'))
        self.assertEqual(adv.status, FarmerAdvance.STATUS_ACTIVE)

        # Partial repayment (40,000 UGX) -> PARTIALLY_RECOVERED
        AdvanceRepayment.objects.create(
            advance=adv,
            repayment_date=date(2026, 11, 5),
            amount_repaid=Decimal('40000.00'),
            repayment_method=AdvanceRepayment.METHOD_CASH,
            recorded_by=self.user,
        )
        adv.refresh_from_db()
        self.assertEqual(adv.amount_recovered, Decimal('40000.00'))
        self.assertEqual(adv.outstanding_balance, Decimal('60000.00'))
        self.assertEqual(adv.status, FarmerAdvance.STATUS_PARTIAL)

        # Over-repayment (70,000 > 60,000 remaining) -> raises ValidationError
        over_repay = AdvanceRepayment(
            advance=adv,
            repayment_date=date(2026, 11, 6),
            amount_repaid=Decimal('70000.00'),
            repayment_method=AdvanceRepayment.METHOD_CASH,
            recorded_by=self.user,
        )
        with self.assertRaises(ValidationError):
            over_repay.save()

        # Exact remaining repayment (60,000 UGX) -> FULLY_RECOVERED
        AdvanceRepayment.objects.create(
            advance=adv,
            repayment_date=date(2026, 11, 7),
            amount_repaid=Decimal('60000.00'),
            repayment_method=AdvanceRepayment.METHOD_MOBILE_MONEY,
            recorded_by=self.user,
        )
        adv.refresh_from_db()
        self.assertEqual(adv.amount_recovered, Decimal('100000.00'))
        self.assertEqual(adv.outstanding_balance, Decimal('0.00'))
        self.assertEqual(adv.status, FarmerAdvance.STATUS_RECOVERED)

    def test_settlement_generation_mid_period_prices_and_advance_cap_carry_forward(self):
        """
        Verifies:
        1) Mid-period price changes are accurately summed into gross_milk_earnings.
        2) When a farmer's advance (200,000 UGX) exceeds their 15-day gross milk earnings
           (120,000 UGX), the deduction caps at 120,000 UGX, net_payable is 0.00, and
           80,000 UGX remains as outstanding_balance on FarmerAdvance for the next period.
        """
        # Farmer 1: 50L on Nov 4 (@ 1,100 = 55,000) + 40L on Nov 10 (@ 1,150 = 46,000) => Gross = 101,000 UGX
        MilkCollection.objects.create(
            farmer=self.farmer_1,
            collection_date=date(2026, 11, 4),
            shift=MilkCollection.SHIFT_MORNING,
            litres_collected=Decimal('50.00'),
        )
        MilkCollection.objects.create(
            farmer=self.farmer_1,
            collection_date=date(2026, 11, 10),
            shift=MilkCollection.SHIFT_EVENING,
            litres_collected=Decimal('40.00'),
        )
        adv_f1 = FarmerAdvance.objects.create(
            farmer=self.farmer_1,
            issue_date=date(2026, 11, 2),
            principal_amount=Decimal('30000.00'),
            payment_method=FarmerAdvance.METHOD_MOBILE_MONEY,
        )

        # Farmer 2: 60L on Nov 3 (@ 1,100 = 66,000) + 46.96L? Let's use exact 120,000 UGX on Nov 3:
        # 60L morning (@ 1,100 = 66,000) + 49.09L? Even simpler:
        # 50L on Nov 3 (@ 1,100 = 55,000) + 50L on Nov 5 (@ 1,100 = 55,000) + 8.695?
        # Wait: 60L on Nov 3 (@ 1,100 = 66,000) + 30L on Nov 5 (@ 1,100 = 33,000) + 18.26?
        # Or adjust sched_early to 1,200? No, 100L @ 1,100 = 110,000, or let's add a Nov 1 schedule or use 60L @ 1,100 (66,000) + 46.95?
        # Wait: 40L on Nov 3 (@ 1,100 = 44,000) + 40L on Nov 4 (@ 1,100 = 44,000) + 27.82?
        # Wait: 30L @ 1,100 = 33,000 and 75.65? What multiple of 1,100 and 1,150 equals 120,000?
        # 55,000 (50L @ 1,100) + 65,000? No, 65000/1150 isn't integer.
        # What about 6,000 + 114,000?
        # Let's check: 1100 * A + 1150 * B = 120000 => 22 A + 23 B = 2400!
        # Solve 22 A + 23 B = 2400:
        # 2400 - 23 B ≡ 0 (mod 22) => 24 - B ≡ 0 (mod 22) => B = 2, A = (2400 - 46)/22 = 2354/22 = 107!
        # Check: 107 L * 1,100 = 117,700; 2 L * 1,150 = 2,300; 117,700 + 2,300 = 120,000.00 UGX!
        MilkCollection.objects.create(
            farmer=self.farmer_2,
            collection_date=date(2026, 11, 3),
            shift=MilkCollection.SHIFT_MORNING,
            litres_collected=Decimal('107.00'),
        )
        MilkCollection.objects.create(
            farmer=self.farmer_2,
            collection_date=date(2026, 11, 9),
            shift=MilkCollection.SHIFT_EVENING,
            litres_collected=Decimal('2.00'),
        )
        adv_f2 = FarmerAdvance.objects.create(
            farmer=self.farmer_2,
            issue_date=date(2026, 11, 4),
            principal_amount=Decimal('200000.00'),
            payment_method=FarmerAdvance.METHOD_CASH,
        )

        preview = preview_period_settlements(self.period)
        self.assertEqual(len(preview), 2)

        batch = generate_period_settlements(self.period, user=self.user)
        self.assertEqual(batch['created'], 2)

        stl_1 = FarmerSettlement.objects.get(settlement_period=self.period, farmer=self.farmer_1)
        self.assertEqual(stl_1.total_litres, Decimal('90.00'))
        self.assertEqual(stl_1.gross_milk_earnings, Decimal('101000.00'))
        self.assertEqual(stl_1.advance_deducted, Decimal('30000.00'))
        self.assertEqual(stl_1.net_payable, Decimal('71000.00'))
        adv_f1.refresh_from_db()
        self.assertEqual(adv_f1.outstanding_balance, Decimal('0.00'))
        self.assertEqual(adv_f1.status, FarmerAdvance.STATUS_RECOVERED)

        stl_2 = FarmerSettlement.objects.get(settlement_period=self.period, farmer=self.farmer_2)
        self.assertEqual(stl_2.gross_milk_earnings, Decimal('120000.00'))
        self.assertEqual(stl_2.advance_deducted, Decimal('120000.00'))
        self.assertEqual(stl_2.net_payable, Decimal('0.00'))
        adv_f2.refresh_from_db()
        self.assertEqual(adv_f2.amount_recovered, Decimal('120000.00'))
        self.assertEqual(adv_f2.outstanding_balance, Decimal('80000.00'))
        self.assertEqual(adv_f2.status, FarmerAdvance.STATUS_PARTIAL)

    def test_farmer_payment_transitions_settlement_status(self):
        """Partial and full FarmerPayment records transition UNPAID -> PARTIALLY_PAID -> PAID."""
        MilkCollection.objects.create(
            farmer=self.farmer_1,
            collection_date=date(2026, 11, 4),
            shift=MilkCollection.SHIFT_MORNING,
            litres_collected=Decimal('100.00'),
        )
        generate_period_settlements(self.period, user=self.user)
        stl = FarmerSettlement.objects.get(settlement_period=self.period, farmer=self.farmer_1)
        self.assertEqual(stl.net_payable, Decimal('110000.00'))
        self.assertEqual(stl.payment_status, FarmerSettlement.STATUS_UNPAID)

        # Partial payment of 50,000 UGX -> PARTIALLY_PAID
        FarmerPayment.objects.create(
            settlement=stl,
            payment_date=date(2026, 11, 15),
            amount_paid=Decimal('50000.00'),
            payment_method=FarmerPayment.METHOD_CASH,
            paid_by=self.user,
        )
        stl.refresh_from_db()
        self.assertEqual(stl.amount_paid, Decimal('50000.00'))
        self.assertEqual(stl.balance_payable, Decimal('60000.00'))
        self.assertEqual(stl.payment_status, FarmerSettlement.STATUS_PARTIAL)

        # Remaining payment of 60,000 UGX -> PAID
        FarmerPayment.objects.create(
            settlement=stl,
            payment_date=date(2026, 11, 15),
            amount_paid=Decimal('60000.00'),
            payment_method=FarmerPayment.METHOD_MOBILE_MONEY,
            paid_by=self.user,
        )
        stl.refresh_from_db()
        self.assertEqual(stl.amount_paid, Decimal('110000.00'))
        self.assertEqual(stl.balance_payable, Decimal('0.00'))
        self.assertEqual(stl.payment_status, FarmerSettlement.STATUS_PAID)

    def test_finance_views_and_payslip_render_cleanly(self):
        """Verify advances dashboard, settlements wizard, and printable payslip return HTTP 200."""
        MilkCollection.objects.create(
            farmer=self.farmer_1,
            collection_date=date(2026, 11, 4),
            shift=MilkCollection.SHIFT_MORNING,
            litres_collected=Decimal('50.00'),
        )
        generate_period_settlements(self.period, user=self.user)
        stl = FarmerSettlement.objects.first()

        self.assertEqual(self.client.get(reverse('finance:advance_list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('finance:settlement_list')).status_code, 200)
        self.assertEqual(
            self.client.get(reverse('finance:settlement_payslip', args=[stl.pk])).status_code,
            200,
        )

    def test_advance_farmer_coverage_lookup(self):
        """
        Verify /finance/advances/farmer-coverage/ returns accrued milk earnings, open advance
        balance, net unencumbered period earnings, and warning indicators.
        """
        MilkCollection.objects.create(
            farmer=self.farmer_1,
            collection_date=date(2026, 11, 4),
            shift=MilkCollection.SHIFT_MORNING,
            litres_collected=Decimal('80.00'),  # 80 * 1,100 = 88,000 UGX
        )
        FarmerAdvance.objects.create(
            farmer=self.farmer_1,
            issue_date=date(2026, 11, 5),
            principal_amount=Decimal('30000.00'),
            payment_method=FarmerAdvance.METHOD_CASH,
            issued_by=self.user,
        )

        resp = self.client.get(
            reverse('finance:advance_farmer_coverage'),
            {'farmer': self.farmer_1.pk},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['period_litres'], Decimal('80.00'))
        self.assertEqual(resp.context['period_gross'], Decimal('88000.00'))
        self.assertEqual(resp.context['open_advance_balance'], Decimal('30000.00'))
        self.assertEqual(resp.context['net_unencumbered_earnings'], Decimal('58000.00'))
        self.assertTrue(resp.context['has_open_advance'])
        self.assertFalse(resp.context['zero_milk_delivered'])

        # Farmer 2 has 0 L delivered in the period
        resp_zero = self.client.get(
            reverse('finance:advance_farmer_coverage'),
            {'farmer': self.farmer_2.pk},
        )
        self.assertEqual(resp_zero.status_code, 200)
        self.assertTrue(resp_zero.context['zero_milk_delivered'])

    def test_other_deductions_math_and_cap_in_settlement_generation(self):
        """
        Verify other_deductions are persisted and capped so advance_deducted + other_deductions
        never exceeds gross_milk_earnings (keeping net_payable >= 0).
        """
        MilkCollection.objects.create(
            farmer=self.farmer_1,
            collection_date=date(2026, 11, 4),
            shift=MilkCollection.SHIFT_MORNING,
            litres_collected=Decimal('50.00'),  # 55,000 UGX gross
        )
        FarmerAdvance.objects.create(
            farmer=self.farmer_1,
            issue_date=date(2026, 11, 2),
            principal_amount=Decimal('20000.00'),
            payment_method=FarmerAdvance.METHOD_CASH,
            issued_by=self.user,
        )

        # POST via settlement_generate_view with deduction = 20,000 and other_deduction = 15,000 -> net = 20,000
        resp = self.client.post(
            reverse('finance:settlement_generate', args=[self.period.pk]),
            {
                f'deduction_{self.farmer_1.pk}': '20000.00',
                f'other_deduction_{self.farmer_1.pk}': '15000.00',
            },
        )
        self.assertEqual(resp.status_code, 200)
        stl = FarmerSettlement.objects.get(settlement_period=self.period, farmer=self.farmer_1)
        self.assertEqual(stl.gross_milk_earnings, Decimal('55000.00'))
        self.assertEqual(stl.advance_deducted, Decimal('20000.00'))
        self.assertEqual(stl.other_deductions, Decimal('15000.00'))
        self.assertEqual(stl.net_payable, Decimal('20000.00'))

        # Re-run with excessive other_deductions (99,000) -> capped at 55,000 - 20,000 = 35,000 -> net = 0
        generate_period_settlements(
            self.period,
            custom_deductions_dict={self.farmer_1.pk: Decimal('20000.00')},
            other_deductions_dict={self.farmer_1.pk: Decimal('99000.00')},
            user=self.user,
        )
        stl.refresh_from_db()
        self.assertEqual(stl.other_deductions, Decimal('35000.00'))
        self.assertEqual(stl.net_payable, Decimal('0.00'))

    def test_bulk_payout_csv_export_and_batch_print_payslips(self):
        """
        Verify bulk payout executes in a single atomic transaction, transitions the period to
        SETTLED when all settlements are PAID, streams CSV payroll exports, and renders batch payslips.
        """
        MilkCollection.objects.create(
            farmer=self.farmer_1,
            collection_date=date(2026, 11, 4),
            shift=MilkCollection.SHIFT_MORNING,
            litres_collected=Decimal('40.00'),  # 44,000 UGX (MOBILE_MONEY)
        )
        MilkCollection.objects.create(
            farmer=self.farmer_2,
            collection_date=date(2026, 11, 5),
            shift=MilkCollection.SHIFT_MORNING,
            litres_collected=Decimal('30.00'),  # 33,000 UGX (CASH)
        )
        generate_period_settlements(self.period, user=self.user)

        # 1) CSV Payroll export (all + filtered by MOBILE_MONEY)
        csv_all = self.client.get(reverse('finance:settlement_export_csv', args=[self.period.pk]))
        self.assertEqual(csv_all.status_code, 200)
        self.assertEqual(csv_all['Content-Type'], 'text/csv; charset=utf-8')
        body_all = csv_all.content.decode('utf-8')
        self.assertIn('Tumwine Gonzaga', body_all)
        self.assertIn('Kyomuhendo Beatrice', body_all)

        csv_momo = self.client.get(
            reverse('finance:settlement_export_csv', args=[self.period.pk]),
            {'method': 'MOBILE_MONEY'},
        )
        body_momo = csv_momo.content.decode('utf-8')
        self.assertIn('Tumwine Gonzaga', body_momo)
        self.assertNotIn('Kyomuhendo Beatrice', body_momo)

        # 2) Batch print all payslips
        print_resp = self.client.get(reverse('finance:settlement_print_all_payslips', args=[self.period.pk]))
        self.assertEqual(print_resp.status_code, 200)
        self.assertContains(print_resp, 'Tumwine Gonzaga')
        self.assertContains(print_resp, 'Kyomuhendo Beatrice')

        # 3) Bulk pay MOBILE_MONEY only first -> Farmer 1 PAID, Farmer 2 still UNPAID, period not SETTLED yet
        bulk_momo = self.client.post(
            reverse('finance:settlement_bulk_pay', args=[self.period.pk]),
            {
                'payment_mode': 'MOBILE_MONEY',
                'payment_date': '2026-11-15',
                'transaction_reference': 'MOMO-BATCH-01',
            },
        )
        self.assertEqual(bulk_momo.status_code, 200)
        stl_1 = FarmerSettlement.objects.get(settlement_period=self.period, farmer=self.farmer_1)
        stl_2 = FarmerSettlement.objects.get(settlement_period=self.period, farmer=self.farmer_2)
        self.assertEqual(stl_1.payment_status, FarmerSettlement.STATUS_PAID)
        self.assertEqual(stl_2.payment_status, FarmerSettlement.STATUS_UNPAID)
        self.period.refresh_from_db()
        self.assertNotEqual(self.period.status, SettlementPeriod.STATUS_SETTLED)

        # 4) Bulk pay remaining (ALL) -> Farmer 2 PAID, period auto-transitions to SETTLED
        bulk_rest = self.client.post(
            reverse('finance:settlement_bulk_pay', args=[self.period.pk]),
            {
                'payment_mode': 'ALL',
                'payment_date': '2026-11-15',
                'transaction_reference': 'CASH-BATCH-01',
            },
        )
        self.assertEqual(bulk_rest.status_code, 200)
        stl_2.refresh_from_db()
        self.assertEqual(stl_2.payment_status, FarmerSettlement.STATUS_PAID)
        self.period.refresh_from_db()
        self.assertEqual(self.period.status, SettlementPeriod.STATUS_SETTLED)

    def test_transporter_settlement_generation_and_payment(self):
        """
        Verify TransporterSettlement aggregates routed milk collections, applies penalties,
        and transitions UNPAID -> PARTIALLY_PAID -> PAID on commission payout.
        """
        MilkCollection.objects.create(
            farmer=self.farmer_1,
            collection_date=date(2026, 11, 4),
            shift=MilkCollection.SHIFT_MORNING,
            litres_collected=Decimal('100.00'),
        )
        MilkCollection.objects.create(
            farmer=self.farmer_2,
            collection_date=date(2026, 11, 6),
            shift=MilkCollection.SHIFT_EVENING,
            litres_collected=Decimal('60.00'),
        )
        # 160 L routed via self.transporter (@ 50 UGX/L = 8,000 UGX gross commission)
        resp = self.client.post(
            reverse('finance:transporter_settlement_generate', args=[self.period.pk]),
            {f'trn_penalty_{self.transporter.pk}': '1000.00'},
        )
        self.assertEqual(resp.status_code, 200)

        trn_stl = TransporterSettlement.objects.get(
            settlement_period=self.period, transporter=self.transporter
        )
        self.assertEqual(trn_stl.total_deliveries_count, 2)
        self.assertEqual(trn_stl.total_litres_transported, Decimal('160.00'))
        self.assertEqual(trn_stl.gross_commission, Decimal('8000.00'))
        self.assertEqual(trn_stl.deductions_or_penalties, Decimal('1000.00'))
        self.assertEqual(trn_stl.net_payable, Decimal('7000.00'))
        self.assertEqual(trn_stl.payment_status, TransporterSettlement.STATUS_UNPAID)

        # Pay 7,000 UGX via transporter_settlement_pay_view -> PAID
        pay_resp = self.client.post(
            reverse('finance:transporter_settlement_pay', args=[trn_stl.pk]),
            {
                'amount_paid': '7000.00',
                'payment_date': '2026-11-15',
                'payment_reference': 'TRN-PAY-001',
            },
        )
        self.assertEqual(pay_resp.status_code, 200)
        trn_stl.refresh_from_db()
        self.assertEqual(trn_stl.amount_paid, Decimal('7000.00'))
        self.assertEqual(trn_stl.balance_payable, Decimal('0.00'))
        self.assertEqual(trn_stl.payment_status, TransporterSettlement.STATUS_PAID)

    def test_operational_expense_validation_and_period_auto_linking(self):
        """
        Verify OperationalExpense auto-resolves its SettlementPeriod from expense_date,
        rejects non-positive amounts, and renders /finance/expenses/ cleanly.
        """
        exp = OperationalExpense.objects.create(
            expense_date=date(2026, 11, 5),
            category=OperationalExpense.CATEGORY_GENERATOR_FUEL,
            description='25L diesel for cooler standby generator',
            amount=Decimal('125000.00'),
            payment_method=OperationalExpense.METHOD_CASH,
            reference_no='EXP-VCH-10',
            recorded_by=self.user,
        )
        self.assertEqual(exp.settlement_period, self.period)
        self.assertTrue(exp.expense_no.startswith('EXP-'))

        # Non-positive amount raises ValidationError
        bad_exp = OperationalExpense(
            expense_date=date(2026, 11, 6),
            category=OperationalExpense.CATEGORY_OTHER,
            description='Invalid zero expense',
            amount=Decimal('0.00'),
        )
        with self.assertRaises(ValidationError):
            bad_exp.save()

        self.assertEqual(self.client.get(reverse('finance:expense_list')).status_code, 200)

    def test_multi_branch_distance_commissions_shortage_staff_payroll_and_batch_pricing(self):
        """
        Comprehensive test covering:
        1) Multi-Branch independent SettlementPeriods for the same dates.
        2) RouteCommissionTier distance-based commission snapshotting + TransporterCoolerDelivery
           shortage deduction in TransporterSettlement.
        3) StaffMember, StaffAdvance, and StaffSalarySettlement with FIFO advance recovery.
        4) End-of-period Batch Farmer Pricing by Farmer Code Range & Date Range.
        """
        # 1) Multi-Branch separation: two branches can open Nov 1–15 periods independently
        b1 = Branch.objects.create(name='Rushere Branch', cooler_capacity_litres=Decimal('5000.00'))
        b2 = Branch.objects.create(name='Kenshunga Branch', cooler_capacity_litres=Decimal('3000.00'))
        p_b1 = SettlementPeriod.objects.create(
            branch=b1,
            name='BRN-001 Nov P1',
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 15),
        )
        p_b2 = SettlementPeriod.objects.create(
            branch=b2,
            name='BRN-002 Nov P1',
            start_date=date(2026, 11, 1),
            end_date=date(2026, 11, 15),
        )
        self.assertNotEqual(p_b1.pk, p_b2.pk)

        # 2) Distance-based RouteCommissionTier (80 UGX/L for Far Zone vs 50 UGX/L default)
        far_tier = RouteCommissionTier.objects.create(
            route_name='Far Zone (25km)',
            transporter=self.transporter,
            distance_km=Decimal('25.0'),
            commission_per_litre=Decimal('80.00'),
        )
        self.farmer_1.route_tier = far_tier
        self.farmer_1.save()

        # Farmer 1 (Far Zone @ 80 UGX/L): 100 L -> 8,000 UGX commission
        # Farmer 2 (Default @ 50 UGX/L): 100 L -> 5,000 UGX commission
        # Total gross commission = 13,000 UGX
        MilkCollection.objects.create(
            farmer=self.farmer_1,
            collection_date=date(2026, 11, 3),
            shift=MilkCollection.SHIFT_MORNING,
            litres_collected=Decimal('100.00'),
            settlement_period=self.period,
        )
        MilkCollection.objects.create(
            farmer=self.farmer_2,
            collection_date=date(2026, 11, 3),
            shift=MilkCollection.SHIFT_MORNING,
            litres_collected=Decimal('100.00'),
            settlement_period=self.period,
        )

        # Log TransporterCoolerDelivery manifest: 200 L farmer-weighed vs 198 L cooler received (-2 L shortage @ 1,100 = 2,200 UGX penalty)
        manifest = TransporterCoolerDelivery.objects.create(
            transporter=self.transporter,
            delivery_date=date(2026, 11, 3),
            shift=MilkCollection.SHIFT_MORNING,
            settlement_period=self.period,
            cooler_received_litres=Decimal('198.00'),
            shortage_penalty_per_litre=Decimal('1100.00'),
        )
        self.assertEqual(manifest.variance_litres, Decimal('-2.00'))
        self.assertEqual(manifest.shortage_value_ugx, Decimal('2200.00'))

        generate_transporter_settlements(self.period, user=self.user)
        trn_stl = TransporterSettlement.objects.get(
            settlement_period=self.period, transporter=self.transporter
        )
        self.assertEqual(trn_stl.gross_commission, Decimal('13000.00'))
        self.assertEqual(trn_stl.total_shortage_litres, Decimal('2.00'))
        self.assertEqual(trn_stl.deductions_or_penalties, Decimal('2200.00'))
        self.assertEqual(trn_stl.net_payable, Decimal('10800.00'))

        # 3) Staff Salaries & Staff Advance FIFO Recovery
        staff = StaffMember.objects.create(
            full_name='Ninsiima Brenda',
            phone_number='0779000111',
            role='Platform Clerk',
            base_salary=Decimal('200000.00'),
        )
        s_adv = StaffAdvance.objects.create(
            staff_member=staff,
            issue_date=date(2026, 11, 4),
            principal_amount=Decimal('50000.00'),
            issued_by=self.user,
        )
        generate_staff_salary_settlements(
            self.period,
            allowances_dict={staff.pk: Decimal('20000.00')},
            user=self.user,
        )
        s_stl = StaffSalarySettlement.objects.get(settlement_period=self.period, staff_member=staff)
        self.assertEqual(s_stl.base_salary, Decimal('200000.00'))
        self.assertEqual(s_stl.allowances, Decimal('20000.00'))
        self.assertEqual(s_stl.advance_deducted, Decimal('50000.00'))
        self.assertEqual(s_stl.net_payable, Decimal('170000.00'))
        s_adv.refresh_from_db()
        self.assertEqual(s_adv.outstanding_balance, Decimal('0.00'))
        self.assertEqual(s_adv.status, StaffAdvance.STATUS_RECOVERED)

        # 4) End-of-Period Batch Farmer Pricing by Farmer Code Range & Date Range
        res_batch = apply_batch_farmer_pricing(
            self.period,
            price_per_litre=Decimal('1250.00'),
            date_from=date(2026, 11, 1),
            date_to=date(2026, 11, 7),
            farmer_code_from=self.farmer_1.farmer_code,
            farmer_code_to=self.farmer_1.farmer_code,
            user=self.user,
        )
        self.assertEqual(res_batch['updated_count'], 1)
        f1_col = MilkCollection.objects.get(farmer=self.farmer_1, collection_date=date(2026, 11, 3))
        f2_col = MilkCollection.objects.get(farmer=self.farmer_2, collection_date=date(2026, 11, 3))
        self.assertEqual(f1_col.unit_price_snapshot, Decimal('1250.00'))
        self.assertEqual(f1_col.gross_amount, Decimal('125000.00'))
        self.assertEqual(f2_col.unit_price_snapshot, Decimal('1100.00'))

    def test_eight_part_upgrade_branches_phone_duplicates_chop_pricing_proof_tracker(self):
        """
        Verify:
        1. Dedicated Branches Management (/branches/) & strict branch filtering
        2. 10-digit phone number validation & duplicate rejection
        3. Automatic advance reduction when money is chopped during settlement payment
        4. Batch pricing by specific multi-selected individual farmers (farmer_ids)
        5. MilkLoading proof of payment upload & duplicate rejection
        6. Advances & Period Payments Explorer (/finance/advances-payments-tracker/)
        """
        from django.core.files.uploadedfile import SimpleUploadedFile
        from apps.partners.models import ReceivingCompany
        from apps.inventory.models import MilkLoading

        self.client.force_login(self.user)

        # 1) Create a new Branch via /branches/create/
        res_branch = self.client.post(
            reverse('core:branch_create'),
            {
                'branch_code': 'BRN-099',
                'name': 'Rushere Cooling Hub',
                'location': 'Kiruhura',
                'cooler_capacity_litres': '8000.00',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(res_branch.status_code, 200)
        self.assertTrue(Branch.objects.filter(branch_code='BRN-099').exists())
        # Switch active branch back to ALL for subsequent period operations
        self.client.post(reverse('core:switch_branch'), {'branch': 'ALL'})

        # 2) 10-digit phone validation rejects +256 country code & duplicates
        bad_phone_farmer = Farmer(
            full_name='Bad Phone Farmer',
            phone_number='+256772111222',
            location_village='Kazo',
        )
        with self.assertRaises(ValidationError):
            bad_phone_farmer.full_clean()

        dup_phone_farmer = Farmer(
            full_name='Unique Name Farmer',
            phone_number=self.farmer_1.phone_number,
            location_village='Kazo',
        )
        with self.assertRaises(ValidationError):
            dup_phone_farmer.full_clean()

        # 3) Batch pricing for specific multi-selected individual farmers (farmer_ids)
        MilkCollection.objects.create(
            farmer=self.farmer_1,
            collection_date=date(2026, 11, 5),
            shift=MilkCollection.SHIFT_MORNING,
            litres_collected=Decimal('100.00'),
        )
        MilkCollection.objects.create(
            farmer=self.farmer_2,
            collection_date=date(2026, 11, 5),
            shift=MilkCollection.SHIFT_MORNING,
            litres_collected=Decimal('100.00'),
        )
        res_indiv = apply_batch_farmer_pricing(
            self.period,
            price_per_litre=Decimal('1300.00'),
            farmer_ids=[self.farmer_1.pk],
            user=self.user,
        )
        self.assertEqual(res_indiv['updated_count'], 1)
        self.assertEqual(
            MilkCollection.objects.get(farmer=self.farmer_1, collection_date=date(2026, 11, 5)).gross_amount,
            Decimal('130000.00'),
        )

        # 4) Advance Chop during Settlement Payment automatically reduces FarmerAdvance balance
        adv = FarmerAdvance.objects.create(
            farmer=self.farmer_1,
            issue_date=date(2026, 11, 5),
            principal_amount=Decimal('50000.00'),
            payment_method=FarmerAdvance.METHOD_CASH,
            issued_by=self.user,
        )
        # Generate settlement initially with 20,000 advance deduction (leaves 30,000 advance open)
        generate_period_settlements(
            self.period,
            custom_deductions_dict={self.farmer_1.pk: Decimal('20000.00')},
            user=self.user,
        )
        stl = FarmerSettlement.objects.get(settlement_period=self.period, farmer=self.farmer_1)
        adv.refresh_from_db()
        self.assertEqual(adv.outstanding_balance, Decimal('30000.00'))
        self.assertEqual(stl.net_payable, Decimal('110000.00'))

        # Now pay farmer_1 via settlement_pay_view and chop an additional 30,000 UGX advance!
        res_pay = self.client.post(
            reverse('finance:settlement_pay', args=[stl.pk]),
            {
                'payment_date': '2026-11-15',
                'amount_paid': '80000.00',
                'payment_method': FarmerPayment.METHOD_CASH,
                'transaction_reference': 'CASH-CHOP-01',
                'advance_chop_amount': '30000.00',
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(res_pay.status_code, 200)
        adv.refresh_from_db()
        stl.refresh_from_db()
        self.assertEqual(adv.outstanding_balance, Decimal('0.00'))
        self.assertEqual(adv.status, FarmerAdvance.STATUS_RECOVERED)
        self.assertEqual(stl.advance_deducted, Decimal('50000.00'))
        self.assertEqual(stl.net_payable, Decimal('80000.00'))
        self.assertEqual(stl.payment_status, FarmerSettlement.STATUS_PAID)

        # 5) MilkLoading proof of payment upload
        company = ReceivingCompany.objects.create(
            company_name='Pearl Dairy Farms Ltd',
            contact_person='Moses',
            phone_number='0772999888',
            default_selling_price_per_litre=Decimal('1500.00'),
        )
        proof_file = SimpleUploadedFile('bank_slip.pdf', b'%PDF-1.4 dummy receipt content', content_type='application/pdf')
        res_load = self.client.post(
            reverse('inventory:loading_create'),
            {
                'receiving_company': company.pk,
                'loading_date': '2026-11-06',
                'vehicle_reg_no': 'UBB 555X',
                'company_attendant': 'Kato',
                'litres_loaded': '180.00',
                'litres_accepted': '180.00',
                'selling_price_per_litre': '1500.00',
                'payment_reference': 'EFT-9901',
                'payment_proof': proof_file,
            },
            HTTP_HX_REQUEST='true',
        )
        self.assertEqual(res_load.status_code, 200)
        loading = MilkLoading.objects.get(vehicle_reg_no='UBB 555X')
        self.assertEqual(loading.payment_reference, 'EFT-9901')
        self.assertTrue(bool(loading.payment_proof))

        # 6) Advances & Period Payments Explorer renders cleanly & exports CSV
        res_tracker = self.client.get(
            reverse('finance:advances_payments_tracker'),
            {'period': self.period.pk, 'advance_filter': 'CHOPPED_IN_PERIOD'},
        )
        self.assertEqual(res_tracker.status_code, 200)
        self.assertContains(res_tracker, self.farmer_1.full_name)

        res_csv = self.client.get(
            reverse('finance:advances_payments_tracker_csv'),
            {'period': self.period.pk},
        )
        self.assertEqual(res_csv.status_code, 200)
        self.assertIn('text/csv', res_csv['Content-Type'])

        # 7) End-of-Period 2-Step General Date-Range Pricing + Specific/Small Negotiated Farmer Pricing
        # Step 1: Set General buying rate for Nov 5..Nov 15 via Farmer Milk Buying Rate & Date Range (core:price_create)
        res_general = self.client.post(
            reverse('core:price_create'),
            {
                'pricing_scope': 'GENERAL',
                'price_per_litre': '1200.00',
                'effective_from': '2026-11-05',
                'effective_to': '2026-11-15',
                'notes': 'End of period general buying price',
                'auto_close_previous': 'on',
            },
        )
        self.assertIn(res_general.status_code, (200, 302))
        # farmer_2 (unpaid) gets repriced to 1,200 UGX/L; farmer_1 (already paid in step 4) is protected!
        self.assertEqual(
            MilkCollection.objects.get(farmer=self.farmer_2, collection_date=date(2026, 11, 5)).unit_price_snapshot,
            Decimal('1200.00'),
        )
        # Step 2: Filter small / specific negotiated farmer (farmer_2, <= 120 L) and give them a custom price (1,280 UGX/L)
        res_specific = self.client.post(
            reverse('core:price_create'),
            {
                'pricing_scope': 'SPECIFIC',
                'price_per_litre': '1280.00',
                'effective_from': '2026-11-01',
                'effective_to': '2026-11-15',
                'max_period_litres': '120.0',
                'farmer_ids': [str(self.farmer_2.pk)],
            },
        )
        self.assertIn(res_specific.status_code, (200, 302))
        col_f2 = MilkCollection.objects.get(farmer=self.farmer_2, collection_date=date(2026, 11, 5))
        self.assertEqual(col_f2.unit_price_snapshot, Decimal('1280.00'))
        self.assertEqual(col_f2.gross_amount, Decimal('128000.00'))






