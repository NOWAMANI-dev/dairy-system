"""
URL configuration for Dairy Management System project.
"""
from django.conf import settings
from django.contrib import admin
from django.urls import include, path, re_path
from django.views.static import serve

urlpatterns = [
    path('admin/', admin.site.urls),
    path('partners/', include('apps.partners.urls', namespace='partners')),
    path('inventory/', include('apps.inventory.urls', namespace='inventory')),
    path('finance/', include('apps.finance.urls', namespace='finance')),
    path('reports/', include('apps.reports.urls', namespace='reports')),
    path('', include('apps.core.urls', namespace='core')),
    re_path(r'^media/(?P<path>.*)$', serve, {'document_root': settings.MEDIA_ROOT}),
]
