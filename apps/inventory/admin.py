from django.contrib import admin
from .models import MilkCollection, MilkLoading, PeriodReconciliation


@admin.register(MilkCollection)
class MilkCollectionAdmin(admin.ModelAdmin):
    list_display = (
        'collection_no',
        'collection_date',
        'shift',
        'farmer',
        'transporter',
        'litres_collected',
        'unit_price_snapshot',
        'gross_amount',
        'settlement_period',
    )
    list_filter = ('shift', 'collection_date', 'settlement_period', 'transporter')
    search_fields = ('collection_no', 'farmer__farmer_code', 'farmer__full_name')
    readonly_fields = ('collection_no', 'price_schedule', 'unit_price_snapshot', 'gross_amount', 'created_at')


@admin.register(MilkLoading)
class MilkLoadingAdmin(admin.ModelAdmin):
    list_display = (
        'loading_no',
        'loading_date',
        'receiving_company',
        'vehicle_reg_no',
        'litres_loaded',
        'litres_accepted',
        'selling_price_per_litre',
        'total_sales_revenue',
        'settlement_period',
    )
    list_filter = ('loading_date', 'receiving_company', 'settlement_period')
    search_fields = ('loading_no', 'vehicle_reg_no', 'company_attendant', 'receiving_company__company_name')
    readonly_fields = ('loading_no', 'total_sales_revenue', 'created_at')


@admin.register(PeriodReconciliation)
class PeriodReconciliationAdmin(admin.ModelAdmin):
    list_display = (
        'settlement_period',
        'opening_stock_litres',
        'total_collected_litres',
        'total_loaded_litres',
        'expected_closing_stock_litres',
        'physical_closing_stock_litres',
        'variance_litres',
        'variance_cause',
        'status',
        'updated_at',
    )
    list_filter = ('status', 'variance_cause')
    readonly_fields = (
        'opening_stock_litres',
        'total_collected_litres',
        'total_loaded_litres',
        'expected_closing_stock_litres',
        'variance_litres',
        'status',
        'updated_at',
    )

