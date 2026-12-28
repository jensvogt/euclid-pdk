"""Match types, across every list action that takes one.

One table rather than a test per module, because the rule is the same everywhere and the point is
that none was missed: the field is sent when a match type other than the default is asked for, and
left out otherwise - so a request that asks for nothing new is byte for byte the one an older server
already understood.
"""

from __future__ import annotations

import pytest

from euclid import Euclid
from euclid.match import CONTAINS, ENDS_WITH, MATCH_TYPES, PREFIX, REGEX, with_match
from test_eam import prepared

#: (target, action, the call, the field the search text travels in)
LISTS = [
    ("eam", "list-users", lambda s, m: s.list_users("ad", match_type=m), "prefix"),
    ("eam", "list-user-groups", lambda s, m: s.list_user_groups("ad", match_type=m), "prefix"),
    ("eam", "list-accounts", lambda s, m: s.list_accounts("ad", match_type=m), "prefix"),
    ("eam", "list-namespaces", lambda s, m: s.list_namespaces("000000000000", "ad", match_type=m), "prefix"),
    ("eam", "list-roles", lambda s, m: s.list_roles("ad", match_type=m), "prefix"),
    ("eap", "list-applications", lambda s, m: s.eap().list_applications("ad", match_type=m), "prefix"),
    ("eag", "list-routes", lambda s, m: s.eag().list_routes("ad", match_type=m), "prefix"),
    ("eag", "get-route-count", lambda s, m: s.eag().count_routes("ad", match_type=m), "prefix"),
    ("ekm", "list-keys", lambda s, m: s.ekm().list_keys("ad", match_type=m), "prefix"),
    ("ekm", "list-certificates", lambda s, m: s.ekm().list_certificates("ad", match_type=m), "prefix"),
    ("ekv", "list-tables", lambda s, m: s.ekv().list_tables("ad", match_type=m), "prefix"),
    ("ens", "list-topics", lambda s, m: s.ens().list_topics("ad", match_type=m), "prefix"),
    ("eqs", "list-queues", lambda s, m: s.eqs().list_queues("ad", match_type=m), "prefix"),
    ("eqs", "list-messages", lambda s, m: s.eqs().list_messages("ern:q", body="ad", match_type=m), "prefix"),
    ("esm", "list-buckets", lambda s, m: s.esm().list_buckets("ad", match_type=m), "prefix"),
    ("esm", "list-objects", lambda s, m: s.esm().list_objects("ern:b", "ad", match_type=m), "prefix"),
    ("esm", "count-objects", lambda s, m: s.esm().count_objects("ern:b", "ad", match_type=m), "prefix"),
    ("esm", "purge-bucket", lambda s, m: s.esm().purge_bucket("ern:b", "ad", match_type=m), "prefix"),
    ("esm", "delete-objects", lambda s, m: s.esm().delete_objects_matching("ern:b", "ad", match_type=m), "prefix"),
    ("esm", "touch-object", lambda s, m: s.esm().touch_object("ern:b", "ad", match_type=m), "prefix"),
    ("ess", "list-secrets", lambda s, m: s.ess().list_secrets("ad", match_type=m), "prefix"),
    ("ets", "list-servers", lambda s, m: s.ets().list_servers("ad", match_type=m), "prefix"),
]


@pytest.fixture
def session(gateway):
    prepared(gateway)
    with Euclid.for_server(gateway.base_url).login("jens", "secret") as logged_in:
        yield logged_in


@pytest.mark.parametrize("target, action, call, field", LISTS, ids=[a for _, a, _, _ in LISTS])
def test_a_match_type_travels_with_the_search_text(gateway, session, target, action, call, field):
    gateway.answer(target, action, {})

    call(session, REGEX)

    sent = gateway.last()
    assert (sent.target, sent.action) == (target, action)
    assert sent.json()[field] == "ad"
    assert sent.json()["matchType"] == "regex"


@pytest.mark.parametrize("target, action, call, field", LISTS, ids=[a for _, a, _, _ in LISTS])
def test_the_default_is_left_out_rather_than_sent(gateway, session, target, action, call, field):
    """What every list action did before the field existed - and what an older server reads."""
    gateway.answer(target, action, {})

    call(session, PREFIX)

    assert "matchType" not in gateway.last().json()


def test_the_wire_names_are_the_servers():
    assert MATCH_TYPES == ("prefix", "endsWith", "contains", "regex")
    assert with_match({}, ENDS_WITH) == {"matchType": "endsWith"}
    assert with_match({}, CONTAINS) == {"matchType": "contains"}


def test_an_unknown_match_type_is_refused_before_the_round_trip(gateway, session):
    gateway.answer("eqs", "list-queues", {})
    before = len(gateway.requests)

    with pytest.raises(ValueError, match="match_type must be one of"):
        session.eqs().list_queues("orders", match_type="Regex")

    assert len(gateway.requests) == before


@pytest.mark.parametrize("match_type", [REGEX, CONTAINS, ENDS_WITH])
@pytest.mark.parametrize("call", [lambda e, m: e.purge_bucket("ern:b", match_type=m),
                                  lambda e, m: e.touch_object("ern:b", match_type=m),
                                  lambda e, m: e.delete_objects_matching("ern:b", "", match_type=m)])
def test_a_pattern_that_went_missing_is_not_the_whole_bucket(gateway, session, call, match_type):
    before = len(gateway.requests)

    with pytest.raises(ValueError):
        call(session.esm(), match_type)

    assert len(gateway.requests) == before
