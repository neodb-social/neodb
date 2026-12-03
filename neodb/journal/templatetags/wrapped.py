from typing import Any

from django import template

from journal.wrapped.record import open_year, reminder
from users.notices import notice_closed

register = template.Library()


@register.inclusion_tag("_wrapped_reminder.html", takes_context=True)
def wrapped_reminder(context: template.Context) -> dict[str, Any]:
    user = context["request"].user
    year = open_year()
    if not year or not user.is_authenticated or notice_closed(user, "wrapped"):
        return {}
    return {"remind": reminder(user.identity, year)}
