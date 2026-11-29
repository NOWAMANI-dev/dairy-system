from django.urls import path

from . import views

app_name = 'reports'

urlpatterns = [
    path('', views.pnl_report_view, name='pnl_report'),
    path('period/<int:period_pk>/export-csv/', views.pnl_export_csv_view, name='pnl_export_csv'),
]

