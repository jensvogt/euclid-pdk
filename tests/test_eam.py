"""Login and EAM operations, end to end against a fake euclid server.

These are the tests that would catch a client that signs one thing and sends another: the gateway
verifies every signed request with the same rules euclid's ``HttpActionServer`` applies, so a
mismatch between the Host header a signature covers and the one that goes on the wire fails here
rather than in production.
"""

from __future__ import annotations

import base64
import json
import time

import pytest

from euclid import AUTH_BEARER, AUTH_SIGNATURE, Euclid, EuclidAuthenticationError, EuclidServiceError
from euclid import credentials
from euclid.auth import SigningScheme

ACCESS_KEY_ID = "AKIAEXAMPLE"
SECRET = "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"


def token(expires_in: int = 3600) -> str:
    def segment(payload: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")

    return f"{segment({'alg': 'HS256'})}.{segment({'exp': int(time.time()) + expires_in})}.sig"


def login_response(the_token: str, *, with_key: bool = True) -> dict:
    return {
        "metadata": {"region": "eu-central-1", "accountId": "000000000000", "user": "jens"},
        "token": the_token,
        "accessKeyId": ACCESS_KEY_ID if with_key else "",
        "secretAccessKey": SECRET if with_key else "",
        "createdAt": "2026-09-08T10:00:00Z",
        "isAdmin": True,
    }


def prepared(gateway, *, with_key: bool = True, the_token: str | None = None):
    """A gateway that answers login and knows the credentials that login hands out."""
    the_token = the_token or token()
    gateway.answer("eam", "login", login_response(the_token, with_key=with_key))
    gateway.tokens[the_token] = "jens"
    if with_key:
        gateway.access_keys[ACCESS_KEY_ID] = (SECRET, "jens")
    return gateway


# -- login -----------------------------------------------------------------------------------


def test_login_sends_one_identifier_and_returns_a_session(gateway):
    prepared(gateway)

    session = Euclid.for_server(gateway.base_url).access().credentials("jens", "secret").login()

    assert gateway.last().json() == {"userId": "jens", "password": "secret", "email": ""}
    assert gateway.last().headers["x-euclid-target"] == "eam"
    assert gateway.last().headers["x-euclid-action"] == "login"
    assert (session.user_id, session.account_id, session.region) == ("jens", "000000000000", "eu-central-1")
    assert session.access_key_id == ACCESS_KEY_ID
    assert session.is_admin
    session.close()


def test_login_by_email_sends_the_email_instead(gateway):
    """The server resolves by user ID first, so sending both would silently ignore the email."""
    prepared(gateway)

    session = Euclid.for_server(gateway.base_url).access().email("jens@example.com").password("s").login()

    assert gateway.last().json() == {"userId": "", "password": "s", "email": "jens@example.com"}
    session.close()


def test_login_is_unauthenticated(gateway):
    """It has to be: it is where the credentials come from."""
    prepared(gateway)

    Euclid.for_server(gateway.base_url).login("jens", "secret").close()

    assert "authorization" not in gateway.last().headers
    assert "signature" not in gateway.last().headers


def test_a_refused_login_raises_with_the_server_reason(gateway):
    gateway.answer("eam", "login", {"error": "Invalid password"}, status=401)

    with pytest.raises(EuclidAuthenticationError) as raised:
        Euclid.for_server(gateway.base_url).login("jens", "wrong")

    assert raised.value.status == 401
    assert raised.value.reason == "Invalid password"


def test_login_without_credentials_says_so_before_any_request(gateway):
    with pytest.raises(ValueError, match="username or email"):
        Euclid.for_server(gateway.base_url).access().login()
    with pytest.raises(ValueError, match="password"):
        Euclid.for_server(gateway.base_url).access().username("jens").login()
    assert gateway.requests == []


# -- the credentials cache -------------------------------------------------------------------


def test_a_login_is_cached_and_reused(gateway, isolated_credentials):
    prepared(gateway)
    server = Euclid.for_server(gateway.base_url)

    server.access().credentials("jens", "secret").login().close()
    assert len(gateway.requests) == 1

    # No second login request: the cached token is still valid, so there is nothing to ask.
    second = server.access().login()
    assert len(gateway.requests) == 1
    assert second.user_id == "jens"
    assert second.access_key_id == ACCESS_KEY_ID
    second.close()

    assert json.loads(isolated_credentials.read_text())["baseUrl"] == gateway.base_url


def test_an_expired_cached_token_is_not_reused(gateway):
    prepared(gateway, the_token=token(expires_in=3600))
    server = Euclid.for_server(gateway.base_url)
    server.access().credentials("jens", "secret").login().close()

    credentials.save(credentials.CachedCredentials(token=token(expires_in=-10),
                                                   base_url=gateway.base_url))

    server.access().credentials("jens", "secret").login().close()
    assert len(gateway.requests) == 2


def test_a_cache_for_another_server_is_not_reused(gateway):
    prepared(gateway)
    credentials.save(credentials.CachedCredentials(token=token(), base_url="https://elsewhere.example.com"))

    Euclid.for_server(gateway.base_url).login("jens", "secret").close()
    assert len(gateway.requests) == 1


def test_use_cache_false_neither_reads_nor_writes(gateway, isolated_credentials):
    prepared(gateway)
    server = Euclid.for_server(gateway.base_url)

    server.access().credentials("jens", "secret").use_cache(False).login().close()
    assert not isolated_credentials.exists()

    server.access().credentials("jens", "secret").use_cache(False).login().close()
    assert len(gateway.requests) == 2


# -- authentication of session calls ----------------------------------------------------------


def test_session_calls_are_signed_with_sigv4_by_default(gateway):
    prepared(gateway)
    gateway.answer("eam", "list-users", {"users": [], "total": 0})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        session.list_users()

    request = gateway.last()
    assert request.auth == "sigv4"
    assert request.subject == "jens"
    assert "authorization" in request.headers and request.headers["authorization"].startswith("AWS4-HMAC-SHA256 ")


def test_session_calls_can_be_signed_with_rfc_9421(gateway):
    prepared(gateway)
    gateway.answer("eam", "list-users", {"users": [], "total": 0})

    session = (Euclid.for_server(gateway.base_url).access().credentials("jens", "secret")
               .signing_scheme(SigningScheme.RFC9421).login())
    with session:
        session.list_users()

    request = gateway.last()
    assert request.auth == "rfc9421"
    assert request.subject == "jens"
    # The two schemes do not collide: this one leaves Authorization alone.
    assert "authorization" not in request.headers
    assert "signature-input" in request.headers and "content-digest" in request.headers


def test_a_session_without_an_access_key_falls_back_to_the_bearer_token(gateway):
    """A login that returns no key still has to be able to make calls."""
    prepared(gateway, with_key=False)
    gateway.answer("eam", "list-users", {"users": [], "total": 0})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        session.list_users()

    assert gateway.last().auth == "bearer"


def test_bearer_can_be_asked_for_even_when_a_key_is_available(gateway):
    prepared(gateway)
    gateway.answer("eam", "list-users", {"users": [], "total": 0})

    session = Euclid.for_server(gateway.base_url).login("jens", "secret", auth=AUTH_BEARER)
    with session:
        session.list_users()

    assert gateway.last().auth == "bearer"


def test_asking_for_signatures_without_a_key_fails_loudly(gateway):
    """Rather than quietly sending a token, which is not what the caller asked for."""
    prepared(gateway, with_key=False)
    gateway.answer("eam", "list-users", {"users": [], "total": 0})

    session = Euclid.for_server(gateway.base_url).login("jens", "secret", auth=AUTH_SIGNATURE)
    with session, pytest.raises(ValueError, match="no access key"):
        session.list_users()


def test_a_tampered_body_is_rejected_by_the_server(gateway):
    """Proof the signature covers the body: re-sending a signed request with a different body
    must not authenticate, or none of the rest of this means anything."""
    prepared(gateway)
    gateway.answer("eam", "list-users", {"users": [], "total": 0})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        session.list_users()
    signed = gateway.last()

    import http.client
    from urllib.parse import urlsplit

    parts = urlsplit(gateway.base_url)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
    body = b'{"prefix":"pwned","pageSize":10,"pageIndex":0,"sortColumn":"userId","sortDirection":"asc"}'
    headers = {name: value for name, value in signed.headers.items() if name != "content-length"}
    connection.request("POST", "/", body=body, headers=headers)
    assert connection.getresponse().status == 403
    connection.close()


# -- operations ------------------------------------------------------------------------------


def test_list_users_parses_the_response(gateway):
    prepared(gateway)
    gateway.answer("eam", "list-users", {"total": 2, "users": [
        {"userId": "jens", "ern": "ern:eam:user/jens", "email": "jens@example.com",
         "accountId": "000000000000", "region": "eu-central-1", "created": "2026-01-01",
         "accountGrants": [{"accountId": "000000000000", "namespaces": ["development"],
                            "isAdmin": True, "granted": "2026-01-01"}]},
        {"userId": "alice"},
    ]})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        result = session.list_users(prefix="j", page_size=25, page_index=1, sort_direction="desc")

    assert gateway.last().json() == {"prefix": "j", "pageSize": 25, "pageIndex": 1,
                                     "sortColumn": "userId", "sortDirection": "desc"}
    assert result.total == 2
    assert [user.user_id for user in result.users] == ["jens", "alice"]
    # A field the server did not send reads as empty rather than raising.
    assert result.users[1].email == ""


def test_get_user_sends_the_id_and_parses_the_user(gateway):
    prepared(gateway)
    gateway.answer("eam", "get-user", {"user": {
        "userId": "jens", "ern": "ern:eam:user/jens", "email": "jens@example.com",
        "accountId": "000000000000", "region": "eu-central-1", "created": "2026-01-01"}})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        user = session.get_user("jens")

    assert gateway.last().json() == {"userId": "jens"}
    assert user.user_id == "jens"
    assert user.ern == "ern:eam:user/jens"
    assert user.email == "jens@example.com"


def test_get_user_reads_the_same_shape_a_listing_does(gateway):
    """One parser behind both, so a field added to the user is picked up by both or by neither."""
    prepared(gateway)
    document = {"userId": "jens", "ern": "ern:eam:user/jens", "email": "jens@example.com"}
    gateway.answer("eam", "get-user", {"user": document})
    gateway.answer("eam", "list-users", {"total": 1, "users": [document]})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        assert session.get_user("jens") == session.list_users().users[0]


def test_get_user_group_sends_the_name_and_parses_the_members(gateway):
    prepared(gateway)
    gateway.answer("eam", "get-user-group", {"userGroup": {
        "name": "ops", "ern": "ern:eam:user-group/ops", "description": "operations",
        "userIds": ["jens", "alice"]}})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        group = session.get_user_group("ops")

    assert gateway.last().json() == {"name": "ops"}
    assert group.name == "ops"
    assert group.user_ids == ["jens", "alice"]


def test_get_user_group_asks_by_ern_when_given_one(gateway):
    prepared(gateway)
    gateway.answer("eam", "get-user-group", {"userGroup": {"name": "ops"}})

    # A name and an ERN are told apart here rather than by the caller, so one method serves both -
    # the ERN being what a grant's principal carries.
    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        session.get_user_group("ern:eam:eu-central-1:1:dev:user-group:ops")

    assert gateway.last().json() == {"ern": "ern:eam:eu-central-1:1:dev:user-group:ops"}


def test_accounts_groups_and_namespaces_round_trip(gateway):
    prepared(gateway)
    gateway.answer("eam", "create-account", {"account": {"accountId": "111", "name": "acme",
                                                         "ern": "ern:eam:account/111"}})
    gateway.answer("eam", "create-namespace", {"namespace": {"accountId": "111", "name": "prod"}})
    gateway.answer("eam", "create-user-group", {"userGroup": {"name": "ops", "userIds": ["jens"]}})
    gateway.answer("eam", "list-accounts", {"accounts": [{"accountId": "111"}], "total": 1})
    gateway.answer("eam", "list-namespaces", {"namespaces": [{"name": "prod"}], "total": 1})
    gateway.answer("eam", "list-user-groups", {"userGroups": [{"name": "ops"}], "total": 1})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        assert session.create_account("111", "acme", "an account").account_id == "111"
        assert session.create_namespace("111", "prod").name == "prod"
        assert session.create_user_group("ops", "operations").user_ids == ["jens"]
        assert session.list_accounts().total == 1
        assert session.list_namespaces("111").namespaces[0].name == "prod"
        assert session.list_user_groups().user_groups[0].name == "ops"


def test_get_account_sends_the_id_and_parses_the_account(gateway):
    prepared(gateway)
    gateway.answer("eam", "get-account", {"account": {
        "accountId": "111", "name": "acme", "ern": "ern:eam:account/111",
        "description": "an account"}})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        account = session.get_account("111")

    assert gateway.last().json() == {"accountId": "111"}
    assert account.account_id == "111"
    assert account.name == "acme"
    assert account.ern == "ern:eam:account/111"


def test_get_account_asks_by_ern_when_given_one(gateway):
    prepared(gateway)
    gateway.answer("eam", "get-account", {"account": {"accountId": "111"}})

    # An ERN names the same account; the ID is what everything else is scoped by.
    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        session.get_account("ern:eam:eu-central-1:111::account:111")

    assert gateway.last().json() == {"ern": "ern:eam:eu-central-1:111::account:111"}


def test_access_keys(gateway):
    prepared(gateway)
    gateway.answer("eam", "create-access-key", {"accessKeyId": "AKIANEW", "secretAccessKey": "s3cret",
                                                "createdAt": "2026-09-08"})
    gateway.answer("eam", "list-access-keys", {"accessKeys": [{"accessKeyId": "AKIANEW", "active": True}]})
    gateway.answer("eam", "delete-access-key", {})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        created = session.create_access_key()
        assert (created.access_key_id, created.secret_access_key) == ("AKIANEW", "s3cret")
        assert [key.access_key_id for key in session.list_access_keys()] == ["AKIANEW"]
        session.delete_access_key("AKIANEW")

    assert gateway.last().json() == {"accessKeyId": "AKIANEW"}


# -- passwords -------------------------------------------------------------------------------


def test_changing_your_own_password_names_nobody(gateway):
    prepared(gateway)
    gateway.answer("eam", "change-password", {})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        session.change_password("old-one", "new-one")

    # No userId at all: an absent one is what tells the server this is the change, not the reset.
    assert gateway.last().json() == {"oldPassword": "old-one", "newPassword": "new-one"}


def test_resetting_somebody_elses_password_names_them_and_sends_no_old_one(gateway):
    prepared(gateway)
    gateway.answer("eam", "change-password", {})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        session.reset_password("jill", "new-one")

    assert gateway.last().json() == {"userId": "jill", "newPassword": "new-one"}


def test_resetting_your_own_password_is_refused_before_it_is_sent(gateway):
    """The server reads a request naming yourself as the change, and would refuse this one for the
    old password it did not get - a confusing way to learn you wanted the other method."""
    prepared(gateway)
    gateway.answer("eam", "change-password", {})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        with pytest.raises(ValueError, match="another user's password"):
            session.reset_password(session.user_id, "new-one")

    assert gateway.last().action == "login"


def test_a_wrong_old_password_is_a_service_error_not_a_lost_session(gateway):
    """403 rather than 401, so a typo does not read as an expired session."""
    prepared(gateway)
    gateway.answer("eam", "change-password", {"error": "The old password is not correct"}, status=403)

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        with pytest.raises(EuclidServiceError) as raised:
            session.change_password("wrong", "new-one")

    assert (raised.value.target, raised.value.action, raised.value.status) == ("eam", "change-password", 403)
    assert raised.value.reason == "The old password is not correct"


def test_the_actions_that_return_nothing_still_check_the_status(gateway):
    prepared(gateway)
    gateway.answer("eam", "delete-user", {"error": "User not found"}, status=404)

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        with pytest.raises(EuclidServiceError) as raised:
            session.delete_user("nobody")

    assert (raised.value.target, raised.value.action, raised.value.status) == ("eam", "delete-user", 404)
    assert raised.value.reason == "User not found"


# -- namespace scoping -------------------------------------------------------------------------


def test_change_namespace_scopes_later_calls_and_updates_the_cache(gateway, isolated_credentials):
    prepared(gateway)
    gateway.answer("eam", "change-namespace", {})
    gateway.answer("eam", "list-users", {"users": [], "total": 0})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        assert "x-euclid-namespace" not in gateway.last().headers

        session.change_namespace("development")
        session.list_users()

    assert gateway.last().headers["x-euclid-namespace"] == "development"
    assert json.loads(isolated_credentials.read_text())["namespace"] == "development"


def test_a_namespace_asked_for_at_login_is_applied_to_a_cached_session(gateway):
    """A cached session may predate the namespace being asked for, or be scoped to another."""
    prepared(gateway)
    gateway.answer("eam", "change-namespace", {})
    server = Euclid.for_server(gateway.base_url)

    server.access().credentials("jens", "secret").login().close()
    session = server.access().namespace("production").login()

    assert session.namespace == "production"
    assert gateway.last().action == "change-namespace"
    assert gateway.last().json() == {"namespace": "production"}
    session.close()


# -- credential refresh ------------------------------------------------------------------------


def test_an_expired_token_is_retried_once_with_a_fresh_one(gateway):
    """A long-lived process holds credentials that do not: one round trip turns a 401 that says
    "expired" into the answer the request would have got a moment earlier."""
    stale = token()
    prepared(gateway, with_key=False, the_token=stale)

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        gateway.answer("eam", "list-users", {"users": [], "total": 0})

        # The server forgets the token the session is holding, then a rotation hands out a new one.
        # A different lifetime, so the two tokens are distinguishable - two calls to token() in the
        # same second produce the same string, and the test would then pass on the first attempt.
        del gateway.tokens[stale]
        refreshed = token(expires_in=7200)
        gateway.tokens[refreshed] = "jens"

        # Stands in for a credentials file that gets rewritten between the two attempts, which is
        # what euclid actually does to an application's token.
        rotating = iter([stale, refreshed])
        session.token_provider = lambda: next(rotating)

        assert session.list_users().total == 0

    # Two attempts for the one call: the rejected one, then the one that carried the new token.
    list_attempts = [r for r in gateway.requests if r.action == "list-users"]
    assert len(list_attempts) == 2
    assert list_attempts[0].auth == ""
    assert list_attempts[1].auth == "bearer"


def test_a_rejection_that_is_not_an_expiry_is_not_retried(gateway):
    """Narrow on purpose: a wrong password or a missing permission is answered once, as before."""
    prepared(gateway)
    gateway.answer("eam", "list-users", {"error": "Not authorized for this namespace"}, status=401)

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        with pytest.raises(EuclidServiceError):
            session.list_users()

    assert len([r for r in gateway.requests if r.action == "list-users"]) == 1


# -- escape hatch ------------------------------------------------------------------------------


def test_call_reaches_an_action_this_sdk_does_not_wrap(gateway):
    prepared(gateway)
    gateway.answer("eam", "some-future-action", {"ok": True})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        assert session.call("some-future-action", {"x": 1}) == {"ok": True}

    assert gateway.last().json() == {"x": 1}
    assert gateway.last().auth == "sigv4"


# ── Roles and grants ────────────────────────────────────────────────────────
#
# What a user may do used to arrive on the user, as an ``accountGrants`` array. It is its own record
# now, so the SDK asks for it separately - and the call that grants one says what the principal may
# do as well as where, which ``grant_namespace_access`` never did.


def test_granting_a_role_answers_with_the_id_that_revokes_it(gateway):
    prepared(gateway)
    gateway.answer("eam", "grant-role", {"grant": {"grantId": "g-1", "role": "operator",
                                                   "principal": "ern:...:user/jens",
                                                   "accountId": "000000000000",
                                                   "namespaces": ["production"],
                                                   "resources": ["*"]}})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        grant = session.grant_role("operator", "ern:...:user/jens", namespaces=["production"])

    assert gateway.last().json() == {"role": "operator", "principal": "ern:...:user/jens",
                                     "accountId": "", "namespaces": ["production"], "resources": ["*"]}
    assert grant.grant_id == "g-1"
    assert grant.namespaces == ["production"]


def test_granting_defaults_to_every_namespace_and_resource(gateway):
    prepared(gateway)
    gateway.answer("eam", "grant-role", {"grant": {"grantId": "g-2"}})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        session.grant_role("reader", "ern:...:usergroup/auditors")

    assert gateway.last().json()["namespaces"] == ["*"]
    assert gateway.last().json()["resources"] == ["*"]


def test_revoking_takes_the_grant_id(gateway):
    prepared(gateway)
    gateway.answer("eam", "revoke-role", {})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        session.revoke_role("g-1")

    assert gateway.last().json() == {"grantId": "g-1"}


def test_listing_grants_with_neither_argument_asks_for_the_account(gateway):
    """The third question - what is granted here at all - which one request per user would
    otherwise cost."""
    prepared(gateway)
    gateway.answer("eam", "list-grants", {"grants": [{"grantId": "g-1", "role": "operator",
                                                      "principal": "ern:...:user/jens",
                                                      "namespaces": ["production"]}], "total": 1})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        result = session.list_grants()

    # A page size of zero is every grant, which is what this call returned before paging existed.
    assert gateway.last().json() == {"principal": "", "role": "", "accountId": "",
                                     "pageSize": 0, "pageIndex": 0,
                                     "sortColumn": "principal", "sortDirection": "asc"}
    assert result.total == 1
    assert result.grants[0].role == "operator"
    assert result.grants[0].grant_id == "g-1"


def test_listing_grants_pages_and_reports_the_unpaged_total(gateway):
    prepared(gateway)
    gateway.answer("eam", "list-grants", {"grants": [{"grantId": "g-1", "role": "operator"}], "total": 57})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        result = session.list_grants(page_size=25, page_index=2, sort_column="created",
                                     sort_direction="desc")

    assert gateway.last().json() == {"principal": "", "role": "", "accountId": "",
                                     "pageSize": 25, "pageIndex": 2,
                                     "sortColumn": "created", "sortDirection": "desc"}
    # The total counts every grant matching the filter, not the page - which is what says there is
    # another page to ask for.
    assert result.total == 57
    assert len(result.grants) == 1


def test_check_permission_answers_with_the_reason(gateway):
    prepared(gateway)
    gateway.answer("eam", "check-permission", {"allowed": False,
                                               "reason": "no role granted here holds 'ens:publish-message'",
                                               "role": ""})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        answer = session.check_permission("order-service", "ens", "publish-message", namespace="production")

    assert gateway.last().json() == {"userId": "order-service", "target": "ens",
                                     "action": "publish-message", "namespace": "production",
                                     "resourceErn": ""}
    assert answer.allowed is False
    assert "ens:publish-message" in answer.reason
    # Empty on a refusal, and on an allow that no grant decided - an administrator's.
    assert answer.role == ""


def test_creating_a_role_sends_the_permissions_as_the_wire_names_them(gateway):
    prepared(gateway)
    gateway.answer("eam", "create-role", {"role": {
        "name": "topic-publisher", "ern": "ern:eam:eu-central-1:000000000000::role/topic-publisher",
        "accountId": "000000000000", "description": "May publish to topics",
        "permissions": ["ens:publish-message", "ens:list-topics"], "created": "2026-09-13"}})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        role = session.create_role("topic-publisher", ["ens:publish-message", "ens:list-topics"],
                                   description="May publish to topics")

    assert gateway.last().json() == {"name": "topic-publisher", "description": "May publish to topics",
                                     "permissions": ["ens:publish-message", "ens:list-topics"]}
    assert role.permissions == ["ens:publish-message", "ens:list-topics"]
    # Not one of the computed ones, so it is a role this account may change.
    assert role.builtin is False


def test_a_role_with_no_permissions_says_so_before_the_round_trip(gateway):
    """It would grant nothing, which is a mistake rather than a configuration."""
    prepared(gateway)

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        for empty in ([], ()):
            with pytest.raises(ValueError, match="grants nothing"):
                session.create_role("useless", list(empty))
            with pytest.raises(ValueError, match="grants nothing"):
                session.update_role("useless", list(empty))

    assert [r for r in gateway.requests if r.action in ("create-role", "update-role")] == []


def test_updating_a_role_replaces_its_permissions(gateway):
    """Replaces rather than merges - leaving one out takes it away, which is the only way to
    narrow a role at all."""
    prepared(gateway)
    gateway.answer("eam", "update-role", {"role": {"name": "topic-publisher",
                                                   "permissions": ["ens:publish-message"]}})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        role = session.update_role("topic-publisher", ["ens:publish-message"])

    assert gateway.last().json()["permissions"] == ["ens:publish-message"]
    assert role.permissions == ["ens:publish-message"]


def test_getting_and_deleting_a_role(gateway):
    prepared(gateway)
    gateway.answer("eam", "get-role", {"role": {"name": "operator", "builtin": True,
                                                "permissions": ["ens:publish-message"]}})
    gateway.answer("eam", "delete-role", {})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        role = session.get_role("operator")
        assert gateway.last().json() == {"name": "operator"}
        # Which is what says it cannot be changed here, without the caller knowing the seven names.
        assert role.builtin is True

        session.delete_role("topic-publisher")
        assert gateway.last().json() == {"name": "topic-publisher"}


def test_listing_roles_puts_the_builtins_outside_the_paging(gateway):
    """``total`` counts the stored roles; the built-ins are computed rather than stored, so there
    is no page to put them on and they come back in front of every one."""
    prepared(gateway)
    gateway.answer("eam", "list-roles", {"roles": [
        {"name": "account-administrator", "builtin": True, "permissions": ["*:*"]},
        {"name": "topic-publisher", "permissions": ["ens:publish-message"]},
    ], "total": 1})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        result = session.list_roles(prefix="t", page_size=25)

    assert gateway.last().json() == {"prefix": "t", "pageSize": 25, "pageIndex": 0,
                                     "sortColumn": "name", "sortDirection": "asc",
                                     "includeBuiltin": True}
    assert result.total == 1 and len(result.roles) == 2
    assert [role.builtin for role in result.roles] == [True, False]


def test_list_permissions_names_what_cannot_be_granted_at_all(gateway):
    """Rather than leaving emm and emd silently missing from a listing that claims to be the whole
    vocabulary."""
    prepared(gateway)
    gateway.answer("eam", "list-permissions", {
        "permissions": ["ens:publish-message", "eqs:receive-messages"],
        "modules": ["ens", "eqs"], "unbindableModules": ["emd", "emm"]})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        vocabulary = session.list_permissions()

    assert vocabulary.permissions == ["ens:publish-message", "eqs:receive-messages"]
    assert vocabulary.unbindable_modules == ["emd", "emm"]
    assert "emm" not in vocabulary.modules


def test_a_grant_scoped_to_no_namespace_says_so_before_the_round_trip(gateway):
    """An empty list grants nothing anywhere. The default is every namespace, which is a different
    thing to have asked for, so the empty list is refused rather than quietly widened."""
    prepared(gateway)

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        with pytest.raises(ValueError, match="ALL_NAMESPACES"):
            session.grant_role("operator", "ern:...:user/jens", namespaces=[])

    assert [r for r in gateway.requests if r.action == "grant-role"] == []


def test_renaming_a_user_answers_with_the_user(gateway):
    """An id is not a label: it is what a grant's principal names, what an application's technical
    identity is, and what the audit trail's userId column holds."""
    prepared(gateway)
    gateway.answer("eam", "change-userid", {"user": {
        "userId": "jens.vogt", "ern": "ern:eam:user/jens.vogt", "email": "jens@example.com",
        "accountId": "000000000000", "region": "eu-central-1"}})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        renamed = session.change_userid("jens", "jens.vogt")

    assert gateway.last().json() == {"userId": "jens", "newUserId": "jens.vogt"}
    assert renamed.user_id == "jens.vogt"
    assert renamed.ern == "ern:eam:user/jens.vogt"


def test_a_rename_the_server_cannot_carry_through_is_refused_whole(gateway):
    """Rather than renaming the user and leaving the references behind, which is the outcome worth
    not having."""
    prepared(gateway)
    gateway.answer("eam", "change-userid", {"error": "User already exists, userId: alice"},
                   status=409)

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        with pytest.raises(EuclidServiceError) as raised:
            session.change_userid("jens", "alice")

    assert raised.value.status == 409


def test_changing_an_email_checks_its_shape_server_side(gateway):
    """A sanity check rather than verification: nothing is sent to the address, so a well-formed
    one nobody reads is accepted."""
    prepared(gateway)
    gateway.answer("eam", "change-email", {"user": {
        "userId": "jens", "email": "jens.vogt@example.com", "accountId": "000000000000"}})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        updated = session.change_email("jens", "jens.vogt@example.com")

    assert gateway.last().json() == {"userId": "jens", "email": "jens.vogt@example.com"}
    assert updated.email == "jens.vogt@example.com"


def test_listing_my_accounts_is_not_listing_every_account(gateway):
    """The caller's own reachable set - their home account plus wherever a grant takes them -
    rather than the installation's, which is list_accounts and administrator only."""
    prepared(gateway)
    gateway.answer("eam", "list-my-accounts", {"total": 2, "homeAccountId": "000000000000",
                                               "accounts": [
        {"accountId": "000000000000", "name": "acme", "description": "home"},
        {"accountId": "111111111111"}]})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        result = session.list_my_accounts()

    assert gateway.last().json() == {}
    assert result.home_account_id == "000000000000"
    assert [a.account_id for a in result.accounts] == ["000000000000", "111111111111"]
    # An account a grant reaches but whose record the caller may not read carries its id and
    # little else, which is deliberate rather than an error.
    assert result.accounts[1].name == ""


# -- copying users and groups ---------------------------------------------------------------------


def test_copying_a_user_says_how_much_of_the_originals_standing_came_along(gateway):
    prepared(gateway)
    gateway.answer("eam", "copy-user", {"user": {"userId": "alice", "email": "alice@example.com"},
                                        "copiedFrom": "jens", "grants": 3, "groups": 2}, status=201)

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        copied = session.copy_user("jens", "alice", "s3cret", "alice@example.com")

    assert gateway.last().json() == {"userId": "jens", "newUserId": "alice", "password": "s3cret",
                                     "email": "alice@example.com"}
    assert (copied.user.user_id, copied.copied_from, copied.grants, copied.groups) == ("alice", "jens", 3, 2)


@pytest.mark.parametrize("new_user_id, password, email, message", [
    ("alice", "", "alice@example.com", "password"),
    ("alice", "s3cret", "", "email of their own"),
    ("jens", "s3cret", "jens2@example.com", "id of the user being copied"),
])
def test_a_copy_the_server_would_refuse_is_refused_here(gateway, new_user_id, password, email, message):
    prepared(gateway)
    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        with pytest.raises(ValueError, match=message):
            session.copy_user("jens", new_user_id, password, email)


def test_copying_a_user_group(gateway):
    prepared(gateway)
    gateway.answer("eam", "copy-user-group", {"userGroup": {"name": "ops-2", "userIds": ["jens", "alice"]},
                                              "copiedFrom": "ops", "members": 2, "grants": 5}, status=201)

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        copied = session.copy_user_group("ops", "ops-2")

    assert gateway.last().json() == {"name": "ops", "newName": "ops-2"}
    assert (copied.user_group.name, copied.members, copied.grants) == ("ops-2", 2, 5)


def test_a_group_copy_is_named_not_given_an_ern(gateway):
    prepared(gateway)
    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        with pytest.raises(ValueError, match="not an ERN"):
            session.copy_user_group("ops", "ern:eam:group/ops-2")


def test_a_namespace_is_read_by_name_or_by_ern(gateway):
    prepared(gateway)
    gateway.answer("eam", "get-namespace", {"namespace": {"accountId": "111", "name": "prod"}})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        assert session.get_namespace("111", "prod").name == "prod"
        assert gateway.last().json() == {"accountId": "111", "name": "prod"}

        # Never both: the server reads the name first, and the ERN carries the account itself.
        session.get_namespace("111", "ern:eam:eu-central-1:111::namespace:prod")
        assert gateway.last().json() == {"ern": "ern:eam:eu-central-1:111::namespace:prod"}
