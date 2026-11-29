import re
from django.apps import AppConfig

_TAG_NORMALIZE_RE = re.compile(r'(\{%[\s\S]*?%\}|\{\{[\s\S]*?\}\})')
_IF_TAG_RE = re.compile(r'^\{%\s*(if|elif)\b')
_OP_SPACE_RE = re.compile(r'\s*(==|!=|<=|>=|<|>)\s*')
_WS_RE = re.compile(r'\s+')


def _normalize_template_tag(match):
    tag = _WS_RE.sub(' ', match.group(0))
    if _IF_TAG_RE.match(tag):
        tag = _OP_SPACE_RE.sub(r' \1 ', tag)
        tag = _WS_RE.sub(' ', tag)
    return tag


def _patch_django_template_lexer():
    from django.template import base as tpl_base

    if getattr(tpl_base.Lexer, '_dairy_patched', False):
        return

    orig_init = tpl_base.Lexer.__init__

    def _patched_lexer_init(self, template_string):
        if isinstance(template_string, str) and ('{%' in template_string or '{{' in template_string):
            template_string = _TAG_NORMALIZE_RE.sub(_normalize_template_tag, template_string)
        orig_init(self, template_string)

    tpl_base.Lexer.__init__ = _patched_lexer_init
    tpl_base.Lexer._dairy_patched = True


class CoreConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.core'
    verbose_name = 'Core & Period Configuration'

    def ready(self):
        _patch_django_template_lexer()
