from django import template
from django.utils.html import format_html

register = template.Library()


@register.simple_tag(takes_context=True)
def qs(context, **changes):
    """Current query string with some keys replaced (None/'' removes them). Changing filters resets the page."""
    params = context['request'].GET.copy()
    if 'page' not in changes:
        params.pop('page', None)
    for key, value in changes.items():
        if value in (None, ''):
            params.pop(key, None)
        else:
            params[key] = value
    encoded = params.urlencode()
    return f'?{encoded}' if encoded else '?'


@register.simple_tag(takes_context=True)
def sort_th(context, key, label, extra_class=''):
    """A sortable <th>: click toggles direction; shows the current direction for screen readers too."""
    current, direction = context['sort'], context['direction']
    active = current == key
    next_dir = 'asc' if active and direction == 'desc' else 'desc' if active else context['default_dirs'].get(key, 'asc')
    icon = ('bi-sort-down' if direction == 'desc' else 'bi-sort-up') if active else 'bi-arrow-down-up'
    aria = ('descending' if direction == 'desc' else 'ascending') if active else 'none'
    href = qs(context, sort=key, dir=next_dir)
    return format_html(
        '<th class="{}" aria-sort="{}"><a class="sort-link{}" href="{}">{} <i class="bi {}" aria-hidden="true"></i></a></th>',
        extra_class, aria, ' is-active' if active else '', href, label, icon,
    )
