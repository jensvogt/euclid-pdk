"""EDS - euclid's domain name service: the zones it answers for, and the records in them.

One object, :class:`EuclidEds`, built from a session that has already logged in::

    eds = Euclid.for_server(url).login("jens", "secret").eds()

    eds.create_zone("example.com")
    eds.put_record("example.com", "www", A, ["10.0.0.1", "10.0.0.2"])

    eds.get_answer("www.example.com")      # what the name server would say

**EDS is two servers in one process**, and only one of them is this client. The Unix socket every
module has is what this talks to: zones and records are managed with the usual credentials and
grants. The other is a DNS server on a UDP and a TCP port, which answers *anybody* who asks - DNS
carries no credentials - from these zones, from the names euclid gives what it runs, and by
forwarding everything else upstream for the networks allowed to recurse.

That split is worth holding on to, because it decides two things a caller would otherwise be
surprised by. A grant can keep somebody from *changing* a zone and cannot keep anybody from
*resolving* a name in it. And :meth:`~EuclidEds.get_answer` is deliberately not resource-checked:
it gives exactly what the DNS port would give, and the DNS port gives it to everyone.

**A write is not read back from the database on a query.** The DNS side serves a catalogue it
reloads, so a record written here is answered within a moment on this instance and within
``euclid.modules.eds.refresh-seconds`` on any other. A test that writes a record and immediately
expects a resolver elsewhere to see it is a test that will flake.
"""

from __future__ import annotations

from typing import Any, Iterable

from ..dto.eds import (A, Answer, DeleteZoneResult, HostedZone, ListRecordsResult, ListZonesResult,
                       Record)
from .base import ModuleClient

__all__ = ["EuclidEds", "TARGET", "DEFAULT_TTL", "ZONE_TTL", "MAX_TTL", "ZONE_APEX"]

TARGET = "eds"

#: The TTL a zone gets when it is created without one, in seconds - five minutes.
DEFAULT_TTL = 300

#: What a record's TTL of zero means: the zone's own default, followed as that changes rather than
#: copied at the moment the record was written.
ZONE_TTL = 0

#: The largest TTL a zone or a record may carry - what fits in the signed 32 bits DNS gives it.
MAX_TTL = 2147483647

#: The zone's own name, as a record's owner. ``@`` is the zone file's way of writing it and EDS
#: takes it, as it takes the empty string and the full name; all three mean the apex.
#:
#: The apex is where the zone's SOA and NS records live, which is why it cannot be a CNAME.
ZONE_APEX = "@"


class EuclidEds(ModuleClient):
    """EDS's operations, on the credentials of the session that created it.

    Built by :meth:`euclid.EuclidSession.eds` rather than directly, so that it shares that
    session's identity, namespace and connection settings - and follows them as they change.
    """

    target = TARGET

    # -- zones -------------------------------------------------------------------------------

    def create_zone(self, name: str, ttl: int = ZONE_TTL, description: str = "") -> HostedZone:
        """Creates a zone EDS will answer for authoritatively.

        :param name: the domain, with or without a trailing dot and in any case - it is normalised.
            A wildcard is refused: ``*`` belongs on a record, not on a zone.
        :param ttl: the default TTL for records in it that set none, in seconds. Zero takes the
            installation's own default of :data:`DEFAULT_TTL`.
        :param description: what the zone is for, for whoever reads the listing later.
        :raises ValueError: if the TTL is out of range, or the name carries a wildcard - both of
            which the server refuses anyway.

        Refused with HTTP 409 if the zone already exists, **anywhere in the installation** rather
        than only in this account: a name can be served authoritatively by one zone only, so this
        is one of the few things in euclid that is not per account.

        Also refused inside the domain euclid gives the things it runs. Those names are made rather
        than stored, so a zone there would either hide them or be hidden by them depending on which
        was the more specific - and which that is, is not something anybody should have to work
        out.
        """
        if not 0 <= ttl <= MAX_TTL:
            raise ValueError(f"ttl must be between 0 and {MAX_TTL} seconds")
        if "*" in name:
            raise ValueError("a zone name cannot hold a wildcard; a wildcard belongs on a record")
        return HostedZone.from_json(self._call("create-zone", {
            "name": name, "ttl": ttl, "description": description}))

    def get_zone(self, name: str) -> HostedZone:
        """One zone, with how many record sets it holds.

        A zone of another account answers 404, exactly as one that does not exist does. That is
        deliberate: the caller may not touch it either way, and "it exists, but not for you" would
        tell them who else is using the installation.
        """
        return HostedZone.from_json(self._call("get-zone", {"name": name}))

    def list_zones(self, prefix: str = "", page_size: int = 10,
                   page_index: int = 0) -> ListZonesResult:
        """One page of this namespace's zones, and how many there are.

        Only the zones the caller may read are on the page, while ``total`` counts the namespace -
        so a grant naming one zone lists that one and the total can be larger than the page
        explains. See :class:`~euclid.dto.eds.ListZonesResult`.
        """
        return ListZonesResult.from_json(self._call("list-zones", {
            "prefix": prefix, "pageSize": page_size, "pageIndex": page_index}))

    def delete_zone(self, name: str) -> DeleteZoneResult:
        """Deletes a zone and every record in it, and says how many records went.

        The count is the only thing that says how much was in it, so it is worth reading rather
        than discarding - there is no undo and no listing afterwards.
        """
        return DeleteZoneResult.from_json(self._call("delete-zone", {"name": name}))

    def update_zone(self, name: str, ttl: int | None = None,
                    description: str | None = None) -> HostedZone:
        """Changes what a zone says about itself - its TTL and description - and nothing else.

        Only what is given is sent, so the TTL can be set without resending the description, and an
        empty description clears it rather than being read as "not given".

        :param ttl: the zone's default TTL, 1 to :data:`MAX_TTL` seconds. **Not 0 here**, unlike
            :meth:`create_zone` where 0 means the installation's default: an update that quietly set
            a zone to 300 because somebody typed 0 would be a change nobody asked for.
        :raises ValueError: if neither is given, or the TTL is out of range - both refused by the
            server too.

        The zone's serial moves even when only the description changed. The zone's TTL is in its
        SOA, so a TTL change is a change to what is answered, and a serial that did not move would
        hide it from a secondary.
        """
        if ttl is None and description is None:
            raise ValueError("nothing to change; give ttl, description or both")
        if ttl is not None and not 1 <= ttl <= MAX_TTL:
            raise ValueError(f"ttl must be between 1 and {MAX_TTL} seconds; 0 is not a zone's TTL")
        payload: dict[str, Any] = {"name": name}
        if ttl is not None:
            payload["ttl"] = ttl
        if description is not None:
            payload["description"] = description
        return HostedZone.from_json(self._call("update-zone", payload))

    # -- records -----------------------------------------------------------------------------

    def put_record(self, zone: str, name: str, type: str, values: Iterable[str],
                   ttl: int = ZONE_TTL) -> Record:
        """Writes a record set: every value held at one name for one type.

        **This replaces rather than adds.** A record set is what DNS actually stores, so three A
        records at one name are one call with three values - and a second call with one value
        leaves one, not four. :meth:`update_record` is the one that adds or removes a value.

        :param zone: the zone, which has to exist and be the caller's.
        :param name: the owner name. :data:`ZONE_APEX`, the empty string, a bare label like
            ``www``, or the whole name - all accepted, and all normalised to the whole name. A name
            outside the zone is refused rather than silently rehomed.
        :param type: one of the eight types in :mod:`euclid.dto.eds`.
        :param values: the values, in zone-file presentation form without the quoting -
            ``10 mail.example.com`` for an MX, ``0 5 443 host.example.com`` for an SRV.
        :param ttl: seconds, or :data:`ZONE_TTL` to follow the zone's default.
        :raises ValueError: if there are no values, if the TTL is out of range, or if a CNAME is
            given anything other than exactly one value. The server refuses each of these too.

        **A CNAME is the only record at its name** (RFC 1034 §3.6.2) - it says "this name is that
        other one", which nothing else at the name could then be about. So the server refuses a
        CNAME beside other records, refuses other records beside a CNAME, and refuses one at the
        apex, which holds the zone's SOA and NS. All three come back as HTTP 409.

        Every value is encoded here and now rather than when the zone is next loaded, so a value
        EDS could not serve is refused to whoever typed it instead of being logged later where
        nobody reads it.
        """
        held = list(values)
        if not held:
            raise ValueError("values is required; delete_record removes a record set")
        if not 0 <= ttl <= MAX_TTL:
            raise ValueError(f"ttl must be between 0 and {MAX_TTL} seconds")
        if type == "CNAME" and len(held) != 1:
            raise ValueError("a CNAME has exactly one value")
        return Record.from_json(self._call("put-record", {
            "zone": zone, "name": name, "type": type, "ttl": ttl, "values": held}))

    def delete_record(self, zone: str, name: str, type: str) -> None:
        """Deletes the whole record set at one name and type.

        Not one value of it: the set is the unit, so removing one of three A records is an
        :meth:`update_record`. A name and type holding nothing is a 404.
        """
        self._call("delete-record", {"zone": zone, "name": name, "type": type})

    def update_record(self, zone: str, name: str, type: str, ttl: int | None = None,
                      add_values: Iterable[str] = (), remove_values: Iterable[str] = ()) -> Record:
        """Changes part of a record set without resending the rest of it.

        Removals are applied before additions, so one call swaps an address for another - and
        changes a CNAME, which has to hold exactly one value throughout. Values are compared as DNS
        compares them rather than as typed, so ``Host.Example.COM.`` removes ``host.example.com``.

        :param ttl: seconds, or :data:`ZONE_TTL` - which a record, unlike a zone, can be put back
            to. ``None`` leaves it alone.
        :param add_values: values to add; one already there is not added twice.
        :param remove_values: values to remove. **Each has to be there**: a typo that removed
            nothing and said "done" would leave the address somebody meant to take out still being
            served, so the server refuses it with HTTP 400.
        :raises ValueError: if nothing is given to change, or the TTL is out of range.

        The set has to exist - :meth:`put_record` creates one - and is refused with HTTP 404
        otherwise. A change that would leave it empty is refused too: :meth:`delete_record` is how a
        set is removed.
        """
        added, removed = list(add_values), list(remove_values)
        if ttl is None and not added and not removed:
            raise ValueError("nothing to change; give ttl, add_values, remove_values or a combination")
        if ttl is not None and not 0 <= ttl <= MAX_TTL:
            raise ValueError(f"ttl must be between 0 (the zone's) and {MAX_TTL} seconds")
        payload: dict[str, Any] = {"zone": zone, "name": name, "type": type,
                                   "addValues": added, "removeValues": removed}
        if ttl is not None:
            payload["ttl"] = ttl
        return Record.from_json(self._call("update-record", payload))

    def list_records(self, zone: str, name: str = "", type: str = "", page_size: int = 10,
                     page_index: int = 0) -> ListRecordsResult:
        """One page of a zone's record sets, and how many match.

        Both filters are optional and narrow what is read: ``name`` to one owner, ``type`` to one
        type. A name outside the zone is refused rather than answered empty, since an empty answer
        would read as "no such record" for a question that was about another zone entirely.
        """
        payload: dict[str, Any] = {"zone": zone, "pageSize": page_size, "pageIndex": page_index}
        if name:
            payload["name"] = name
        if type:
            payload["type"] = type
        return ListRecordsResult.from_json(self._call("list-records", payload))

    # -- lookups -----------------------------------------------------------------------------

    def get_answer(self, name: str, type: str = A) -> Answer:
        """What the name server would answer for a name, without needing a DNS client.

        The same resolution the DNS port performs, over the same loaded catalogue - so this is the
        way to check what a record actually does rather than what was stored. It reads the
        catalogue rather than the database, which is why a record written a moment ago may not be
        in it yet on another instance.

        **Not resource-checked**, deliberately and unlike everything else here: the DNS port gives
        this answer to anybody who asks, so a grant that withheld it would protect nothing while
        suggesting it did.

        ``authoritative`` false with ``rcode`` :data:`~euclid.dto.eds.REFUSED` means no zone here
        covers the name at all. That is not a failure - it is what the DNS port would forward
        upstream - and it is reported rather than guessed at, since what upstream would have said
        is not something EDS knows.
        """
        return Answer.from_json(self._call("get-answer", {"name": name, "type": type}))

    # -- monitoring --------------------------------------------------------------------------

    def metrics(self) -> dict[str, Any]:
        """EDS's own metrics, as the server collects them. Returned unparsed - the shape belongs to
        the monitoring module rather than to EDS."""
        return self._call("get-metrics")
