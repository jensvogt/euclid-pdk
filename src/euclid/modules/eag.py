"""EAG - euclid's API gateway: the paths it publishes, and the ports it publishes them on.

One object, :class:`EuclidEag`, built from a session that has already logged in::

    eag = Euclid.for_server(url).login("jens", "secret").eag()

    eag.create_route("orders", "/api/orders", application_id="order-service")
    eag.create_module_route("login", "/euclid/login", "eam", "login")

A route publishes a path prefix and says where everything beneath it goes: to an application euclid
runs, or to one action of a euclid module. It is one or the other, never both and never neither -
those are reached in entirely different ways, and a route that named both would leave which one wins
up to the proxy.

An upload route is the third kind, and goes nowhere: it is the endpoint itself, and writes the
request body into a bucket - :meth:`EuclidEag.create_upload_route`. It is how something outside
euclid hands over a file with nothing but HTTP, without an SDK and without a credential to ESM.

Module routes are the way in for something outside euclid that needs euclid itself - a browser that
has to log in before it can call anything. Without one, a front end would talk to the API gateway for
the application and to euclid's own gateway for its credentials: two ports, two origins, and CORS
between them.

Every action here is administrator-only, server-side. :attr:`~euclid.EuclidSession.is_admin` says
whether the logged-in user is one, though the server enforces it regardless.
"""

from __future__ import annotations

from typing import Any, Iterable

from ..dto.eag import AllowedSources, ListListenersResult, Route
from ..match import PREFIX, with_match
from .base import ModuleClient

__all__ = ["EuclidEag", "TARGET", "NO_AUTH", "EUCLID_AUTH", "BASIC_AUTH", "HTTP", "HTTPS",
           "PROXY", "UPLOAD", "DEFAULT_UPLOAD_PART_SIZE",
           "MAX_ROUTE_TIMEOUT", "GATEWAY_DEFAULT_TIMEOUT"]

TARGET = "eag"

#: The longest a route may wait for its target, in seconds - one hour. Past that a request is a job
#: rather than a request: it ties up a connection to the caller and one to the instance for the
#: whole of it, and is better started asynchronously and polled for.
MAX_ROUTE_TIMEOUT = 3600

#: What a route's timeout of zero means - the gateway's own configured default, followed as that
#: changes rather than frozen at whatever it says today.
GATEWAY_DEFAULT_TIMEOUT = 0

#: Proxied as it arrives: whatever the application requires, it enforces itself.
NO_AUTH = "NONE"
#: A euclid credential is required and verified before anything is forwarded - whatever euclid's own
#: gateway accepts, which is a bearer token, an RFC 9421 signature or SigV4.
EUCLID_AUTH = "EUCLID"
#: HTTP Basic against a euclid user's password, for the callers a euclid credential does not suit: a
#: browser, which prompts when it is answered with ``WWW-Authenticate``, and a script with nothing
#: but curl.
BASIC_AUTH = "BASIC"

#: What a route does with a request: forward it to an application or module...
PROXY = "PROXY"
#: ...or write its body into a bucket.
UPLOAD = "UPLOAD"

#: How many bytes of an upload route's body go to ESM per part, unless the route says otherwise.
DEFAULT_UPLOAD_PART_SIZE = 5 * 1024 * 1024

#: What a listener speaks, as :class:`~euclid.dto.eag.Listener` reports it.
HTTP = "http"
HTTPS = "https"


class EuclidEag(ModuleClient):
    """EAG's operations, on the credentials of the session that created it.

    Built by :meth:`euclid.EuclidSession.eag` rather than directly, so that it shares that
    session's identity, namespace and connection settings - and follows them as they change.
    """

    target = TARGET

    # -- routes ------------------------------------------------------------------------------

    def create_route(self, route_id: str, path: str, application_id: str = "",
                     module_target: str = "", module_action: str = "",
                     methods: Iterable[str] = (), authentication: str = NO_AUTH,
                     active: bool = True, namespace: str = "", region: str = "",
                     timeout: int = GATEWAY_DEFAULT_TIMEOUT,
                     allowed_sources: str | Iterable[str] = ()) -> Route:
        """Publishes a path, and sends everything beneath it to an application or to a module.

        Refused with HTTP 409 if the route ID is taken, or if another route already answers for this
        path and one of these methods. An application that does not exist is refused with 404 rather
        than becoming a route that answers 503 for every request - which looks like an application
        that is down rather than one that was never deployed.

        :param route_id: the name to manage this route under, unique within the account and the
            namespace it is published in - two namespaces may each have an "orders" route.
        :param path: the path prefix to publish, which has to start with ``/``.
        :param timeout: how long to wait for this route's target, in seconds, up to
            :data:`MAX_ROUTE_TIMEOUT`. :data:`GATEWAY_DEFAULT_TIMEOUT` follows the gateway's own
            setting as that changes. The server refuses a value out of range rather than clamping
            it - a route cut off sooner than its author was told is worse than a refused create.
        :raises ValueError: if the timeout is outside that range.
        :param application_id: the application requests are sent to, which has to exist already.
        :param module_target: the euclid module to reach instead, e.g. ``"eam"`` - see
            :meth:`create_module_route`, which is this with the pair spelled out.
        :param module_action: the one action that module answers for on this route.
        :param methods: the HTTP methods this route answers for; none means every method.
        :param authentication: :data:`NO_AUTH`, :data:`EUCLID_AUTH` or :data:`BASIC_AUTH`.
        :param active: whether the gateway serves it from the start.
        :param namespace: the namespace requests carried by this route act in. Left empty, the
            session's own - which is almost always what is meant, and nameable because it is not
            always: a route published for one namespace should not act in another just because an
            administrator of the first happened to configure it.
        :param region: likewise, defaulting to the session's.
        :param allowed_sources: the networks it may be called from - ``"10.0.0.0/8"``, or a single
            address. None means anywhere. Checked before authentication, so a leaked credential is
            useless from elsewhere, and against the connection's own address rather than an
            ``X-Forwarded-For`` header: behind another proxy, that proxy is what has to be listed.
        :raises ValueError: if neither an application nor a module was named, or both were. The
            server refuses that too; this just says so before the round trip.
        """
        if bool(application_id) == bool(module_target):
            raise ValueError("name either an application_id or a module_target, not both and not neither")
        if not 0 <= timeout <= MAX_ROUTE_TIMEOUT:
            raise ValueError(f"timeout must be between 0 and {MAX_ROUTE_TIMEOUT} seconds, "
                             "0 being the gateway's default")
        if module_target and not module_action:
            raise ValueError("module_action is required when a module_target is named")

        payload: dict[str, Any] = {
            "routeId": route_id, "path": path, "methods": list(methods),
            "authentication": authentication, "active": active}
        # Only when the caller named one: the server reads an empty string as the empty namespace
        # rather than as "unspecified", so sending one would scope the route to nothing.
        if application_id:
            payload["applicationId"] = application_id
        if module_target:
            payload["moduleTarget"] = module_target
            payload["moduleAction"] = module_action
        if namespace:
            payload["namespace"] = namespace
        if region:
            payload["region"] = region
        if timeout:
            payload["timeout"] = timeout
        if sources := _sources(allowed_sources):
            payload["allowedSources"] = sources
        return Route.from_json(self._call("create-route", payload))

    def create_module_route(self, route_id: str, path: str, module_target: str, module_action: str,
                            methods: Iterable[str] = (), authentication: str = NO_AUTH,
                            active: bool = True, namespace: str = "", region: str = "",
                            timeout: int = GATEWAY_DEFAULT_TIMEOUT,
                            allowed_sources: str | Iterable[str] = ()) -> Route:
        """Publishes a path that reaches one action of a euclid module rather than an application.

        The same call as :meth:`create_route` with the module pair required rather than optional,
        because that pair is what makes a module route: a target with no action gives the gateway
        nothing to dispatch on, and would answer 400 for every request the route ever carries.
        """
        return self.create_route(route_id, path, module_target=module_target,
                                 module_action=module_action, methods=methods,
                                 authentication=authentication, active=active,
                                 namespace=namespace, region=region, timeout=timeout,
                                 allowed_sources=allowed_sources)

    def create_upload_route(self, route_id: str, path: str, bucket_ern: str,
                            authentication: str = EUCLID_AUTH, key_prefix: str = "",
                            max_bytes: int = 0, part_size: int = DEFAULT_UPLOAD_PART_SIZE,
                            content_types: Iterable[str] = (), methods: Iterable[str] = (),
                            active: bool = True, namespace: str = "", region: str = "",
                            timeout: int = GATEWAY_DEFAULT_TIMEOUT,
                            allowed_sources: str | Iterable[str] = ()) -> Route:
        """Publishes a path whose request bodies are written into a bucket, as objects.

        No application or module behind it: the route is the endpoint. The body streams into ESM in
        parts of ``part_size`` as it arrives, so a large upload is never held in memory whole.

        :param bucket_ern: the bucket written to, which has to exist - refused with HTTP 404
            otherwise, before anybody has sent a whole upload to a route with nowhere to put it.
        :param authentication: :data:`EUCLID_AUTH` or :data:`BASIC_AUTH`. Never :data:`NO_AUTH`:
            that would be a public write endpoint into somebody's bucket, and the server refuses it
            rather than defaulting to it.
        :param key_prefix: the prefix every key is confined to; empty for the whole bucket.
        :param max_bytes: the largest body accepted, in bytes; 0 for no limit.
        :param content_types: the content types accepted; none for any.
        :param allowed_sources: the networks it may be called from - see :meth:`create_route`.
        :raises ValueError: for :data:`NO_AUTH`, a part size that is not positive, a negative
            ``max_bytes`` or a timeout out of range - each refused by the server too.
        """
        if authentication == NO_AUTH:
            raise ValueError("an upload route must authenticate: use EUCLID_AUTH or BASIC_AUTH")
        if part_size <= 0:
            raise ValueError("part_size must be greater than zero")
        if max_bytes < 0:
            raise ValueError("max_bytes cannot be negative; 0 means no limit")
        if not 0 <= timeout <= MAX_ROUTE_TIMEOUT:
            raise ValueError(f"timeout must be between 0 and {MAX_ROUTE_TIMEOUT} seconds, "
                             "0 being the gateway's default")
        payload: dict[str, Any] = {
            "routeId": route_id, "path": path, "type": UPLOAD, "bucket": bucket_ern,
            "keyPrefix": key_prefix, "maxBytes": max_bytes, "partSize": part_size,
            "contentTypes": list(content_types), "methods": list(methods),
            "authentication": authentication, "active": active}
        if namespace:
            payload["namespace"] = namespace
        if region:
            payload["region"] = region
        if timeout:
            payload["timeout"] = timeout
        if sources := _sources(allowed_sources):
            payload["allowedSources"] = sources
        return Route.from_json(self._call("create-route", payload))

    def update_route(self, route_id: str, path: str | None = None, application_id: str | None = None,
                     module_target: str | None = None, module_action: str | None = None,
                     methods: Iterable[str] | None = None, authentication: str | None = None,
                     active: bool | None = None, namespace: str | None = None,
                     region: str | None = None, timeout: int | None = None, *,
                     type: str | None = None, bucket_ern: str | None = None,
                     key_prefix: str | None = None, max_bytes: int | None = None,
                     part_size: int | None = None,
                     content_types: Iterable[str] | None = None,
                     allowed_sources: str | Iterable[str] | None = None) -> Route:
        """Changes a route that already exists. Only what this names changes.

        The distinction the server draws is between a field being sent and not being sent, rather
        than between its values - so leaving ``path`` as None leaves the stored path alone. Moving a
        route to an application clears its module target and the other way round, since leaving both
        set would make which one wins depend on the proxy.

        ``timeout`` is sent even as zero, because there zero is the instruction to go back to the
        gateway's default rather than "nothing to say".

        ``allowed_sources`` replaces the whole list, and an empty one opens the route to every
        address - :meth:`add_allowed_sources` and :meth:`remove_allowed_sources` change part of it.

        The other keyword-only fields are an upload route's - see :meth:`create_upload_route`. ``type``
        turns one kind of route into the other. The server judges the route the change produces
        rather than each field on its own, so a route turned into an upload route has to end up
        with a bucket and an authentication, and lose its application or module, in the same call.
        """
        return Route.from_json(self._call("update-route", self._route_changes(
            {"routeId": route_id}, path, application_id, module_target, module_action, methods,
            authentication, active, namespace, region, timeout, type, bucket_ern, key_prefix,
            max_bytes, part_size, content_types, allowed_sources)))

    def copy_route(self, route_id: str, new_route_id: str = "", path: str | None = None,
                   application_id: str | None = None, module_target: str | None = None,
                   module_action: str | None = None, methods: Iterable[str] | None = None,
                   authentication: str | None = None, active: bool | None = None,
                   namespace: str | None = None, region: str | None = None,
                   timeout: int | None = None, *, type: str | None = None,
                   bucket_ern: str | None = None, key_prefix: str | None = None,
                   max_bytes: int | None = None, part_size: int | None = None,
                   content_types: Iterable[str] | None = None,
                   allowed_sources: str | Iterable[str] | None = None) -> Route:
        """A new route made from an existing one, with the fields named here changed.

        For a route that differs from another in one or two settings - the same path for another
        namespace, another method on the same backend - without restating the rest, and without the
        copy mistyping one of them. The changes are applied exactly as :meth:`update_route` applies
        them, and held to the same rules.

        :param new_route_id: the copy's name. Empty keeps the source's, which works only together
            with another ``namespace``: a route ID is unique within a namespace, so a copy into the
            same one with the same name is refused with HTTP 409.
        """
        payload: dict[str, Any] = {"routeId": route_id}
        if new_route_id:
            payload["newRouteId"] = new_route_id
        return Route.from_json(self._call("copy-route", self._route_changes(
            payload, path, application_id, module_target, module_action, methods, authentication,
            active, namespace, region, timeout, type, bucket_ern, key_prefix, max_bytes, part_size,
            content_types, allowed_sources)))

    def rename_route(self, route_id: str, new_route_id: str) -> Route:
        """Gives a route another name, and nothing else.

        Path, backend, authentication, state and namespace stay as they are, and so does what the
        gateway serves: the change is one write, so its next refresh sees the route under the new
        name and never twice or not at all. The ERN moves with the name, since it is made from it.

        Refused with HTTP 409 when the new name is taken, and when the route is declared by an
        application's ``euclid/`` folder - EAP finds it there by name, so it is renamed there and
        the application applied, rather than here.
        """
        if not new_route_id:
            raise ValueError("new_route_id is required")
        if new_route_id == route_id:
            raise ValueError("new_route_id is the route's current name")
        return Route.from_json(self._call("rename-route", {"routeId": route_id, "newRouteId": new_route_id}))

    @staticmethod
    def _route_changes(payload: dict[str, Any], path: str | None, application_id: str | None,
                       module_target: str | None, module_action: str | None,
                       methods: Iterable[str] | None, authentication: str | None,
                       active: bool | None, namespace: str | None, region: str | None,
                       timeout: int | None, type: str | None, bucket_ern: str | None,
                       key_prefix: str | None, max_bytes: int | None, part_size: int | None,
                       content_types: Iterable[str] | None,
                       allowed_sources: str | Iterable[str] | None) -> dict[str, Any]:
        """The fields an update or a copy names, each sent only when it was given."""
        if timeout is not None and not 0 <= timeout <= MAX_ROUTE_TIMEOUT:
            raise ValueError(f"timeout must be between 0 and {MAX_ROUTE_TIMEOUT} seconds, "
                             "0 being the gateway's default")
        if path is not None:
            payload["path"] = path
        if application_id is not None:
            payload["applicationId"] = application_id
        if module_target is not None:
            payload["moduleTarget"] = module_target
        if module_action is not None:
            payload["moduleAction"] = module_action
        if methods is not None:
            payload["methods"] = list(methods)
        if authentication is not None:
            payload["authentication"] = authentication
        if active is not None:
            payload["active"] = active
        if namespace is not None:
            payload["namespace"] = namespace
        if region is not None:
            payload["region"] = region
        if timeout is not None:
            payload["timeout"] = timeout
        if type is not None:
            payload["type"] = type
        if bucket_ern is not None:
            payload["bucket"] = bucket_ern
        if key_prefix is not None:
            payload["keyPrefix"] = key_prefix
        if max_bytes is not None:
            payload["maxBytes"] = max_bytes
        if part_size is not None:
            payload["partSize"] = part_size
        if content_types is not None:
            payload["contentTypes"] = list(content_types)
        if allowed_sources is not None:
            payload["allowedSources"] = _sources(allowed_sources)
        return payload

    def set_route_active(self, route_id: str, active: bool) -> Route:
        """Takes a route out of service, or puts it back, without changing anything else about it.

        This is how something stops being exposed in a hurry: the route stays exactly as it was and
        comes back the same when it is reactivated, which deleting and recreating it would not
        guarantee.
        """
        return self.update_route(route_id, active=active)

    def list_routes(self, path_prefix: str = "", match_type: str = PREFIX) -> list[Route]:
        """The routes whose *route ID* starts with a prefix. An empty prefix lists them all.

        :param path_prefix: the text route IDs are matched against. Not the path, whatever the
            name says: the server matched paths once and no longer does, and the parameter keeps
            its name for the callers that pass it by keyword.
        :param match_type: how it is matched - :data:`~euclid.match.PREFIX`,
            :data:`~euclid.match.ENDS_WITH`, :data:`~euclid.match.CONTAINS` or
            :data:`~euclid.match.REGEX`. See :mod:`euclid.match`.
        """
        routes = self._call("list-routes", with_match({"prefix": path_prefix}, match_type)).get("routes")
        return [Route.from_json(route) for route in routes] if isinstance(routes, list) else []

    def count_routes(self, prefix: str = "", match_type: str = PREFIX) -> int:
        """How many routes :meth:`list_routes` would answer with, without sending them.

        :param match_type: how ``prefix`` is matched - see :meth:`list_routes`.
        """
        return self._number("get-route-count", with_match({"prefix": prefix}, match_type), "count")

    def get_route(self, route_id: str) -> Route:
        """One route, by its ID."""
        return Route.from_json(self._call("get-route", {"routeId": route_id}))

    def delete_route(self, route_id: str) -> None:
        """Deletes a route, which stops the gateway serving its path.

        Deleting is not how something is taken out of service temporarily - see
        :meth:`set_route_active`, which leaves the route as it was so it returns exactly the same.
        """
        self._call("delete-route", {"routeId": route_id})

    # -- allowed sources ---------------------------------------------------------------------

    def list_allowed_sources(self, route_id: str) -> AllowedSources:
        """The networks a route may be called from. An empty list is a route open to everybody."""
        return AllowedSources.from_json(self._call("list-allowed-sources", {"routeId": route_id}))

    def add_allowed_sources(self, route_id: str, sources: str | Iterable[str]) -> AllowedSources:
        """Lets further networks call a route, leaving the ones it lists alone.

        **The first one added to an open route closes it to every other address.** One already
        listed is not an error, and is left out of the result's ``added``. An entry that is not an
        address or a CIDR range is refused with HTTP 400, and nothing is added.

        :param sources: one address or range, or several.
        :raises ValueError: if none is named.
        """
        return AllowedSources.from_json(self._call("add-allowed-source", {
            "routeId": route_id, "sources": _named_sources(sources)}))

    def remove_allowed_sources(self, route_id: str, sources: str | Iterable[str],
                               open_route: bool = False) -> AllowedSources:
        """Stops networks calling a route: all of those named, or none if one is not listed, which
        is refused with HTTP 404.

        :param open_route: allows the last one to be removed. That opens the route to every
            address rather than closing it, so without this it is refused with HTTP 409.
        :raises ValueError: if none is named.
        """
        return AllowedSources.from_json(self._call("remove-allowed-source", {
            "routeId": route_id, "sources": _named_sources(sources), "open": open_route}))

    # -- listeners ---------------------------------------------------------------------------

    def list_listeners(self) -> ListListenersResult:
        """The ports the gateway was configured to answer on, and whether it is answering.

        A listener whose port was taken, or whose certificate could not be loaded, is still listed -
        it is the one somebody is looking for - and
        :attr:`~euclid.dto.eag.ListListenersResult.serving` is what says whether anything is bound.
        For an HTTPS listener the certificate comes with it, including whether euclid minted it
        itself.
        """
        return ListListenersResult.from_json(self._call("list-listeners"))

    # -- monitoring --------------------------------------------------------------------------

    def metrics(self) -> dict[str, Any]:
        """EAG's own metrics, as the server collects them. Returned unparsed - the shape belongs to
        the monitoring module rather than to EAG."""
        return self._call("get-metrics")


def _sources(sources: str | Iterable[str]) -> list[str]:
    """One network or several, as a list. A lone string is one network, not its characters."""
    return [sources] if isinstance(sources, str) else list(sources)


def _named_sources(sources: str | Iterable[str]) -> list[str]:
    named = [source for source in _sources(sources) if source]
    if not named:
        raise ValueError("name at least one address or CIDR range")
    return named
