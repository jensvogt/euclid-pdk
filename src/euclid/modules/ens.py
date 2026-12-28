"""ENS - euclid's notification module: topics, published messages, and the subscriptions that
deliver them onward.

One object, :class:`EuclidEns`, built from a session that has already logged in::

    ens = Euclid.for_server(url).login("jens", "secret").ens()
    topic = ens.create_topic("order-events")

    ens.subscribe(topic.ern, eqs.get_queue_ern("orders"))
    ens.publish_message(topic.ern, '{"order": 17}')

A subscription delivers to a queue, a bucket or an email address, and may filter on a message's
attributes - see :meth:`~EuclidEns.subscribe`.

The difference from EQS is what happens to a message once it is there. A queue holds a message
until a consumer takes it; a topic hands each message to every subscriber and keeps it as a record
of having done so. So there is no receive here, and no receipt handle: a subscriber consumes from
its own queue - or bucket, or mailbox - which is where the message was delivered.

Three things about a topic can be changed while it is in service. :meth:`~EuclidEns.stop_topic`
holds delivery without refusing publishers - what arrives meanwhile is kept and fanned out when the
topic is started again - which is what a subscriber being redeployed asks for.
:meth:`~EuclidEns.set_topic_retention` says how long a published message is kept at all, since a
topic is fanned out at publish time and nothing else would ever remove it. And
:meth:`~EuclidEns.set_topic_max_message_length` says how large one may be. All three apply to what
is published from here on; what the topic already holds was accepted under the rules of its own day
and is left alone.
"""

from __future__ import annotations

from typing import Any, Mapping

from ..dto.com import Variant
from ..dto.ens import (Email, Message, Topic, CreateTopicResult, ListTopicsResult, MessageAttribute,
                       MessageCount, MessagesResult, ResendResult, SubscribeResult, Subscription,
                       TopicDeleteAfterDeliveryResult, TopicMaxMessageLengthResult, TopicMetadata,
                       TopicRetentionResult, TopicStateResult, UpdateMessageBodyResult)
from ..exceptions import EuclidServiceError
from ..match import PREFIX, with_match
from .base import ModuleClient

__all__ = ["EuclidEns", "TARGET", "QUEUE", "BUCKET", "EMAIL", "ACTIVE", "INACTIVE",
           "DEFAULT_MAX_MESSAGE_LENGTH", "RUNNING", "STOPPED",
           "INSTALLATION_RETENTION", "RETENTION_FOREVER", "EVERY_NAMESPACE"]

TARGET = "ens"

#: What a subscription delivers to: an EQS queue, by its ERN...
QUEUE = "SQS"
#: ...an ESM bucket, by its ERN, each message becoming an object named
#: ``<topic>/<yyyy>/<mm>/<dd>/<messageId>.<json|xml|txt>``...
BUCKET = "ESM"
#: ...or an email address, if the installation has email enabled.
EMAIL = "EMAIL"

#: What a subscription's ``status`` reads as: delivered to...
ACTIVE = "ACTIVE"
#: ...or passed over - see :meth:`EuclidEns.set_subscription_status`.
INACTIVE = "INACTIVE"

#: The largest message a topic accepts, in bytes.
DEFAULT_MAX_MESSAGE_LENGTH = 1024 * 1024

#: What a topic's ``status`` reads as: delivering what is published to it...
RUNNING = "RUNNING"
#: ...or holding it until somebody starts the topic again.
STOPPED = "STOPPED"

#: The retention period that means "whatever the installation says", rather than a number of
#: seconds of this topic's own - see :meth:`EuclidEns.set_topic_retention`.
INSTALLATION_RETENTION = 0

#: The retention period that keeps every message published to the topic. Not a very large number of
#: seconds: the server stores such a message with no expiry at all, which is what its TTL index
#: ignores, so nothing is ever going to remove it. The topic then grows without limit and only
#: :meth:`EuclidEns.purge_topic` empties it - see :meth:`EuclidEns.set_topic_retention`.
RETENTION_FOREVER = -1

#: What the server reads as "every namespace of this account" where a namespace is asked for -
#: see :meth:`EuclidEns.purge_all_topics`.
EVERY_NAMESPACE = ""


class EuclidEns(ModuleClient):
    """ENS's operations, on the credentials of the session that created it.

    Built by :meth:`euclid.EuclidSession.ens` rather than directly, so that it shares that
    session's identity, namespace and connection settings - and follows them as they change.
    """

    target = TARGET

    # -- topics ------------------------------------------------------------------------------

    def create_topic(self, name: str,
                     max_message_length: int = DEFAULT_MAX_MESSAGE_LENGTH) -> CreateTopicResult:
        """Creates a topic, and returns the ERN everything else names it by."""
        return CreateTopicResult.from_json(self._call("create-topic", {
            "name": name, "maxMessageLength": max_message_length}))

    def delete_topic(self, ern: str) -> None:
        """Deletes a topic, its messages and its subscriptions."""
        self._call("delete-topic", {"ern": ern})

    def list_topics(self, prefix: str = "", page_size: int = 10, page_index: int = 0,
                    sort_column: str = "name", sort_direction: str = "asc",
                    match_type: str = PREFIX) -> ListTopicsResult:
        """One page of topics, and how many exist in total.

        :param match_type: how ``prefix`` is matched - :data:`~euclid.match.PREFIX`,
            :data:`~euclid.match.ENDS_WITH`, :data:`~euclid.match.CONTAINS` or
            :data:`~euclid.match.REGEX`. See :mod:`euclid.match`.
        """
        return ListTopicsResult.from_json(self._call("list-topics", with_match({
            "prefix": prefix, "pageSize": page_size, "pageIndex": page_index,
            "sortColumn": sort_column, "sortDirection": sort_direction}, match_type)))

    def count_topics(self, prefix: str = "", match_type: str = PREFIX) -> int:
        """How many topics there are, optionally only those whose name matches.

        The total of a one-row :meth:`list_topics`, which is how ``euclid-cli ens get-topic-count``
        answers it too: there is no counting action of its own.
        """
        return self.list_topics(prefix, page_size=1, match_type=match_type).total

    def get_topic(self, name_or_ern: str) -> Topic:
        """One topic, by name or by ERN.

        What comes back is exactly what :meth:`list_topics` describes each of its own with -
        the ERN, the owner, retention, tags, how much it holds and what has been published through it - so this is the single-topic form of a listing rather than another view of one.

        A value starting with ``ern:`` is taken as an ERN and names one topic in the
        installation; anything else is a name and is resolved in the session's own account and
        namespace, the way :meth:`get_topic_ern` resolves one.
        """
        payload = {"ern": name_or_ern} if name_or_ern.startswith("ern:") else {"name": name_or_ern}
        return Topic.from_json(self._call("get-topic", payload).get("topic"))

    def get_message(self, message_id: str) -> Message:
        """One message, by its id.

        The message id, not a receipt handle: a receipt handle belongs to one delivery and is void
        once that delivery's claim has expired, while the id names the message for as long as it
        exists - and asking about a message is something one does after the fact.

        What comes back is what :meth:`list_messages` describes each of its own with: the body, the
        attributes, the topic it belongs to, its status and its timestamps.
        """
        return Message.from_json(self._call("get-message", {"messageId": message_id}).get("message"))

    def get_topic_ern(self, name: str) -> str:
        """The ERN of the topic of this name, in the session's account and namespace."""
        return self._text("get-topic-ern", {"name": name}, "ern")

    def exists_topic(self, name: str) -> bool:
        """Whether a topic exists.

        Three answers, not two. ``True`` and ``False`` are the ones a caller expects; the third is
        an :class:`~euclid.exceptions.EuclidServiceError`, and it is the one that matters. An
        expired session, an unreachable gateway or a refused permission is not the same as "not
        there", and returning ``False`` for them would have callers deleting and recreating things
        over an outage. Only HTTP 404 - the answer that actually says it is absent - becomes
        ``False``; everything else is raised.

        :param name: name of the topic, resolved in the session's account and namespace.
        :raises EuclidServiceError: if the question could not be answered.
        """
        try:
            self.get_topic_ern(name)
        except EuclidServiceError as error:
            if error.status == 404:
                return False
            raise
        return True

    def get_topic_metadata(self, ern: str) -> TopicMetadata:
        """Where a topic lives, how much has been published to it, and whether it is delivering.

        ``held`` is the useful half of a stopped topic: it says how much has piled up waiting for
        :meth:`start_topic`, which is what decides whether starting it is a moment's work or a fan-out
        of a fortnight's traffic.
        """
        return TopicMetadata.from_json(self._call("get-topic-metadata", {"ern": ern}))

    def stop_topic(self, ern: str) -> TopicStateResult:
        """Stops a topic delivering, without stopping it accepting.

        A stopped topic still takes what is published to it and stores it - it simply does not fan
        it out. That is the point: a subscriber being redeployed, or a downstream system taken down
        for the evening, is a reason to hold delivery rather than to lose what arrives meanwhile.
        Those messages are kept and delivered oldest first when :meth:`start_topic` runs.

        Nothing already delivered is affected: a message on a subscriber's queue belongs to that
        queue, and this is about what happens next.
        """
        return TopicStateResult.from_json(self._call("stop-topic", {"ern": ern}))

    def start_topic(self, ern: str) -> TopicStateResult:
        """Starts a topic delivering again, and hands its subscribers everything it held.

        The backlog goes out oldest first as part of this call, so a topic that collected a
        fortnight of traffic is a fortnight of fan-out here - the result's ``released`` says how
        many messages went. The server works a page at a time and marks each message as it goes, so
        a start that is interrupted has delivered a prefix rather than nothing, and running it again
        picks up where it stopped.

        Starting a topic that was never stopped is not an error: there is nothing held, nothing is
        released, and the status simply reads ``RUNNING``.
        """
        return TopicStateResult.from_json(self._call("start-topic", {"ern": ern}))

    def resend_messages(self, ern: str, message_id: str = "", background: bool = False) -> ResendResult:
        """Hands what a topic still holds to its subscribers again, oldest first.

        A topic is not consumed the way a queue is: publishing fans a message out there and then,
        and what stays behind is the record of what was published - kept for the topic's retention
        period, and once a subscriber has consumed the queue message it received, that record is the
        only copy left. This is the way back to it for a subscriber that was down, one subscribed
        after the fact, or one that acknowledged a message and then failed to process it.

        **It goes to every subscriber**, not only the one that missed something. A consumer that is
        idempotent does not care; one that is not will double-process. On a busy topic, name a
        single ``message_id`` rather than replaying a fortnight of traffic to everybody.

        Messages held because the topic was stopped are not resent - they have never been delivered
        at all, and :meth:`start_topic` is what releases them and marks them delivered. They are
        counted in the result's ``held`` instead. A stopped topic is refused outright, for the same
        reason: it delivers nothing by somebody's decision, and this would be the way around that.

        :param message_id: resend only this message, as :meth:`list_messages` reports its id; empty
            resends everything the topic holds. One belonging to another topic is refused rather
            than fanned out to subscriptions it was never published to.
        :param background: answer as soon as the server has counted what it is about to hand over,
            rather than when it has finished. What a topic with a long retention wants: resending a
            fortnight of traffic outlasts the request, and inline the caller waits for all of it,
            gets a timeout anyway, and the resending carries on invisibly behind the abandoned
            request. Nothing is resumed if the server stops partway and nothing needs to be - a
            resend removes nothing, so asking again hands over all of them, the ones already sent
            for a second time. That is the same replay this call always is. Cannot be combined with
            ``message_id``: one delivery is not worth a status the caller then has to chase, and
            the server refuses the pair rather than quietly ignoring one of them.
        """
        return ResendResult.from_json(self._call("resend-messages", {
            "ern": ern, "messageId": message_id, "async": background}))

    def set_topic_retention(self, ern: str, retention_period: int) -> TopicRetentionResult:
        """Sets how long a message published to this topic is kept, in seconds.

        Worth setting. A topic is fanned out at publish time, so nothing ever consumes its messages
        and nothing else removes them: without a retention period the collection only grows, and
        because every topic shares it, one busy topic is paid for by every publish in the
        installation.

        :param retention_period: seconds; :data:`INSTALLATION_RETENTION` to follow
            ``euclid.modules.ens.retention-period`` as it changes rather than freezing a copy of
            whatever it says today; or :data:`RETENTION_FOREVER` to keep every message published to
            this topic.
        :raises ValueError: if the period is below :data:`RETENTION_FOREVER`, which the server
            refuses anyway - this just says so before the round trip.

        The change applies to messages published afterwards; the ones already stored keep the expiry
        they were given, since that is stamped on each message rather than looked up when it is read.
        """
        # -1 is the one negative that means something: keep everything. Anything below it is a typo
        # the server refuses too, said here so that it costs no round trip.
        if retention_period < RETENTION_FOREVER:
            raise ValueError("retention_period has to be seconds, 0 to follow the installation default, "
                             "or -1 to keep messages forever")
        return TopicRetentionResult.from_json(self._call("set-topic-retention", {
            "ern": ern, "retentionPeriod": retention_period}))

    def set_topic_max_message_length(self, ern: str,
                                     max_message_length: int) -> TopicMaxMessageLengthResult:
        """Changes the largest message this topic accepts, in bytes.

        Applies to what is published from here on. A message already in the topic was accepted under
        the rule in force when it arrived, and lowering the limit is not a reason to go back and lose
        it.

        Unlike a queue's limit, zero is not "follow the installation's default" here - it is a topic
        that accepts nothing, and the server refuses it. Taking nothing for a while is what
        :meth:`stop_topic` is for, and that says so reversibly.

        :raises ValueError: if the limit is not positive, which the server refuses anyway - this
            just says so before the round trip.
        """
        if max_message_length <= 0:
            raise ValueError("max_message_length has to be a positive number of bytes; "
                             "stop_topic is how a topic stops taking anything")
        return TopicMaxMessageLengthResult.from_json(self._call("set-topic-max-message-length", {
            "ern": ern, "maxMessageLength": max_message_length}))

    def set_topic_delete_after_delivery(self, ern: str,
                                        delete_after_delivery: bool = True
                                        ) -> TopicDeleteAfterDeliveryResult:
        """Makes a topic drop each message once every subscription has it, rather than keeping it
        for the retention period.

        Off until it is turned on here, which is how topics have always behaved and how one created
        before this setting existed reads back.

        **"Handed to" is not "consumed".** A publish fans a message out to the subscriptions at
        once - one event per subscription, written to the event bus, which holds it until EQS has
        turned it into a queue message. With this on, the topic's own copy goes right after that,
        and the queue messages are what remain. A message published while the topic is stopped is
        held rather than handed on, and goes when :meth:`start_topic` delivers it; a message on a
        topic with *no* subscription has been handed to nobody, so it is kept for the retention
        period as on any topic rather than quietly lost undelivered.

        **What it costs is :meth:`resend_messages`.** That works from the topic's record of what
        was published, so a message this deletes cannot be sent again - a subscriber that was down,
        was subscribed after the fact, or acknowledged a message and then failed to process it has
        no way back to it. The trade is a topic that does not grow against a topic that can be
        replayed, and it is worth making deliberately.

        Applies to what is published from here on. The messages already held were delivered under
        the old rule and stay until their retention runs out - turning this on is not a purge, and
        :meth:`purge_topic` is what is.
        """
        return TopicDeleteAfterDeliveryResult.from_json(
            self._call("set-topic-delete-after-delivery", {
                "ern": ern, "deleteAfterDelivery": delete_after_delivery}))

    def purge_topic(self, ern: str) -> None:
        """Deletes every message a topic has kept, leaving the topic and its subscriptions in place.

        It does not un-deliver anything: a message already handed to a subscriber is on that
        subscriber's queue and belongs to it now.
        """
        self._call("purge-topic", {"ern": ern})

    def purge_all_topics(self, region: str = "", account_id: str = "",
                         namespace: str | None = None) -> None:
        """Purges every topic of one namespace, which defaults to this session's own.

        As blunt as it sounds, and there is no undo: it exists for a test environment between runs.

        :param namespace: the namespace to empty. Left as None it is the session's own;
            :data:`EVERY_NAMESPACE` empties every namespace of the account, which is a different
            and much larger thing to ask for.
        """
        self._call("purge-all-topics", {
            "region": region or self._session.region,
            "accountId": account_id or self._session.account_id,
            "nameSpace": self._session.namespace if namespace is None else namespace})

    def add_topic_tag(self, ern: str, key: str, value: str) -> None:
        """Tags a topic."""
        self._call("add-topic-tag", {"ern": ern, "key": key, "value": value})

    def set_topic_tag(self, ern: str, key: str, value: str) -> None:
        """Sets the value of a tag the topic already has."""
        self._call("set-topic-tag", {"ern": ern, "key": key, "value": value})

    def delete_topic_tag(self, ern: str, key: str) -> None:
        """Removes a tag from a topic."""
        self._call("delete-topic-tag", {"ern": ern, "key": key})

    # -- messages ----------------------------------------------------------------------------

    def publish_message(self, topic_ern: str, body: str, attributes: Mapping[str, Any] | None = None,
                        priority: str = "") -> str:
        """Publishes a message to a topic, and returns the ID the server gave it.

        Every subscription on the topic gets a copy, each on its own queue and each consumed
        independently: a subscriber that is slow or stopped delays nobody else, and a message
        already delivered is not withdrawn if the subscription is later removed.

        ``priority`` is ``"LOW"``, ``"MEDIUM"`` or ``"HIGH"``, and travels with the message onto
        the queues it is delivered to.
        """
        payload: dict[str, Any] = {"ern": topic_ern, "body": body,
                                   "attributes": Variant.map_to_json(attributes)}
        if priority:
            payload["priority"] = priority
        return self._text("publish-message", payload, "messageId")

    def list_messages(self, topic_ern: str, page_size: int = 10, page_index: int = 0,
                      sort_column: str = "created", sort_direction: str = "asc") -> MessagesResult:
        """One page of the messages a topic has kept, and how many it holds in total."""
        return MessagesResult.from_json(self._call("list-messages", {
            "topicErn": topic_ern, "pageSize": page_size, "pageIndex": page_index,
            "sortColumn": sort_column, "sortDirection": sort_direction}))

    def get_message_count(self, ern: str) -> MessageCount:
        """A topic's message counters: what is on it, what went out, and what had to go out again."""
        return MessageCount.from_json(self._call("get-message-count", {"ern": ern}))

    def update_message_body(self, message_id: str, body: str) -> UpdateMessageBodyResult:
        """Replaces the body of a message already published to a topic.

        The whole body, not part of it. The message keeps its ID and its attributes; the body, its
        size and its content type are what change.

        What this reaches is the copy ENS still holds - what :meth:`list_messages` and
        :meth:`get_message` answer with, and what :meth:`resend_messages` would send. A topic fans a
        message out to its subscribers when it is published, so the copies that already left are
        past changing: this corrects the record rather than the delivery, which is the opposite of
        what one would assume.

        The topic's maximum message length applies exactly as it does to :meth:`publish_message`.
        """
        return UpdateMessageBodyResult.from_json(self._call("update-message-body", {
            "messageId": message_id, "body": body}))

    def get_message_attribute(self, message_id: str, key: str) -> MessageAttribute:
        """One attribute of one published message.

        The attribute's name travels as ``key`` throughout ENS and as ``name`` in most of EQS - the
        server's own asymmetry, reproduced rather than papered over.
        """
        return MessageAttribute.from_json(self._call("get-message-attribute", {
            "messageId": message_id, "key": key}))

    def set_message_attribute(self, message_id: str, key: str, value: Any) -> MessageAttribute:
        """Sets one attribute of one published message, creating it if it was not there.

        The value is a :class:`~euclid.dto.com.Variant` or a plain Python value to be tagged as one.
        """
        return MessageAttribute.from_json(self._call("set-message-attribute", {
            "messageId": message_id, "key": key, "value": Variant.of(value).to_json()}))

    # -- subscriptions -----------------------------------------------------------------------

    def subscribe(self, topic_ern: str, target_ern: str, target_type: str = QUEUE,
                  filter: Mapping[str, str] | None = None) -> SubscribeResult:
        """Delivers a topic's messages onward from now on - to a queue, a bucket or an address.

        A message published before this call is not delivered retrospectively - a subscription says
        what happens next.

        Subscribing the same target again is the same subscription, with the same ERN: it keeps its
        status, and its filter too unless this call names one.

        :param target_ern: the ERN of a queue or bucket, or for :data:`EMAIL` the address itself.
        :param target_type: :data:`QUEUE`, :data:`BUCKET` or :data:`EMAIL`. A bucket needs
            ``esm:put-object`` on it, refused with HTTP 403 otherwise; an email's subject is the
            message's ``subject`` attribute, or else the topic's name.
        :param filter: message attribute names, each with a regular expression. Only a message that
            has every one of them, each matching as a whole, is delivered: ``"shop"`` does not
            match ``workshop``. None or empty delivers everything, or leaves the filter of an
            existing subscription alone - :meth:`set_subscription_filter` is what removes one.
        """
        payload: dict[str, Any] = {"sourceErn": topic_ern, "type": target_type, "targetErn": target_ern}
        if filter:
            payload["filter"] = dict(filter)
        return SubscribeResult.from_json(self._call("subscribe", payload))

    def set_subscription_status(self, ern: str, status: str) -> Subscription:
        """Switches one subscription off, or on again, leaving the topic's others alone.

        Nothing is held for it: what is published while it is :data:`INACTIVE` is never delivered
        to it. To have messages wait instead, :meth:`stop_topic`.

        :param ern: the subscription's own ERN.
        :param status: :data:`ACTIVE` or :data:`INACTIVE`.
        """
        return Subscription.from_json(self._call("set-subscription-status", {"ern": ern, "status": status}))

    def set_subscription_filter(self, ern: str, filter: Mapping[str, str]) -> Subscription:
        """Replaces one subscription's filter; an empty one removes it, so everything is delivered.

        :param ern: the subscription's own ERN.
        :param filter: as :meth:`subscribe` takes it.
        """
        return Subscription.from_json(self._call("set-subscription-filter", {
            "ern": ern, "filter": dict(filter)}))

    def unsubscribe(self, ern: str) -> None:
        """Removes a subscription, by the ERN :meth:`subscribe` returned - not the topic's, and not
        the queue's."""
        self._call("unsubscribe", {"ern": ern})

    def list_subscriptions(self, topic_ern: str) -> list[Subscription]:
        """Every subscription currently registered on a topic."""
        subscriptions = self._call("list-subscriptions", {"topicErn": topic_ern}).get("subscriptions")
        return [Subscription.from_json(s) for s in subscriptions] if isinstance(subscriptions, list) else []

    def list_emails(self, topic_ern: str, status: str = "", limit: int = 100) -> list[Email]:
        """The emails a topic's :data:`EMAIL` subscriptions have not sent: waiting, being sent, or
        given up on. A sent one is deleted, so an empty list is the healthy answer.

        :param status: only ``PENDING``, ``SENDING`` or ``FAILED`` ones; empty for all.
        :param limit: at most this many, which the server holds to between 1 and 1000.
        """
        payload: dict[str, Any] = {"topicErn": topic_ern, "limit": limit}
        if status:
            payload["status"] = status
        emails = self._call("list-emails", payload).get("emails")
        return [Email.from_json(e) for e in emails] if isinstance(emails, list) else []
