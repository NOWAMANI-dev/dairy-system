from django.urls import path
from . import views

app_name = 'core'

urlpatterns = [
    path('', views.dashboard_view, name='dashboard'),
    path('login/', views.DairyLoginView.as_view(), name='login'),
    path('logout/', views.DairyLogoutView.as_view(), name='logout'),
    # HTMX / Form endpoints for PurchasePriceSchedule
    path('prices/save/', views.create_or_update_price_schedule, name='price_create'),
    path('prices/<int:pk>/save/', views.create_or_update_price_schedule, name='price_update'),
    path('prices/<int:pk>/edit/', views.edit_price_schedule_form, name='price_edit'),
    path('prices/lookup/', views.check_price_for_date_view, name='price_lookup'),
    # HTMX / Form endpoints for SettlementPeriod & Multi-Branch Switcher / Management
    path('periods/create/', views.create_settlement_period, name='period_create'),
    path('periods/<int:pk>/transition/', views.transition_settlement_period, name='period_transition'),
    path('branches/', views.branch_list_view, name='branch_list'),
    path('branches/switch/', views.switch_branch_view, name='switch_branch'),
    path('branches/create/', views.create_branch_view, name='branch_create'),
    path('branches/<int:pk>/save/', views.branch_save_view, name='branch_save'),
    path('branches/<int:pk>/toggle/', views.branch_toggle_view, name='branch_toggle'),
    path('system/clear-data/', views.clear_all_data_view, name='clear_all_data'),
]

