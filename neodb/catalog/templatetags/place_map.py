from typing import Any

from django import template
from django.utils.formats import number_format

from catalog.models.place_map import (
    PlaceMap,
    dark_style_url,
    map_style_url,
    maplibre_urls,
)

register = template.Library()


@register.inclusion_tag("_place_map.html", takes_context=True)
def place_map(
    context: template.Context, map: PlaceMap | None, manual: bool = False
) -> dict[str, Any]:
    """The "Show map" button of a map, and its points; nothing when maps are
    turned off or there is no point. A ``manual`` map loads only on a press,
    even for a visitor who asked to always show maps."""
    style = map_style_url() if map else ""
    if not map or not style:
        return {"map": None}
    lib, css = maplibre_urls(context.get("cdn_url") or "")
    return {
        "map": map,
        "style": style,
        "style_dark": dark_style_url(style),
        "lib": lib,
        "css": css,
        "manual": manual,
    }


@register.filter
def distance(metres: float | None) -> str:
    if metres is None:
        return ""
    if metres < 995:
        return f"{round(metres / 10) * 10} m"
    km = metres / 1000
    digits = 0 if km >= 10 or round(km, 1).is_integer() else 1
    # number_format cuts off the digits past decimal_pos, so round first
    return f"{number_format(round(km, digits), digits)} km"
