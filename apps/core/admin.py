from django.contrib import admin
from .models import PurchasePriceSchedule, SettlementPeriod


@admin.register(PurchasePriceSchedule)
class PurchasePriceScheduleAdmin(admin.ModelAdmin):
    list_display = (
        'price_per_litre',
        'effective_from',
        'effective_to',
        'notes',
        'created_by',
        'created_at',
    )
    list_filter = ('effective_from', 'effective_to')
    search_fields = ('notes',)
    readonly_fields = ('created_at',)
    ordering = ('-effective_from',)

    def save_model(self, request, obj, form, change):
        if not obj.pk and not obj.created_by:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)


@admin.register(SettlementPeriod)
class SettlementPeriodAdmin(admin.ModelAdmin):
    list_display = (
        'name',
        'start_date',
        'end_date',
        'status',
        'opening_cooler_stock_litres',
        'closing_cooler_stock_litres',
        'is_editable_display',
        'locked_by',
        'locked_at',
    )
    list_filter = ('status', 'start_date')
    search_fields = ('name',)
    readonly_fields = ('created_at', 'locked_at')
    ordering = ('-start_date',)

    @admin.display(boolean=True, description='Editable?')
    def is_editable_display(self, obj):
        return obj.is_editable
