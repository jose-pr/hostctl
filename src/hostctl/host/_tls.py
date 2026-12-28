"""What `verify=True` trusts on the transports that speak HTTPS through `requests`.

The operating system's trust, checked by the platform's own verifier
(`syshttp.tls`), unless `REQUESTS_CA_BUNDLE` or `CURL_CA_BUNDLE` names a
bundle, which is then the only trust. certifi is never consulted. Each HTTP
library builds its own `requests` session, so the decision is installed on the
adapter that session mounts for `https://`; nothing else in the process is
changed.
"""

from __future__ import annotations

import ssl
import typing

#: The variables `requests` honours, in its order; the first non-empty one wins.
_ENV_BUNDLES = ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")


def _default_context() -> ssl.SSLContext:
    """The context `verify=True` checks with: an environment bundle, else the OS trust.

    A bundle replaces the OS trust rather than adding to it, as it replaces
    certifi in `requests`. No client certificate of the OS store is offered.
    """
    from syshttp import tls

    context = tls.client_context(
        True, bundle_variables=_ENV_BUNDLES, client_certificates=False
    )
    return typing.cast(ssl.SSLContext, context)


def _trust_adapter(
    adapter: typing.Any, context: typing.Optional[ssl.SSLContext] = None
) -> None:
    """Make a `requests` `HTTPAdapter` verify with exactly `context`.

    `context` defaults to `_default_context()`. An adapter already trusted is
    left alone: its open connections, and any authentication bound to them,
    belong to the context they were made with.
    """
    from syshttp import tls

    if getattr(adapter, "_hostctl_trust", None) is not None:
        return
    adapter._hostctl_trust = _default_context() if context is None else context
    tls.trust_adapter(adapter, adapter._hostctl_trust)


def _trust_session(session: typing.Any) -> None:
    """Install `_default_context()` on the adapter `session` mounts for `https://`."""
    _trust_adapter(session.get_adapter("https://"))
