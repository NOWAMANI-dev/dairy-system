from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from apps.core.models import PurchasePriceSchedule, SettlementPeriod
from apps.core.permissions import ROLE_MANAGER
from apps.finance.models import OperationalExpense
from apps.finance.services import generate_transporter_settlements
from apps.inventory.models import MilkCollection, MilkLoading, PeriodReconciliation
from apps.partners.models import Farmer, ReceivingCompany, Transporter
from .views import compute_period_pnl


class ReportsPhase5Tests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(
            username='reports_manager',
            password='TestPassword123!',
            is_staff=True,
        )
        manager_group, _ = Group.objects.get_or_create(name=ROLE_MANAGER)
        self.user.groups.add(manager_group)
        self.client.force_login(self.user)

        PurchasePriceSchedule.objects.create(
            effective_from=date(2026, 11, 1),
            effective_to=None,
            price_per_litre=Decimal('1100.00'),
            notes='Nov buying rate',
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

        self.farmer = Farmer.objects.create(
            full_name='Tumwine Gonzaga',
            phone_number='0774200101',
            location_village='Rwenkuba',
            default_transporter=self.transporter,
            payment_preference=Farmer.PAYMENT_MOBILE_MONEY,
            mobile_money_number='0774200101',
            status=Farmer.STATUS_ACTIVE,
        )

        self.company = ReceivingCompany.objects.create(
            company_name='Pearl Dairy Farms (Lato)',
            contact_person='Eng. Rajesh Kumar',
            phone_number='0752800901',
            default_selling_price_per_litre=Decimal('1500.00'),
            is_active=True,
        )

    def test_period_pnl_math_and_views(self):
        """
        Verifies:
        Revenue (200 L accepted @ 1,500 = 300,000)
        - Farmer Milk Cost (200 L collected @ 1,100 = 220,000)
        = Gross Trading Margin (80,000)
        - Transporter Commissions (200 L @ 50 = 10,000)
        - Operational Expenses (15,000)
        = Net Centre Operating Profit (55,000 UGX).
        """
        MilkCollection.objects.create(
            farmer=self.farmer,
            collection_date=date(2026, 11, 4),
            shift=MilkCollection.SHIFT_MORNING,
            litres_collected=Decimal('200.00'),
            recorded_by=self.user,
        )
        MilkLoading.objects.create(
            loading_date=date(2026, 11, 5),
            receiving_company=self.company,
            vehicle_reg_no='UBD 780Q',
            company_attendant='Eng. Rajesh',
            litres_loaded=Decimal('205.00'),
            litres_accepted=Decimal('200.00'),
            selling_price_per_litre=Decimal('1500.00'),
            recorded_by=self.user,
        )
        generate_transporter_settlements(self.period, user=self.user)
        OperationalExpense.objects.create(
            expense_date=date(2026, 11, 6),
            category=OperationalExpense.CATEGORY_GENERATOR_FUEL,
            description='Generator diesel',
            amount=Decimal('15000.00'),
            payment_method=OperationalExpense.METHOD_CASH,
            recorded_by=self.user,
        )
        recon = PeriodReconciliation.objects.create(
            settlement_period=self.period,
            physical_closing_stock_litres=Decimal('92.00'),
        )
        recon.recalculate_from_period(physical_dip_override=Decimal('92.00'), save=True)

        pnl = compute_period_pnl(self.period)
        self.assertEqual(pnl['sales_revenue'], Decimal('300000.00'))
        self.assertEqual(pnl['farmer_milk_cost'], Decimal('220000.00'))
        self.assertEqual(pnl['gross_margin'], Decimal('80000.00'))
        self.assertEqual(pnl['transporter_commissions'], Decimal('10000.00'))
        self.assertEqual(pnl['operational_expenses'], Decimal('15000.00'))
        self.assertEqual(pnl['net_operating_profit'], Decimal('55000.00'))
        self.assertEqual(pnl['transit_loss_litres'], Decimal('5.00'))
        self.assertEqual(pnl['expected_closing_litres'], Decimal('95.00'))
        self.assertEqual(pnl['cooler_variance_litres'], Decimal('-3.00'))

        resp = self.client.get(reverse('reports:pnl_report'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, '55,000')

        csv_resp = self.client.get(reverse('reports:pnl_export_csv', args=[self.period.pk]))
        self.assertEqual(csv_resp.status_code, 200)
        self.assertEqual(csv_resp['Content-Type'], 'text/csv; charset=utf-8')
        self.assertIn('55000.00', csv_resp.content.decode('utf-8'))

