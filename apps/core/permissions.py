from functools import wraps
from django.contrib.auth.mixins import AccessMixin
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect


ROLE_MANAGER = 'Manager'
ROLE_ACCOUNTANT = 'Accountant'
ROLE_CLERK = 'Collection Clerk'


def get_user_role(user) -> str:
    """
    Returns the primary dairy role label for the user:
    'Manager', 'Accountant', 'Collection Clerk', or 'Staff'.
    """
    if not user or not user.is_authenticated:
        return 'Guest'

    user_groups = set(user.groups.values_list('name', flat=True))
    if ROLE_MANAGER in user_groups or user.is_superuser:
        return ROLE_MANAGER
    if ROLE_ACCOUNTANT in user_groups:
        return ROLE_ACCOUNTANT
    if ROLE_CLERK in user_groups:
        return ROLE_CLERK
    return 'Staff'


def user_has_role(user, allowed_roles) -> bool:
    """
    Checks if `user` belongs to any of the `allowed_roles` groups.
    Superusers automatically satisfy 'Manager' role checks.
    """
    if not user or not user.is_authenticated:
        return False

    if user.is_superuser and ROLE_MANAGER in allowed_roles:
        return True

    user_groups = set(user.groups.values_list('name', flat=True))
    return bool(user_groups.intersection(set(allowed_roles)))


def role_required(allowed_roles):
    """
    Decorator for views that restricts access to users belonging to `allowed_roles`.
    Example: `@role_required(['Manager', 'Accountant'])`
    """
    def decorator(view_func):
        @wraps(view_func)
        def _wrapped_view(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect('core:login')
            if not user_has_role(request.user, allowed_roles):
                raise PermissionDenied(
                    f"Access denied. Required role: {', '.join(allowed_roles)}."
                )
            return view_func(request, *args, **kwargs)
        return _wrapped_view
    return decorator


class RoleRequiredMixin(AccessMixin):
    """
    CBV mixin restricting access to `allowed_roles`.
    """
    allowed_roles = []

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not user_has_role(request.user, self.allowed_roles):
            raise PermissionDenied(
                f"Access denied. Required role: {', '.join(self.allowed_roles)}."
            )
        return super().dispatch(request, *args, **kwargs)

