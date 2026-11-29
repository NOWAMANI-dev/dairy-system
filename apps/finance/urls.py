from django.urls import path

from . import views

app_name = 'finance'

urlpatterns = [
    path('advances/', views.advance_list_view, name='advance_list'),
    path('advances/issue/', views.advance_create_view, name='advance_create'),
    path('advances/farmer-coverage/', views.advance_farmer_coverage_view, name='advance_farmer_coverage'),
    path('advances/<int:pk>/repay/', views.advance_repay_view, name='advance_repay'),
    path('advances-payments-tracker/', views.advances_payments_tracker_view, name='advances_payments_tracker'),
    path('advances-payments-tracker/export-csv/', views.advances_payments_tracker_csv_view, name='advances_payments_tracker_csv'),
    path('settlements/', views.settlement_list_view, name='settlement_list'),
    path('settlements/period/<int:period_pk>/generate/', views.settlement_generate_view, name='settlement_generate'),
    path('settlements/period/<int:period_pk>/batch-pricing/', views.settlement_batch_pricing_view, name='settlement_batch_pricing'),
    path('settlements/<int:period_pk>/bulk-pay/', views.settlement_bulk_pay_view, name='settlement_bulk_pay'),
    path('settlements/<int:period_pk>/export-csv/', views.settlement_export_csv_view, name='settlement_export_csv'),
    path('settlements/<int:period_pk>/payslips/print-all/', views.settlement_print_all_payslips_view, name='settlement_print_all_payslips'),
    path('settlements/<int:pk>/pay/', views.settlement_pay_view, name='settlement_pay'),
    path('settlements/<int:pk>/payslip/', views.settlement_payslip_view, name='settlement_payslip'),
    path('transporter-settlements/', views.transporter_settlement_list_view, name='transporter_settlement_list'),
    path('transporter-settlements/period/<int:period_pk>/generate/', views.transporter_settlement_generate_view, name='transporter_settlement_generate'),
    path('transporter-settlements/<int:pk>/pay/', views.transporter_settlement_pay_view, name='transporter_settlement_pay'),
    path('staff-payroll/', views.staff_payroll_view, name='staff_payroll'),
    path('staff/create/', views.staff_member_create_view, name='staff_member_create'),
    path('staff/advances/issue/', views.staff_advance_create_view, name='staff_advance_create'),
    path('staff/period/<int:period_pk>/generate/', views.staff_salary_generate_view, name='staff_salary_generate'),
    path('staff/salaries/<int:pk>/pay/', views.staff_salary_pay_view, name='staff_salary_pay'),
    path('expenses/', views.expense_list_view, name='expense_list'),
    path('expenses/create/', views.expense_create_view, name='expense_create'),
]

