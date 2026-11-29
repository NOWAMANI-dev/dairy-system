"""
WSGI config for Dairy Management System project.
"""
import os
from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

application = get_wsgi_application()

# Auto-initialize schema & RBAC accounts on serverless startup without overwriting business data
if os.environ.get('VERCEL') or os.environ.get('DATABASE_URL') or os.environ.get('POSTGRES_URL'):
    try:
        from django.contrib.auth import get_user_model
        from django.core.management import call_command
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor

        executor = MigrationExecutor(connection)
        targets = executor.loader.graph.leaf_nodes()
        if executor.migration_plan(targets):
            call_command('migrate', interactive=False, verbosity=0)

        User = get_user_model()
        if not User.objects.filter(username='manager').exists():
            call_command('init_dairy_roles', verbosity=0)
    except Exception:
        pass

app = application
