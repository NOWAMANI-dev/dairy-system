from django.contrib import admin

from .models import (
    AdvanceRepayment,
    FarmerAdvance,
    FarmerPayment,
    FarmerSettlement,
    OperationalExpense,
    TransporterSettlement,
)


class AdvanceRepaymentInline(admin.TabularInline):
    model = AdvanceRepayment
    fk_name = 'advance'
    extra = 0
    readonly_fields = ('repayment_no', 'settlement', 'repayment_date', 'amount_repaid',
                       'repayment_method', 'reference_no', 'recorded_by')
    can_delete = False


class FarmerPaymentInline(admin.TabularInline):
    model = FarmerPayment
    extra = 0
    readonly_fields = ('payment_no', 'payment_date', 'amount_paid', 'payment_method',
                       'transaction_reference', 'paid_by')
    can_delete = False


@admin.register(FarmerAdvance)
class FarmerAdvanceAdmin(admin.ModelAdmin):
    list_display = ('advance_no', 'farmer', 'issue_date', 'principal_amount', 'amount_recovered',
                    'outstanding_balance', 'payment_method', 'status')
    list_filter = ('status', 'payment_method', 'issue_date')
    search_fields = ('advance_no', 'farmer__farmer_code', 'farmer__full_name', 'reference_no')
    readonly_fields = ('advance_no', 'amount_recovered', 'outstanding_balance', 'status', 'created_at')
    inlines = [AdvanceRepaymentInline]


@admin.register(AdvanceRepayment)
class AdvanceRepaymentAdmin(admin.ModelAdmin):
    list_display = ('repayment_no', 'advance', 'repayment_date', 'amount_repaid', 'repayment_method', 'settlement')
    list_filter = ('repayment_method', 'repayment_date')
    search_fields = ('repayment_no', 'advance__advance_no', 'advance__farmer__full_name', 'reference_no')
    readonly_fields = ('repayment_no', 'created_at')


@admin.register(FarmerSettlement)
class FarmerSettlementAdmin(admin.ModelAdmin):
    list_display = ('settlement_no', 'farmer', 'settlement_period', 'total_litres', 'gross_milk_earnings',
                    'advance_deducted', 'net_payable', 'amount_paid', 'balance_payable', 'payment_status')
    list_filter = ('payment_status', 'settlement_period')
    search_fields = ('settlement_no', 'farmer__farmer_code', 'farmer__full_name')
    readonly_fields = ('settlement_no', 'net_payable', 'amount_paid', 'balance_payable',
                       'payment_status', 'created_at')
    inlines = [FarmerPaymentInline]


@admin.register(FarmerPayment)
class FarmerPaymentAdmin(admin.ModelAdmin):
    list_display = ('payment_no', 'settlement', 'payment_date', 'amount_paid', 'payment_method', 'transaction_reference')
    list_filter = ('payment_method', 'payment_date')
    search_fields = ('payment_no', 'settlement__settlement_no', 'settlement__farmer__full_name', 'transaction_reference')
    readonly_fields = ('payment_no', 'created_at')


@admin.register(TransporterSettlement)
class TransporterSettlementAdmin(admin.ModelAdmin):
    list_display = (
        'settlement_no',
        'transporter',
        'settlement_period',
        'total_deliveries_count',
        'total_litres_transported',
        'commission_per_litre_snapshot',
        'gross_commission',
        'deductions_or_penalties',
        'net_payable',
        'amount_paid',
        'balance_payable',
        'payment_status',
    )
    list_filter = ('payment_status', 'settlement_period')
    search_fields = ('settlement_no', 'transporter__transporter_code', 'transporter__full_name')
    readonly_fields = ('settlement_no', 'net_payable', 'balance_payable', 'payment_status', 'created_at')


@admin.register(OperationalExpense)
class OperationalExpenseAdmin(admin.ModelAdmin):
    list_display = (
        'expense_no',
        'expense_date',
        'category',
        'description',
        'amount',
        'payment_method',
        'settlement_period',
        'recorded_by',
    )
    list_filter = ('category', 'payment_method', 'settlement_period', 'expense_date')
    search_fields = ('expense_no', 'description', 'reference_no')
    readonly_fields = ('expense_no', 'created_at')


