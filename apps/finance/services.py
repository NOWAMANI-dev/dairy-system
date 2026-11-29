"""
15-Day Farmer Settlement Service Engine (Module 5).

preview_period_settlements()  -> read-only preview of each farmer's period earnings & suggested deduction
generate_period_settlements() -> atomic batch run creating/updating FarmerSettlement rows and
                                 allocating milk deductions FIFO across the farmer's open advances
"""
from collections import OrderedDict
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q, Sum

from apps.inventory.models import MilkCollection, TransporterCoolerDelivery
from .models import (
    AdvanceRepayment,
    FarmerAdvance,
    FarmerSettlement,
    StaffAdvance,
    StaffAdvanceRepayment,
    StaffMember,
    StaffSalarySettlement,
    TransporterSettlement,
    ZERO,
    _q,
)

OPEN_ADVANCE_STATUSES = [FarmerAdvance.STATUS_ACTIVE, FarmerAdvance.STATUS_PARTIAL]


def _open_advances_for(farmer_id, period):
    """Farmer's advances issued on/before the period end that still carry a balance (oldest first)."""
    return (
        FarmerAdvance.objects.filter(
            farmer_id=farmer_id,
            issue_date__lte=period.end_date,
        )
        .exclude(outstanding_balance__lte=ZERO)
        .order_by('issue_date', 'advance_no')
    )


def _deductible_balance(farmer_id, period, existing_settlement=None):
    """
    Outstanding advance balance available for deduction in this period.
    Milk deductions already booked against this period's (unpaid) settlement are added back,
    so re-running the batch never double-counts them.
    """
    balance = FarmerAdvance.objects.filter(
        farmer_id=farmer_id, issue_date__lte=period.end_date
    ).aggregate(total=Sum('outstanding_balance')).get('total')
    balance = _q(balance)
    if existing_settlement is not None:
        already = existing_settlement.advance_repayments.filter(
            repayment_method=AdvanceRepayment.METHOD_MILK_DEDUCTION
        ).aggregate(total=Sum('amount_repaid')).get('total')
        balance += _q(already)
    return balance


def preview_period_settlements(settlement_period):
    """
    Returns a list of dicts (one per farmer with collections in the period):
      farmer, total_litres, price_breakdown [{unit_price, litres, gross}], gross_milk_earnings,
      outstanding_advance_balance, suggested_advance_deduction, estimated_net_payable,
      existing_settlement, is_locked (already has payments).
    """
    rows = (
        MilkCollection.objects.filter(settlement_period=settlement_period)
        .values('farmer_id', 'unit_price_snapshot')
        .annotate(litres=Sum('litres_collected'), gross=Sum('gross_amount'))
        .order_by('farmer_id', 'unit_price_snapshot')
    )

    by_farmer = OrderedDict()
    for row in rows:
        entry = by_farmer.setdefault(row['farmer_id'], {
            'total_litres': ZERO,
            'gross_milk_earnings': ZERO,
            'price_breakdown': [],
        })
        litres, gross = _q(row['litres']), _q(row['gross'])
        entry['total_litres'] += litres
        entry['gross_milk_earnings'] += gross
        entry['price_breakdown'].append({
            'unit_price': _q(row['unit_price_snapshot']),
            'litres': litres,
            'gross': gross,
        })

    from apps.partners.models import Farmer
    farmers = Farmer.objects.in_bulk(list(by_farmer.keys()))
    existing = {
        s.farmer_id: s
        for s in FarmerSettlement.objects.filter(settlement_period=settlement_period)
    }

    preview = []
    for farmer_id, entry in by_farmer.items():
        settlement = existing.get(farmer_id)
        outstanding = _deductible_balance(farmer_id, settlement_period, settlement)
        gross = _q(entry['gross_milk_earnings'])
        suggested = min(gross, outstanding)
        is_locked = bool(settlement and settlement.amount_paid > ZERO)
        approved = _q(settlement.advance_deducted) if is_locked else suggested
        raw_other = _q(settlement.other_deductions) if settlement is not None else ZERO
        other_ded = min(raw_other, max(ZERO, _q(gross - approved)))
        preview.append({
            'farmer': farmers[farmer_id],
            'total_litres': _q(entry['total_litres']),
            'price_breakdown': entry['price_breakdown'],
            'has_price_change': len(entry['price_breakdown']) > 1,
            'gross_milk_earnings': gross,
            'outstanding_advance_balance': outstanding,
            'suggested_advance_deduction': suggested,
            'approved_advance_deduction': approved,
            'other_deductions': other_ded,
            'estimated_net_payable': _q(max(ZERO, gross - approved - other_ded)),
            'existing_settlement': settlement,
            'is_locked': is_locked,
        })
    preview.sort(key=lambda r: r['farmer'].farmer_code)
    return preview


def _allocate_fifo(settlement, amount, period, user=None):
    """Creates MILK_DEDUCTION repayments oldest-advance-first until `amount` is fully allocated."""
    remaining = _q(amount)
    created = []
    for advance in _open_advances_for(settlement.farmer_id, period):
        if remaining <= ZERO:
            break
        portion = min(remaining, _q(advance.outstanding_balance))
        if portion <= ZERO:
            continue
        repayment = AdvanceRepayment(
            advance=advance,
            settlement=settlement,
            repayment_date=period.end_date,
            amount_repaid=portion,
            repayment_method=AdvanceRepayment.METHOD_MILK_DEDUCTION,
            reference_no=settlement.settlement_no,
            recorded_by=user if getattr(user, 'is_authenticated', False) else None,
        )
        repayment.save()
        created.append(repayment)
        remaining -= portion
    if remaining > ZERO:
        raise ValidationError(
            f"Could not allocate UGX {remaining:,.2f} of the advance deduction for "
            f"{settlement.farmer.full_name}: insufficient outstanding advance balance."
        )
    return created


@transaction.atomic
def generate_period_settlements(
    settlement_period, custom_deductions_dict=None, other_deductions_dict=None, user=None
):
    """
    Creates (or refreshes, if not yet paid) one FarmerSettlement per farmer with collections in
    the period, and allocates the approved advance deduction FIFO across open advances.

    custom_deductions_dict: {farmer_id: Decimal} approved advance deductions (capped to allowed max).
    other_deductions_dict:  {farmer_id: Decimal} non-advance deductions (capped so net_payable >= 0).
    Returns dict: {'created': n, 'updated': n, 'skipped_paid': n, 'settlements': [...]}
    """
    from apps.core.models import SettlementPeriod

    if settlement_period.status == SettlementPeriod.STATUS_SETTLED:
        raise ValidationError(
            f"'{settlement_period.name}' is already SETTLED; settlements can no longer be regenerated."
        )

    custom = {int(k): v for k, v in (custom_deductions_dict or {}).items()}
    custom_other = {int(k): v for k, v in (other_deductions_dict or {}).items()}
    result = {'created': 0, 'updated': 0, 'skipped_paid': 0, 'settlements': []}
    gen_user = user if getattr(user, 'is_authenticated', False) else None

    for row in preview_period_settlements(settlement_period):
        farmer = row['farmer']
        settlement = row['existing_settlement']

        if row['is_locked']:
            result['skipped_paid'] += 1
            result['settlements'].append(settlement)
            continue

        # Reverse previously booked milk deductions so the batch is idempotent.
        if settlement is not None:
            for rp in list(settlement.advance_repayments.all()):
                rp.delete()

        max_deduction = min(row['gross_milk_earnings'], row['outstanding_advance_balance'])
        requested = custom.get(farmer.pk, row['suggested_advance_deduction'])
        try:
            requested = _q(requested)
        except Exception:
            requested = row['suggested_advance_deduction']
        deduction = max(ZERO, min(requested, max_deduction))

        max_other = max(ZERO, _q(row['gross_milk_earnings'] - deduction))
        req_other = custom_other.get(farmer.pk, row['other_deductions'])
        try:
            req_other = _q(req_other)
        except Exception:
            req_other = row['other_deductions']
        other_ded = max(ZERO, min(req_other, max_other))

        if settlement is None:
            settlement = FarmerSettlement(settlement_period=settlement_period, farmer=farmer)
            result['created'] += 1
        else:
            result['updated'] += 1

        settlement.total_litres = row['total_litres']
        settlement.gross_milk_earnings = row['gross_milk_earnings']
        settlement.advance_deducted = deduction
        settlement.other_deductions = other_ded
        if gen_user:
            settlement.generated_by = gen_user
        settlement.save()

        if deduction > ZERO:
            _allocate_fifo(settlement, deduction, settlement_period, user=gen_user)

        result['settlements'].append(settlement)

    return result


@transaction.atomic
def apply_settlement_advance_chop(settlement: FarmerSettlement, additional_chop_amount, user=None):
    """
    Atomically deducts ('chops') an additional advance amount from `settlement` (e.g. during payout),
    allocating `AdvanceRepayment(repayment_method='MILK_DEDUCTION')` in FIFO order across the farmer's
    open `FarmerAdvance` records, immediately reducing `FarmerAdvance.outstanding_balance`,
    incrementing `FarmerAdvance.amount_recovered`, and recalculating `settlement.net_payable` and
    `settlement.balance_payable`.
    """
    chop = _q(additional_chop_amount)
    if chop <= ZERO:
        return ZERO

    open_balance = (
        FarmerAdvance.objects.filter(
            farmer_id=settlement.farmer_id,
            issue_date__lte=settlement.settlement_period.end_date,
        )
        .exclude(outstanding_balance__lte=ZERO)
        .aggregate(total=Sum('outstanding_balance'))
        .get('total')
    )
    open_balance = _q(open_balance)
    max_additional = min(_q(settlement.balance_payable), open_balance)
    actual_chop = min(chop, max_additional)
    if actual_chop <= ZERO:
        return ZERO

    gen_user = user if getattr(user, 'is_authenticated', False) else None
    _allocate_fifo(settlement, actual_chop, settlement.settlement_period, user=gen_user)
    settlement.advance_deducted = _q(_q(settlement.advance_deducted) + actual_chop)
    settlement.save()
    return actual_chop



# ---------------------------------------------------------------------------
# Module 6: Transporter 15-Day Commission Settlement Engine (Distance + Excess/Shortage)
# ---------------------------------------------------------------------------

def preview_transporter_settlements(settlement_period):
    """
    Aggregates MilkCollection rows in `settlement_period` where `transporter__isnull=False`,
    summing distance-based `transporter_commission_amount` across routes and computing
    route excess/shortage litres and shortage penalties from `TransporterCoolerDelivery`.
    """
    rows = (
        MilkCollection.objects.filter(
            settlement_period=settlement_period,
            transporter__isnull=False,
        )
        .values('transporter_id')
        .annotate(
            deliveries=Count('id'),
            litres=Sum('litres_collected'),
            distance_comm=Sum('transporter_commission_amount'),
        )
        .order_by('transporter_id')
    )

    from apps.partners.models import Transporter
    t_ids = [r['transporter_id'] for r in rows]
    transporters = Transporter.objects.in_bulk(t_ids)
    existing = {
        s.transporter_id: s
        for s in TransporterSettlement.objects.filter(settlement_period=settlement_period)
    }

    # Aggregate excess & shortage from TransporterCoolerDelivery manifests in this period
    manifests = TransporterCoolerDelivery.objects.filter(settlement_period=settlement_period)
    manifest_stats = {}
    for m in manifests:
        st = manifest_stats.setdefault(m.transporter_id, {
            'excess_litres': ZERO,
            'shortage_litres': ZERO,
            'shortage_ugx': ZERO,
        })
        if m.variance_litres > ZERO:
            st['excess_litres'] += _q(m.variance_litres)
        elif m.variance_litres < ZERO:
            st['shortage_litres'] += _q(abs(m.variance_litres))
            st['shortage_ugx'] += _q(m.shortage_value_ugx)

    preview = []
    for r in rows:
        t_id = r['transporter_id']
        transporter = transporters.get(t_id)
        if not transporter:
            continue
        stl = existing.get(t_id)
        deliveries = int(r['deliveries'] or 0)
        litres = _q(r['litres'])
        dist_comm = _q(r['distance_comm'])
        fallback_rate = _q(transporter.commission_per_litre)
        gross = dist_comm if dist_comm > ZERO else _q(litres * fallback_rate)
        effective_rate = _q(gross / litres) if litres > ZERO else fallback_rate

        m_stat = manifest_stats.get(t_id, {
            'excess_litres': ZERO,
            'shortage_litres': ZERO,
            'shortage_ugx': ZERO,
        })
        excess_l = _q(m_stat['excess_litres'])
        shortage_l = _q(m_stat['shortage_litres'])
        shortage_ugx = _q(m_stat['shortage_ugx'])

        if stl is not None and stl.amount_paid > ZERO:
            penalties = _q(stl.deductions_or_penalties)
        elif stl is not None and stl.deductions_or_penalties > ZERO:
            penalties = min(_q(stl.deductions_or_penalties), gross)
        else:
            penalties = min(shortage_ugx, gross)

        net = _q(max(ZERO, gross - penalties))
        is_locked = bool(stl and stl.amount_paid > ZERO)
        preview.append({
            'transporter': transporter,
            'total_deliveries_count': deliveries,
            'total_litres_transported': litres,
            'commission_per_litre_snapshot': effective_rate,
            'gross_commission': gross,
            'total_excess_litres': excess_l,
            'total_shortage_litres': shortage_l,
            'shortage_deduction_ugx': shortage_ugx,
            'deductions_or_penalties': penalties,
            'net_payable': net,
            'existing_settlement': stl,
            'is_locked': is_locked,
        })

    preview.sort(key=lambda item: item['transporter'].transporter_code)
    return preview


@transaction.atomic
def generate_transporter_settlements(settlement_period, penalties_dict=None, user=None):
    """
    Creates or refreshes one TransporterSettlement per transporter with routed milk collections
    in `settlement_period`, summing distance commissions and deducting shortage penalties.
    """
    from apps.core.models import SettlementPeriod

    if settlement_period.status == SettlementPeriod.STATUS_SETTLED:
        raise ValidationError(
            f"'{settlement_period.name}' is already SETTLED; transporter settlements cannot be regenerated."
        )

    custom_penalties = {int(k): v for k, v in (penalties_dict or {}).items()}
    result = {'created': 0, 'updated': 0, 'skipped_paid': 0, 'settlements': []}

    for row in preview_transporter_settlements(settlement_period):
        transporter = row['transporter']
        stl = row['existing_settlement']

        if row['is_locked']:
            result['skipped_paid'] += 1
            result['settlements'].append(stl)
            continue

        req_penalty = custom_penalties.get(transporter.pk, row['deductions_or_penalties'])
        try:
            req_penalty = _q(req_penalty)
        except Exception:
            req_penalty = row['deductions_or_penalties']
        penalty = max(ZERO, min(req_penalty, row['gross_commission']))

        if stl is None:
            stl = TransporterSettlement(
                settlement_period=settlement_period,
                transporter=transporter,
            )
            result['created'] += 1
        else:
            result['updated'] += 1

        stl.total_deliveries_count = row['total_deliveries_count']
        stl.total_litres_transported = row['total_litres_transported']
        stl.commission_per_litre_snapshot = row['commission_per_litre_snapshot']
        stl.gross_commission = row['gross_commission']
        stl.total_excess_litres = row['total_excess_litres']
        stl.total_shortage_litres = row['total_shortage_litres']
        stl.shortage_deduction_ugx = row['shortage_deduction_ugx']
        stl.deductions_or_penalties = penalty
        stl.save()
        result['settlements'].append(stl)

    return result


# ---------------------------------------------------------------------------
# Module 9: Staff Salaries & Staff Advance FIFO Recovery Engine
# ---------------------------------------------------------------------------

def _open_staff_advances_for(staff_id, period):
    return (
        StaffAdvance.objects.filter(
            staff_member_id=staff_id,
            issue_date__lte=period.end_date,
        )
        .exclude(outstanding_balance__lte=ZERO)
        .order_by('issue_date', 'advance_no')
    )


def _staff_deductible_balance(staff_id, period, existing_settlement=None):
    bal = StaffAdvance.objects.filter(
        staff_member_id=staff_id,
        issue_date__lte=period.end_date,
    ).aggregate(total=Sum('outstanding_balance')).get('total')
    bal = _q(bal)
    if existing_settlement is not None:
        already = existing_settlement.advance_repayments.filter(
            repayment_method=StaffAdvanceRepayment.METHOD_SALARY_DEDUCTION
        ).aggregate(total=Sum('amount_repaid')).get('total')
        bal += _q(already)
    return bal


def preview_staff_salary_settlements(settlement_period, branch=None):
    staff_qs = StaffMember.objects.filter(is_active=True).select_related('branch').order_by('staff_code')
    if branch is not None:
        staff_qs = staff_qs.filter(Q(branch=branch) | Q(branch__isnull=True))
    elif settlement_period and settlement_period.branch_id:
        staff_qs = staff_qs.filter(Q(branch_id=settlement_period.branch_id) | Q(branch__isnull=True))

    existing = {
        s.staff_member_id: s
        for s in StaffSalarySettlement.objects.filter(settlement_period=settlement_period)
    }

    preview = []
    for member in staff_qs:
        stl = existing.get(member.pk)
        base_sal = _q(stl.base_salary) if (stl and stl.amount_paid > ZERO) else _q(member.base_salary)
        allowances = _q(stl.allowances) if stl is not None else ZERO
        gross = _q(base_sal + allowances)
        outstanding = _staff_deductible_balance(member.pk, settlement_period, stl)
        suggested_adv = min(gross, outstanding)
        is_locked = bool(stl and stl.amount_paid > ZERO)
        approved_adv = _q(stl.advance_deducted) if is_locked else suggested_adv
        raw_other = _q(stl.other_deductions) if stl is not None else ZERO
        other_ded = min(raw_other, max(ZERO, _q(gross - approved_adv)))
        net = _q(max(ZERO, gross - approved_adv - other_ded))

        preview.append({
            'staff_member': member,
            'base_salary': base_sal,
            'allowances': allowances,
            'gross_salary': gross,
            'outstanding_advance_balance': outstanding,
            'suggested_advance_deduction': suggested_adv,
            'approved_advance_deduction': approved_adv,
            'other_deductions': other_ded,
            'net_payable': net,
            'existing_settlement': stl,
            'is_locked': is_locked,
        })
    return preview


@transaction.atomic
def generate_staff_salary_settlements(
    settlement_period,
    allowances_dict=None,
    advance_deductions_dict=None,
    other_deductions_dict=None,
    user=None,
):
    from apps.core.models import SettlementPeriod

    if settlement_period.status == SettlementPeriod.STATUS_SETTLED:
        raise ValidationError(
            f"'{settlement_period.name}' is already SETTLED; staff salary settlements cannot be regenerated."
        )

    c_allow = {int(k): v for k, v in (allowances_dict or {}).items()}
    c_adv = {int(k): v for k, v in (advance_deductions_dict or {}).items()}
    c_other = {int(k): v for k, v in (other_deductions_dict or {}).items()}
    gen_user = user if getattr(user, 'is_authenticated', False) else None
    result = {'created': 0, 'updated': 0, 'skipped_paid': 0, 'settlements': []}

    for row in preview_staff_salary_settlements(settlement_period):
        member = row['staff_member']
        stl = row['existing_settlement']

        if row['is_locked']:
            result['skipped_paid'] += 1
            result['settlements'].append(stl)
            continue

        if stl is not None:
            for rp in list(stl.advance_repayments.all()):
                rp.delete()

        base_sal = _q(member.base_salary)
        try:
            allowances = max(ZERO, _q(c_allow.get(member.pk, row['allowances'])))
        except Exception:
            allowances = row['allowances']
        gross = _q(base_sal + allowances)

        max_adv = min(gross, row['outstanding_advance_balance'])
        try:
            req_adv = _q(c_adv.get(member.pk, min(gross, row['outstanding_advance_balance'])))
        except Exception:
            req_adv = min(gross, row['outstanding_advance_balance'])
        adv_ded = max(ZERO, min(req_adv, max_adv))

        max_other = max(ZERO, _q(gross - adv_ded))
        try:
            req_other = _q(c_other.get(member.pk, row['other_deductions']))
        except Exception:
            req_other = row['other_deductions']
        other_ded = max(ZERO, min(req_other, max_other))

        if stl is None:
            stl = StaffSalarySettlement(
                settlement_period=settlement_period,
                staff_member=member,
            )
            result['created'] += 1
        else:
            result['updated'] += 1

        stl.base_salary = base_sal
        stl.allowances = allowances
        stl.advance_deducted = adv_ded
        stl.other_deductions = other_ded
        stl.save()

        # Allocate FIFO across open StaffAdvance records
        remaining = _q(adv_ded)
        for adv in _open_staff_advances_for(member.pk, settlement_period):
            if remaining <= ZERO:
                break
            portion = min(remaining, _q(adv.outstanding_balance))
            if portion <= ZERO:
                continue
            StaffAdvanceRepayment.objects.create(
                advance=adv,
                salary_settlement=stl,
                repayment_date=settlement_period.end_date,
                amount_repaid=portion,
                repayment_method=StaffAdvanceRepayment.METHOD_SALARY_DEDUCTION,
                reference_no=stl.settlement_no,
                recorded_by=gen_user,
            )
            remaining -= portion

        result['settlements'].append(stl)

    return result


# ---------------------------------------------------------------------------
# End-of-Period Batch Farmer Buying Price & Mid-Period Price Change Manager
# ---------------------------------------------------------------------------

@transaction.atomic
def apply_batch_farmer_pricing(
    settlement_period,
    price_per_litre,
    date_from=None,
    date_to=None,
    farmer_code_from=None,
    farmer_code_to=None,
    farmer_ids=None,
    village=None,
    transporter_id=None,
    branch_id=None,
    max_period_litres=None,
    min_period_litres=None,
    user=None,
):
    """
    Applies `price_per_litre` in bulk to matching `MilkCollection` rows in `settlement_period`,
    supporting filtering by:
      - Date range within the period (`date_from` .. `date_to`) for mid-period price changes
      - Farmer Code Range (`farmer_code_from` .. `farmer_code_to`, e.g. 'FRM-0001' to 'FRM-0050')
      - Specific Farmer IDs (`farmer_ids`)
      - Village / Location (`village`)
      - Transporter / Route (`transporter_id` or 'DIRECT')
      - Branch (`branch_id`)
      - Period Volume Filter (`max_period_litres` for small farmers, `min_period_litres` for large farmers)
    Excludes farmers who already have a paid FarmerSettlement (`amount_paid > 0`) in the period.
    """
    from apps.core.models import SettlementPeriod

    if settlement_period and settlement_period.status == SettlementPeriod.STATUS_SETTLED:
        raise ValidationError(
            f"Cannot modify farmer buying prices: '{settlement_period.name}' is already SETTLED."
        )

    rate = _q(price_per_litre)
    if rate <= ZERO:
        raise ValidationError("Buying price per litre must be strictly greater than 0.")

    qs = MilkCollection.objects.select_for_update()
    if settlement_period is not None:
        qs = qs.filter(settlement_period=settlement_period)
    else:
        qs = qs.exclude(settlement_period__status=SettlementPeriod.STATUS_SETTLED)

    # Exclude farmers whose settlement in this period has already started being paid
    paid_stl_qs = FarmerSettlement.objects.filter(amount_paid__gt=ZERO)
    if settlement_period is not None:
        paid_stl_qs = paid_stl_qs.filter(settlement_period=settlement_period)
    paid_farmer_ids = list(paid_stl_qs.values_list('farmer_id', flat=True))
    if paid_farmer_ids:
        qs = qs.exclude(farmer_id__in=paid_farmer_ids)

    if date_from:
        qs = qs.filter(collection_date__gte=date_from)
    if date_to:
        qs = qs.filter(collection_date__lte=date_to)
    if farmer_code_from:
        qs = qs.filter(farmer__farmer_code__gte=farmer_code_from.strip().upper())
    if farmer_code_to:
        qs = qs.filter(farmer__farmer_code__lte=farmer_code_to.strip().upper())
    if farmer_ids:
        clean_ids = [int(x) for x in farmer_ids if str(x).isdigit()]
        if clean_ids:
            qs = qs.filter(farmer_id__in=clean_ids)
    if village and village.strip():
        qs = qs.filter(farmer__location_village__icontains=village.strip())
    if str(transporter_id or '').upper() == 'DIRECT':
        qs = qs.filter(transporter__isnull=True)
    elif str(transporter_id or '').isdigit():
        qs = qs.filter(transporter_id=int(transporter_id))
    if str(branch_id or '').isdigit():
        qs = qs.filter(
            Q(branch_id=int(branch_id)) | Q(farmer__branch_id=int(branch_id))
        )

    if max_period_litres is not None or min_period_litres is not None:
        vol_base_qs = MilkCollection.objects.all()
        if settlement_period is not None:
            vol_base_qs = vol_base_qs.filter(settlement_period=settlement_period)
        elif date_from or date_to:
            if date_from:
                vol_base_qs = vol_base_qs.filter(collection_date__gte=date_from)
            if date_to:
                vol_base_qs = vol_base_qs.filter(collection_date__lte=date_to)
        vol_rows = vol_base_qs.values('farmer_id').annotate(total_l=Sum('litres_collected'))
        qualifying_ids = []
        for vr in vol_rows:
            tl = _q(vr['total_l'])
            if max_period_litres is not None and tl > _q(max_period_litres):
                continue
            if min_period_litres is not None and tl < _q(min_period_litres):
                continue
            qualifying_ids.append(vr['farmer_id'])
        qs = qs.filter(farmer_id__in=qualifying_ids)

    matched_collections = list(qs)
    updated_count = 0
    total_litres_repriced = ZERO
    affected_period_ids = set()

    for col in matched_collections:
        litres = _q(col.litres_collected)
        gross = _q(litres * rate)
        MilkCollection.objects.filter(pk=col.pk).update(
            unit_price_snapshot=rate,
            gross_amount=gross,
        )
        updated_count += 1
        total_litres_repriced += litres
        if col.settlement_period_id:
            affected_period_ids.add(col.settlement_period_id)

    # Refresh any existing unpaid FarmerSettlement rows in affected periods so register stays in sync
    if updated_count > 0:
        target_periods = (
            [settlement_period]
            if settlement_period is not None
            else list(SettlementPeriod.objects.filter(pk__in=affected_period_ids))
        )
        for tp in target_periods:
            if tp and tp.status != SettlementPeriod.STATUS_SETTLED and FarmerSettlement.objects.filter(
                settlement_period=tp, amount_paid=ZERO
            ).exists():
                generate_period_settlements(tp, user=user)

    return {
        'updated_count': updated_count,
        'total_litres_repriced': _q(total_litres_repriced),
        'applied_rate': rate,
    }



