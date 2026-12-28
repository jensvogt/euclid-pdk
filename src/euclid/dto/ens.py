"""The shapes ENS sends back.

Parsed the same defensive way as every other module's. Where a type here looks like one in
:mod:`euclid.dto.eqs`, it is not the same type: a topic's message has no receipt handle and no
visibility, because nothing leases it - it is delivered to the topic's subscribers and kept as a
record of that. The server keeps them apart for the same reason, so this does too.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import _json
from .com import Variant

__all__ = [
    "Topic",
    "Message",
    "MessageAttribute",
    "Subscription",
    "Email",
    "CreateTopicResult",
    "ListTopicsResult",
    "MessagesResult",
    "TopicMetadata",
    "MessageCount",
    "SubscribeResult",
    "TopicStateResult",
    "UpdateMessageBodyResult",
    "TopicRetentionResult",
    "TopicMaxMessageLengthResult",
    "TopicDeleteAfterDeliveryResult",
]


# -- resources -----------------------------------------------------------------------------------


@dataclass
class Topic:
    """A topic: what a publisher publishes to, and what subscriptions hang off."""

    name: str = ""
    owner: str = ""
    ern: str = ""
    tags: dict[str, str] = field(default_factory=dict)
    size: int = 0
    messages: int = 0
    max_message_length: int = 0
    #: ``RUNNING`` or ``STOPPED`` - see :meth:`~euclid.modules.ens.EuclidEns.stop_topic`. A stopped
    #: topic still accepts what is published to it; it holds it rather than fanning it out.
    status: str = ""
    #: How long a published message is kept, in seconds. Zero means this topic has never been told
    #: what it wants and follows the installation's default as that changes.
    retention_period: int = 0
    created: str = ""
    modified: str = ""

    @staticmethod
    def from_json(document: Any) -> "Topic":
        return Topic(
            _json.text(document, "name"), _json.text(document, "owner"), _json.text(document, "ern"),
            _json.string_map(document, "tags"), _json.number(document, "size"),
            _json.number(document, "messages"), _json.number(document, "maxMessageLength"),
            _json.text(document, "status"), _json.number(document, "retentionPeriod"),
            _json.text(document, "created"), _json.text(document, "modified"))


@dataclass
class Message:
    """One message published to a topic."""

    ern: str = ""
    topic_ern: str = ""
    message_id: str = ""
    status: str = ""
    body: str = ""
    content_type: str = ""
    attributes: dict[str, Variant] = field(default_factory=dict)
    last_received: str = ""
    created: str = ""
    modified: str = ""

    @staticmethod
    def from_json(document: Any) -> "Message":
        attributes = document.get("attributes") if isinstance(document, dict) else None
        return Message(
            _json.text(document, "ern"), _json.text(document, "topicErn"),
            _json.text(document, "messageId"), _json.text(document, "status"),
            _json.text(document, "body"), _json.text(document, "contentType"),
            Variant.map_from_json(attributes), _json.text(document, "lastReceived"),
            _json.text(document, "created"), _json.text(document, "modified"))


@dataclass
class MessageAttribute:
    """One attribute of one message.

    The wire field is ``key`` here and ``name`` in EQS - the same thing under two names, which this
    SDK reproduces rather than papers over, so that a request built from this documentation matches
    what the server and euclid-cli exchange.
    """

    message_id: str = ""
    key: str = ""
    value: Variant = field(default_factory=lambda: Variant("string", ""))

    @staticmethod
    def from_json(document: Any) -> "MessageAttribute":
        value = document.get("value") if isinstance(document, dict) else None
        return MessageAttribute(_json.text(document, "messageId"), _json.text(document, "key"),
                                Variant.from_json(value))


@dataclass
class Subscription:
    """A standing instruction to deliver a topic's messages onward - to a queue, a bucket or an
    email address, as ``type`` says."""

    ern: str = ""
    source_ern: str = ""
    type: str = ""
    #: Where messages go: a queue's or a bucket's ERN, or an email address.
    target_ern: str = ""
    created: str = ""
    modified: str = ""
    #: ``ACTIVE``, or ``INACTIVE`` while nothing is delivered. Empty from a server that predates it.
    status: str = ""
    #: The expressions a message's attributes have to match; empty when everything is delivered.
    filter: dict[str, str] = field(default_factory=dict)

    @staticmethod
    def from_json(document: Any) -> "Subscription":
        return Subscription(
            _json.text(document, "ern"), _json.text(document, "sourceErn"), _json.text(document, "type"),
            _json.text(document, "targetErn"), _json.text(document, "created"),
            _json.text(document, "modified"), _json.text(document, "status"),
            _json.string_map(document, "filter"))


@dataclass
class Email:
    """An email a topic's subscriptions have not delivered. One that was sent is no longer kept."""

    email_id: str = ""
    message_id: str = ""
    subscription_ern: str = ""
    recipient: str = ""
    subject: str = ""
    #: ``PENDING``, ``SENDING`` or ``FAILED``.
    status: str = ""
    attempts: int = 0
    #: Why the last attempt failed; empty before the first.
    last_error: str = ""
    created: str = ""
    #: When it is tried next. Only a pending one has a next attempt.
    next_attempt_at: str = ""
    #: When the record itself is removed, if it is going to be.
    expire_at: str = ""

    @staticmethod
    def from_json(document: Any) -> "Email":
        return Email(
            _json.text(document, "emailId"), _json.text(document, "messageId"),
            _json.text(document, "subscriptionErn"), _json.text(document, "recipient"),
            _json.text(document, "subject"), _json.text(document, "status"),
            _json.number(document, "attempts"), _json.text(document, "lastError"),
            _json.text(document, "created"), _json.text(document, "nextAttemptAt"),
            _json.text(document, "expireAt"))


# -- what the actions answer with ------------------------------------------------------------------


@dataclass
class CreateTopicResult:
    """A newly created topic: its name, and the ERN everything else names it by."""

    name: str = ""
    ern: str = ""

    @staticmethod
    def from_json(document: Any) -> "CreateTopicResult":
        return CreateTopicResult(_json.text(document, "name"), _json.text(document, "ern"))


@dataclass
class ListTopicsResult:
    """One page of topics, and how many exist in total."""

    topics: list[Topic] = field(default_factory=list)
    total: int = 0

    @staticmethod
    def from_json(document: Any) -> "ListTopicsResult":
        return ListTopicsResult([Topic.from_json(t) for t in _json.documents(document, "topics")],
                                _json.number(document, "total"))


@dataclass
class MessagesResult:
    """One page of a topic's messages, and how many it holds in total."""

    messages: list[Message] = field(default_factory=list)
    total: int = 0

    @staticmethod
    def from_json(document: Any) -> "MessagesResult":
        return MessagesResult([Message.from_json(m) for m in _json.documents(document, "messages")],
                              _json.number(document, "total"))


@dataclass
class TopicMetadata:
    """Where a topic lives, how much has been published to it, and whether it is delivering."""

    region: str = ""
    account_id: str = ""
    owner: str = ""
    namespace: str = ""
    name: str = ""
    ern: str = ""
    size: int = 0
    messages: int = 0
    #: ``RUNNING`` or ``STOPPED``.
    status: str = ""
    #: How long a published message is kept, in seconds; zero follows the installation's default.
    retention_period: int = 0
    #: Whether the topic drops each message as soon as every subscription has it, rather than
    #: keeping it for the retention period - see
    #: :meth:`~euclid.modules.ens.EuclidEns.set_topic_delete_after_delivery`.
    delete_after_delivery: bool = False
    #: How many messages are waiting for this topic to be started again. Nothing but a stopped
    #: topic - or one that was stopped - has any.
    held: int = 0

    @staticmethod
    def from_json(document: Any) -> "TopicMetadata":
        return TopicMetadata(
            _json.text(document, "region"), _json.text(document, "accountId"),
            _json.text(document, "owner"), _json.text(document, "nameSpace"),
            _json.text(document, "name"), _json.text(document, "ern"), _json.number(document, "size"),
            _json.number(document, "messages"), _json.text(document, "status"),
            _json.number(document, "retentionPeriod"),
            _json.flag(document, "deleteAfterDelivery"), _json.number(document, "held"))


@dataclass
class MessageCount:
    """A topic's message counters - the server's own three, which are not a queue's.

    A topic does not hold a backlog the way a queue does, so these count delivery rather than
    state: what is on the topic, what has gone out to subscribers, and what had to go out again.
    """

    ern: str = ""
    available: int = 0
    send: int = 0
    resend: int = 0

    @staticmethod
    def from_json(document: Any) -> "MessageCount":
        return MessageCount(
            _json.text(document, "ern"), _json.number(document, "available"),
            _json.number(document, "send"), _json.number(document, "resend"))


@dataclass
class UpdateMessageBodyResult:
    """What a message looks like after its body was replaced.

    ``previous_size`` is the one thing a caller cannot go back and check: the body it replaced is
    gone by the time the answer arrives.
    """

    message_id: str = ""
    topic_ern: str = ""
    size: int = 0
    previous_size: int = 0
    content_type: str = ""

    @staticmethod
    def from_json(document: Any) -> "UpdateMessageBodyResult":
        return UpdateMessageBodyResult(
            _json.text(document, "messageId"), _json.text(document, "topicErn"),
            _json.number(document, "size"), _json.number(document, "previousSize"),
            _json.text(document, "contentType"))


@dataclass
class TopicStateResult:
    """A topic after being started or stopped, and what starting it let go.

    ``released`` is how many held messages were delivered to the topic's subscriptions on the way -
    zero for a stop, and zero for a start of a topic that was never stopped. It is delivery rather
    than a promise of it: the messages went to the subscriptions as they went out.
    """

    ern: str = ""
    #: ``RUNNING`` or ``STOPPED``, as it now stands.
    status: str = ""
    released: int = 0

    @staticmethod
    def from_json(document: Any) -> "TopicStateResult":
        return TopicStateResult(_json.text(document, "ern"), _json.text(document, "status"),
                                _json.number(document, "released"))


@dataclass(frozen=True)
class ResendResult:
    """What a resend handed over, and what it passed by.

    ``held`` is the number that says a resend was not the right command: those messages were
    published while the topic was stopped and have never been delivered at all, so
    :meth:`EuclidEns.start_topic` is what releases them. A resend leaves them alone, because
    delivering one from here would hand it over without marking it delivered and the next start
    would deliver it a second time.

    ``background`` says the server answered before handing over any of them, in which case
    ``messages`` is how many the topic held when the resend started and both counts are zero. The
    module log carries the finished figures.
    """

    ern: str = ""
    #: How many messages went to the topic's subscriptions again; zero when ``background``.
    resent: int = 0
    #: How many were passed over as never having been delivered; zero when ``background``.
    held: int = 0
    #: How many the topic held when a background resend started, zero otherwise.
    messages: int = 0
    #: Whether the server is still handing them over.
    background: bool = False

    @staticmethod
    def from_json(document: Any) -> "ResendResult":
        return ResendResult(_json.text(document, "ern"), _json.number(document, "resent"),
                            _json.number(document, "held"), _json.number(document, "messages"),
                            _json.flag(document, "async"))


@dataclass
class TopicRetentionResult:
    """A topic's retention period after setting it, in seconds.

    Zero means the installation's own; -1 means the topic keeps everything published to it.
    """

    ern: str = ""
    retention_period: int = 0

    @staticmethod
    def from_json(document: Any) -> "TopicRetentionResult":
        return TopicRetentionResult(_json.text(document, "ern"), _json.number(document, "retentionPeriod"))


@dataclass
class TopicMaxMessageLengthResult:
    """A topic's message-size limit after setting it, in bytes.

    One number rather than EQS's two: a topic will not take a zero, so what it holds and what a
    publish is measured against cannot come apart the way a queue's can.
    """

    ern: str = ""
    max_message_length: int = 0

    @staticmethod
    def from_json(document: Any) -> "TopicMaxMessageLengthResult":
        return TopicMaxMessageLengthResult(_json.text(document, "ern"),
                                           _json.number(document, "maxMessageLength"))


@dataclass
class TopicDeleteAfterDeliveryResult:
    """Whether a topic now drops a message once every subscription has it."""

    ern: str = ""
    delete_after_delivery: bool = False

    @staticmethod
    def from_json(document: Any) -> "TopicDeleteAfterDeliveryResult":
        return TopicDeleteAfterDeliveryResult(_json.text(document, "ern"),
                                              _json.flag(document, "deleteAfterDelivery"))


@dataclass
class SubscribeResult:
    """A subscription as it now stands. ``ern`` is the subscription's own - what ``unsubscribe``
    takes.

    ``status`` and ``filter`` are worth reading when subscribing again: both are kept from before,
    so ``INACTIVE`` here means nothing is delivered until it is activated.
    """

    ern: str = ""
    source_ern: str = ""
    type: str = ""
    target_ern: str = ""
    status: str = ""
    filter: dict[str, str] = field(default_factory=dict)

    @staticmethod
    def from_json(document: Any) -> "SubscribeResult":
        return SubscribeResult(_json.text(document, "ern"), _json.text(document, "sourceErn"),
                               _json.text(document, "type"), _json.text(document, "targetErn"),
                               _json.text(document, "status"), _json.string_map(document, "filter"))
