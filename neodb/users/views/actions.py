import json

from django.contrib.auth.decorators import login_required
from django.core.exceptions import BadRequest
from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _

from common.config import *
from common.models import int_
from common.utils import (
    AuthedHttpRequest,
    HTTPResponseHXRedirect,
    target_identity_required,
)
from takahe.utils import Takahe

from ..models import APIdentity
from ..notices import NOTICES, close_notice
from .account import *
from .data import *
from common.validators import get_safe_referer_url


def query_identity(request, handle):
    from catalog.search import get_actor_fetch_lock

    try:
        i = APIdentity.get_by_handle(handle)
        return redirect(i.url)
    except APIdentity.DoesNotExist:
        if len(handle.split("@")) == 3:
            # Each miss makes Takahe send a signed request to whichever domain
            # the caller names, so this shares the per-user / anonymous fetch
            # slot with catalog fetches. Without a slot, show the busy page
            # instead of queueing the request.
            if not get_actor_fetch_lock(request.user):
                return render(request, "users/fetch_identity_pending.html", {})
            Takahe.fetch_remote_identity(handle)
            return render(
                request, "users/fetch_identity_pending.html", {"handle": handle}
            )
        else:
            raise Http404(_("User not found"))


def fetch_refresh(request):
    handle = request.GET.get("handle", "")
    try:
        i = APIdentity.get_by_handle(handle)
        return HTTPResponseHXRedirect(i.url)
    except Exception:
        retry = int_(request.GET.get("retry")) + 1
        if retry > 10:
            return render(request, "users/fetch_identity_failed.html")
        else:
            return render(
                request,
                "users/fetch_identity_refresh.html",
                {"handle": handle, "retry": retry, "delay": retry * 2},
            )


def _render_relationship(request: AuthedHttpRequest, identity: APIdentity):
    """The sidebar swaps the whole action row; a compact caller such as the
    article header only holds the follow icon and asks for that alone."""
    if request.GET.get("compact"):
        return render(
            request,
            "users/_follow_action.html",
            context={"identity": identity, "compact": True},
        )
    return render(request, "users/profile_actions.html", context={"identity": identity})


@login_required
@target_identity_required
@require_http_methods(["POST"])
def follow(request: AuthedHttpRequest, user_name):
    request.user.identity.follow(request.target_identity)
    return _render_relationship(request, request.target_identity)


@login_required
@target_identity_required
@require_http_methods(["POST"])
def unfollow(request: AuthedHttpRequest, user_name):
    request.user.identity.unfollow(request.target_identity)
    return _render_relationship(request, request.target_identity)


@login_required
@target_identity_required
@require_http_methods(["POST"])
def mute(request: AuthedHttpRequest, user_name):
    request.user.identity.mute(request.target_identity)
    return _render_relationship(request, request.target_identity)


@login_required
@target_identity_required
@require_http_methods(["POST"])
def unmute(request: AuthedHttpRequest, user_name):
    request.user.identity.unmute(request.target_identity)
    return _render_relationship(request, request.target_identity)


@login_required
@target_identity_required
@require_http_methods(["POST"])
def block(request: AuthedHttpRequest, user_name):
    request.user.identity.block(request.target_identity)
    return _render_relationship(request, request.target_identity)


@login_required
@require_http_methods(["POST"])
def unblock(request: AuthedHttpRequest, user_name):
    try:
        target = APIdentity.get_by_handle(user_name)
    except APIdentity.DoesNotExist:
        raise Http404(_("User not found"))
    target_user = target.user
    if target_user and not target_user.is_active:
        raise Http404(_("User no longer exists"))
    request.user.identity.unblock(target)
    return _render_relationship(request, target)


@login_required
@target_identity_required
@require_http_methods(["POST"])
def accept_follow_request(request: AuthedHttpRequest, user_name):
    request.user.identity.accept_follow_request(request.target_identity)
    return _render_relationship(request, request.target_identity)


@login_required
@target_identity_required
@require_http_methods(["POST"])
def reject_follow_request(request: AuthedHttpRequest, user_name):
    request.user.identity.reject_follow_request(request.target_identity)
    return _render_relationship(request, request.target_identity)


@login_required
@require_http_methods(["POST"])
def set_layout(request: AuthedHttpRequest):
    layout = json.loads(request.POST.get("layout", "{}"))
    if request.POST.get("name") == "profile":
        request.user.preference.profile_layout = layout
        request.user.preference.save(update_fields=["profile_layout"])
        return redirect(request.user.url)
    elif request.POST.get("name") == "discover":
        request.user.preference.discover_layout = layout
        request.user.preference.save(update_fields=["discover_layout"])
        return redirect(reverse("catalog:discover"))
    raise BadRequest(_("Invalid parameter"))


@login_required
@require_http_methods(["POST"])
def mark_announcements_read(request: AuthedHttpRequest):
    Takahe.mark_announcements_seen(request.user)
    referer = get_safe_referer_url(request)
    return HttpResponseRedirect(referer)


@login_required
@require_http_methods(["POST"])
def close_notice_view(request: AuthedHttpRequest, notice: str):
    if notice not in NOTICES:
        raise Http404
    close_notice(request.user, notice)
    # empty, for the htmx swap that removes the notice
    return HttpResponse()


def announcements(request):
    return render(
        request,
        "users/announcements.html",
        {"announcements": Takahe.get_announcements()},
    )
