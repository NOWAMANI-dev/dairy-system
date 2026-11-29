"""
Module 8: Executive Financial Reports & Expanded 15-Day Period Profit & Loss (P&L) Engine.
Supports Multi-Branch filtering and itemized breakdowns of:
  1. Gross Income from Receiving Companies (per processor)
  2. Less: Payable Amount to Farmers (with buying price tier breakdown)
  3. Gross Trading Margin
  4. Less: All Expenses Incurred (Transporter Commissions net of shortage recoveries,
     Staff Salaries & Wages, and Operational Expenses by category)
  5. Net Operating Profit / (Loss)
"""
import csv
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_http_methods

from apps.core.context_processors import get_active_branch
from apps.core.models import Branch, SettlementPeriod
from apps.finance.models import (
    FarmerSettlement,
    OperationalExpense,
    StaffSalarySettlement,
    TransporterSettlement,
    ZERO,
    _q,
)
from apps.inventory.models import (
    MilkCollection,
    MilkLoading,
    PeriodReconciliation,
    TransporterCoolerDelivery,
)
from apps.partners.models import ReceivingCompany, Transporter


def _sum(qs, field):
    return _q(qs.aggregate(total=Sum(field)).get('total'))


def compute_period_pnl(period: SettlementPeriod, branch=None) -> dict:
    """
    Computes the complete 15-Day Period Profit & Loss (P&L), Unit Economics, and
    Volume & Shrinkage Mass-Balance for `period` (optionally scoped to `branch`).
    """
    collections_qs = MilkCollection.objects.filter(settlement_period=period)
    loadings_qs = MilkLoading.objects.filter(settlement_period=period)
    if branch is not None:
        collections_qs = collections_qs.filter(
            Q(branch=branch) | Q(farmer__branch=branch) | Q(branch__isnull=True)
        )
        loadings_qs = loadings_qs.filter(Q(branch=branch) | Q(branch__isnull=True))

    # 1. Gross Income from Receiving Companies (Itemized per Processor)
    loaded_litres = _sum(loadings_qs, 'litres_loaded')
    accepted_litres = _sum(loadings_qs, 'litres_accepted')
    sales_revenue = _sum(loadings_qs, 'total_sales_revenue')
    loadings_count = loadings_qs.count()
    transit_loss_litres = _q(loaded_litres - accepted_litres)

    proc_rows = (
        loadings_qs.values('receiving_company_id')
        .annotate(
            dispatches=Count('id'),
            loaded=Sum('litres_loaded'),
            accepted=Sum('litres_accepted'),
            revenue=Sum('total_sales_revenue'),
        )
        .order_by('-revenue')
    )
    companies_bulk = ReceivingCompany.objects.in_bulk([r['receiving_company_id'] for r in proc_rows])
    processor_breakdown = []
    for r in proc_rows:
        comp = companies_bulk.get(r['receiving_company_id'])
        if not comp:
            continue
        p_loaded = _q(r['loaded'])
        p_accepted = _q(r['accepted'])
        p_rev = _q(r['revenue'])
        p_rate = _q(p_rev / p_accepted) if p_accepted > ZERO else _q(comp.default_selling_price_per_litre)
        processor_breakdown.append({
            'company': comp,
            'dispatches': int(r['dispatches'] or 0),
            'loaded_litres': p_loaded,
            'accepted_litres': p_accepted,
            'transit_loss_litres': _q(p_loaded - p_accepted),
            'selling_price_per_litre': p_rate,
            'gross_revenue': p_rev,
        })

    # 2. Payable Amount to Farmers (with Price Tier / Mid-Period Rate Change Breakdown)
    collected_litres = _sum(collections_qs, 'litres_collected')
    rejected_litres = _sum(collections_qs, 'rejected_litres')
    farmer_milk_cost = _sum(collections_qs, 'gross_amount')
    collections_count = collections_qs.count()

    tier_rows = (
        collections_qs.values('unit_price_snapshot')
        .annotate(
            deliveries=Count('id'),
            litres=Sum('litres_collected'),
            gross=Sum('gross_amount'),
        )
        .order_by('unit_price_snapshot')
    )
    farmer_price_tiers = [
        {
            'unit_price': _q(tr['unit_price_snapshot']),
            'deliveries': int(tr['deliveries'] or 0),
            'litres': _q(tr['litres']),
            'gross_payable': _q(tr['gross']),
        }
        for tr in tier_rows
    ]

    # 3. Gross Trading Margin
    gross_margin = _q(sales_revenue - farmer_milk_cost)

    # 4A. Transporter Route Commissions (net of shortage recoveries)
    trn_stl_map = {
        s.transporter_id: s
        for s in TransporterSettlement.objects.filter(settlement_period=period)
    }
    shortage_by_trn = {
        r['transporter_id']: _q(r['shortage_ugx'])
        for r in TransporterCoolerDelivery.objects.filter(settlement_period=period)
        .values('transporter_id')
        .annotate(shortage_ugx=Sum('shortage_value_ugx'))
    }
    routed_rows = (
        collections_qs.filter(transporter__isnull=False)
        .values('transporter_id')
        .annotate(
            litres=Sum('litres_collected'),
            deliveries=Count('id'),
            dist_comm=Sum('transporter_commission_amount'),
        )
        .order_by('transporter_id')
    )
    transporters_bulk = Transporter.objects.in_bulk([r['transporter_id'] for r in routed_rows])

    transporter_commissions = ZERO
    routed_litres_total = ZERO
    transporter_breakdown = []
    for r in routed_rows:
        t_id = r['transporter_id']
        trn = transporters_bulk.get(t_id)
        if not trn:
            continue
        t_litres = _q(r['litres'])
        routed_litres_total += t_litres
        stl_obj = trn_stl_map.get(t_id)
        if stl_obj is not None:
            gross_comm = _q(stl_obj.gross_commission)
            penalties = _q(stl_obj.deductions_or_penalties)
            comm_amount = _q(stl_obj.net_payable)
            source_label = 'Settled'
        else:
            d_comm = _q(r['dist_comm'])
            gross_comm = d_comm if d_comm > ZERO else _q(t_litres * _q(trn.commission_per_litre))
            penalties = min(shortage_by_trn.get(t_id, ZERO), gross_comm)
            comm_amount = _q(max(ZERO, gross_comm - penalties))
            source_label = 'Accrued'
        transporter_commissions += comm_amount
        transporter_breakdown.append({
            'transporter': trn,
            'deliveries': int(r['deliveries'] or 0),
            'litres': t_litres,
            'rate': _q(gross_comm / t_litres) if t_litres > ZERO else _q(trn.commission_per_litre),
            'gross_commission': gross_comm,
            'shortage_deduction': penalties,
            'amount': _q(comm_amount),
            'source': source_label,
        })
    transporter_commissions = _q(transporter_commissions)

    # 4B. Staff Salaries & Wages for the Period
    staff_stl_qs = StaffSalarySettlement.objects.filter(settlement_period=period).select_related('staff_member')
    if branch is not None:
        staff_stl_qs = staff_stl_qs.filter(
            Q(staff_member__branch=branch) | Q(staff_member__branch__isnull=True)
        )
    staff_salaries_expense = ZERO
    staff_breakdown = []
    for s_stl in staff_stl_qs:
        gross_sal = _q(s_stl.base_salary + s_stl.allowances)
        staff_salaries_expense += gross_sal
        staff_breakdown.append({
            'staff_member': s_stl.staff_member,
            'base_salary': _q(s_stl.base_salary),
            'allowances': _q(s_stl.allowances),
            'advance_deducted': _q(s_stl.advance_deducted),
            'net_payable': _q(s_stl.net_payable),
            'gross_salary': gross_sal,
        })
    staff_salaries_expense = _q(staff_salaries_expense)

    # 4C. Centre Operational Expenses for the Period
    expenses_qs = OperationalExpense.objects.filter(
        Q(settlement_period=period)
        | (
            Q(settlement_period__isnull=True)
            & Q(expense_date__gte=period.start_date)
            & Q(expense_date__lte=period.end_date)
        )
    )
    if branch is not None:
        expenses_qs = expenses_qs.filter(Q(branch=branch) | Q(branch__isnull=True))

    operational_expenses = _sum(expenses_qs, 'amount')
    cat_labels = dict(OperationalExpense.CATEGORY_CHOICES)
    expense_breakdown = [
        {
            'category_code': row['category'],
            'category_label': cat_labels.get(row['category'], row['category']),
            'count': row['cnt'],
            'amount': _q(row['total']),
        }
        for row in expenses_qs.values('category')
        .annotate(cnt=Count('id'), total=Sum('amount'))
        .order_by('-total')
    ]

    total_all_expenses = _q(transporter_commissions + staff_salaries_expense + operational_expenses)

    # 5. Net Operating Profit / (Loss)
    net_operating_profit = _q(gross_margin - total_all_expenses)

    # Unit economics (UGX / Litre)
    avg_buying_rate = _q(farmer_milk_cost / collected_litres) if collected_litres > ZERO else ZERO
    avg_selling_rate = _q(sales_revenue / accepted_litres) if accepted_litres > ZERO else ZERO
    denom_litres = accepted_litres if accepted_litres > ZERO else collected_litres
    gross_margin_per_litre = _q(gross_margin / denom_litres) if denom_litres > ZERO else ZERO
    net_profit_per_litre = _q(net_operating_profit / denom_litres) if denom_litres > ZERO else ZERO
    net_margin_pct = (
        _q((net_operating_profit / sales_revenue) * Decimal('100.00'))
        if sales_revenue > ZERO
        else ZERO
    )

    # Cooler Reconciliation & Shrinkage
    reconciliation = PeriodReconciliation.objects.filter(settlement_period=period).first()
    opening_stock_litres = _q(period.opening_cooler_stock_litres)
    expected_closing_litres = (
        _q(reconciliation.expected_closing_stock_litres)
        if reconciliation
        else _q(opening_stock_litres + collected_litres - loaded_litres)
    )
    physical_closing_litres = (
        _q(reconciliation.physical_closing_stock_litres)
        if reconciliation
        else (
            _q(period.closing_cooler_stock_litres)
            if period.closing_cooler_stock_litres is not None
            else expected_closing_litres
        )
    )
    cooler_variance_litres = (
        _q(reconciliation.variance_litres)
        if reconciliation
        else _q(physical_closing_litres - expected_closing_litres)
    )

    farmer_settlements_qs = FarmerSettlement.objects.filter(settlement_period=period)
    farmer_paid_ugx = _sum(farmer_settlements_qs, 'amount_paid')
    farmer_balance_due_ugx = _sum(farmer_settlements_qs, 'balance_payable')

    return {
        'period': period,
        'collections_count': collections_count,
        'collected_litres': collected_litres,
        'rejected_litres': rejected_litres,
        'routed_litres_total': _q(routed_litres_total),
        'loadings_count': loadings_count,
        'loaded_litres': loaded_litres,
        'accepted_litres': accepted_litres,
        'transit_loss_litres': transit_loss_litres,
        'opening_stock_litres': opening_stock_litres,
        'expected_closing_litres': expected_closing_litres,
        'physical_closing_litres': physical_closing_litres,
        'cooler_variance_litres': cooler_variance_litres,
        'reconciliation': reconciliation,
        'sales_revenue': sales_revenue,
        'processor_breakdown': processor_breakdown,
        'farmer_milk_cost': farmer_milk_cost,
        'farmer_price_tiers': farmer_price_tiers,
        'gross_margin': gross_margin,
        'transporter_commissions': transporter_commissions,
        'transporter_breakdown': transporter_breakdown,
        'staff_salaries_expense': staff_salaries_expense,
        'staff_breakdown': staff_breakdown,
        'operational_expenses': operational_expenses,
        'expense_breakdown': expense_breakdown,
        'total_all_expenses': total_all_expenses,
        'net_operating_profit': net_operating_profit,
        'is_profitable': net_operating_profit >= ZERO,
        'avg_buying_rate': avg_buying_rate,
        'avg_selling_rate': avg_selling_rate,
        'gross_margin_per_litre': gross_margin_per_litre,
        'net_profit_per_litre': net_profit_per_litre,
        'net_margin_pct': net_margin_pct,
        'farmer_paid_ugx': farmer_paid_ugx,
        'farmer_balance_due_ugx': farmer_balance_due_ugx,
    }


def _resolve_report_period(request):
    raw = (request.GET.get('period') or '').strip()
    if raw.isdigit():
        found = SettlementPeriod.objects.filter(pk=int(raw)).first()
        if found:
            return found
    today = timezone.localdate()
    return (
        SettlementPeriod.objects.filter(start_date__lte=today, end_date__gte=today).first()
        or SettlementPeriod.objects.order_by('-start_date').first()
    )


@login_required
@require_http_methods(["GET"])
def pnl_report_view(request):
    all_periods = list(SettlementPeriod.objects.order_by('-start_date'))
    selected_period = _resolve_report_period(request)

    branch_raw = (request.GET.get('branch') or '').strip()
    if branch_raw.isdigit():
        selected_branch = Branch.objects.filter(pk=int(branch_raw)).first()
    elif branch_raw == 'ALL':
        selected_branch = None
    else:
        selected_branch = get_active_branch(request)

    pnl = compute_period_pnl(selected_period, branch=selected_branch) if selected_period else None
    all_periods_pnl = [compute_period_pnl(p, branch=selected_branch) for p in all_periods]

    context = {
        'all_periods': all_periods,
        'all_branches': Branch.objects.filter(is_active=True).order_by('branch_code'),
        'selected_branch': selected_branch,
        'selected_period': selected_period,
        'pnl': pnl,
        'all_periods_pnl': all_periods_pnl,
        'printed_at': timezone.localtime(),
    }
    if request.headers.get('HX-Request'):
        return render(request, 'reports/partials/pnl_section.html', context)
    return render(request, 'reports/pnl_report.html', context)


@login_required
@require_http_methods(["GET"])
def pnl_export_csv_view(request, period_pk):
    period = get_object_or_404(SettlementPeriod, pk=period_pk)
    pnl = compute_period_pnl(period)
    period_slug = slugify(period.name) or f"period-{period.pk}"

    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="pnl_{period_slug}.csv"'

    writer = csv.writer(response)
    writer.writerow(['15-Day Period Financial & Mass-Balance Statement', period.name])
    writer.writerow(['Period Window', f"{period.start_date} to {period.end_date}", 'Status', period.get_status_display()])
    writer.writerow([])
    writer.writerow(['PROFIT & LOSS LINE ITEM', 'VOLUME / BASIS', 'AMOUNT (UGX)'])
    writer.writerow(['1. Gross Income from Receiving Companies', f"{pnl['accepted_litres']:.2f} L accepted", f"{pnl['sales_revenue']:.2f}"])
    for pb in pnl['processor_breakdown']:
        writer.writerow([f"   - {pb['company'].company_name}", f"{pb['accepted_litres']:.2f} L @ {pb['selling_price_per_litre']:.2f}/L", f"{pb['gross_revenue']:.2f}"])
    writer.writerow(['2. Less: Payable Amount to Farmers', f"{pnl['collected_litres']:.2f} L collected", f"-{pnl['farmer_milk_cost']:.2f}"])
    writer.writerow(['3. Gross Trading Margin', f"UGX {pnl['gross_margin_per_litre']:.2f}/L", f"{pnl['gross_margin']:.2f}"])
    writer.writerow(['4A. Less: Transporter Route Commissions (Net)', f"{pnl['routed_litres_total']:.2f} L routed", f"-{pnl['transporter_commissions']:.2f}"])
    writer.writerow(['4B. Less: Staff Salaries & Wages', f"{len(pnl['staff_breakdown'])} staff", f"-{pnl['staff_salaries_expense']:.2f}"])
    writer.writerow(['4C. Less: Centre Operational Expenses', f"{len(pnl['expense_breakdown'])} categories", f"-{pnl['operational_expenses']:.2f}"])
    writer.writerow(['5. Net Centre Operating Profit / (Loss)', f"UGX {pnl['net_profit_per_litre']:.2f}/L ({pnl['net_margin_pct']:.2f}%)", f"{pnl['net_operating_profit']:.2f}"])
    writer.writerow([])
    writer.writerow(['VOLUME & SHRINKAGE SUMMARY', 'LITRES'])
    writer.writerow(['Opening Cooler Stock', f"{pnl['opening_stock_litres']:.2f}"])
    writer.writerow(['Total Farmer Milk Collected', f"{pnl['collected_litres']:.2f}"])
    writer.writerow(['Total Tanker Loaded (Dispatched)', f"{pnl['loaded_litres']:.2f}"])
    writer.writerow(['Total Processor Accepted', f"{pnl['accepted_litres']:.2f}"])
    writer.writerow(['Transit Loss (Loaded - Accepted)', f"{pnl['transit_loss_litres']:.2f}"])
    writer.writerow(['Expected Closing Cooler Stock', f"{pnl['expected_closing_litres']:.2f}"])
    writer.writerow(['Physical Dipstick Closing Stock', f"{pnl['physical_closing_litres']:.2f}"])
    writer.writerow(['Cooler Variance (Physical - Expected)', f"{pnl['cooler_variance_litres']:.2f}"])

    return response
