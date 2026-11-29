from decimal import Decimal
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from apps.partners.models import Farmer, ReceivingCompany, Transporter


class PartnersModelsTests(TestCase):
    def test_sequential_code_auto_generation(self):
        """
        Verify sequential auto-generation of TRN-0001, FRM-0001, and BUY-0001 codes
        and strict 10-digit phone number validation (rejecting +256 country codes and duplicates).
        """
        t1 = Transporter.objects.create(
            full_name='Mugisha Samuel',
            phone_number='0772000001',
            commission_per_litre=Decimal('50.00'),
        )
        t2 = Transporter.objects.create(
            full_name='Kasozi Ronald',
            phone_number='0772000002',
            commission_per_litre=Decimal('70.00'),
        )
        self.assertEqual(t1.transporter_code, 'TRN-0001')
        self.assertEqual(t2.transporter_code, 'TRN-0002')

        # Reject phone numbers with +256 country code or non-10-digit lengths
        with self.assertRaises(ValidationError):
            Farmer.objects.create(
                full_name='Country Code Farmer',
                phone_number='+256774000001',
                location_village='Rwenkuba',
            )
        with self.assertRaises(ValidationError):
            Farmer.objects.create(
                full_name='Short Phone Farmer',
                phone_number='0774001',
                location_village='Rwenkuba',
            )

        f1 = Farmer.objects.create(
            full_name='Tumwine Gonzaga',
            phone_number='0774000001',
            location_village='Rwenkuba',
            default_transporter=t1,
            payment_preference=Farmer.PAYMENT_MOBILE_MONEY,
        )
        f2 = Farmer.objects.create(
            full_name='Asiimwe Jolly',
            phone_number='0774000002',
            location_village='Rushere',
            default_transporter=None,
            payment_preference=Farmer.PAYMENT_CASH,
        )
        self.assertEqual(f1.farmer_code, 'FRM-0001')
        self.assertEqual(f2.farmer_code, 'FRM-0002')
        # Mobile Money number auto-populated from 10-digit phone_number when blank
        self.assertEqual(f1.mobile_money_number, '0774000001')

        # Reject duplicate farmer name in same branch
        with self.assertRaises(ValidationError):
            Farmer.objects.create(
                full_name='Tumwine Gonzaga',
                phone_number='0774000099',
                location_village='Rwenkuba',
            )

        c1 = ReceivingCompany.objects.create(
            company_name='Pearl Dairy Farms (Lato)',
            default_selling_price_per_litre=Decimal('1450.00'),
        )
        c2 = ReceivingCompany.objects.create(
            company_name='Jesa Farm Dairy',
            default_selling_price_per_litre=Decimal('1500.00'),
        )
        self.assertEqual(c1.company_code, 'BUY-0001')
        self.assertEqual(c2.company_code, 'BUY-0002')

    def test_assigning_inactive_transporter_to_farmer_raises_validation_error(self):
        """Assigning an inactive transporter to a farmer must raise ValidationError."""
        inactive_trn = Transporter.objects.create(
            full_name='Inactive Transporter',
            phone_number='0772999999',
            commission_per_litre=Decimal('50.00'),
            is_active=False,
        )
        with self.assertRaises(ValidationError) as ctx:
            Farmer.objects.create(
                full_name='Test Farmer',
                phone_number='0774999999',
                location_village='Sanga',
                default_transporter=inactive_trn,
            )
        self.assertIn('default_transporter', ctx.exception.message_dict)

    def test_negative_commission_and_non_positive_selling_price_rejected(self):
        """
        Negative commission_per_litre or default_selling_price_per_litre <= 0
        must raise ValidationError.
        """
        with self.assertRaises(ValidationError):
            Transporter.objects.create(
                full_name='Invalid Rate Transporter',
                phone_number='0772888888',
                commission_per_litre=Decimal('-10.00'),
            )

        with self.assertRaises(ValidationError):
            ReceivingCompany.objects.create(
                company_name='Zero Rate Buyer',
                default_selling_price_per_litre=Decimal('0.00'),
            )

        with self.assertRaises(ValidationError):
            ReceivingCompany.objects.create(
                company_name='Negative Rate Buyer',
                default_selling_price_per_litre=Decimal('-1400.00'),
            )


class PartnersViewsAndHTMXSearchTests(TestCase):
    def setUp(self):
        call_command('init_dairy_roles', seed=True)
        User = get_user_model()
        self.manager = User.objects.get(username='manager')
        self.clerk = User.objects.get(username='clerk')
        self.accountant = User.objects.get(username='accountant')

    def test_seeded_partners_counts(self):
        self.assertEqual(Transporter.objects.count(), 3)
        self.assertEqual(Farmer.objects.count(), 8)
        self.assertEqual(ReceivingCompany.objects.count(), 2)

    def test_htmx_farmer_search_by_code_name_and_transporter(self):
        """
        Verify HTMX farmer search endpoint filters accurately by code, name, and transporter.
        """
        self.client.force_login(self.clerk)
        url = reverse('partners:farmer_list')
        htmx_headers = {
            'HTTP_HX_REQUEST': 'true',
            'HTTP_HX_TARGET': 'farmer-table-body',
        }

        # 1. Search by farmer_code FRM-0001
        resp_code = self.client.get(url, {'q': 'FRM-0001'}, **htmx_headers)
        self.assertEqual(resp_code.status_code, 200)
        self.assertContains(resp_code, 'Tumwine Gonzaga')
        self.assertNotContains(resp_code, 'Asiimwe Jolly')

        # 2. Search by name 'Asiimwe'
        resp_name = self.client.get(url, {'q': 'Asiimwe'}, **htmx_headers)
        self.assertEqual(resp_name.status_code, 200)
        self.assertContains(resp_name, 'FRM-0002')
        self.assertNotContains(resp_name, 'FRM-0001')

        # 3. Filter by transporter TRN-0002
        trn_2 = Transporter.objects.get(transporter_code='TRN-0002')
        resp_trn = self.client.get(url, {'transporter': str(trn_2.pk)}, **htmx_headers)
        self.assertEqual(resp_trn.status_code, 200)
        self.assertContains(resp_trn, 'Rwakajara Charles')
        self.assertContains(resp_trn, 'Kyomuhendo Beatrice')
        self.assertNotContains(resp_trn, 'Tumwine Gonzaga')

        # 4. Filter by Self-Delivery ('SELF')
        resp_self = self.client.get(url, {'transporter': 'SELF'}, **htmx_headers)
        self.assertEqual(resp_self.status_code, 200)
        self.assertContains(resp_self, 'Asiimwe Jolly')
        self.assertContains(resp_self, 'Namanya Annet')
        self.assertNotContains(resp_self, 'Tumwine Gonzaga')

    def test_all_partner_pages_and_passbook_render_cleanly(self):
        self.client.force_login(self.manager)
        farmer = Farmer.objects.first()

        for url in [
            reverse('partners:farmer_list'),
            reverse('partners:farmer_detail', args=[farmer.pk]),
            reverse('partners:transporter_list'),
            reverse('partners:company_list'),
        ]:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)

