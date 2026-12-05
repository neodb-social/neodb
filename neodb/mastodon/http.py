import functools
import typing

import requests

from common.models import SiteConfig


def _request(method: str, url: str, **kwargs: typing.Any) -> requests.Response:
    # resolved at call time so a runtime SiteConfig change applies at once
    kwargs.setdefault("timeout", SiteConfig.system.mastodon_timeout)
    # is_valid_url vets only the first URL; a redirect could point anywhere,
    # so a 3xx is returned to the caller, which treats it as a failure
    kwargs["allow_redirects"] = False
    return requests.request(method, url, **kwargs)


get = functools.partial(_request, "get")
put = functools.partial(_request, "put")
post = functools.partial(_request, "post")
delete = functools.partial(_request, "delete")
