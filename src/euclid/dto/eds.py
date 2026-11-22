"""The shapes EDS sends back.

Parsed the same defensive way as every other module's. Two resources - a hosted zone and a record
set - and one answer, which is what the name server itself would say rather than anything stored.

Record names and zone names come back **normalised**: lower case, and without the trailing dot a
zone file would write. That is the server's doing rather than this SDK's, and it is why a name sent
as ``WWW.Example.COM.`` reads back as ``www.example.com``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import _json

__all__ = [
    "A", "AAAA", "CNAME", "MX", "NS", "PTR", "SRV", "TXT",
    "NOERROR", "NXDOMAIN", "REFUSED", "SERVFAIL",
    "HostedZone",
    "ListZonesResult",
    "Record",
    "ListRecordsResult",
    "Answer",
    "AnswerRecord",
    "DeleteZoneResult",
]


#: The record types a zone may hold. Anything else is refused: these are the ones EDS can both
#: store and put on the wire, and a type it could store but not serve would be a record that
#: silently answers nothing.
A = "A"
AAAA = "AAAA"
CNAME = "CNAME"
MX = "MX"
NS = "NS"
PTR = "PTR"
SRV = "SRV"
TXT = "TXT"

#: What :meth:`~euclid.modules.eds.EuclidEds.get_answer` reports as the ``rcode``: the name exists
#: and the question is answered...
NOERROR = "NOERROR"
#: ...the zone is ours and the name is not in it...
NXDOMAIN = "NXDOMAIN"
#: ...no zone here covers the name at all, so the DNS port would forward it upstream or refuse it...
REFUSED = "REFUSED"
#: ...or the zone is ours and something went wrong answering from it.
SERVFAIL = "SERVFAIL"


@dataclass
class HostedZone:
    """A domain EDS answers for, authoritatively.

    ``serial`` is derived from ``modified`` rather than kept as a counter, so every write to the
    zone moves it and a secondary comparing serials sees the change. It is seconds, so two writes
    inside one second leave it where it was.

    ``record_count`` is filled in by the server on both the single read and the listing, which is
    why a listing of zones costs a count per zone.
    """

    name: str = ""
    ern: str = ""
    namespace: str = ""
    #: The TTL records in this zone get when they do not set one of their own, in seconds.
    ttl: int = 0
    description: str = ""
    record_count: int = 0
    #: The zone's serial, as a secondary would read it - see above.
    serial: int = 0
    created: str = ""
    modified: str = ""

    @staticmethod
    def from_json(document: Any) -> "HostedZone":
        return HostedZone(
            _json.text(document, "name"), _json.text(document, "ern"),
            _json.text(document, "namespace"), _json.number(document, "ttl"),
            _json.text(document, "description"), _json.number(document, "recordCount"),
            _json.number(document, "serial"), _json.text(document, "created"),
            _json.text(document, "modified"))


@dataclass
class ListZonesResult:
    """One page of the account's zones, and how many there are.

    ``total`` counts the zones in the namespace; the page itself holds only the ones the caller may
    read, so a grant naming one zone lists that one and ``total`` can be larger than the page
    explains. That is the server being honest about the scope rather than about the grant.
    """

    zones: list[HostedZone] = field(default_factory=list)
    total: int = 0

    @staticmethod
    def from_json(document: Any) -> "ListZonesResult":
        return ListZonesResult([HostedZone.from_json(z) for z in _json.documents(document, "zones")],
                               _json.number(document, "total"))


@dataclass
class Record:
    """One record set: every value held at one name for one type.

    A record set rather than a record, which is what DNS actually stores and what makes
    :meth:`~euclid.modules.eds.EuclidEds.put_record` a replace rather than an add - three A records
    at one name are one of these with three ``values``.
    """

    zone: str = ""
    #: The owner name, fully qualified and normalised. ``@`` and a bare label are both accepted on
    #: the way in; what comes back is the whole name.
    name: str = ""
    #: One of :data:`A`, :data:`AAAA`, :data:`CNAME`, :data:`MX`, :data:`NS`, :data:`PTR`,
    #: :data:`SRV` or :data:`TXT`.
    type: str = ""
    #: Seconds; zero means the zone's own default applies.
    ttl: int = 0
    #: The values, in zone-file presentation form without the quoting - ``10 mail.example.com`` for
    #: an MX, the text itself for a TXT.
    values: list[str] = field(default_factory=list)
    created: str = ""
    modified: str = ""

    @staticmethod
    def from_json(document: Any) -> "Record":
        return Record(
            _json.text(document, "zone"), _json.text(document, "name"),
            _json.text(document, "type"), _json.number(document, "ttl"),
            _json.strings(document, "values"), _json.text(document, "created"),
            _json.text(document, "modified"))


@dataclass
class ListRecordsResult:
    """One page of a zone's record sets, and how many match."""

    records: list[Record] = field(default_factory=list)
    total: int = 0

    @staticmethod
    def from_json(document: Any) -> "ListRecordsResult":
        return ListRecordsResult(
            [Record.from_json(r) for r in _json.documents(document, "records")],
            _json.number(document, "total"))


@dataclass
class AnswerRecord:
    """One record in an answer, as it would go on the wire.

    One ``value`` rather than a set, because this is the wire form: a record set of three becomes
    three of these, which is what a resolver receives.
    """

    name: str = ""
    type: str = ""
    ttl: int = 0
    value: str = ""

    @staticmethod
    def from_json(document: Any) -> "AnswerRecord":
        return AnswerRecord(_json.text(document, "name"), _json.text(document, "type"),
                            _json.number(document, "ttl"), _json.text(document, "value"))


@dataclass
class Answer:
    """What the name server would answer, asked without a DNS client.

    ``authoritative`` false with :data:`REFUSED` means no zone here covers the name: the DNS port
    would forward it upstream or refuse it, and this says so rather than guessing what upstream
    would have replied. Everything else is an answer out of a zone EDS holds.

    ``authority`` is the section a resolver uses to go on - the zone's NS records on a delegation,
    its SOA on an NXDOMAIN - and is empty on a question that was simply answered.
    """

    name: str = ""
    type: str = ""
    #: Whether a zone here covers the name.
    authoritative: bool = False
    #: :data:`NOERROR`, :data:`NXDOMAIN`, :data:`REFUSED` or :data:`SERVFAIL`.
    rcode: str = ""
    #: The zone the answer came out of. Empty when none covers the name.
    zone: str = ""
    answers: list[AnswerRecord] = field(default_factory=list)
    authority: list[AnswerRecord] = field(default_factory=list)

    @staticmethod
    def from_json(document: Any) -> "Answer":
        return Answer(
            _json.text(document, "name"), _json.text(document, "type"),
            _json.flag(document, "authoritative"), _json.text(document, "rcode"),
            _json.text(document, "zone"),
            [AnswerRecord.from_json(r) for r in _json.documents(document, "answers")],
            [AnswerRecord.from_json(r) for r in _json.documents(document, "authority")])

    @property
    def is_answered(self) -> bool:
        """Whether the question was answered out of a zone here, with records."""
        return self.rcode == NOERROR and bool(self.answers)


@dataclass
class DeleteZoneResult:
    """How many records went with a deleted zone.

    The count is the point: deleting a zone takes its records with it, and the number is the only
    thing that says how much was in it.
    """

    deleted_records: int = 0

    @staticmethod
    def from_json(document: Any) -> "DeleteZoneResult":
        return DeleteZoneResult(_json.number(document, "deletedRecords"))
