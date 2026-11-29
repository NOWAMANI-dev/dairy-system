from decimal import Decimal
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone

from apps.core.models import validate_ten_digit_phone


def _generate_next_code(model_cls, field_name: str, prefix: str) -> str:
    """
    Generates a sequential 4-digit padded code such as FRM-0001, TRN-0001, BUY-0001.
    Finds the highest existing integer suffix for the given prefix to prevent collisions.
    """
    prefix_with_dash = f"{prefix}-"
    existing_codes = (
        model_cls.objects.select_for_update()
        .filter(**{f"{field_name}__startswith": prefix_with_dash})
        .values_list(field_name, flat=True)
    )
    max_num = 0
    for code in existing_codes:
        suffix = code[len(prefix_with_dash):]
        if suffix.isdigit():
            num = int(suffix)
            if num > max_num:
                max_num = num
    return f"{prefix_with_dash}{max_num + 1:04d}"


class Transporter(models.Model):
    """
    Module 8 Master Entity: Milk Transporters who collect milk from farmers
    along designated routes/zones and earn a commission per eligible litre.
    """
    transporter_code = models.CharField(
        max_length=20,
        unique=True,
        editable=False,
        db_index=True,
        help_text="Auto-generated sequential code (e.g., TRN-0001)."
    )
    full_name = models.CharField(max_length=150, db_index=True)
    phone_number = models.CharField(max_length=30, unique=True)
    vehicle_reg_no = models.CharField(
        max_length=50,
        blank=True,
        help_text="Vehicle, motorcycle, or bicycle registration plate (e.g., UBD 412K)."
    )
    route_or_zone = models.CharField(max_length=120, blank=True)
    distance_km = models.DecimalField(
        max_digits=6,
        decimal_places=1,
        default=Decimal('0.0'),
        help_text="Average route distance to collection centre in kilometres (km)."
    )
    commission_per_litre = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Default commission in UGX per eligible litre collected (must be >= 0)."
    )
    branch = models.ForeignKey(
        'core.Branch',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='transporters',
        help_text="Primary collection branch served by this transporter."
    )
    is_active = models.BooleanField(default=True)
    registered_on = models.DateField(default=timezone.localdate)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['transporter_code']
        verbose_name = 'Transporter'
        verbose_name_plural = 'Transporters'

    def __str__(self):
        return f"{self.transporter_code} — {self.full_name}"

    def clean(self):
        super().clean()
        errors = {}
        if self.commission_per_litre is not None and self.commission_per_litre < Decimal('0.00'):
            errors['commission_per_litre'] = "Commission per litre cannot be negative (must be >= 0)."
        if self.phone_number:
            try:
                self.phone_number = validate_ten_digit_phone(self.phone_number, 'Phone number')
            except ValidationError as exc:
                errors['phone_number'] = exc.messages[0]
        if self.full_name:
            self.full_name = self.full_name.strip()
            dup_name = Transporter.objects.exclude(pk=self.pk).filter(
                full_name__iexact=self.full_name,
                branch=self.branch,
            )
            if dup_name.exists():
                errors['full_name'] = (
                    f"Duplicate transporter: '{self.full_name}' is already registered in this branch."
                )
        if self.phone_number and 'phone_number' not in errors:
            dup_phone = Transporter.objects.exclude(pk=self.pk).filter(phone_number=self.phone_number)
            if dup_phone.exists():
                errors['phone_number'] = f"Phone number '{self.phone_number}' is already registered to another transporter."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self.transporter_code:
                self.transporter_code = _generate_next_code(Transporter, 'transporter_code', 'TRN')
            self.full_clean()
            super().save(*args, **kwargs)


class RouteCommissionTier(models.Model):
    """
    Distance-based route commission tiers so a transporter can earn different
    commission rates per litre depending on the route/distance of the farmers or zones served.
    """
    tier_code = models.CharField(
        max_length=20,
        unique=True,
        editable=False,
        db_index=True,
        help_text="Auto-generated sequential code (e.g., RTE-0001)."
    )
    route_name = models.CharField(max_length=120, db_index=True)
    branch = models.ForeignKey(
        'core.Branch',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='route_tiers'
    )
    transporter = models.ForeignKey(
        Transporter,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='route_tiers',
        help_text="Optional dedicated transporter for this route tier."
    )
    distance_km = models.DecimalField(
        max_digits=6,
        decimal_places=1,
        default=Decimal('0.0'),
        help_text="Distance in km from collection centre."
    )
    commission_per_litre = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('50.00'),
        help_text="Commission rate in UGX per litre for this route/distance tier."
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['distance_km', 'tier_code']
        verbose_name = 'Route Commission Tier'
        verbose_name_plural = 'Route Commission Tiers'

    def __str__(self):
        return f"{self.tier_code} — {self.route_name} ({self.distance_km} km @ UGX {self.commission_per_litre:,.0f}/L)"

    def clean(self):
        super().clean()
        errors = {}
        if self.distance_km is not None and self.distance_km < Decimal('0.0'):
            errors['distance_km'] = "Route distance cannot be negative."
        if self.commission_per_litre is not None and self.commission_per_litre < Decimal('0.00'):
            errors['commission_per_litre'] = "Commission per litre cannot be negative."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self.tier_code:
                self.tier_code = _generate_next_code(RouteCommissionTier, 'tier_code', 'RTE')
            self.full_clean()
            super().save(*args, **kwargs)


class Farmer(models.Model):
    """
    Module 1 Master Entity: Dairy Farmers supplying raw milk to the collection centre.
    Supports optional default transporter assignment and Cash / Mobile Money payout preferences.
    """
    STATUS_ACTIVE = 'ACTIVE'
    STATUS_SUSPENDED = 'SUSPENDED'
    STATUS_INACTIVE = 'INACTIVE'

    STATUS_CHOICES = [
        (STATUS_ACTIVE, 'Active'),
        (STATUS_SUSPENDED, 'Suspended'),
        (STATUS_INACTIVE, 'Inactive'),
    ]

    PAYMENT_CASH = 'CASH'
    PAYMENT_MOBILE_MONEY = 'MOBILE_MONEY'

    PAYMENT_PREF_CHOICES = [
        (PAYMENT_CASH, 'Cash'),
        (PAYMENT_MOBILE_MONEY, 'Mobile Money'),
    ]

    farmer_code = models.CharField(
        max_length=20,
        unique=True,
        editable=False,
        db_index=True,
        help_text="Auto-generated sequential code (e.g., FRM-0001)."
    )
    full_name = models.CharField(max_length=150, db_index=True)
    phone_number = models.CharField(max_length=30, unique=True)
    alt_contact_info = models.CharField(
        max_length=150,
        blank=True,
        help_text="Next of kin or secondary phone/contact details."
    )
    location_village = models.CharField(max_length=150, db_index=True)
    branch = models.ForeignKey(
        'core.Branch',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='farmers',
        help_text="Collection branch where this farmer supplies milk."
    )
    route_tier = models.ForeignKey(
        RouteCommissionTier,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='farmers',
        help_text="Distance-based route commission tier for this farmer's collection zone."
    )
    default_transporter = models.ForeignKey(
        Transporter,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_farmers',
        help_text="Leave blank if the farmer delivers milk directly (self-delivery)."
    )
    payment_preference = models.CharField(
        max_length=20,
        choices=PAYMENT_PREF_CHOICES,
        default=PAYMENT_CASH
    )
    mobile_money_number = models.CharField(max_length=30, blank=True)
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_ACTIVE,
        db_index=True
    )
    registered_on = models.DateField(default=timezone.localdate)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['farmer_code']
        verbose_name = 'Farmer'
        verbose_name_plural = 'Farmers'

    def __str__(self):
        return f"{self.farmer_code} — {self.full_name}"

    @property
    def is_self_delivering(self) -> bool:
        return self.default_transporter_id is None

    def clean(self):
        super().clean()
        errors = {}

        if self.phone_number:
            try:
                self.phone_number = validate_ten_digit_phone(self.phone_number, 'Phone number')
            except ValidationError as exc:
                errors['phone_number'] = exc.messages[0]

        if self.payment_preference == self.PAYMENT_MOBILE_MONEY and not self.mobile_money_number:
            if self.phone_number:
                self.mobile_money_number = self.phone_number

        if self.mobile_money_number:
            try:
                self.mobile_money_number = validate_ten_digit_phone(
                    self.mobile_money_number, 'Mobile Money number'
                )
            except ValidationError as exc:
                errors['mobile_money_number'] = exc.messages[0]

        if self.full_name:
            self.full_name = self.full_name.strip()
            dup_name = Farmer.objects.exclude(pk=self.pk).filter(
                full_name__iexact=self.full_name,
                branch=self.branch,
            )
            if dup_name.exists():
                errors['full_name'] = (
                    f"Duplicate farmer: '{self.full_name}' is already registered in this branch."
                )

        if self.phone_number and 'phone_number' not in errors:
            dup_phone = Farmer.objects.exclude(pk=self.pk).filter(phone_number=self.phone_number)
            if dup_phone.exists():
                errors['phone_number'] = f"Phone number '{self.phone_number}' is already registered to another farmer."

        if self.default_transporter is not None and not self.default_transporter.is_active:
            errors['default_transporter'] = (
                f"Cannot assign inactive transporter '{self.default_transporter.full_name}' "
                f"({self.default_transporter.transporter_code}) to a farmer."
            )

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self.farmer_code:
                self.farmer_code = _generate_next_code(Farmer, 'farmer_code', 'FRM')
            self.full_clean()
            super().save(*args, **kwargs)


class ReceivingCompany(models.Model):
    """
    Bulk Milk Buyers / Processors (e.g., Pearl Dairy Farms, Jesa Farm Dairy, Brookside)
    for Module 3 Daily Milk Loading & Reconciliation.
    """
    company_code = models.CharField(
        max_length=20,
        unique=True,
        editable=False,
        help_text="Auto-generated sequential code (e.g., BUY-0001)."
    )
    company_name = models.CharField(max_length=150, unique=True)
    contact_person = models.CharField(max_length=120, blank=True)
    phone_number = models.CharField(max_length=30, blank=True)
    default_selling_price_per_litre = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text="Default milk selling price per litre in UGX (must be > 0)."
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['company_code']
        verbose_name = 'Receiving Company'
        verbose_name_plural = 'Receiving Companies'

    def __str__(self):
        return f"{self.company_code} — {self.company_name}"

    def clean(self):
        super().clean()
        errors = {}
        if (
            self.default_selling_price_per_litre is not None
            and self.default_selling_price_per_litre <= Decimal('0.00')
        ):
            errors['default_selling_price_per_litre'] = (
                "Default selling price per litre must be strictly greater than 0."
            )
        if self.phone_number:
            try:
                self.phone_number = validate_ten_digit_phone(self.phone_number, 'Phone number')
            except ValidationError as exc:
                errors['phone_number'] = exc.messages[0]
        if self.company_name:
            self.company_name = self.company_name.strip()
            if ReceivingCompany.objects.exclude(pk=self.pk).filter(company_name__iexact=self.company_name).exists():
                errors['company_name'] = f"Receiving company '{self.company_name}' already exists."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if not self.company_code:
                self.company_code = _generate_next_code(ReceivingCompany, 'company_code', 'BUY')
            self.full_clean()
            super().save(*args, **kwargs)
