from datetime import date
from decimal import Decimal
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand
from apps.core.models import Branch, PurchasePriceSchedule, SettlementPeriod
from apps.finance.models import (
    AdvanceRepayment,
    FarmerAdvance,
    FarmerPayment,
    FarmerSettlement,
    OperationalExpense,
    StaffAdvance,
    StaffAdvanceRepayment,
    StaffMember,
    StaffSalarySettlement,
    TransporterSettlement,
)
from apps.finance.services import (
    generate_period_settlements,
    generate_staff_salary_settlements,
    generate_transporter_settlements,
)
from apps.inventory.models import (
    MilkCollection,
    MilkLoading,
    PeriodReconciliation,
    TransporterCoolerDelivery,
)
from apps.partners.models import Farmer, ReceivingCompany, RouteCommissionTier, Transporter


class Command(BaseCommand):
    help = (
        "Initialize Dairy ERP RBAC roles (Manager, Accountant, Collection Clerk) "
        "and optionally seed default role users, Phase 1 schedules/periods, Phase 2 partners, "
        "and Phase 3 inventory collections/loadings/reconciliation (--seed)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--seed',
            action='store_true',
            help=(
                'Create default users (manager/pass1234, accountant/pass1234, clerk/pass1234, admin/admin123), '
                'sample PurchasePriceSchedules, active 15-day SettlementPeriod, '
                '3 Transporters, 8 Farmers, 2 Receiving Companies, '
                '16 MilkCollections, 3 MilkLoadings, and 1 PeriodReconciliation.'
            ),
        )
        parser.add_argument(
            '--purge-demo',
            action='store_true',
            help=(
                'Delete all seeded demo business records while preserving '
                'RBAC roles and staff login accounts.'
            ),
        )

    def handle(self, *args, **options):
        roles = ['Manager', 'Accountant', 'Collection Clerk']
        created_roles = []

        managed_models = [
            Branch,
            PurchasePriceSchedule,
            SettlementPeriod,
            Transporter,
            RouteCommissionTier,
            Farmer,
            ReceivingCompany,
            MilkCollection,
            MilkLoading,
            PeriodReconciliation,
            TransporterCoolerDelivery,
            FarmerAdvance,
            AdvanceRepayment,
            FarmerSettlement,
            FarmerPayment,
            TransporterSettlement,
            OperationalExpense,
            StaffMember,
            StaffAdvance,
            StaffSalarySettlement,
            StaffAdvanceRepayment,
        ]
        cts = [ContentType.objects.get_for_model(m) for m in managed_models]
        all_perms = Permission.objects.filter(content_type__in=cts)

        for role_name in roles:
            group, created = Group.objects.get_or_create(name=role_name)
            if role_name == 'Manager':
                group.permissions.set(all_perms)
            elif role_name == 'Accountant':
                acct_perms = all_perms.filter(
                    codename__startswith=('view_', 'change_', 'add_')
                )
                group.permissions.set(acct_perms)
            elif role_name == 'Collection Clerk':
                clerk_perms = all_perms.filter(
                    codename__in=[
                        'view_purchasepriceschedule',
                        'view_settlementperiod',
                        'view_transporter',
                        'view_receivingcompany',
                        'view_farmer',
                        'add_farmer',
                        'change_farmer',
                        'view_milkcollection',
                        'add_milkcollection',
                        'change_milkcollection',
                        'view_milkloading',
                        'add_milkloading',
                        'change_milkloading',
                        'view_periodreconciliation',
                    ]
                )
                group.permissions.set(clerk_perms)

            status_label = "Created" if created else "Verified"
            created_roles.append(f"{role_name} ({status_label})")

        self.stdout.write(
            self.style.SUCCESS(f"RBAC Roles initialized: {', '.join(created_roles)}")
        )

        User = get_user_model()
        default_staff_users = [
            {
                'username': 'manager',
                'password': 'pass1234',
                'first_name': 'Dairy',
                'last_name': 'Manager',
                'email': 'manager@dairy-erp.local',
                'group': 'Manager',
                'is_staff': True,
                'is_superuser': True,
            },
            {
                'username': 'accountant',
                'password': 'pass1234',
                'first_name': 'Finance',
                'last_name': 'Accountant',
                'email': 'accountant@dairy-erp.local',
                'group': 'Accountant',
                'is_staff': True,
                'is_superuser': False,
            },
            {
                'username': 'clerk',
                'password': 'pass1234',
                'first_name': 'Collection',
                'last_name': 'Clerk',
                'email': 'clerk@dairy-erp.local',
                'group': 'Collection Clerk',
                'is_staff': False,
                'is_superuser': False,
            },
            {
                'username': 'admin',
                'password': 'admin123',
                'first_name': 'System',
                'last_name': 'Admin',
                'email': 'admin@dairy-erp.local',
                'group': 'Manager',
                'is_staff': True,
                'is_superuser': True,
            },
        ]
        for u_info in default_staff_users:
            user_obj, created = User.objects.get_or_create(
                username=u_info['username'],
                defaults={
                    'first_name': u_info['first_name'],
                    'last_name': u_info['last_name'],
                    'email': u_info['email'],
                    'is_staff': u_info['is_staff'],
                    'is_superuser': u_info['is_superuser'],
                },
            )
            if created:
                user_obj.set_password(u_info['password'])
                user_obj.save()
            group_obj = Group.objects.get(name=u_info['group'])
            if not user_obj.groups.filter(pk=group_obj.pk).exists():
                user_obj.groups.add(group_obj)

        if options.get('purge_demo'):
            StaffAdvanceRepayment.objects.all().delete()
            StaffSalarySettlement.objects.all().delete()
            StaffAdvance.objects.all().delete()
            StaffMember.objects.all().delete()
            fp_del, _ = FarmerPayment.objects.all().delete()
            ar_del, _ = AdvanceRepayment.objects.all().delete()
            fs_del, _ = FarmerSettlement.objects.all().delete()
            ts_del, _ = TransporterSettlement.objects.all().delete()
            oe_del, _ = OperationalExpense.objects.all().delete()
            fa_del, _ = FarmerAdvance.objects.all().delete()
            TransporterCoolerDelivery.objects.all().delete()
            mc_del, _ = MilkCollection.objects.all().delete()
            ml_del, _ = MilkLoading.objects.all().delete()
            pr_del, _ = PeriodReconciliation.objects.all().delete()
            f_del, _ = Farmer.objects.all().delete()
            RouteCommissionTier.objects.all().delete()
            t_del, _ = Transporter.objects.all().delete()
            c_del, _ = ReceivingCompany.objects.all().delete()
            p_del, _ = PurchasePriceSchedule.objects.all().delete()
            s_del, _ = SettlementPeriod.objects.all().delete()
            Branch.objects.all().delete()

            self.stdout.write(
                self.style.SUCCESS(
                    f"Purged demo business data: {fp_del} Payments, {ar_del} Repayments, "
                    f"{fs_del} Settlements, {ts_del} TransporterSettlements, {oe_del} Expenses, "
                    f"{fa_del} Advances, {mc_del} Collections, {ml_del} Loadings, "
                    f"{pr_del} Reconciliations, {f_del} Farmers, {t_del} Transporters, "
                    f"{c_del} ReceivingCompanies, {p_del} PurchasePriceSchedules, "
                    f"and {s_del} SettlementPeriods removed. Staff login accounts preserved."
                )
            )
            return

        if options['seed']:
            manager_user = None
            clerk_user = None
            for u_info in default_staff_users:
                user_obj, _ = User.objects.update_or_create(
                    username=u_info['username'],
                    defaults={
                        'first_name': u_info['first_name'],
                        'last_name': u_info['last_name'],
                        'email': u_info['email'],
                        'is_staff': u_info['is_staff'],
                        'is_superuser': u_info['is_superuser'],
                    }
                )
                user_obj.set_password(u_info['password'])
                user_obj.save()
                group_obj = Group.objects.get(name=u_info['group'])
                user_obj.groups.set([group_obj])
                if u_info['username'] == 'manager':
                    manager_user = user_obj
                elif u_info['username'] == 'clerk':
                    clerk_user = user_obj
                self.stdout.write(
                    self.style.SUCCESS(
                        f"Seeded user '{u_info['username']}' (password: '{u_info['password']}', role: {u_info['group']})"
                    )
                )

            # Delete child finance & inventory records first to respect models.PROTECT
            StaffAdvanceRepayment.objects.all().delete()
            StaffSalarySettlement.objects.all().delete()
            StaffAdvance.objects.all().delete()
            StaffMember.objects.all().delete()
            FarmerPayment.objects.all().delete()
            AdvanceRepayment.objects.all().delete()
            FarmerSettlement.objects.all().delete()
            TransporterSettlement.objects.all().delete()
            OperationalExpense.objects.all().delete()
            FarmerAdvance.objects.all().delete()
            TransporterCoolerDelivery.objects.all().delete()
            MilkCollection.objects.all().delete()
            MilkLoading.objects.all().delete()
            PeriodReconciliation.objects.all().delete()
            Farmer.objects.all().delete()
            RouteCommissionTier.objects.all().delete()
            Transporter.objects.all().delete()
            ReceivingCompany.objects.all().delete()
            PurchasePriceSchedule.objects.all().delete()
            SettlementPeriod.objects.all().delete()
            Branch.objects.all().delete()

            # Seed Branches (BRN-001 Main & BRN-002 Kenshunga Satellite)
            brn_main = Branch.objects.create(
                name='Rushere Main Cooler Centre',
                location='Rushere Town Council, Kiruhura',
                cooler_capacity_litres=Decimal('5000.00'),
                is_active=True,
            )
            brn_sat = Branch.objects.create(
                name='Kenshunga Satellite Cooler',
                location='Kenshunga Trading Centre',
                cooler_capacity_litres=Decimal('3000.00'),
                is_active=True,
            )

            # Seed sample non-overlapping PurchasePriceSchedule records demonstrating a mid-period change
            sched_1 = PurchasePriceSchedule.objects.create(
                effective_from=date(2026, 11, 1),
                effective_to=date(2026, 11, 7),
                price_per_litre=Decimal('1100.00'),
                notes='Nov 1-7 baseline buying price',
                created_by=manager_user,
            )
            sched_2 = PurchasePriceSchedule.objects.create(
                effective_from=date(2026, 11, 8),
                effective_to=None,
                price_per_litre=Decimal('1150.00'),
                notes='Mid-period buying rate increase from Nov 8',
                created_by=manager_user,
            )
            self.stdout.write(
                self.style.SUCCESS(f"Seeded PurchasePriceSchedules: [{sched_1}] and [{sched_2}]")
            )

            # Seed active 15-day SettlementPeriod (Nov 2026 - Period 1 (01-15))
            active_period = SettlementPeriod.objects.create(
                name='Nov 2026 - Period 1 (01-15)',
                start_date=date(2026, 11, 1),
                end_date=date(2026, 11, 15),
                status=SettlementPeriod.STATUS_OPEN,
                opening_cooler_stock_litres=Decimal('450.00'),
            )
            self.stdout.write(
                self.style.SUCCESS(f"Seeded active SettlementPeriod: {active_period}")
            )

            # Seed Phase 2 Partners: 3 Transporters, 8 Farmers, 2 Receiving Companies (strictly 10-digit phones)
            trn_1 = Transporter.objects.create(
                full_name='Mugisha Samuel',
                phone_number='0772100201',
                vehicle_reg_no='UBD 412K',
                route_or_zone='Rushere – Rwenkuba Route',
                commission_per_litre=Decimal('50.00'),
                branch=brn_main,
                is_active=True,
                registered_on=date(2026, 1, 15),
            )
            trn_2 = Transporter.objects.create(
                full_name='Kasozi Ronald',
                phone_number='0782300402',
                vehicle_reg_no='UFL 889M',
                route_or_zone='Kenshunga – Akaku Zone',
                commission_per_litre=Decimal('70.00'),
                branch=brn_main,
                is_active=True,
                registered_on=date(2026, 2, 10),
            )
            trn_3 = Transporter.objects.create(
                full_name='Byaruhanga Denis',
                phone_number='0701500603',
                vehicle_reg_no='UEJ 214P',
                route_or_zone='Sanga – Nombe Route',
                commission_per_litre=Decimal('60.00'),
                branch=brn_main,
                is_active=True,
                registered_on=date(2026, 3, 5),
            )
            self.stdout.write(
                self.style.SUCCESS(
                    f"Seeded 3 Transporters: {trn_1.transporter_code}, {trn_2.transporter_code}, {trn_3.transporter_code}"
                )
            )

            farmers_seed = [
                {
                    'full_name': 'Tumwine Gonzaga',
                    'phone_number': '0774200101',
                    'alt_contact_info': 'Grace Tumwine (0774999101)',
                    'location_village': 'Rwenkuba',
                    'branch': brn_main,
                    'default_transporter': trn_1,
                    'payment_preference': Farmer.PAYMENT_MOBILE_MONEY,
                    'mobile_money_number': '0774200101',
                    'status': Farmer.STATUS_ACTIVE,
                },
                {
                    'full_name': 'Asiimwe Jolly',
                    'phone_number': '0775200102',
                    'alt_contact_info': 'Mbabazi Peter',
                    'location_village': 'Rushere Central',
                    'branch': brn_main,
                    'default_transporter': None,  # Self-delivering
                    'payment_preference': Farmer.PAYMENT_CASH,
                    'mobile_money_number': '',
                    'status': Farmer.STATUS_ACTIVE,
                },
                {
                    'full_name': 'Rwakajara Charles',
                    'phone_number': '0783200103',
                    'alt_contact_info': 'Next of kin: Kiconco Sarah',
                    'location_village': 'Kenshunga',
                    'branch': brn_main,
                    'default_transporter': trn_2,
                    'payment_preference': Farmer.PAYMENT_MOBILE_MONEY,
                    'mobile_money_number': '0783200103',
                    'status': Farmer.STATUS_ACTIVE,
                },
                {
                    'full_name': 'Kyomuhendo Beatrice',
                    'phone_number': '0702200104',
                    'alt_contact_info': 'Nuwagaba Ivan',
                    'location_village': 'Akaku',
                    'branch': brn_main,
                    'default_transporter': trn_2,
                    'payment_preference': Farmer.PAYMENT_CASH,
                    'mobile_money_number': '',
                    'status': Farmer.STATUS_ACTIVE,
                },
                {
                    'full_name': 'Katureebe Moses',
                    'phone_number': '0776200105',
                    'alt_contact_info': 'Busingye Mary',
                    'location_village': 'Sanga',
                    'branch': brn_main,
                    'default_transporter': trn_3,
                    'payment_preference': Farmer.PAYMENT_MOBILE_MONEY,
                    'mobile_money_number': '0776200105',
                    'status': Farmer.STATUS_ACTIVE,
                },
                {
                    'full_name': 'Mwesigwa Patrick',
                    'phone_number': '0754200106',
                    'alt_contact_info': 'Twinomujuni Eric',
                    'location_village': 'Rwenkuba',
                    'branch': brn_main,
                    'default_transporter': trn_1,
                    'payment_preference': Farmer.PAYMENT_CASH,
                    'mobile_money_number': '',
                    'status': Farmer.STATUS_ACTIVE,
                },
                {
                    'full_name': 'Namanya Annet',
                    'phone_number': '0788200107',
                    'alt_contact_info': 'Ahimbisibwe Paul',
                    'location_village': 'Rushere Central',
                    'branch': brn_main,
                    'default_transporter': None,  # Self-delivering
                    'payment_preference': Farmer.PAYMENT_MOBILE_MONEY,
                    'mobile_money_number': '0788200107',
                    'status': Farmer.STATUS_ACTIVE,
                },
                {
                    'full_name': 'Mutebile Godfrey',
                    'phone_number': '0704200108',
                    'alt_contact_info': 'Karungi Agnes',
                    'location_village': 'Nombe',
                    'branch': brn_main,
                    'default_transporter': trn_3,
                    'payment_preference': Farmer.PAYMENT_CASH,
                    'mobile_money_number': '',
                    'status': Farmer.STATUS_SUSPENDED,
                },
            ]

            created_farmers = []
            for f_data in farmers_seed:
                created_farmers.append(Farmer.objects.create(**f_data))

            self.stdout.write(self.style.SUCCESS("Seeded 8 Farmers (FRM-0001 to FRM-0008)."))

            buy_1 = ReceivingCompany.objects.create(
                company_name='Pearl Dairy Farms (Lato)',
                contact_person='Eng. Rajesh Kumar (Milk Procurement)',
                phone_number='0752800901',
                default_selling_price_per_litre=Decimal('1450.00'),
                is_active=True,
            )
            buy_2 = ReceivingCompany.objects.create(
                company_name='Jesa Farm Dairy',
                contact_person='Mr. Wasswa Kenneth',
                phone_number='0772800902',
                default_selling_price_per_litre=Decimal('1500.00'),
                is_active=True,
            )
            self.stdout.write(
                self.style.SUCCESS(
                    f"Seeded 2 Receiving Companies: {buy_1.company_code} ({buy_1.company_name}) "
                    f"& {buy_2.company_code} ({buy_2.company_name})"
                )
            )

            # Seed Phase 3 Inventory: 16 MilkCollections across Nov 3, Nov 5 (1,100 UGX/L) & Nov 9, Nov 11 (1,150 UGX/L)
            active_farmers = created_farmers[:7]  # FRM-0001..FRM-0007 (ACTIVE)
            collections_seed = [
                # Before Nov 8 rate increase (1,100.00 UGX/L)
                (active_farmers[0], date(2026, 11, 3), MilkCollection.SHIFT_MORNING, Decimal('85.00'), Decimal('29.0')),
                (active_farmers[1], date(2026, 11, 3), MilkCollection.SHIFT_MORNING, Decimal('60.00'), Decimal('28.5')),
                (active_farmers[2], date(2026, 11, 3), MilkCollection.SHIFT_EVENING, Decimal('75.00'), Decimal('29.2')),
                (active_farmers[3], date(2026, 11, 3), MilkCollection.SHIFT_EVENING, Decimal('50.00'), Decimal('28.8')),
                (active_farmers[4], date(2026, 11, 5), MilkCollection.SHIFT_MORNING, Decimal('90.00'), Decimal('29.5')),
                (active_farmers[5], date(2026, 11, 5), MilkCollection.SHIFT_MORNING, Decimal('65.00'), Decimal('28.7')),
                (active_farmers[6], date(2026, 11, 5), MilkCollection.SHIFT_EVENING, Decimal('55.00'), Decimal('29.0')),
                (active_farmers[0], date(2026, 11, 5), MilkCollection.SHIFT_EVENING, Decimal('70.00'), Decimal('29.1')),
                # On/After Nov 8 mid-period rate increase (1,150.00 UGX/L)
                (active_farmers[0], date(2026, 11, 9), MilkCollection.SHIFT_MORNING, Decimal('95.00'), Decimal('29.4')),
                (active_farmers[1], date(2026, 11, 9), MilkCollection.SHIFT_MORNING, Decimal('68.00'), Decimal('28.9')),
                (active_farmers[2], date(2026, 11, 9), MilkCollection.SHIFT_EVENING, Decimal('82.00'), Decimal('29.3')),
                (active_farmers[3], date(2026, 11, 9), MilkCollection.SHIFT_EVENING, Decimal('58.00'), Decimal('28.6')),
                (active_farmers[4], date(2026, 11, 11), MilkCollection.SHIFT_MORNING, Decimal('105.00'), Decimal('29.6')),
                (active_farmers[5], date(2026, 11, 11), MilkCollection.SHIFT_MORNING, Decimal('72.00'), Decimal('29.0')),
                (active_farmers[6], date(2026, 11, 11), MilkCollection.SHIFT_EVENING, Decimal('60.00'), Decimal('28.8')),
                (active_farmers[1], date(2026, 11, 11), MilkCollection.SHIFT_EVENING, Decimal('50.00'), Decimal('29.1')),
            ]

            for farmer_obj, c_date, c_shift, litres, lacto in collections_seed:
                MilkCollection.objects.create(
                    farmer=farmer_obj,
                    collection_date=c_date,
                    shift=c_shift,
                    litres_collected=litres,
                    lactometer_reading=lacto,
                    recorded_by=clerk_user,
                )
            self.stdout.write(
                self.style.SUCCESS("Seeded 16 MilkCollection records (COL-00001 to COL-00016).")
            )

            # Seed 3 MilkLoading dispatches (Total Loaded = 1,200.00 L; Total Collected = 1,140.00 L; Opening = 450.00 L -> Expected Closing = 390.00 L)
            loadings_seed = [
                {
                    'loading_date': date(2026, 11, 4),
                    'receiving_company': buy_1,
                    'vehicle_reg_no': 'UBD 780Q',
                    'company_attendant': 'Eng. Rajesh Kumar',
                    'litres_loaded': Decimal('400.00'),
                    'litres_accepted': Decimal('400.00'),
                    'notes': 'Batch #1 morning tanker dispatch',
                    'recorded_by': clerk_user,
                },
                {
                    'loading_date': date(2026, 11, 8),
                    'receiving_company': buy_2,
                    'vehicle_reg_no': 'UFL 310T',
                    'company_attendant': 'Mr. Wasswa Kenneth',
                    'litres_loaded': Decimal('420.00'),
                    'litres_accepted': Decimal('415.00'),
                    'notes': '5L transit calibration difference at weighbridge',
                    'recorded_by': clerk_user,
                },
                {
                    'loading_date': date(2026, 11, 12),
                    'receiving_company': buy_1,
                    'vehicle_reg_no': 'UBD 780Q',
                    'company_attendant': 'Eng. Rajesh Kumar',
                    'litres_loaded': Decimal('380.00'),
                    'litres_accepted': Decimal('380.00'),
                    'notes': 'Mid-period bulk dispatch',
                    'recorded_by': manager_user,
                },
            ]
            for l_data in loadings_seed:
                MilkLoading.objects.create(**l_data)
            self.stdout.write(
                self.style.SUCCESS("Seeded 3 MilkLoading records (LDG-0001 to LDG-0003).")
            )

            # Seed 1 PeriodReconciliation with a realistic -15.00 L variance flagged for investigation
            # Expected Closing = 450.00 (Opening) + 1140.00 (Collected) - 1200.00 (Loaded) = 390.00 L
            # Physical Dipstick = 375.00 L -> Variance = -15.00 L (FLAGGED_FOR_INVESTIGATION)
            recon = PeriodReconciliation.objects.create(
                settlement_period=active_period,
                physical_closing_stock_litres=Decimal('375.00'),
            )
            recon.recalculate_from_period(physical_dip_override=Decimal('375.00'), save=True)
            self.stdout.write(
                self.style.SUCCESS(
                    f"Seeded PeriodReconciliation: Expected={recon.expected_closing_stock_litres} L, "
                    f"Physical={recon.physical_closing_stock_litres} L, Variance={recon.variance_litres} L "
                    f"[{recon.status}]"
                )
            )

            # Seed Phase 4 Finance: 4 FarmerAdvances + 1 direct CASH AdvanceRepayment + 15-Day Settlements & Payments
            adv_1 = FarmerAdvance.objects.create(
                farmer=active_farmers[0],  # FRM-0001 Tumwine Gonzaga
                issue_date=date(2026, 11, 2),
                principal_amount=Decimal('60000.00'),
                payment_method=FarmerAdvance.METHOD_MOBILE_MONEY,
                reference_no='MOMO-ADV-9012',
                reason_notes='Veterinary drugs & salt blocks',
                issued_by=manager_user,
            )
            adv_2 = FarmerAdvance.objects.create(
                farmer=active_farmers[1],  # FRM-0002 Asiimwe Jolly
                issue_date=date(2026, 11, 3),
                principal_amount=Decimal('80000.00'),
                payment_method=FarmerAdvance.METHOD_CASH,
                reference_no='CSH-VCH-104',
                reason_notes='School fees support advance',
                issued_by=manager_user,
            )
            # Direct CASH repayment of 30,000 UGX against adv_2 before period settlement
            AdvanceRepayment.objects.create(
                advance=adv_2,
                repayment_date=date(2026, 11, 6),
                amount_repaid=Decimal('30000.00'),
                repayment_method=AdvanceRepayment.METHOD_CASH,
                reference_no='CSH-RCP-211',
                recorded_by=manager_user,
            )
            # Advance larger than 15-day gross milk earnings (200,000 > 121,700) to demonstrate deduction cap & carry-forward
            adv_3 = FarmerAdvance.objects.create(
                farmer=active_farmers[3],  # FRM-0004 Kyomuhendo Beatrice (gross = 50*1100 + 58*1150 = 121,700)
                issue_date=date(2026, 11, 4),
                principal_amount=Decimal('200000.00'),
                payment_method=FarmerAdvance.METHOD_CASH,
                reference_no='CSH-VCH-109',
                reason_notes='Paddock fencing poles & wire (multi-period recovery)',
                issued_by=manager_user,
            )
            adv_4 = FarmerAdvance.objects.create(
                farmer=active_farmers[4],  # FRM-0005 Katureebe Moses
                issue_date=date(2026, 11, 5),
                principal_amount=Decimal('50000.00'),
                payment_method=FarmerAdvance.METHOD_MOBILE_MONEY,
                reference_no='MOMO-ADV-9045',
                reason_notes='Acaricide spray purchase',
                issued_by=manager_user,
            )
            self.stdout.write(
                self.style.SUCCESS(
                    f"Seeded 4 FarmerAdvance records ({adv_1.advance_no}..{adv_4.advance_no}) + 1 direct Cash Repayment."
                )
            )

            batch_res = generate_period_settlements(active_period, user=manager_user)
            stl_map = {s.farmer_id: s for s in batch_res['settlements']}

            # 1) Full Mobile Money payout on FRM-0001's settlement -> PAID
            stl_1 = stl_map.get(active_farmers[0].pk)
            if stl_1 and stl_1.balance_payable > Decimal('0.00'):
                FarmerPayment.objects.create(
                    settlement=stl_1,
                    payment_date=date(2026, 11, 15),
                    amount_paid=stl_1.balance_payable,
                    payment_method=FarmerPayment.METHOD_MOBILE_MONEY,
                    transaction_reference='MOMO-PAY-77401',
                    paid_by=manager_user,
                )

            # 2) Partial Cash payout on FRM-0002's settlement -> PARTIALLY_PAID
            stl_2 = stl_map.get(active_farmers[1].pk)
            if stl_2 and stl_2.balance_payable > Decimal('50000.00'):
                FarmerPayment.objects.create(
                    settlement=stl_2,
                    payment_date=date(2026, 11, 15),
                    amount_paid=Decimal('100000.00'),
                    payment_method=FarmerPayment.METHOD_CASH,
                    transaction_reference='CSH-PAY-301',
                    paid_by=manager_user,
                )

            self.stdout.write(
                self.style.SUCCESS(
                    f"Seeded {len(batch_res['settlements'])} FarmerSettlements and sample FarmerPayment disbursements."
                )
            )

            # Seed TransporterSettlements & sample OperationalExpenses for Module 6 & 7
            trn_res = generate_transporter_settlements(active_period, user=manager_user)
            if trn_res['settlements']:
                first_trn_stl = trn_res['settlements'][0]
                if first_trn_stl.balance_payable > Decimal('0.00'):
                    first_trn_stl.record_payment(
                        amount=first_trn_stl.balance_payable,
                        payment_date=date(2026, 11, 15),
                        reference='TRN-PAY-401',
                        user=manager_user,
                    )

            expenses_seed = [
                {
                    'expense_date': date(2026, 11, 4),
                    'settlement_period': active_period,
                    'category': OperationalExpense.CATEGORY_GENERATOR_FUEL,
                    'description': '35L diesel for cooler standby generator',
                    'amount': Decimal('45000.00'),
                    'payment_method': OperationalExpense.METHOD_CASH,
                    'reference_no': 'EXP-VCH-01',
                    'recorded_by': manager_user,
                },
                {
                    'expense_date': date(2026, 11, 8),
                    'settlement_period': active_period,
                    'category': OperationalExpense.CATEGORY_CLEANING_SANITIZATION,
                    'description': 'Food-grade caustic soda & alcohol test reagent refill',
                    'amount': Decimal('20000.00'),
                    'payment_method': OperationalExpense.METHOD_MOBILE_MONEY,
                    'reference_no': 'MOMO-EXP-18',
                    'recorded_by': manager_user,
                },
                {
                    'expense_date': date(2026, 11, 12),
                    'settlement_period': active_period,
                    'category': OperationalExpense.CATEGORY_STAFF_WAGES,
                    'description': 'Platform casual yard & loading assistant allowance',
                    'amount': Decimal('25000.00'),
                    'payment_method': OperationalExpense.METHOD_CASH,
                    'reference_no': 'EXP-VCH-09',
                    'recorded_by': manager_user,
                },
            ]
            for e_data in expenses_seed:
                OperationalExpense.objects.create(**e_data)

            self.stdout.write(
                self.style.SUCCESS(
                    f"Seeded {len(trn_res['settlements'])} TransporterSettlements and {len(expenses_seed)} OperationalExpenses."
                )
            )

            # Seed StaffMembers, StaffAdvance, and StaffSalarySettlements (strictly 10-digit phones)
            stf_1 = StaffMember.objects.create(
                full_name='Ninsiima Brenda',
                phone_number='0779400101',
                role='Senior Platform Clerk',
                branch=brn_main,
                base_salary=Decimal('180000.00'),
                payment_preference=StaffMember.PREF_MOBILE_MONEY,
                is_active=True,
            )
            stf_2 = StaffMember.objects.create(
                full_name='Mugerwa Denis',
                phone_number='0703400102',
                role='Cooler Technician',
                branch=brn_main,
                base_salary=Decimal('220000.00'),
                payment_preference=StaffMember.PREF_CASH,
                is_active=True,
            )
            StaffAdvance.objects.create(
                staff_member=stf_1,
                issue_date=date(2026, 11, 5),
                principal_amount=Decimal('40000.00'),
                payment_method=FarmerAdvance.METHOD_MOBILE_MONEY,
                reference_no='SADV-MOMO-01',
                reason_notes='Mid-period salary advance',
                issued_by=manager_user,
            )
            generate_staff_salary_settlements(active_period, user=manager_user)
            self.stdout.write(self.style.SUCCESS("Seeded 2 StaffMembers, 1 StaffAdvance, and StaffSalarySettlements."))
