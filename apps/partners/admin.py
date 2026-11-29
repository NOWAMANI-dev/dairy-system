from django.contrib import admin
from .models import Farmer, ReceivingCompany, Transporter


@admin.register(Transporter)
class TransporterAdmin(admin.ModelAdmin):
    list_display = (
        'transporter_code',
        'full_name',
        'phone_number',
        'vehicle_reg_no',
        'route_or_zone',
        'commission_per_litre',
        'is_active',
        'registered_on',
    )
    list_filter = ('is_active', 'route_or_zone', 'registered_on')
    search_fields = ('transporter_code', 'full_name', 'phone_number', 'vehicle_reg_no', 'route_or_zone')
    readonly_fields = ('transporter_code', 'created_at')
    ordering = ('transporter_code',)


@admin.register(Farmer)
class FarmerAdmin(admin.ModelAdmin):
    list_display = (
        'farmer_code',
        'full_name',
        'phone_number',
        'location_village',
        'default_transporter',
        'payment_preference',
        'status',
        'registered_on',
    )
    list_filter = ('status', 'payment_preference', 'default_transporter', 'location_village')
    search_fields = ('farmer_code', 'full_name', 'phone_number', 'location_village')
    readonly_fields = ('farmer_code', 'created_at')
    ordering = ('farmer_code',)


@admin.register(ReceivingCompany)
class ReceivingCompanyAdmin(admin.ModelAdmin):
    list_display = (
        'company_code',
        'company_name',
        'contact_person',
        'phone_number',
        'default_selling_price_per_litre',
        'is_active',
    )
    list_filter = ('is_active',)
    search_fields = ('company_code', 'company_name', 'contact_person', 'phone_number')
    readonly_fields = ('company_code', 'created_at')
    ordering = ('company_code',)

