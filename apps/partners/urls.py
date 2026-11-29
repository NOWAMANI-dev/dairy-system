from django.urls import path
from . import views

app_name = 'partners'

urlpatterns = [
    # Farmers Directory & Passbook Profile
    path('farmers/', views.farmer_list_view, name='farmer_list'),
    path('farmers/save/', views.farmer_save_view, name='farmer_create'),
    path('farmers/<int:pk>/save/', views.farmer_save_view, name='farmer_update'),
    path('farmers/<int:pk>/edit/', views.farmer_edit_form_view, name='farmer_edit'),
    path('farmers/<int:pk>/status/', views.farmer_status_toggle_view, name='farmer_status_toggle'),
    path('farmers/<int:pk>/', views.farmer_detail_view, name='farmer_detail'),

    # Transporters Management & Distance Commission Tiers
    path('transporters/', views.transporter_list_view, name='transporter_list'),
    path('transporters/save/', views.transporter_save_view, name='transporter_create'),
    path('transporters/<int:pk>/save/', views.transporter_save_view, name='transporter_update'),
    path('transporters/<int:pk>/edit/', views.transporter_edit_form_view, name='transporter_edit'),
    path('transporters/<int:pk>/assign-farmer/', views.transporter_assign_farmer_view, name='transporter_assign_farmer'),
    path('transporters/route-tiers/save/', views.route_tier_save_view, name='route_tier_create'),

    # Receiving Companies (Bulk Milk Buyers / Processors)
    path('companies/', views.company_list_view, name='company_list'),
    path('companies/save/', views.company_save_view, name='company_create'),
    path('companies/<int:pk>/save/', views.company_save_view, name='company_update'),
    path('companies/<int:pk>/edit/', views.company_edit_form_view, name='company_edit'),
]

