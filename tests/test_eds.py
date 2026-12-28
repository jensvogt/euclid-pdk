"""EDS, end to end against a fake euclid server.

Every action is one request, so what these check is the wire: the fields the server reads, and the
shapes it answers with. Three things get more than a field assertion, because each is a rule a
caller can get wrong without the server being reachable - a record set replaces rather than adds, a
CNAME is the only record at its name, and a TTL has a range.

Nothing here exercises the DNS port. That is the other half of EDS, it carries no credentials, and
it is not what this client talks to - ``get_answer`` is the way in to what it would say.
"""

from __future__ import annotations

import pytest

from euclid import Euclid, EuclidServiceError
from euclid.dto.eds import A, AAAA, CNAME, MX, NOERROR, NXDOMAIN, REFUSED, TXT
from euclid.modules.eds import MAX_TTL, ZONE_APEX, ZONE_TTL
from test_eam import prepared

ZONE = {"name": "example.com", "ern": "ern:eds:zone/example.com", "namespace": "development",
        "ttl": 300, "description": "the public zone", "recordCount": 4,
        "serial": 1764000000, "created": "2026-11-01", "modified": "2026-11-22"}


@pytest.fixture
def eds(gateway):
    """An EDS client on a logged-in session, closed with it."""
    prepared(gateway)
    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        yield session.eds()


# -- zones ----------------------------------------------------------------------------------------


def test_creating_a_zone(gateway, eds):
    gateway.answer("eds", "create-zone", ZONE)

    zone = eds.create_zone("example.com", ttl=300, description="the public zone")

    assert gateway.last().json() == {"name": "example.com", "ttl": 300,
                                     "description": "the public zone"}
    assert (zone.name, zone.ttl, zone.record_count) == ("example.com", 300, 4)
    # Derived from modified rather than counted, so a secondary comparing serials sees a write.
    assert zone.serial == 1764000000


def test_a_zone_created_without_a_ttl_takes_the_installations(gateway, eds):
    gateway.answer("eds", "create-zone", dict(ZONE, ttl=300))

    eds.create_zone("example.com")

    assert gateway.last().json()["ttl"] == ZONE_TTL


def test_a_wildcard_zone_says_so_before_the_round_trip(gateway, eds):
    """A wildcard belongs on a record, not on a zone."""
    with pytest.raises(ValueError, match="cannot hold a wildcard"):
        eds.create_zone("*.example.com")

    assert [r for r in gateway.requests if r.action == "create-zone"] == []


def test_a_zone_ttl_outside_what_dns_can_carry(gateway, eds):
    for refused in (-1, MAX_TTL + 1):
        with pytest.raises(ValueError, match="between 0 and 2147483647"):
            eds.create_zone("example.com", ttl=refused)


def test_a_zone_of_another_account_is_a_404_like_one_that_does_not_exist(gateway, eds):
    """Deliberately: the caller may not touch it either way, and "it exists, but not for you"
    would say who else is using the installation."""
    gateway.answer("eds", "get-zone", {"error": "Zone does not exist: other.com"}, status=404)

    with pytest.raises(EuclidServiceError) as raised:
        eds.get_zone("other.com")

    assert raised.value.status == 404


def test_listing_zones_counts_the_namespace_rather_than_the_page(gateway, eds):
    """Only the zones the caller may read are on the page, so the total can be larger than the
    page explains - which is the server being honest about the scope, not about the grant."""
    gateway.answer("eds", "list-zones", {"total": 3, "zones": [ZONE, {"name": "internal.test"}]})

    result = eds.list_zones(prefix="ex", page_size=25)

    assert gateway.last().json() == {"prefix": "ex", "pageSize": 25, "pageIndex": 0}
    assert result.total == 3 and len(result.zones) == 2
    # A field the server did not send reads as empty rather than raising.
    assert (result.zones[1].ttl, result.zones[1].ern) == (0, "")


def test_deleting_a_zone_says_how_many_records_went_with_it(gateway, eds):
    gateway.answer("eds", "delete-zone", {"deletedRecords": 7})

    assert eds.delete_zone("example.com").deleted_records == 7
    assert gateway.last().json() == {"name": "example.com"}


def test_a_zone_name_already_served_is_a_conflict(gateway, eds):
    """Installation-wide rather than per account: a name can be served authoritatively by one zone
    only, which is one of the few things in euclid that is not scoped to an account."""
    gateway.answer("eds", "create-zone", {"error": "Zone exists already: example.com"}, status=409)

    with pytest.raises(EuclidServiceError) as raised:
        eds.create_zone("example.com")

    assert raised.value.status == 409


# -- records --------------------------------------------------------------------------------------


def test_a_record_set_is_every_value_at_one_name_and_type(gateway, eds):
    """Which is what DNS stores, and what makes put_record a replace rather than an add."""
    gateway.answer("eds", "put-record", {
        "zone": "example.com", "name": "www.example.com", "type": "A", "ttl": 60,
        "values": ["10.0.0.1", "10.0.0.2"], "created": "2026-11-22", "modified": "2026-11-22"})

    record = eds.put_record("example.com", "www", A, ["10.0.0.1", "10.0.0.2"], ttl=60)

    assert gateway.last().json() == {"zone": "example.com", "name": "www", "type": "A",
                                     "ttl": 60, "values": ["10.0.0.1", "10.0.0.2"]}
    # The owner name comes back whole and normalised, whatever was sent.
    assert record.name == "www.example.com"
    assert record.values == ["10.0.0.1", "10.0.0.2"]


def test_the_apex_can_be_named_three_ways(gateway, eds):
    gateway.answer("eds", "put-record", {"zone": "example.com", "name": "example.com",
                                         "type": "MX", "values": ["10 mail.example.com"]})

    for named in (ZONE_APEX, "", "example.com"):
        eds.put_record("example.com", named, MX, ["10 mail.example.com"])
        assert gateway.last().json()["name"] == named


def test_a_record_set_with_no_values_says_so_before_the_round_trip(gateway, eds):
    """delete_record is what removes a set; an empty put would be a set that answers nothing."""
    with pytest.raises(ValueError, match="values is required"):
        eds.put_record("example.com", "www", A, [])

    assert [r for r in gateway.requests if r.action == "put-record"] == []


def test_a_cname_has_exactly_one_value(gateway, eds):
    """It says "this name is that other one", which cannot be two other ones."""
    with pytest.raises(ValueError, match="exactly one value"):
        eds.put_record("example.com", "www", CNAME, ["a.example.com", "b.example.com"])

    assert [r for r in gateway.requests if r.action == "put-record"] == []


def test_a_cname_beside_other_records_is_refused_by_the_server(gateway, eds):
    """RFC 1034 §3.6.2, and the server enforces it both ways round plus at the apex."""
    gateway.answer("eds", "put-record", {
        "error": "www.example.com has A records, and a CNAME cannot sit beside them"}, status=409)

    with pytest.raises(EuclidServiceError) as raised:
        eds.put_record("example.com", "www", CNAME, ["other.example.com"])

    assert raised.value.status == 409
    assert "CNAME cannot sit beside" in raised.value.reason


def test_a_record_ttl_outside_what_dns_can_carry(gateway, eds):
    for refused in (-1, MAX_TTL + 1):
        with pytest.raises(ValueError, match="between 0 and 2147483647"):
            eds.put_record("example.com", "www", A, ["10.0.0.1"], ttl=refused)


def test_a_value_eds_could_not_serve_is_refused_to_whoever_typed_it(gateway, eds):
    """Encoded now rather than when the zone is next loaded, so the refusal reaches a person
    instead of a log nobody reads."""
    gateway.answer("eds", "put-record", {"error": "not an IPv4 address: nonsense"}, status=400)

    with pytest.raises(EuclidServiceError) as raised:
        eds.put_record("example.com", "www", A, ["nonsense"])

    assert raised.value.status == 400


def test_deleting_a_record_takes_the_whole_set(gateway, eds):
    gateway.answer("eds", "delete-record", {"deleted": True})

    eds.delete_record("example.com", "www", A)

    assert gateway.last().json() == {"zone": "example.com", "name": "www", "type": "A"}


def test_listing_records_narrows_by_what_it_is_given(gateway, eds):
    gateway.answer("eds", "list-records", {"total": 2, "records": [
        {"zone": "example.com", "name": "www.example.com", "type": "A",
         "values": ["10.0.0.1"], "ttl": 300},
        {"zone": "example.com", "name": "example.com", "type": "TXT",
         "values": ["v=spf1 -all"]}]})

    result = eds.list_records("example.com")
    assert gateway.last().json() == {"zone": "example.com", "pageSize": 10, "pageIndex": 0}
    assert result.total == 2
    assert [r.type for r in result.records] == [A, TXT]

    eds.list_records("example.com", name="www", type=AAAA, page_size=50)
    assert gateway.last().json() == {"zone": "example.com", "pageSize": 50, "pageIndex": 0,
                                     "name": "www", "type": "AAAA"}


def test_a_name_outside_the_zone_is_refused_rather_than_answered_empty(gateway, eds):
    """An empty answer would read as "no such record" for a question about another zone."""
    gateway.answer("eds", "list-records",
                   {"error": "'www.other.com' is not in the zone example.com"}, status=400)

    with pytest.raises(EuclidServiceError) as raised:
        eds.list_records("example.com", name="www.other.com")

    assert raised.value.status == 400


# -- lookups --------------------------------------------------------------------------------------


def test_an_answer_is_what_the_dns_port_would_say(gateway, eds):
    gateway.answer("eds", "get-answer", {
        "name": "www.example.com", "type": "A", "authoritative": True, "rcode": "NOERROR",
        "zone": "example.com",
        "answers": [{"name": "www.example.com", "type": "A", "ttl": 300, "value": "10.0.0.1"},
                    {"name": "www.example.com", "type": "A", "ttl": 300, "value": "10.0.0.2"}],
        "authority": []})

    answer = eds.get_answer("www.example.com")

    assert gateway.last().json() == {"name": "www.example.com", "type": "A"}
    assert answer.is_answered and answer.zone == "example.com"
    # One value per record here, because this is the wire form a resolver receives.
    assert [r.value for r in answer.answers] == ["10.0.0.1", "10.0.0.2"]


def test_a_name_no_zone_here_covers_is_refused_rather_than_guessed_at(gateway, eds):
    """The DNS port would forward it upstream; what upstream would have said is not something EDS
    knows, so it says which it is instead."""
    gateway.answer("eds", "get-answer", {"name": "www.elsewhere.com", "type": "A",
                                         "authoritative": False, "rcode": "REFUSED",
                                         "answers": []})

    answer = eds.get_answer("www.elsewhere.com")

    assert not answer.authoritative
    assert answer.rcode == REFUSED
    assert not answer.is_answered and answer.zone == ""


def test_a_name_in_our_zone_that_does_not_exist_is_authoritative_nxdomain(gateway, eds):
    """Which is a different thing from REFUSED, and the authority section is what a resolver goes
    on."""
    gateway.answer("eds", "get-answer", {
        "name": "nope.example.com", "type": "A", "authoritative": True, "rcode": "NXDOMAIN",
        "zone": "example.com", "answers": [],
        "authority": [{"name": "example.com", "type": "SOA", "ttl": 300, "value": "ns1 hostmaster"}]})

    answer = eds.get_answer("nope.example.com")

    assert answer.authoritative and answer.rcode == NXDOMAIN
    assert not answer.is_answered
    assert answer.authority[0].type == "SOA"


def test_an_answer_with_no_records_is_not_answered_even_on_noerror(gateway, eds):
    """NOERROR with an empty answer section is the name existing with nothing of that type."""
    gateway.answer("eds", "get-answer", {"name": "example.com", "type": "AAAA",
                                         "authoritative": True, "rcode": "NOERROR",
                                         "answers": []})

    answer = eds.get_answer("example.com", AAAA)

    assert answer.rcode == NOERROR and not answer.is_answered


def test_an_answer_defaults_to_asking_for_an_address(gateway, eds):
    gateway.answer("eds", "get-answer", {"name": "www.example.com", "type": "A", "answers": []})

    eds.get_answer("www.example.com")

    assert gateway.last().json()["type"] == A


# -- the client itself ----------------------------------------------------------------------------


def test_eds_is_signed_and_follows_the_session(gateway):
    prepared(gateway)
    gateway.answer("eam", "change-namespace", {})
    gateway.answer("eds", "list-zones", {"zones": [], "total": 0})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        eds = session.eds()
        eds.list_zones()
        assert gateway.last().headers["x-euclid-target"] == "eds"
        assert gateway.last().auth == "sigv4"

        session.change_namespace("development")
        eds.list_zones()
        assert gateway.last().headers["x-euclid-namespace"] == "development"

        assert session.eds() is eds


def test_metrics_and_call(gateway, eds):
    gateway.answer("eds", "get-metrics", {"items": [{"name": "eds-queries", "value": 42}]})
    gateway.answer("eds", "some-future-action", {"ok": True})

    assert eds.metrics() == {"items": [{"name": "eds-queries", "value": 42}]}
    assert eds.call("some-future-action", {"x": 1}) == {"ok": True}
    assert gateway.last().json() == {"x": 1}


# -- changing in place ----------------------------------------------------------------------------


def test_updating_a_zone_sends_only_what_was_given(gateway, eds):
    gateway.answer("eds", "update-zone", dict(ZONE, ttl=600))

    zone = eds.update_zone("example.com", ttl=600)

    assert gateway.last().json() == {"name": "example.com", "ttl": 600}
    assert zone.ttl == 600


def test_an_empty_description_clears_it_rather_than_being_left_out(gateway, eds):
    gateway.answer("eds", "update-zone", dict(ZONE, description=""))

    eds.update_zone("example.com", description="")

    assert gateway.last().json() == {"name": "example.com", "description": ""}


@pytest.mark.parametrize("ttl, description, message", [
    (None, None, "nothing to change"),
    (0, None, "0 is not a zone's TTL"),
    (MAX_TTL + 1, None, "between 1 and"),
])
def test_a_zone_update_that_could_not_mean_anything(gateway, eds, ttl, description, message):
    with pytest.raises(ValueError, match=message):
        eds.update_zone("example.com", ttl=ttl, description=description)


def test_swapping_one_address_for_another(gateway, eds):
    gateway.answer("eds", "update-record", {"zone": "example.com", "name": "www.example.com", "type": "A",
                                            "ttl": 0, "values": ["10.0.0.1", "10.0.0.3"]})

    record = eds.update_record("example.com", "www", A, add_values=["10.0.0.3"], remove_values=["10.0.0.2"])

    assert gateway.last().json() == {"zone": "example.com", "name": "www", "type": "A",
                                     "addValues": ["10.0.0.3"], "removeValues": ["10.0.0.2"]}
    assert record.values == ["10.0.0.1", "10.0.0.3"]


def test_a_record_can_be_put_back_to_the_zones_ttl(gateway, eds):
    """Zero is a setting on a record, unlike on a zone - so it is sent, not dropped."""
    gateway.answer("eds", "update-record", {"name": "www.example.com", "type": "A", "ttl": 0})

    eds.update_record("example.com", "www", A, ttl=ZONE_TTL)

    assert gateway.last().json()["ttl"] == 0


def test_a_record_update_with_nothing_in_it(gateway, eds):
    with pytest.raises(ValueError, match="nothing to change"):
        eds.update_record("example.com", "www", A)
