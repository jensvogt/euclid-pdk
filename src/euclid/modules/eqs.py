"""EQS - euclid's queue module: queues, messages, leases, dead letter queues.

One object, :class:`EuclidEqs`, built from a session that has already logged in::

    eqs = Euclid.for_server(url).login("jens", "secret").eqs()
    queue = eqs.create_queue("orders")

    eqs.send_message(queue.ern, '{"order": 17}')
    for message in eqs.receive_messages(queue.ern, wait_time=20).messages:
        handle(message.body)
        eqs.delete_message(message.receipt_handle)

Receiving is a lease rather than a read: a message a consumer takes is invisible to every other
consumer until its visibility timeout expires, and deleting it with the receipt handle is what says
the work was done. A consumer that dies instead simply stops holding the lease, and the message
comes back - which is why the delete belongs after the work rather than before it.
"""

from __future__ import annotations

import math
import time
from typing import Any, Mapping, Sequence

from ..dto.com import Variant
from ..dto.eqs import (Queue, CreateQueueResult, ListQueuesResult, Message, MessageAttribute, MessageCount,
                       MessageMetadata, MessagesResult, QueueMaxMessageLengthResult, QueueMetadata,
                       QueueStatusResult, RedriveDlqResult, SendBatchResult, UpdateMessageBodyResult)
from ..exceptions import EuclidServiceError
from ..match import PREFIX, with_match
from .base import ModuleClient

__all__ = ["EuclidEqs", "TARGET", "DEFAULT_VISIBILITY", "DEFAULT_MAX_RETRIES",
           "DEFAULT_MAX_MESSAGE_LENGTH", "INSTALLATION_MAX_MESSAGE_LENGTH", "MAX_DELAY",
           "MAX_VISIBILITY", "EVERY_NAMESPACE"]

TARGET = "eqs"

#: How long a received message stays invisible before it goes back on the queue, in seconds.
DEFAULT_VISIBILITY = 30

#: How many times a message may be received before it goes to the dead letter queue.
DEFAULT_MAX_RETRIES = 3

#: The largest message a queue accepts, in bytes.
DEFAULT_MAX_MESSAGE_LENGTH = 1024 * 1024

#: The message-size limit that means "whatever the installation's default is" rather than a number
#: of bytes of this queue's own - see :meth:`EuclidEqs.set_queue_max_message_length`. Not "accepts
#: nothing", which is what a bare zero reads as.
INSTALLATION_MAX_MESSAGE_LENGTH = 0

#: The longest a queue may hold a sent message back, in seconds. The bound AWS SQS holds
#: DelaySeconds to, and euclid keeps it: a delay is for smoothing a burst, and anything longer is a
#: schedule rather than a queue.
MAX_DELAY = 900

#: The longest a message may stay invisible, in seconds - twelve hours, the bound AWS SQS holds
#: VisibilityTimeout to. The same figure for a queue's default and for one message's lease: a
#: default outside the range a message may be given would be one no message could ever take. See
#: :meth:`EuclidEqs.set_queue_visibility` and :meth:`EuclidEqs.set_message_visibility`.
MAX_VISIBILITY = 43200

#: What the server reads as "every namespace of this account" where a namespace is asked for. Named
#: rather than written as an empty string, because the two things an empty string could plausibly
#: mean here - the unnamed namespace, and all of them - are very different sizes of mistake.
EVERY_NAMESPACE = ""

#: How long to pause before asking again when the server answered a long poll immediately because
#: it had no slot free to wait in. Only reached when the server is short of threads, which is the
#: moment to ask less often rather than more.
SLOTS_BUSY_BACKOFF = 0.5

#: How close to its deadline a long poll may come back and still count as having been waited out
#: rather than answered early. Absorbs the jitter between the server's clock and this one, so an
#: honoured wait is not followed by a pointless extra request for the last few milliseconds.
HONOURED_WAIT_TOLERANCE = 0.25

#: Added to a long poll's wait to give the response time to travel: the server answers at the end of
#: the window it was asked for, so a timeout of exactly that window would race the network.
LONG_POLL_RESPONSE_MARGIN = 10.0


class EuclidEqs(ModuleClient):
    """EQS's operations, on the credentials of the session that created it.

    Built by :meth:`euclid.EuclidSession.eqs` rather than directly, so that it shares that
    session's identity, namespace and connection settings - and follows them as they change.
    """

    target = TARGET

    # -- queues ------------------------------------------------------------------------------

    def create_queue(self, name: str, visibility: int = DEFAULT_VISIBILITY,
                     max_retries: int = DEFAULT_MAX_RETRIES,
                     max_message_length: int = DEFAULT_MAX_MESSAGE_LENGTH, dlq_name: str = "",
                     delay: int = 0, priority: str = "", internal: bool = False) -> CreateQueueResult:
        """Creates a queue, and returns the ERN everything else names it by.

        :param visibility: how long a received message stays invisible, in seconds, unless
            :meth:`receive_messages` is told otherwise.
        :param max_retries: how many times a message may be received before it is moved to
            ``dlq_name``. A queue without a dead letter queue keeps redelivering.
        :param max_message_length: the largest message this queue accepts, in bytes.
        :param dlq_name: the name of the queue that failed messages end up on.
        :param delay: how long a sent message waits before it can be received at all, in seconds.
        :param priority: the priority every message of this queue gets unless :meth:`send_message`
            overrides it - ``"LOW"``, ``"MEDIUM"`` or ``"HIGH"``, and the server's default when
            left empty.
        :param internal: marks the queue as euclid's own plumbing, which leaves it out of an
            ordinary listing.
        """
        return CreateQueueResult.from_json(self._call("create-queue", {
            "name": name, "visibility": visibility, "maxRetries": max_retries,
            "maxMessageLength": max_message_length, "dlqName": dlq_name, "delay": delay,
            "priority": priority, "internal": internal}))

    def delete_queue(self, ern: str) -> None:
        """Deletes a queue and everything on it."""
        self._call("delete-queue", {"ern": ern})

    def list_queues(self, prefix: str = "", page_size: int = 10, page_index: int = 0,
                    sort_column: str = "name", sort_direction: str = "asc",
                    include_internal: bool = False, match_type: str = PREFIX) -> ListQueuesResult:
        """One page of queues, and how many exist in total.

        euclid's own queues - the delivery queue behind a bucket listener, say - are left out
        unless ``include_internal`` asks for them, so a listing shows what a person would
        recognise. A component looking for the queues it created has to ask, and only an
        administrator is answered: for anybody else the ask is dropped rather than refused.

        :param match_type: how ``prefix`` is matched - :data:`~euclid.match.PREFIX`,
            :data:`~euclid.match.ENDS_WITH`, :data:`~euclid.match.CONTAINS` or
            :data:`~euclid.match.REGEX`. See :mod:`euclid.match`.
        """
        return ListQueuesResult.from_json(self._call("list-queues", with_match({
            "prefix": prefix, "pageSize": page_size, "pageIndex": page_index,
            "sortColumn": sort_column, "sortDirection": sort_direction,
            "includeInternal": include_internal}, match_type)))

    def count_queues(self, prefix: str = "", include_internal: bool = False,
                     match_type: str = PREFIX) -> int:
        """How many queues there are, optionally only those whose name matches.

        The total of a one-row :meth:`list_queues`, which is how ``euclid-cli eqs get-queue-count``
        answers it too - so ``include_internal`` follows the same rule there as here.
        """
        return self.list_queues(prefix, page_size=1, include_internal=include_internal,
                                match_type=match_type).total

    def get_queue(self, name_or_ern: str) -> Queue:
        """One queue, by name or by ERN.

        What comes back is exactly what :meth:`list_queues` describes each of its own with -
        the ERN, the owner, visibility, delay and retention, the dead letter queue, tags, and how many messages are available, delayed and in flight - so this is the single-queue form of a listing rather than another view of one.

        A value starting with ``ern:`` is taken as an ERN and names one queue in the
        installation; anything else is a name and is resolved in the session's own account and
        namespace, the way :meth:`get_queue_ern` resolves one.
        """
        payload = {"ern": name_or_ern} if name_or_ern.startswith("ern:") else {"name": name_or_ern}
        return Queue.from_json(self._call("get-queue", payload).get("queue"))

    def get_message(self, message_id: str) -> Message:
        """One message, by its id.

        The message id, not a receipt handle: a receipt handle belongs to one delivery and is void
        once that delivery's claim has expired, while the id names the message for as long as it
        exists - and asking about a message is something one does after the fact.

        What comes back is what :meth:`list_messages` describes each of its own with: the body, the
        attributes, the queue it belongs to, its status and its timestamps.
        """
        return Message.from_json(self._call("get-message", {"messageId": message_id}).get("message"))

    def get_queue_ern(self, name: str) -> str:
        """The ERN of the queue of this name, in the session's account and namespace."""
        return self._text("get-queue-ern", {"name": name}, "ern")

    def exists_queue(self, name: str) -> bool:
        """Whether a queue exists.

        Three answers, not two. ``True`` and ``False`` are the ones a caller expects; the third is
        an :class:`~euclid.exceptions.EuclidServiceError`, and it is the one that matters. An
        expired session, an unreachable gateway or a refused permission is not the same as "not
        there", and returning ``False`` for them would have callers deleting and recreating things
        over an outage. Only HTTP 404 - the answer that actually says it is absent - becomes
        ``False``; everything else is raised.

        :param name: name of the queue, resolved in the session's account and namespace.
        :raises EuclidServiceError: if the question could not be answered.
        """
        try:
            self.get_queue_ern(name)
        except EuclidServiceError as error:
            if error.status == 404:
                return False
            raise
        return True

    def get_queue_metadata(self, ern: str) -> QueueMetadata:
        """Where a queue lives and how much is in it."""
        return QueueMetadata.from_json(self._call("get-queue-metadata", {"ern": ern}))

    def purge_queue(self, ern: str) -> None:
        """Deletes every message on a queue, leaving the queue itself in place."""
        self._call("purge-queue", {"ern": ern})

    def purge_all_queues(self, region: str = "", account_id: str = "",
                         namespace: str | None = None) -> None:
        """Deletes every message on every queue of one namespace, which defaults to the session's.

        Exactly as blunt as it sounds, and there is no undo: it exists for a test environment
        between runs rather than for anything that has consumers attached.

        :param namespace: the namespace to empty. Left as None it is the session's own, which is
            the answer that matches what the caller can see; :data:`EVERY_NAMESPACE` empties every
            namespace of the account, which is a different and much larger thing to ask for.
        """
        self._call("purge-all-queues", {
            "region": region or self._session.region,
            "accountId": account_id or self._session.account_id,
            "nameSpace": self._session.namespace if namespace is None else namespace})

    def stop_queue(self, ern: str) -> QueueStatusResult:
        """Stops a queue, so it hands no more messages out.

        Messages already in flight are left alone: their consumer took them before the queue was
        stopped and is still entitled to finish, so deleting one still works. Only new receives are
        refused, with HTTP 409.
        """
        return self._set_queue_status("stop-queue", ern)

    def start_queue(self, ern: str) -> QueueStatusResult:
        """Starts a queue that was stopped, so it hands messages out again."""
        return self._set_queue_status("start-queue", ern)

    def set_queue_visibility(self, ern: str, visibility: int) -> int:
        """Changes a queue's default visibility timeout, and returns the one it now has.

        Only the default changes. Messages already in flight keep the window they were given when
        they were received, so this can neither expire a lease a consumer is still working on nor
        hold back a message its consumer has already given up on.

        :param visibility: seconds, 0 to :data:`MAX_VISIBILITY`.
        :raises ValueError: if the timeout is outside that range, which the server refuses anyway -
            this just says so before the round trip.
        """
        if not 0 <= visibility <= MAX_VISIBILITY:
            raise ValueError(f"visibility must be between 0 and {MAX_VISIBILITY} seconds")
        return self._number("set-queue-visibility", {"ern": ern, "visibility": visibility}, "visibility")

    def set_queue_delay(self, ern: str, delay: int) -> int:
        """Changes how long a sent message is held back before it can be received, and returns the
        delay the queue now has.

        Only what is sent from here on. A message already waiting was given its due time when it
        arrived, so lowering the delay does not bring it forward and raising it does not push it
        back - which is what keeps this from disturbing work already in the queue.

        :param delay: seconds, 0 to :data:`MAX_DELAY`.
        :raises ValueError: if the delay is outside that range, which the server refuses anyway -
            this just says so before the round trip.
        """
        if not 0 <= delay <= MAX_DELAY:
            raise ValueError(f"delay must be between 0 and {MAX_DELAY} seconds")
        return self._number("set-queue-delay", {"ern": ern, "delay": delay}, "delay")

    def set_queue_max_retries(self, ern: str, max_retries: int) -> int:
        """Changes how many times a message may be received before it goes to the dead letter
        queue, and returns the count the queue now has.

        Counts receives rather than failures: a consumer that takes a message and dies without
        deleting it has used one, which is the point - the count is there to catch a message
        nothing can process, and a consumer crashing on it is exactly that.

        Applies to what is on the queue as well as what arrives: the count lives on the queue and
        each message carries how often it has been received, so lowering it can send a message that
        has already been round several times to the dead letter queue on its next receive.

        :param max_retries: 1 to 1000.
        :raises ValueError: if the count is outside that range, which the server refuses anyway -
            this just says so before the round trip.
        """
        if not 1 <= max_retries <= 1000:
            raise ValueError("max_retries must be between 1 and 1000")
        return self._number("set-queue-max-retries", {"ern": ern, "maxRetries": max_retries},
                            "maxRetries")

    def set_queue_max_message_length(self, ern: str,
                                     max_message_length: int) -> QueueMaxMessageLengthResult:
        """Changes the largest message this queue accepts, and returns both limits it now has.

        Two numbers come back because they can differ: what the queue holds, and what a send is
        actually measured against. :data:`INSTALLATION_MAX_MESSAGE_LENGTH` stores nothing of the
        queue's own and follows the installation's default as that changes, and the effective limit
        is what that default currently is - reporting the stored zero alone would read as a queue
        that accepts nothing.

        Applies to what is sent from here on. A message already on the queue was accepted under the
        rule in force when it arrived, and lowering the limit is not a reason to lose it.

        :raises ValueError: if the limit is negative, which the server refuses anyway.
        """
        if max_message_length < 0:
            raise ValueError("max_message_length cannot be negative; "
                             f"{INSTALLATION_MAX_MESSAGE_LENGTH} follows the installation's default")
        return QueueMaxMessageLengthResult.from_json(self._call("set-queue-max-message-length", {
            "ern": ern, "maxMessageLength": max_message_length}))

    def redrive_dlq(self, ern: str, target_ern: str = "") -> RedriveDlqResult:
        """Moves messages out of a dead letter queue and back onto the queues they came from.

        ``ern`` has to name a queue that some other queue points at as its dead letter queue; an
        ordinary queue is refused rather than redriven into itself. A named ``target_ern`` has to be
        one of the queues that feed it, since anything else would be a move rather than a redrive.

        Left unnamed, each message goes back where it came from - and a message whose origin was
        never recorded is left alone rather than guessed at. The result says how many, so a caller
        can name a target and deal with them deliberately.
        """
        return RedriveDlqResult.from_json(self._call("redrive-dlq", {"ern": ern, "targetErn": target_ern}))

    def add_queue_tag(self, ern: str, key: str, value: str) -> None:
        """Tags a queue."""
        self._call("add-queue-tag", {"ern": ern, "key": key, "value": value})

    def set_queue_tag(self, ern: str, key: str, value: str) -> None:
        """Sets the value of a tag the queue already has."""
        self._call("set-queue-tag", {"ern": ern, "key": key, "value": value})

    def delete_queue_tag(self, ern: str, key: str) -> None:
        """Removes a tag from a queue."""
        self._call("delete-queue-tag", {"ern": ern, "key": key})

    def _set_queue_status(self, action: str, ern: str) -> QueueStatusResult:
        """stop-queue and start-queue take the same request and differ only in what they record."""
        return QueueStatusResult.from_json(self._call(action, {"ern": ern}))

    # -- messages ----------------------------------------------------------------------------

    def send_message(self, queue_ern: str, body: str, attributes: Mapping[str, Any] | None = None,
                     priority: str = "", system_attributes: Mapping[str, Any] | None = None) -> str:
        """Puts a message on a queue, and returns the ID the server gave it.

        Two attribute maps, and they are not the same one. ``attributes`` are the sender's own, and
        come back on the received message. ``system_attributes`` are euclid's envelope: they travel
        with the message across every hop, which is what lets a service pass on what it received
        rather than what it happens to know.

        ``priority`` is ``"LOW"``, ``"MEDIUM"`` or ``"HIGH"``; left empty, the message takes the
        queue's own default.
        """
        payload: dict[str, Any] = {"ern": queue_ern, "body": body,
                                   "attributes": Variant.map_to_json(attributes)}
        if system_attributes:
            payload["systemAttributes"] = Variant.map_to_json(system_attributes)
        if priority:
            payload["priority"] = priority
        return self._text("send-message", payload, "messageId")

    def send_message_batch(self, queue_ern: str, messages: Sequence[Mapping[str, Any]]) -> SendBatchResult:
        """Puts several messages on one queue in a single call.

        Each entry is a mapping with the same fields :meth:`send_message` takes for one message -
        ``body``, and optionally ``attributes``, ``system_attributes`` and ``priority``. The queue
        is named once, so every message in a batch goes to the same queue.

        The saving over calling :meth:`send_message` in a loop is mostly in the database rather
        than the round trips: the whole batch is written in one insert, and the queue's counters
        are adjusted once instead of once per message.

        A message that cannot be sent does not stop the others. The result says how many were asked
        for and how many went, lists the ids of those that went in request order, and names each
        rejection by its position in ``messages`` - so a producer retries exactly those rather than
        the whole batch and duplicates everything else.

        Every message being rejected is still a successful call: the request was well formed and
        has been answered with a reason for each. Check ``sent``, not the absence of an exception.

        :param queue_ern: the queue ERN, or a bare queue name
        :param messages: the messages, in the order they are to be sent
        :raises EuclidServiceException: with status 400 if the batch is empty or over the
            installation's ``euclid.modules.eqs.max-batch-size`` - mistakes in the request rather
            than in a message, so there is no partial outcome to report
        """
        entries: list[dict[str, Any]] = []
        for message in messages:
            entry: dict[str, Any] = {"body": message.get("body", "")}
            if message.get("attributes"):
                entry["attributes"] = Variant.map_to_json(message["attributes"])
            if message.get("system_attributes"):
                entry["systemAttributes"] = Variant.map_to_json(message["system_attributes"])
            # Sent only when named: an empty priority is what tells the server to use the queue's
            # own, and spelling it out as "MEDIUM" here would override a queue configured otherwise.
            if message.get("priority"):
                entry["priority"] = message["priority"]
            entries.append(entry)

        return SendBatchResult.from_json(
            self._call("send-message-batch", {"ern": queue_ern, "messages": entries}))

    def receive_messages(self, queue_ern: str, max_messages: int = 10,
                         wait_time: int = 0) -> MessagesResult:
        """Takes up to ``max_messages`` messages off a queue, waiting up to ``wait_time`` seconds.

        The waiting is the server's, not this client's: it holds the request open until a message
        lands or the time runs out, so an idle queue costs one request for the whole window rather
        than one per poll tick, and a message comes back the instant it is sent.

        The one case that loops is the server declining to wait. It keeps a bounded number of
        long-poll slots - one fewer than it has threads - so that consumers sitting in a wait cannot
        starve the producers trying to send to them; with none free it answers at once with whatever
        is on the queue. That comes back empty with time still on the clock, and the answer is to
        wait a moment and ask again rather than immediately, since asking again at once is what a
        server short of threads does not need.

        With no wait asked for, the queue's depth is checked first and an empty queue costs no
        receive at all - a receive is a write, and one that takes nothing is work the server did
        for nothing.
        """
        if wait_time <= 0:
            if self.get_message_count(queue_ern).available <= 0:
                return MessagesResult()
            return self._receive(queue_ern, max_messages, 0)

        deadline = time.monotonic() + wait_time
        while True:
            remaining = deadline - time.monotonic()
            # Rounded up rather than truncated: the wait travels in whole seconds, and a caller who
            # asked for five would otherwise be given four and a round trip to ask for the fifth.
            result = self._receive(queue_ern, max_messages, max(1, math.ceil(remaining)))
            if result.messages:
                return result

            remaining = deadline - time.monotonic()
            if remaining <= HONOURED_WAIT_TOLERANCE:
                return result
            time.sleep(min(SLOTS_BUSY_BACKOFF, remaining))

    def receive_all_messages(self, queue_ern: str, batch_size: int = 10) -> list[Message]:
        """Takes everything off a queue, a batch at a time, until it comes back empty.

        For draining a queue rather than for consuming one: every message comes back on a lease, so
        a caller that does not delete them will see them all again once the visibility timeout
        expires.
        """
        messages: list[Message] = []
        while True:
            batch = self.receive_messages(queue_ern, batch_size, 0).messages
            if not batch:
                return messages
            messages.extend(batch)

    def list_messages(self, queue_ern: str, page_size: int = 10, page_index: int = 0,
                      sort_column: str = "created", sort_direction: str = "asc",
                      body: str = "", match_type: str = PREFIX) -> MessagesResult:
        """One page of a queue's messages, without receiving them.

        A read rather than a lease: nothing here becomes invisible, nothing counts as a delivery,
        and nothing can be deleted by receipt handle afterwards. It is how a queue is inspected,
        not how it is consumed.

        :param body: only the messages whose body matches this text; empty lists them all. The
            body is the only thing searched, there being nothing else of a message to search by,
            and ``total`` counts the matches rather than the queue.
        :param match_type: how ``body`` is matched. :data:`~euclid.match.PREFIX` by default, so
            :data:`~euclid.match.CONTAINS` is usually the one wanted. See :mod:`euclid.match`.
        """
        payload: dict[str, Any] = {"queueErn": queue_ern, "pageSize": page_size, "pageIndex": page_index,
                                   "sortColumn": sort_column, "sortDirection": sort_direction}
        if body:
            # Sent as "prefix", the search text's name in every other list request.
            payload["prefix"] = body
        return MessagesResult.from_json(self._call("list-messages", with_match(payload, match_type)))

    def delete_message(self, receipt_handle: str) -> None:
        """Deletes a received message, by the handle the receive handed out.

        The handle is a lease: this works while the message's visibility timeout is still running
        and fails once it has expired and the message has gone back on the queue.
        """
        self._call("delete-message", {"receiptHandle": receipt_handle})

    def delete_message_by_id(self, message_id: str) -> None:
        """Deletes a message by its ID, including one nobody has received.

        Bypasses the lease :meth:`delete_message` goes through, which is what makes it able to
        remove a message that is still waiting or still delayed. A euclid extension with no SQS
        equivalent.
        """
        self._call("delete-message", {"messageId": message_id})

    def get_message_count(self, ern: str) -> MessageCount:
        """How many messages a queue holds, by the state they are in."""
        return MessageCount.from_json(self._call("get-message-count", {"ern": ern}))

    def get_message_metadata(self, message_id: str) -> MessageMetadata:
        """Everything about one message except its body."""
        return MessageMetadata.from_json(self._call("get-message-metadata", {"messageId": message_id}))

    def set_message_visibility(self, message_id: str, visibility: int) -> None:
        """Changes how long one message stays invisible - extending a lease a consumer needs longer.

        Sent as ``set-message-visibility``, the name that says what it changes and pairs with
        :meth:`set_queue_visibility`. euclid answers to ``set-visibility`` as well, which is what
        euclid-jdk sends and what a server older than the newer name knows it by; such a server
        refuses this with HTTP 404, and :meth:`~euclid.modules.base.ModuleClient.call` is the way
        round that.

        :param visibility: seconds, 0 to :data:`MAX_VISIBILITY` - the same range a queue's default
            is held to.
        :raises ValueError: if the timeout is outside that range, which the server refuses anyway.
        """
        if not 0 <= visibility <= MAX_VISIBILITY:
            raise ValueError(f"visibility must be between 0 and {MAX_VISIBILITY} seconds")
        self._call("set-message-visibility", {"messageId": message_id, "visibility": visibility})

    def update_message_body(self, message_id: str, body: str) -> UpdateMessageBodyResult:
        """Replaces the body of a message already on a queue.

        The whole body, not part of it - a message body is opaque to euclid, so there is nothing
        that could merge two of them. The message keeps its ID, status, priority, visibility and
        attributes; the body, its size and its content type are what change.

        The queue's maximum message length applies exactly as it does to :meth:`send_message`, so a
        body that could not have been sent cannot be reached by sending something short and then
        growing it.
        """
        return UpdateMessageBodyResult.from_json(self._call("update-message-body", {
            "messageId": message_id, "body": body}))

    def get_message_attribute(self, message_id: str, name: str) -> MessageAttribute:
        """One attribute of one message."""
        return MessageAttribute.from_json(self._call("get-message-attribute", {
            "messageId": message_id, "name": name}))

    def set_message_attribute(self, message_id: str, name: str, value: Any) -> MessageAttribute:
        """Sets one attribute of one message, creating it if it was not there.

        The value is a :class:`~euclid.dto.com.Variant` or a plain Python value to be tagged as one.

        The attribute's name travels as ``key`` on this action and as ``name`` on the one that reads
        it back - the server's own asymmetry, reproduced rather than papered over, so that a request
        built from this SDK matches what euclid-cli and euclid-jdk send.
        """
        return MessageAttribute.from_json(self._call("set-message-attribute", {
            "messageId": message_id, "key": name, "value": Variant.of(value).to_json()}))

    # -- monitoring --------------------------------------------------------------------------

    def metrics(self) -> dict[str, Any]:
        """EQS's own metrics, as the server collects them. Returned unparsed - the shape belongs to
        the monitoring module rather than to EQS."""
        return self._call("get-metrics")

    def as_internal(self) -> "EuclidEqs":
        """A view of this client whose requests are marked as euclid's own traffic.

        Some calls observe the system rather than use it: reading a queue's depth to report it,
        polling for a heartbeat. They are indistinguishable from real work by their action alone -
        the same ``get-message-count`` is a user's question one moment and a metric collector's poll
        the next - so the caller says which it is, and the server logs and scales accordingly.
        Instrumentation that polls every few seconds would otherwise keep a pool permanently awake
        and make an idle module look busy: the monitoring preventing the thing it exists to measure.

        A separate client rather than a flag on this one, so that no call has to remember to set it
        back - but the same connection, since two clients that differ by a header have no reason to
        differ by a socket. Closing either closes both, which the owning session does anyway.
        """
        return EuclidEqs(self._session, client=self._client, headers={"x-euclid-internal": "true"})

    # -- transport ---------------------------------------------------------------------------

    def _receive(self, queue_ern: str, max_messages: int, wait_time: int) -> MessagesResult:
        """One receive-messages request, held open by the server for ``wait_time`` seconds.

        The client's own timeout is sized for an answer that comes straight back, so a long poll
        gets its own: the request is meant to take as long as the server was asked to hold it, and
        abandoning it at the usual deadline would abandon a request being served correctly.
        """
        timeout = wait_time + LONG_POLL_RESPONSE_MARGIN if wait_time > 0 else None
        return MessagesResult.from_json(self._call(
            "receive-messages", {"ern": queue_ern, "maxCount": max_messages, "waitTime": wait_time},
            timeout))
