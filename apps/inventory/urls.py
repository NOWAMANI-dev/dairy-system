from django.urls import path
from . import views

app_name = 'inventory'

urlpatterns = [
    path('collections/', views.collection_list_view, name='collection_list'),
    path('collections/create/', views.collection_create_view, name='collection_create'),
    path('collections/rate-banner/', views.collection_rate_banner_view, name='collection_rate_banner'),
    path('collections/<int:pk>/edit/', views.collection_update_view, name='collection_update'),
    path('collections/<int:pk>/delete/', views.collection_delete_view, name='collection_delete'),
    path('collections/<int:pk>/receipt/', views.collection_receipt_view, name='collection_receipt'),
    path('loadings/', views.loading_list_view, name='loading_list'),
    path('loadings/create/', views.loading_create_view, name='loading_create'),
    path('loadings/<int:pk>/update-acceptance/', views.loading_update_acceptance_view, name='loading_update_acceptance'),
    path('loadings/period/<int:period_pk>/apply-selling-price/', views.loading_apply_period_selling_price_view, name='loading_apply_selling_price'),
    path('reconciliation/', views.reconciliation_detail_view, name='reconciliation_detail'),
    path('reconciliation/<int:period_pk>/save/', views.reconciliation_save_view, name='reconciliation_save'),
    path('transporter-deliveries/create/', views.transporter_delivery_create_view, name='transporter_delivery_create'),
]
