"""Native Misskey APIs used by the shared Fediverse account."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from html import escape
from time import sleep
from urllib.parse import quote

import requests
from django.conf import settings
from django.core.exceptions import PermissionDenied, RequestAborted
from django.utils.text import Truncator
from django.utils.translation import gettext as _

from common.models import SiteConfig
from common.validators import is_valid_url
from mastodon.http import post
from takahe.html import FediverseHtmlParser


def misskey_scope(mastodon_scope: str) -> str:
    # Respect the site's configured read/write permissions for Fediverse logins.
    scopes = set(mastodon_scope.split())
    result = ["read:account"]
    for mastodon, misskey in (
        ("read:follows", "read:following"),
        ("read:mutes", "read:mutes"),
        ("read:blocks", "read:blocks"),
        ("write:statuses", "write:notes"),
        ("write:media", "write:drive"),
    ):
        if mastodon in scopes or mastodon.partition(":")[0] in scopes:
            result.append(misskey)
    return " ".join(result)


def _id(record) -> str:
    value = record.get("id") if isinstance(record, dict) else None
    if not isinstance(value, str) or not value:
        raise RequestAborted(_("Misskey returned a record without an ID."))
    return value


@dataclass
class MisskeyClient:
    domain: str
    token: str = field(repr=False)

    def _call(self, endpoint, payload, *, file=None, missing_note_ok=False):
        url = f"https://{self.domain}/api/{endpoint}"
        if not is_valid_url(url):
            raise RequestAborted(_("Invalid instance domain"))
        try:
            headers = {
                "Authorization": f"Bearer {self.token}",
                "User-Agent": settings.NEODB_USER_AGENT,
            }
            if file is None:
                response = post(url, json=payload, headers=headers)
                if response.status_code == 429:
                    delay = response.headers.get("Retry-After", "")
                    if delay.isdecimal() and int(delay) <= 5:
                        # Misskey enforces a one-second minimum between deletes.
                        # Retry only an explicit refusal with a short wait.
                        sleep(int(delay))
                        response = post(url, json=payload, headers=headers)
            else:
                response = post(
                    url, data=payload, files={"file": file}, headers=headers
                )
        except requests.RequestException as exc:
            if endpoint == "notes/create":
                raise self._unknown_create_result() from exc
            raise RequestAborted(
                _("Unable to connect to {domain}.").format(domain=self.domain)
            ) from exc
        if endpoint == "notes/create" and response.status_code >= 500:
            raise self._unknown_create_result()
        if response.status_code == 204:
            return None
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.status_code == 401:
            raise PermissionDenied(_("Please re-authorize your Fediverse account."))
        if 200 <= response.status_code < 300 and body is not None:
            return body
        if endpoint == "notes/create" and 200 <= response.status_code < 300:
            raise self._unknown_create_result()
        error = body.get("error") if isinstance(body, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        if code == "PERMISSION_DENIED":
            raise PermissionDenied(_("Please re-authorize your Fediverse account."))
        if missing_note_ok and code == "NO_SUCH_NOTE":
            return None
        raise RequestAborted(
            f"{self.domain} {endpoint}: HTTP {response.status_code} ({code or 'unexpected response'})"
        )

    def _rows(
        self, endpoint: str, params: dict, *, max_pages: int | None = None
    ) -> Iterator[dict]:
        seen_cursors = set()
        while True:
            rows = self._call(endpoint, {**params, "limit": 100})
            if not isinstance(rows, list) or not all(
                isinstance(row, dict) for row in rows
            ):
                raise RequestAborted(_("Misskey returned an invalid list."))
            yield from rows
            if len(rows) < 100:
                return
            cursor = _id(rows[-1])
            if cursor in seen_cursors:
                raise RequestAborted(_("Misskey returned a repeated page."))
            seen_cursors.add(cursor)
            if max_pages is not None and len(seen_cursors) >= max_pages:
                raise RequestAborted(
                    _("Too many renotes to check for an existing boost.")
                )
            params["untilId"] = cursor

    def relationships(self, uid: str, account_domain: str) -> dict[str, list[str]]:
        scopes = misskey_scope(SiteConfig.system.mastodon_client_scope).split()
        graph = {}
        for field_name, endpoint, key, scope in (
            ("followers", "users/followers", "follower", "read:following"),
            ("following", "users/following", "followee", "read:following"),
            ("mutes", "mute/list", "mutee", "read:mutes"),
            ("blocks", "blocking/list", "blockee", "read:blocks"),
        ):
            handles = []
            graph[field_name] = handles
            if scope not in scopes:
                continue
            params = {"userId": uid} if scope == "read:following" else {}
            for row in self._rows(endpoint, params):
                user = row.get(key)
                if (
                    not isinstance(user, dict)
                    or not isinstance(user.get("username"), str)
                    or not user["username"]
                ):
                    raise RequestAborted(_("Misskey returned an invalid relationship."))
                handles.append(
                    f"{user['username']}@{user.get('host') or account_domain}"
                )
        return graph

    def note_url(self, note_id: str) -> str:
        return f"https://{self.domain}/notes/{quote(note_id, safe='')}"

    def renote(self, url: str, uid: str, public_mode: int = 0) -> None:
        resolved = self._call("ap/show", {"uri": url})
        note = (
            resolved.get("object")
            if isinstance(resolved, dict) and resolved.get("type") == "Note"
            else None
        )
        if not isinstance(note, dict):
            raise RequestAborted(_("Misskey did not resolve the post to a note."))
        note_id = _id(note)
        if url not in (note.get("uri"), note.get("url"), self.note_url(note_id)):
            raise RequestAborted(
                _("{domain} returned a different post.").format(domain=self.domain)
            )
        # Misskey allows multiple renotes. A retried job should leave one share.
        for row in self._rows("notes/renotes", {"noteId": note_id}, max_pages=5):
            if row.get("userId") == uid and not any(
                row.get(k) for k in ("text", "cw", "fileIds", "poll", "replyId")
            ):
                return
        self._create_note(
            {
                "renoteId": note_id,
                "visibility": "home" if public_mode == 1 else "public",
                "localOnly": public_mode == 4,
            }
        )

    def _unknown_create_result(self):
        return RequestAborted(
            _(
                "Misskey may have published the note. Check your account on {domain} before retrying."
            ).format(domain=self.domain)
        )

    def _create_note(self, payload: dict) -> dict:
        body = self._call("notes/create", payload)
        note = body.get("createdNote") if isinstance(body, dict) else None
        try:
            note_id = _id(note)
        except RequestAborted as exc:
            raise self._unknown_create_result() from exc
        return {"id": note_id, "url": self.note_url(note_id)}

    def delete_note(self, note_id: str) -> None:
        self._call("notes/delete", {"noteId": note_id}, missing_note_ok=True)

    def publish(
        self,
        text,
        visibility,
        *,
        reply_id,
        cw,
        sensitive,
        attachments,
        local_only,
    ):
        audience = {
            "public": "public",
            "unlisted": "home",
            "private": "followers",
            "direct": "specified",
        }[visibility]
        payload = {
            "text": text or None,
            "visibility": audience,
            "localOnly": local_only,
        }
        if cw:
            payload["cw"] = Truncator(cw).chars(100)
        if reply_id:
            payload["replyId"] = reply_id
        if audience == "specified":
            # Misskey requires recipient IDs independently of mentions in the text.
            plain_text = " ".join(text.splitlines())
            mentions = FediverseHtmlParser(
                escape(plain_text), find_mentions=True
            ).mentions
            recipients = []
            for handle in sorted({mention.rstrip(".") for mention in mentions}):
                username, _, host = handle.partition("@")
                if not username:
                    continue
                user = self._call(
                    "users/show", {"username": username, "host": host or None}
                )
                recipients.append(_id(user))
            payload["visibleUserIds"] = list(dict.fromkeys(recipients))
        if attachments:
            file_ids = []
            for attachment in attachments:
                uploaded = self._call(
                    "drive/files/create",
                    {"isSensitive": "true" if sensitive else "false"},
                    file=attachment,
                )
                file_ids.append(_id(uploaded))
            payload["fileIds"] = file_ids
        return self._create_note(payload)
