from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from apps.core.context_processors import get_active_branch
from apps.core.permissions import (
    ROLE_ACCOUNTANT,
    ROLE_CLERK,
    ROLE_MANAGER,
    role_required,
)
from .forms import FarmerForm, ReceivingCompanyForm, RouteCommissionTierForm, TransporterForm
from .models import Farmer, ReceivingCompany, RouteCommissionTier, Transporter


def _get_filtered_farmers(request):
    """
    Filters Farmer queryset based on query parameters:
    - q: searches farmer_code, full_name, phone_number, location_village
    - status: ACTIVE, SUSPENDED, INACTIVE
    - transporter: transporter ID or 'SELF' for self-delivering
    - active branch in session (when switched to a specific branch)
    """
    qs = Farmer.objects.select_related('default_transporter', 'branch', 'route_tier').all()
    active_branch = get_active_branch(request)
    if active_branch is not None:
        qs = qs.filter(branch=active_branch)
    q = request.GET.get('q', '').strip()
    status_filter = request.GET.get('status', '').strip()
    transporter_filter = request.GET.get('transporter', '').strip()

    if q:
        qs = qs.filter(
            Q(farmer_code__icontains=q)
            | Q(full_name__icontains=q)
            | Q(phone_number__icontains=q)
            | Q(location_village__icontains=q)
        )

    if status_filter:
        qs = qs.filter(status=status_filter)

    if transporter_filter == 'SELF':
        qs = qs.filter(default_transporter__isnull=True)
    elif transporter_filter.isdigit():
        qs = qs.filter(default_transporter_id=int(transporter_filter))

    return qs, q, status_filter, transporter_filter


def _get_farmer_page_context(request, farmer_form=None, editing_farmer=None):
    active_branch = get_active_branch(request)
    all_farmers = Farmer.objects.filter(branch=active_branch) if active_branch is not None else Farmer.objects.all()
    farmers, q, status_filter, transporter_filter = _get_filtered_farmers(request)
    trn_qs = Transporter.objects.filter(is_active=True)
    if active_branch is not None:
        trn_qs = trn_qs.filter(branch=active_branch)

    return {
        'farmers': farmers,
        'total_farmers_count': all_farmers.count(),
        'active_farmers_count': all_farmers.filter(status=Farmer.STATUS_ACTIVE).count(),
        'transporter_assigned_count': all_farmers.filter(default_transporter__isnull=False).count(),
        'self_delivering_count': all_farmers.filter(default_transporter__isnull=True).count(),
        'transporters': trn_qs,
        'all_transporters': Transporter.objects.filter(branch=active_branch) if active_branch is not None else Transporter.objects.all(),
        'q': q,
        'status_filter': status_filter,
        'transporter_filter': transporter_filter,
        'farmer_form': farmer_form or FarmerForm(initial={'branch': active_branch}),
        'editing_farmer': editing_farmer,
        'active_branch': active_branch,
    }


@login_required
def farmer_list_view(request):
    """
    Module 1: Farmers Directory & Live HTMX Search (/partners/farmers/).
    If triggered by HTMX search/filter (`HX-Target == 'farmer-table-body'`),
    returns only the table rows partial.
    """
    context = _get_farmer_page_context(request)
    if request.headers.get('HX-Request') and request.headers.get('HX-Target') == 'farmer-table-body':
        return render(request, 'partners/partials/farmer_table_rows.html', context)
    return render(request, 'partners/farmer_list.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_CLERK])
@require_http_methods(["POST"])
def farmer_save_view(request, pk=None):
    """
    HTMX/standard endpoint to Register New Farmer or Edit Farmer (Manager & Collection Clerk).
    """
    instance = get_object_or_404(Farmer, pk=pk) if pk else None
    form = FarmerForm(request.POST, instance=instance)
    active_branch = get_active_branch(request)

    if form.is_valid():
        try:
            farmer = form.save(commit=False)
            if farmer.branch_id is None and active_branch is not None:
                farmer.branch = active_branch
            farmer.save()
            action_word = "updated" if instance else "registered"
            messages.success(
                request,
                f"Farmer {farmer.farmer_code} ({farmer.full_name}) {action_word} successfully."
            )
            form = FarmerForm()
            instance = None
        except ValidationError as exc:
            for err in exc.messages:
                form.add_error(None, err)
            messages.error(request, "Could not save farmer due to validation error.")
    else:
        messages.error(request, "Please correct the highlighted errors in the Farmer form.")

    context = _get_farmer_page_context(request, farmer_form=form, editing_farmer=instance)
    if request.headers.get('HX-Request'):
        return render(request, 'partners/partials/farmer_section.html', context)
    return render(request, 'partners/farmer_list.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_CLERK])
@require_http_methods(["GET"])
def farmer_edit_form_view(request, pk):
    """Loads an existing Farmer into the HTMX form for editing."""
    instance = get_object_or_404(Farmer, pk=pk)
    form = FarmerForm(instance=instance)
    context = _get_farmer_page_context(request, farmer_form=form, editing_farmer=instance)
    if request.headers.get('HX-Request'):
        return render(request, 'partners/partials/farmer_section.html', context)
    return render(request, 'partners/farmer_list.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_CLERK])
@require_http_methods(["POST"])
def farmer_status_toggle_view(request, pk):
    """Quick HTMX status toggle for a Farmer (ACTIVE / SUSPENDED / INACTIVE)."""
    farmer = get_object_or_404(Farmer, pk=pk)
    new_status = request.POST.get('status', '').strip().upper()
    valid_statuses = dict(Farmer.STATUS_CHOICES).keys()

    if new_status in valid_statuses:
        farmer.status = new_status
        farmer.save()
        messages.success(
            request,
            f"Updated status for {farmer.farmer_code} ({farmer.full_name}) to {farmer.get_status_display()}."
        )
    else:
        messages.error(request, "Invalid farmer status selected.")

    context = _get_farmer_page_context(request)
    if request.headers.get('HX-Request'):
        return render(request, 'partners/partials/farmer_section.html', context)
    return redirect('partners:farmer_list')


@login_required
def farmer_detail_view(request, pk):
    """
    Farmer Profile & Printable Passbook Card (/partners/farmers/<int:pk>/).
    Displays real total litres collected, gross milk earnings, and recent deliveries
    for the active SettlementPeriod.
    """
    from decimal import Decimal
    from django.db.models import Sum
    from apps.core.models import SettlementPeriod
    from apps.finance.models import FarmerAdvance, FarmerSettlement
    from apps.inventory.models import MilkCollection

    farmer = get_object_or_404(Farmer.objects.select_related('default_transporter'), pk=pk)
    active_period = (
        SettlementPeriod.objects.filter(
            status__in=[SettlementPeriod.STATUS_OPEN, SettlementPeriod.STATUS_RECONCILING]
        )
        .order_by('-start_date')
        .first()
    ) or SettlementPeriod.objects.first()

    farmer_collections_qs = MilkCollection.objects.filter(farmer=farmer).select_related(
        'settlement_period', 'transporter'
    )
    if active_period:
        period_collections = farmer_collections_qs.filter(settlement_period=active_period)
    else:
        period_collections = farmer_collections_qs

    period_litres = (
        period_collections.aggregate(total=Sum('litres_collected')).get('total')
        or Decimal('0.00')
    ).quantize(Decimal('0.01'))
    period_gross_ugx = (
        period_collections.aggregate(total=Sum('gross_amount')).get('total')
        or Decimal('0.00')
    ).quantize(Decimal('0.01'))

    farmer_advances = FarmerAdvance.objects.filter(farmer=farmer).order_by('-issue_date', '-advance_no')
    outstanding_advance_balance = (
        farmer_advances.aggregate(total=Sum('outstanding_balance')).get('total')
        or Decimal('0.00')
    ).quantize(Decimal('0.01'))
    settlement_history = (
        FarmerSettlement.objects.filter(farmer=farmer)
        .select_related('settlement_period')
        .order_by('-settlement_period__start_date')[:15]
    )

    return render(
        request,
        'partners/farmer_detail.html',
        {
            'farmer': farmer,
            'active_period': active_period,
            'period_litres': period_litres,
            'period_gross_ugx': period_gross_ugx,
            'recent_collections': period_collections[:25],
            'outstanding_advance_balance': outstanding_advance_balance,
            'recent_advances': farmer_advances[:10],
            'settlement_history': settlement_history,
        },
    )


# ---------------------------------------------------------------------------
# Transporters Management (/partners/transporters/)
# ---------------------------------------------------------------------------

def _get_transporter_context(request=None, transporter_form=None, editing_transporter=None, route_tier_form=None):
    active_branch = get_active_branch(request) if request is not None else None
    transporters = Transporter.objects.select_related('branch').annotate(
        farmer_count=Count('assigned_farmers')
    ).prefetch_related('assigned_farmers', 'route_tiers')
    all_farmers = Farmer.objects.select_related('default_transporter', 'route_tier').all()
    route_tiers = RouteCommissionTier.objects.select_related('transporter', 'branch').all()
    if active_branch is not None:
        transporters = transporters.filter(branch=active_branch)
        all_farmers = all_farmers.filter(branch=active_branch)
        route_tiers = route_tiers.filter(branch=active_branch)

    return {
        'transporters': transporters,
        'all_farmers': all_farmers,
        'route_tiers': route_tiers,
        'transporter_form': transporter_form or TransporterForm(initial={'branch': active_branch}),
        'route_tier_form': route_tier_form or RouteCommissionTierForm(initial={'branch': active_branch}),
        'editing_transporter': editing_transporter,
        'active_branch': active_branch,
    }


@login_required
def transporter_list_view(request):
    context = _get_transporter_context(request)
    return render(request, 'partners/transporter_list.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_ACCOUNTANT])
@require_http_methods(["POST"])
def transporter_save_view(request, pk=None):
    instance = get_object_or_404(Transporter, pk=pk) if pk else None
    form = TransporterForm(request.POST, instance=instance)
    active_branch = get_active_branch(request)

    if form.is_valid():
        try:
            transporter = form.save(commit=False)
            if transporter.branch_id is None and active_branch is not None:
                transporter.branch = active_branch
            transporter.save()
            action_word = "updated" if instance else "created"
            messages.success(
                request,
                f"Transporter {transporter.transporter_code} ({transporter.full_name}) {action_word} successfully."
            )
            form = TransporterForm(initial={'branch': active_branch})
            instance = None
        except ValidationError as exc:
            for err in exc.messages:
                form.add_error(None, err)
            messages.error(request, "Could not save transporter due to validation error.")
    else:
        messages.error(request, "Please correct the highlighted errors in the Transporter form.")

    context = _get_transporter_context(request, transporter_form=form, editing_transporter=instance)
    if request.headers.get('HX-Request'):
        return render(request, 'partners/partials/transporter_section.html', context)
    return render(request, 'partners/transporter_list.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_ACCOUNTANT])
@require_http_methods(["GET"])
def transporter_edit_form_view(request, pk):
    instance = get_object_or_404(Transporter, pk=pk)
    form = TransporterForm(instance=instance)
    context = _get_transporter_context(request, transporter_form=form, editing_transporter=instance)
    if request.headers.get('HX-Request'):
        return render(request, 'partners/partials/transporter_section.html', context)
    return render(request, 'partners/transporter_list.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_ACCOUNTANT])
@require_http_methods(["POST"])
def transporter_assign_farmer_view(request, pk):
    """
    Assign or unassign a farmer to/from a Transporter via HTMX.
    """
    transporter = get_object_or_404(Transporter, pk=pk)
    farmer_id = request.POST.get('farmer_id', '').strip()
    action = request.POST.get('action', 'assign').strip()

    if not farmer_id.isdigit():
        messages.error(request, "Please select a valid farmer.")
    else:
        farmer = get_object_or_404(Farmer, pk=int(farmer_id))
        try:
            if action == 'unassign':
                farmer.default_transporter = None
                farmer.save()
                messages.success(
                    request,
                    f"Unassigned {farmer.farmer_code} ({farmer.full_name}) from {transporter.transporter_code}."
                )
            else:
                farmer.default_transporter = transporter
                farmer.save()
                messages.success(
                    request,
                    f"Assigned {farmer.farmer_code} ({farmer.full_name}) to {transporter.transporter_code} ({transporter.full_name})."
                )
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))

    context = _get_transporter_context()
    if request.headers.get('HX-Request'):
        return render(request, 'partners/partials/transporter_section.html', context)
    return redirect('partners:transporter_list')


@login_required
@role_required([ROLE_MANAGER, ROLE_ACCOUNTANT])
@require_http_methods(["POST"])
def route_tier_save_view(request):
    """Creates a new Distance-Based RouteCommissionTier (RTE-XXXX) via HTMX."""
    form = RouteCommissionTierForm(request.POST)
    if form.is_valid():
        try:
            tier = form.save()
            messages.success(
                request,
                f"Created distance commission tier {tier.tier_code} ({tier.route_name} — "
                f"{tier.distance_km} km @ UGX {tier.commission_per_litre:,.0f}/L).",
            )
            form = RouteCommissionTierForm()
        except ValidationError as exc:
            for err in exc.messages:
                form.add_error(None, err)
            messages.error(request, "Could not save route commission tier due to validation error.")
    else:
        messages.error(request, "Please correct the highlighted errors in the Distance Tier form.")

    context = _get_transporter_context(route_tier_form=form)
    if request.headers.get('HX-Request'):
        return render(request, 'partners/partials/transporter_section.html', context)
    return redirect('partners:transporter_list')


# ---------------------------------------------------------------------------
# Receiving Companies (/partners/companies/)
# ---------------------------------------------------------------------------

def _get_company_context(company_form=None, editing_company=None):
    return {
        'companies': ReceivingCompany.objects.all(),
        'company_form': company_form or ReceivingCompanyForm(),
        'editing_company': editing_company,
    }


@login_required
def company_list_view(request):
    context = _get_company_context()
    return render(request, 'partners/company_list.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_ACCOUNTANT])
@require_http_methods(["POST"])
def company_save_view(request, pk=None):
    instance = get_object_or_404(ReceivingCompany, pk=pk) if pk else None
    form = ReceivingCompanyForm(request.POST, instance=instance)

    if form.is_valid():
        try:
            company = form.save()
            action_word = "updated" if instance else "added"
            messages.success(
                request,
                f"Receiving Company {company.company_code} ({company.company_name}) {action_word} successfully."
            )
            form = ReceivingCompanyForm()
            instance = None
        except ValidationError as exc:
            for err in exc.messages:
                form.add_error(None, err)
            messages.error(request, "Could not save receiving company due to validation error.")
    else:
        messages.error(request, "Please correct the highlighted errors in the Receiving Company form.")

    context = _get_company_context(company_form=form, editing_company=instance)
    if request.headers.get('HX-Request'):
        return render(request, 'partners/partials/company_section.html', context)
    return render(request, 'partners/company_list.html', context)


@login_required
@role_required([ROLE_MANAGER, ROLE_ACCOUNTANT])
@require_http_methods(["GET"])
def company_edit_form_view(request, pk):
    instance = get_object_or_404(ReceivingCompany, pk=pk)
    form = ReceivingCompanyForm(instance=instance)
    context = _get_company_context(company_form=form, editing_company=instance)
    if request.headers.get('HX-Request'):
        return render(request, 'partners/partials/company_section.html', context)
    return render(request, 'partners/company_list.html', context)

