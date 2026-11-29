from decimal import Decimal
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Sum
from django.utils import timezone

from apps.core.models import PurchasePriceSchedule, SettlementPeriod
from apps.partners.models import Farmer, ReceivingCompany, Transporter


def _generate_next_inventory_code(model_cls, field_name: str, prefix: str, digits: int = 5) -> str:
    """
    Generates a sequential zero-padded code such as COL-00001 (5 digits) or LDG-0001 (4 digits).
    Uses select_for_update() inside transaction.atomic() to prevent collisions.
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
    return f"{prefix_with_dash}{max_num + 1:0{digits}d}"


class MilkCollection(models.Model):
    """
    Module 2: Daily Farmer Milk Deliveries (Morning & Evening Shifts).
    Automatically resolves the effective PurchasePriceSchedule and open SettlementPeriod
    for `collection_date`, snapshots `unit_price_snapshot`, and computes `gross_amount`.
    """
    SHIFT_MORNING = 'MORNING'
    SHIFT_EVENING = 'EVENING'

    SHIFT_CHOICES = [
        (SHIFT_MORNING, 'Morning'),
        (SHIFT_EVENING, 'Evening'),
    ]

    collection_no = models.CharField(
        max_length=25,
        unique=True,
        editable=False,
        db_index=True,
        help_text="Auto-generated sequential code (e.g., COL-00001)."
    )
    collection_date = models.DateField(default=timezone.localdate, db_index=True)
    shift = models.CharField(
        max_length=15,
        choices=SHIFT_CHOICES,
        default=SHIFT_MORNING,
        db_index=True
    )
    settlement_period = models.ForeignKey(
        'core.SettlementPeriod',
        on_delete=models.PROTECT,
        related_name='collections'
    )
    branch = models.ForeignKey(
        'core.Branch',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='milk_collections'
    )
    farmer = models.ForeignKey(
        'partners.Farmer',
        on_delete=models.PROTECT,
        related_name='collections'
    )
    transporter = models.ForeignKey(
        'partners.Transporter',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='collections',
        help_text="Defaults to farmer's default transporter if left blank."
    )
    route_tier = models.ForeignKey(
        'partners.RouteCommissionTier',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='collections',
        help_text="Distance-based route commission tier snapshotted for this delivery."
    )
    transporter_commission_rate = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Snapshotted transporter commission rate (UGX/L) for this delivery."
    )
    transporter_commission_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        editable=False
    )
    litres_collected = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text="Accepted milk volume in litres (must be > 0)."
    )
    lactometer_reading = models.DecimalField(
        max_digits=5,
        decimal_places=1,
        null=True,
        blank=True,
        help_text="Optional lactometer quality reading (e.g., 28.5)."
    )
    rejected_litres = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Rejected milk volume in litres (must be >= 0)."
    )
    rejection_reason = models.CharField(max_length=150, blank=True)
    price_schedule = models.ForeignKey(
        'core.PurchasePriceSchedule',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False
    )
    unit_price_snapshot = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        editable=False
    )
    gross_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        editable=False
    )
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-collection_date', '-id']
        verbose_name = 'Milk Collection'
        verbose_name_plural = 'Milk Collections'
        constraints = [
            models.UniqueConstraint(
                fields=['farmer', 'collection_date', 'shift'],
                name='unique_farmer_date_shift_collection'
            )
        ]

    def __str__(self):
        return f"{self.collection_no} — {self.farmer.farmer_code} ({self.litres_collected} L on {self.collection_date})"

    def _resolve_dependencies(self):
        # 1. Default transporter, route_tier, and branch from farmer if not explicitly provided
        if self.farmer_id:
            try:
                farmer_obj = self.farmer
                if not self.pk and self.transporter_id is None and farmer_obj.default_transporter_id:
                    self.transporter = farmer_obj.default_transporter
                if self.route_tier_id is None and farmer_obj.route_tier_id:
                    self.route_tier = farmer_obj.route_tier
                if self.branch_id is None and farmer_obj.branch_id:
                    self.branch_id = farmer_obj.branch_id
            except Farmer.DoesNotExist:
                pass

        # 2. Auto-resolve settlement_period from collection_date (and branch if set)
        if self.collection_date:
            if not self.settlement_period_id or not (
                self.settlement_period.start_date <= self.collection_date <= self.settlement_period.end_date
            ):
                p_qs = SettlementPeriod.objects.filter(
                    start_date__lte=self.collection_date,
                    end_date__gte=self.collection_date,
                )
                if self.branch_id:
                    period = (
                        p_qs.filter(branch_id=self.branch_id).order_by('-start_date').first()
                        or p_qs.filter(branch__isnull=True).order_by('-start_date').first()
                        or p_qs.order_by('-start_date').first()
                    )
                else:
                    period = p_qs.order_by('-start_date').first()
                if period:
                    self.settlement_period = period
                    if self.branch_id is None and period.branch_id:
                        self.branch_id = period.branch_id
            elif self.branch_id is None and self.settlement_period.branch_id:
                self.branch_id = self.settlement_period.branch_id

            # 3. Auto-resolve price_schedule, unit_price_snapshot, and gross_amount
            try:
                schedule = PurchasePriceSchedule.get_price_for_date(self.collection_date)
                self.price_schedule = schedule
                if not self.unit_price_snapshot or self.unit_price_snapshot <= Decimal('0.00'):
                    self.unit_price_snapshot = schedule.price_per_litre
            except ValidationError:
                if self.unit_price_snapshot is None:
                    self.unit_price_snapshot = Decimal('0.00')

            if self.litres_collected is not None:
                self.gross_amount = (
                    Decimal(str(self.litres_collected))
                    * Decimal(str(self.unit_price_snapshot or '0.00'))
                ).quantize(Decimal('0.01'))

        # 4. Snapshot distance-based transporter_commission_rate & transporter_commission_amount
        if self.transporter_id:
            try:
                if self.transporter_commission_rate is None or self.transporter_commission_rate == Decimal('0.00'):
                    if self.route_tier_id and self.route_tier:
                        self.transporter_commission_rate = self.route_tier.commission_per_litre
                    else:
                        self.transporter_commission_rate = self.transporter.commission_per_litre
                if self.litres_collected is not None and self.transporter_commission_rate is not None:
                    self.transporter_commission_amount = (
                        Decimal(str(self.litres_collected))
                        * Decimal(str(max(Decimal('0.00'), self.transporter_commission_rate)))
                    ).quantize(Decimal('0.01'))
            except Transporter.DoesNotExist:
                pass
        else:
            self.transporter_commission_rate = Decimal('0.00')
            self.transporter_commission_amount = Decimal('0.00')

    def clean(self):
        super().clean()
        self._resolve_dependencies()
        errors = {}

        if self.litres_collected is None or self.litres_collected <= Decimal('0.00'):
            errors['litres_collected'] = "Litres collected must be strictly greater than 0."

        if self.rejected_litres is not None and self.rejected_litres < Decimal('0.00'):
            errors['rejected_litres'] = "Rejected litres cannot be negative (must be >= 0)."

        if self.transporter_commission_rate is not None and self.transporter_commission_rate < Decimal('0.00'):
            errors['transporter_commission_rate'] = "Transporter commission per litre cannot be negative (must be >= 0)."

        if self.farmer_id:
            if self.farmer.status != Farmer.STATUS_ACTIVE:
                errors['farmer'] = (
                    f"Cannot record milk collection for non-active farmer "
                    f"'{self.farmer.full_name}' ({self.farmer.get_status_display()})."
                )

        if self.transporter_id:
            if not self.transporter.is_active:
                errors['transporter'] = (
                    f"Cannot assign inactive transporter '{self.transporter.full_name}' "
                    f"({self.transporter.transporter_code})."
                )

        if self.collection_date:
            if not self.settlement_period_id or not (
                self.settlement_period.start_date <= self.collection_date <= self.settlement_period.end_date
            ):
                errors['collection_date'] = (
                    f"No active 15-day Settlement Period covers {self.collection_date}. "
                    f"Please open the settlement period first."
                )
            elif not self.settlement_period.is_editable:
                errors['settlement_period'] = (
                    f"Cannot record or modify collections in period '{self.settlement_period.name}' "
                    f"because its status is {self.settlement_period.get_status_display()}."
                )

            try:
                schedule = PurchasePriceSchedule.get_price_for_date(self.collection_date)
                self.price_schedule = schedule
                if not self.unit_price_snapshot or self.unit_price_snapshot <= Decimal('0.00'):
                    self.unit_price_snapshot = schedule.price_per_litre
            except ValidationError:
                if self.unit_price_snapshot is None:
                    self.unit_price_snapshot = Decimal('0.00')

            if self.litres_collected is not None and self.litres_collected > Decimal('0.00'):
                self.gross_amount = (
                    Decimal(str(self.litres_collected))
                    * Decimal(str(self.unit_price_snapshot or '0.00'))
                ).quantize(Decimal('0.01'))

        if self.farmer_id and self.collection_date and self.shift:
            dup_qs = MilkCollection.objects.exclude(pk=self.pk).filter(
                farmer_id=self.farmer_id,
                collection_date=self.collection_date,
                shift=self.shift,
            )
            if dup_qs.exists():
                errors['shift'] = (
                    f"Duplicate collection: {self.farmer.farmer_code} ({self.farmer.full_name}) "
                    f"already has a {self.get_shift_display()} delivery recorded on {self.collection_date}."
                )

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            self._resolve_dependencies()
            if not self.collection_no:
                self.collection_no = _generate_next_inventory_code(
                    MilkCollection, 'collection_no', 'COL', digits=5
                )
            self.full_clean()
            super().save(*args, **kwargs)
            if self.settlement_period_id:
                recon = PeriodReconciliation.objects.filter(
                    settlement_period_id=self.settlement_period_id
                ).first()
                if recon:
                    recon.recalculate_from_period()

    def delete(self, *args, **kwargs):
        with transaction.atomic():
            period_id = self.settlement_period_id
            res = super().delete(*args, **kwargs)
            if period_id:
                recon = PeriodReconciliation.objects.filter(
                    settlement_period_id=period_id
                ).first()
                if recon:
                    recon.recalculate_from_period()
            return res


class MilkLoading(models.Model):
    """
    Module 3: Bulk Milk Dispatch / Loading to Receiving Companies (Processors).
    Tracks dispatched litres vs. processor-accepted litres and calculates total sales revenue.
    """
    loading_no = models.CharField(
        max_length=25,
        unique=True,
        editable=False,
        db_index=True,
        help_text="Auto-generated sequential code (e.g., LDG-0001)."
    )
    loading_date = models.DateField(default=timezone.localdate, db_index=True)
    settlement_period = models.ForeignKey(
        'core.SettlementPeriod',
        on_delete=models.PROTECT,
        related_name='loadings'
    )
    branch = models.ForeignKey(
        'core.Branch',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='milk_loadings'
    )
    receiving_company = models.ForeignKey(
        'partners.ReceivingCompany',
        on_delete=models.PROTECT,
        related_name='loadings'
    )
    vehicle_reg_no = models.CharField(max_length=50)
    company_attendant = models.CharField(max_length=120)
    litres_loaded = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        help_text="Quantity dispatched from the collection centre cooler tank (must be > 0)."
    )
    litres_accepted = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        blank=True,
        help_text="Quantity accepted at the processor weighbridge (defaults to litres_loaded)."
    )
    selling_price_per_litre = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        blank=True,
        help_text="Selling price in UGX/L (defaults to processor's default selling price)."
    )
    total_sales_revenue = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        editable=False
    )
    payment_reference = models.CharField(
        max_length=100,
        blank=True,
        help_text="Processor payment reference, bank slip number, or weighbridge receipt ID."
    )
    payment_proof = models.FileField(
        upload_to='loading_payment_proofs/%Y/%m/',
        null=True,
        blank=True,
        help_text="Uploaded proof of payment / weighbridge slip (Image or PDF)."
    )
    notes = models.CharField(max_length=255, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-loading_date', '-id']
        verbose_name = 'Milk Loading'
        verbose_name_plural = 'Milk Loadings'

    def __str__(self):
        return f"{self.loading_no} — {self.receiving_company.company_name} ({self.litres_loaded} L on {self.loading_date})"

    @property
    def transit_loss_litres(self) -> Decimal:
        if self.litres_loaded is not None and self.litres_accepted is not None:
            return (self.litres_loaded - self.litres_accepted).quantize(Decimal('0.01'))
        return Decimal('0.00')

    @staticmethod
    def get_available_cooler_stock(period, exclude_loading_pk=None) -> Decimal:
        opening = (
            period.opening_cooler_stock_litres
            if period and period.opening_cooler_stock_litres is not None
            else Decimal('0.00')
        ).quantize(Decimal('0.01'))
        collected = (
            MilkCollection.objects.filter(settlement_period=period)
            .aggregate(total=Sum('litres_collected'))
            .get('total') or Decimal('0.00')
        )
        other_loadings = MilkLoading.objects.filter(settlement_period=period)
        if exclude_loading_pk:
            other_loadings = other_loadings.exclude(pk=exclude_loading_pk)
        loaded = other_loadings.aggregate(total=Sum('litres_loaded')).get('total') or Decimal('0.00')
        return (
            opening + Decimal(str(collected)) - Decimal(str(loaded))
        ).quantize(Decimal('0.01'))

    def _resolve_dependencies(self):
        if self.litres_accepted is None and self.litres_loaded is not None:
            self.litres_accepted = self.litres_loaded

        if self.selling_price_per_litre is None and self.receiving_company_id:
            try:
                if self.receiving_company and self.receiving_company.default_selling_price_per_litre:
                    self.selling_price_per_litre = self.receiving_company.default_selling_price_per_litre
            except ReceivingCompany.DoesNotExist:
                pass

        if self.loading_date:
            if not self.settlement_period_id or not (
                self.settlement_period.start_date <= self.loading_date <= self.settlement_period.end_date
            ):
                period = (
                    SettlementPeriod.objects.filter(
                        start_date__lte=self.loading_date,
                        end_date__gte=self.loading_date,
                    )
                    .order_by('-start_date')
                    .first()
                )
                if period:
                    self.settlement_period = period
                    if self.branch_id is None and period.branch_id:
                        self.branch_id = period.branch_id
            elif self.branch_id is None and self.settlement_period.branch_id:
                self.branch_id = self.settlement_period.branch_id

        if self.litres_accepted is not None and self.selling_price_per_litre is not None:
            self.total_sales_revenue = (
                Decimal(str(self.litres_accepted)) * Decimal(str(self.selling_price_per_litre))
            ).quantize(Decimal('0.01'))

    def clean(self):
        super().clean()
        self._resolve_dependencies()
        errors = {}

        if self.litres_loaded is None or self.litres_loaded <= Decimal('0.00'):
            errors['litres_loaded'] = "Litres loaded must be strictly greater than 0."

        if self.litres_accepted is None or self.litres_accepted <= Decimal('0.00'):
            errors['litres_accepted'] = "Litres accepted must be strictly greater than 0."
        elif self.litres_loaded is not None and self.litres_accepted > self.litres_loaded:
            errors['litres_accepted'] = "Litres accepted cannot exceed litres loaded from the cooler."

        if self.selling_price_per_litre is None:
            self.selling_price_per_litre = Decimal('0.00')
        elif self.selling_price_per_litre < Decimal('0.00'):
            errors['selling_price_per_litre'] = "Selling price per litre cannot be negative (must be >= 0)."

        if self.receiving_company_id:
            if not self.receiving_company.is_active:
                errors['receiving_company'] = (
                    f"Cannot dispatch milk to inactive receiving company "
                    f"'{self.receiving_company.company_name}' ({self.receiving_company.company_code})."
                )

        if self.loading_date:
            if not self.settlement_period_id or not (
                self.settlement_period.start_date <= self.loading_date <= self.settlement_period.end_date
            ):
                errors['loading_date'] = (
                    f"No active 15-day Settlement Period covers {self.loading_date}. "
                    f"Please open the settlement period first."
                )
            elif not self.pk and not self.settlement_period.is_editable:
                errors['settlement_period'] = (
                    f"Cannot record new loadings in period '{self.settlement_period.name}' "
                    f"because its status is {self.settlement_period.get_status_display()}."
                )
            elif self.litres_loaded is not None and self.litres_loaded > Decimal('0.00'):
                available_stock = self.get_available_cooler_stock(
                    self.settlement_period, exclude_loading_pk=self.pk
                )
                if self.litres_loaded > available_stock:
                    errors['litres_loaded'] = (
                        f"Cannot dispatch {self.litres_loaded:,.2f} L: exceeds available cooler tank stock "
                        f"of {available_stock:,.2f} L in '{self.settlement_period.name}'."
                    )

        # Prevent duplicate loading dispatch (same receiving_company, loading_date, vehicle_reg_no, litres_loaded)
        if (
            self.receiving_company_id
            and self.loading_date
            and self.vehicle_reg_no
            and self.litres_loaded is not None
        ):
            dup_loading = MilkLoading.objects.exclude(pk=self.pk).filter(
                receiving_company_id=self.receiving_company_id,
                loading_date=self.loading_date,
                vehicle_reg_no__iexact=self.vehicle_reg_no.strip(),
                litres_loaded=self.litres_loaded,
            )
            if dup_loading.exists():
                errors['vehicle_reg_no'] = (
                    f"Duplicate loading dispatch: vehicle '{self.vehicle_reg_no}' already has a "
                    f"{self.litres_loaded:,.2f} L dispatch to {self.receiving_company.company_name} on {self.loading_date}."
                )

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            self._resolve_dependencies()
            if not self.loading_no:
                self.loading_no = _generate_next_inventory_code(
                    MilkLoading, 'loading_no', 'LDG', digits=4
                )
            self.full_clean()
            super().save(*args, **kwargs)
            if self.settlement_period_id:
                recon = PeriodReconciliation.objects.filter(
                    settlement_period_id=self.settlement_period_id
                ).first()
                if recon:
                    recon.recalculate_from_period()


class PeriodReconciliation(models.Model):
    """
    Module 3: Collection vs. Loading Mass-Balance & Variance Investigation per 15-day SettlementPeriod.
    Equation:
      Expected Closing Stock = Opening Stock + Total Collected - Total Loaded
      Variance Litres = Physical Closing Stock (Dipstick) - Expected Closing Stock
    """
    STATUS_MATCHED = 'MATCHED'
    STATUS_FLAGGED = 'FLAGGED_FOR_INVESTIGATION'
    STATUS_RESOLVED = 'INVESTIGATED_RESOLVED'

    STATUS_CHOICES = [
        (STATUS_MATCHED, 'Matched (Zero Variance)'),
        (STATUS_FLAGGED, 'Flagged for Investigation'),
        (STATUS_RESOLVED, 'Investigated & Resolved'),
    ]

    CAUSE_NONE = 'NONE'
    CAUSE_COOLER_CARRYOVER = 'COOLER_CARRYOVER'
    CAUSE_MEASUREMENT_CALIBRATION = 'MEASUREMENT_CALIBRATION'
    CAUSE_SPILLAGE_HANDLING = 'SPILLAGE_HANDLING'
    CAUSE_SPOILAGE_REJECTED = 'SPOILAGE_REJECTED'
    CAUSE_TRANSIT_SHORTAGE = 'TRANSIT_SHORTAGE'
    CAUSE_UNEXPLAINED_LOSS = 'UNEXPLAINED_LOSS'

    CAUSE_CHOICES = [
        (CAUSE_NONE, 'None / Not Applicable'),
        (CAUSE_COOLER_CARRYOVER, 'Cooler Carryover Timing'),
        (CAUSE_MEASUREMENT_CALIBRATION, 'Dipstick / Scale Calibration Variance'),
        (CAUSE_SPILLAGE_HANDLING, 'Handling & Transfer Spillage'),
        (CAUSE_SPOILAGE_REJECTED, 'Spoilage / Post-Intake Rejection'),
        (CAUSE_TRANSIT_SHORTAGE, 'Processor Transit Shortage'),
        (CAUSE_UNEXPLAINED_LOSS, 'Unexplained Shrinkage / Loss'),
    ]

    settlement_period = models.OneToOneField(
        'core.SettlementPeriod',
        on_delete=models.CASCADE,
        related_name='reconciliation'
    )
    branch = models.ForeignKey(
        'core.Branch',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='reconciliations'
    )
    opening_stock_litres = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00')
    )
    total_collected_litres = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00')
    )
    total_loaded_litres = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00')
    )
    expected_closing_stock_litres = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00')
    )
    physical_closing_stock_litres = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00')
    )
    variance_litres = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00')
    )
    approved_adjustment_litres = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00')
    )
    variance_cause = models.CharField(
        max_length=40,
        choices=CAUSE_CHOICES,
        default=CAUSE_NONE
    )
    investigation_notes = models.TextField(blank=True)
    status = models.CharField(
        max_length=35,
        choices=STATUS_CHOICES,
        default=STATUS_MATCHED
    )
    reconciled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-settlement_period__start_date']
        verbose_name = 'Period Reconciliation'
        verbose_name_plural = 'Period Reconciliations'

    def __str__(self):
        return f"Reconciliation — {self.settlement_period.name} [{self.get_status_display()}]"

    @property
    def net_collection_vs_loading_diff_litres(self) -> Decimal:
        """Whole-period Total Collections - Total Loadings difference (positive = buildup, negative = drawdown)."""
        col = self.total_collected_litres if self.total_collected_litres is not None else Decimal('0.00')
        load = self.total_loaded_litres if self.total_loaded_litres is not None else Decimal('0.00')
        return (Decimal(str(col)) - Decimal(str(load))).quantize(Decimal('0.01'))

    @property
    def net_unexplained_variance_litres(self) -> Decimal:
        variance = self.variance_litres if self.variance_litres is not None else Decimal('0.00')
        adj = self.approved_adjustment_litres if self.approved_adjustment_litres is not None else Decimal('0.00')
        return (Decimal(str(variance)) - Decimal(str(adj))).quantize(Decimal('0.01'))

    @property
    def unexplained_residual_litres(self) -> Decimal:
        return self.net_unexplained_variance_litres

    @property
    def shrinkage_pct(self) -> Decimal:
        if self.total_collected_litres and self.total_collected_litres > Decimal('0.00'):
            return (
                (Decimal(str(self.variance_litres)) / Decimal(str(self.total_collected_litres)))
                * Decimal('100')
            ).quantize(Decimal('0.01'))
        return Decimal('0.00')

    @property
    def is_high_shrinkage(self) -> bool:
        return self.shrinkage_pct < Decimal('-0.50')

    def _compute_status(self):
        if self.variance_litres == Decimal('0.00'):
            self.status = self.STATUS_MATCHED
        elif (
            self.variance_cause != self.CAUSE_NONE
            and bool(self.investigation_notes and self.investigation_notes.strip())
        ):
            self.status = self.STATUS_RESOLVED
        else:
            self.status = self.STATUS_FLAGGED

    def recalculate_from_period(self, physical_dip_override=None, save=True):
        """
        Pulls opening_cooler_stock_litres (and closing_cooler_stock_litres if set)
        from settlement_period, sums all litres_collected and litres_loaded in that period,
        and computes expected_closing_stock_litres, variance_litres, and status.
        """
        period = self.settlement_period
        self.opening_stock_litres = (
            period.opening_cooler_stock_litres
            if period.opening_cooler_stock_litres is not None
            else Decimal('0.00')
        ).quantize(Decimal('0.01'))

        collected_agg = (
            MilkCollection.objects.filter(settlement_period=period)
            .aggregate(total=Sum('litres_collected'))
            .get('total')
        ) or Decimal('0.00')
        self.total_collected_litres = Decimal(str(collected_agg)).quantize(Decimal('0.01'))

        loaded_agg = (
            MilkLoading.objects.filter(settlement_period=period)
            .aggregate(total=Sum('litres_loaded'))
            .get('total')
        ) or Decimal('0.00')
        self.total_loaded_litres = Decimal(str(loaded_agg)).quantize(Decimal('0.01'))

        self.expected_closing_stock_litres = (
            self.opening_stock_litres + self.total_collected_litres - self.total_loaded_litres
        ).quantize(Decimal('0.01'))

        if physical_dip_override is not None:
            self.physical_closing_stock_litres = Decimal(str(physical_dip_override)).quantize(Decimal('0.01'))
        elif period.closing_cooler_stock_litres is not None:
            self.physical_closing_stock_litres = Decimal(str(period.closing_cooler_stock_litres)).quantize(Decimal('0.01'))
        elif not self.pk and self.physical_closing_stock_litres == Decimal('0.00'):
            self.physical_closing_stock_litres = self.expected_closing_stock_litres

        self.variance_litres = (
            self.physical_closing_stock_litres - self.expected_closing_stock_litres
        ).quantize(Decimal('0.01'))

        self._compute_status()

        if save:
            self.save()
        return self

    def clean(self):
        super().clean()
        errors = {}
        if self.physical_closing_stock_litres is not None and self.physical_closing_stock_litres < Decimal('0.00'):
            errors['physical_closing_stock_litres'] = "Physical closing cooler stock cannot be negative."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.settlement_period_id and self.branch_id is None and self.settlement_period.branch_id:
            self.branch_id = self.settlement_period.branch_id
        self.expected_closing_stock_litres = (
            self.opening_stock_litres + self.total_collected_litres - self.total_loaded_litres
        ).quantize(Decimal('0.01'))
        self.variance_litres = (
            self.physical_closing_stock_litres - self.expected_closing_stock_litres
        ).quantize(Decimal('0.01'))
        self._compute_status()
        self.full_clean()
        super().save(*args, **kwargs)


class TransporterCoolerDelivery(models.Model):
    """
    Daily / Shift Transporter Route Manifest Check-In at the Branch Cooler Tank.
    Compares total farmer-weighed litres collected by a transporter on a shift/day
    against actual physical litres received at the branch cooler tank:
      variance_litres = cooler_received_litres - farmer_collected_litres
        - Positive (> 0): Excess litres delivered
        - Negative (< 0): Shortage litres (valued at shortage_penalty_per_litre for commission deduction)
    """
    manifest_no = models.CharField(
        max_length=25,
        unique=True,
        editable=False,
        db_index=True,
        help_text="Auto-generated sequential code (e.g., MNF-0001)."
    )
    delivery_date = models.DateField(default=timezone.localdate, db_index=True)
    shift = models.CharField(
        max_length=15,
        choices=MilkCollection.SHIFT_CHOICES,
        default=MilkCollection.SHIFT_MORNING,
        db_index=True
    )
    settlement_period = models.ForeignKey(
        'core.SettlementPeriod',
        on_delete=models.PROTECT,
        related_name='transporter_deliveries'
    )
    branch = models.ForeignKey(
        'core.Branch',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='transporter_deliveries'
    )
    transporter = models.ForeignKey(
        'partners.Transporter',
        on_delete=models.PROTECT,
        related_name='cooler_deliveries'
    )
    farmer_collected_litres = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text="Total litres weighed from farmers on this transporter's route for the date/shift."
    )
    cooler_received_litres = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        help_text="Actual physical litres received into the branch cooler tank from this transporter."
    )
    variance_litres = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        editable=False,
        help_text="cooler_received_litres - farmer_collected_litres (+ Excess, - Shortage)."
    )
    shortage_penalty_per_litre = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('1150.00'),
        help_text="Penalty rate (UGX/L) charged for route shortage losses."
    )
    shortage_value_ugx = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal('0.00'),
        editable=False
    )
    notes = models.CharField(max_length=255, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-delivery_date', '-id']
        verbose_name = 'Transporter Cooler Delivery'
        verbose_name_plural = 'Transporter Cooler Deliveries'
        constraints = [
            models.UniqueConstraint(
                fields=['transporter', 'delivery_date', 'shift'],
                name='unique_transporter_date_shift_delivery'
            )
        ]

    def __str__(self):
        return f"{self.manifest_no} — {self.transporter.full_name} ({self.delivery_date} {self.shift})"

    @property
    def is_excess(self) -> bool:
        return self.variance_litres > Decimal('0.00')

    @property
    def is_shortage(self) -> bool:
        return self.variance_litres < Decimal('0.00')

    def _resolve_dependencies(self):
        if self.transporter_id and self.branch_id is None and self.transporter.branch_id:
            self.branch_id = self.transporter.branch_id

        if self.delivery_date and (
            not self.settlement_period_id
            or not (self.settlement_period.start_date <= self.delivery_date <= self.settlement_period.end_date)
        ):
            period = (
                SettlementPeriod.objects.filter(
                    start_date__lte=self.delivery_date,
                    end_date__gte=self.delivery_date,
                )
                .order_by('-start_date')
                .first()
            )
            if period:
                self.settlement_period = period
                if self.branch_id is None and period.branch_id:
                    self.branch_id = period.branch_id

        if (
            self.transporter_id
            and self.delivery_date
            and self.shift
            and (self.farmer_collected_litres is None or self.farmer_collected_litres <= Decimal('0.00'))
        ):
            agg = (
                MilkCollection.objects.filter(
                    transporter_id=self.transporter_id,
                    collection_date=self.delivery_date,
                    shift=self.shift,
                )
                .aggregate(total=Sum('litres_collected'))
                .get('total')
                or Decimal('0.00')
            )
            self.farmer_collected_litres = Decimal(str(agg)).quantize(Decimal('0.01'))

        if self.delivery_date and (
            self.shortage_penalty_per_litre is None or self.shortage_penalty_per_litre <= Decimal('0.00')
        ):
            try:
                sched = PurchasePriceSchedule.get_price_for_date(self.delivery_date)
                self.shortage_penalty_per_litre = sched.price_per_litre
            except ValidationError:
                self.shortage_penalty_per_litre = Decimal('1150.00')

        if self.cooler_received_litres is not None and self.farmer_collected_litres is not None:
            self.variance_litres = (
                Decimal(str(self.cooler_received_litres)) - Decimal(str(self.farmer_collected_litres))
            ).quantize(Decimal('0.01'))
            if self.variance_litres < Decimal('0.00'):
                self.shortage_value_ugx = (
                    abs(self.variance_litres) * Decimal(str(self.shortage_penalty_per_litre or '0.00'))
                ).quantize(Decimal('0.01'))
            else:
                self.shortage_value_ugx = Decimal('0.00')

    def clean(self):
        super().clean()
        self._resolve_dependencies()
        errors = {}
        if self.cooler_received_litres is None or self.cooler_received_litres < Decimal('0.00'):
            errors['cooler_received_litres'] = "Cooler received litres cannot be negative."
        if not self.settlement_period_id:
            errors['delivery_date'] = f"No 15-day Settlement Period covers {self.delivery_date}."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        with transaction.atomic():
            self._resolve_dependencies()
            if not self.manifest_no:
                self.manifest_no = _generate_next_inventory_code(
                    TransporterCoolerDelivery, 'manifest_no', 'MNF', digits=4
                )
            self.full_clean()
            super().save(*args, **kwargs)

