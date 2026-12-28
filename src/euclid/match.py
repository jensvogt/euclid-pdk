"""How a list action's search text is matched against a name.

Every list action that takes a ``prefix`` also takes a match type, which says what the text is:

    session.eqs().list_queues("orders", match_type=CONTAINS)
    session.esm().list_objects(bucket_ern, r"^2026/q[34]/.*\\.pdf$", match_type=REGEX)

The field is still called ``prefix`` on the wire whatever the type - the server kept the one name
so that every list request is built alike - and these methods keep the parameter name for the same
reason. Only :data:`REGEX` reads the text as an expression; the other three take it literally, so a
search for ``a.b`` does not also find ``aXb``.

A regular expression is MongoDB's (PCRE), unanchored: it matches anywhere in the name unless it
starts with ``^`` or ends with ``$``. The server refuses one it cannot compile with HTTP 400 rather
than answering an empty page, which would read as "nothing matched". It is not compiled here:
Python's ``re`` and the server's dialect disagree at the edges, and a check that refused what the
server accepts would be worse than none.
"""

from __future__ import annotations

from typing import Any, MutableMapping

__all__ = ["PREFIX", "ENDS_WITH", "CONTAINS", "REGEX", "MATCH_TYPES", "with_match", "with_bulk_match"]

#: The name starts with the text - what every list action did before match types existed.
PREFIX = "prefix"
#: The name ends with the text.
ENDS_WITH = "endsWith"
#: The text appears anywhere in the name.
CONTAINS = "contains"
#: The text is a regular expression - see the module documentation for its dialect.
REGEX = "regex"

MATCH_TYPES = (PREFIX, ENDS_WITH, CONTAINS, REGEX)


def with_match(payload: MutableMapping[str, Any], match_type: str) -> MutableMapping[str, Any]:
    """Adds ``matchType`` to a list request, unless it is the default.

    Left out for :data:`PREFIX` rather than sent, so a request that asks for nothing new is the
    request an older server already understood. An unknown type raises here: the server would
    refuse it too, and a typo is cheaper to find before the round trip.

    :raises ValueError: if ``match_type`` is not one of :data:`MATCH_TYPES`.
    """
    if match_type not in MATCH_TYPES:
        raise ValueError(f"match_type must be one of {', '.join(MATCH_TYPES)}, not {match_type!r}")
    if match_type != PREFIX:
        payload["matchType"] = match_type
    return payload


def with_bulk_match(payload: MutableMapping[str, Any], match_type: str) -> MutableMapping[str, Any]:
    """:func:`with_match`, for the actions that change every object they match.

    One rule more: a match type other than :data:`PREFIX` needs a text. No prefix has always meant
    the whole bucket, but a pattern that is empty is one that went missing on the way - and taking
    it for the whole bucket would delete what nobody named. The server refuses it too.

    :raises ValueError: for an unknown match type, or a pattern with no text.
    """
    if match_type != PREFIX and match_type in MATCH_TYPES and not payload.get("prefix"):
        raise ValueError(f"match_type {match_type!r} needs a text to match; "
                         "leave it out to mean the whole bucket")
    return with_match(payload, match_type)
