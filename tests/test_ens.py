"""ENS, end to end against a fake euclid server.

Topics have no receive and no lease, so there is nothing here that needs a stateful stand-in the way
EQS's long poll does: every action is one request, and what these check is that it carries the
fields the server reads and parses the ones it answers with.
"""

from __future__ import annotations

import pytest

from euclid import Euclid, EuclidServiceError, Variant
from euclid.dto.com import PRIORITY_HIGH
from euclid.modules import ens as ens_module
from euclid.modules.ens import EVERY_NAMESPACE, INSTALLATION_RETENTION, RETENTION_FOREVER, RUNNING, STOPPED
from fake_queues import queue_ern
from test_eam import prepared
from euclid.match import REGEX

TOPIC = "ern:euclid:ens:eu-central-1:000000000000:topic/order-events"
QUEUE = queue_ern("orders")


@pytest.fixture
def ens(gateway):
    """An ENS client on a logged-in session, closed with it."""
    prepared(gateway)
    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        yield session.ens()


# -- topics ------------------------------------------------------------------------------------


def test_create_and_list_topics(gateway, ens):
    gateway.answer("ens", "create-topic", {"name": "order-events", "ern": TOPIC})
    gateway.answer("ens", "list-topics", {"total": 2, "topics": [
        {"name": "order-events", "ern": TOPIC, "owner": "jens", "tags": {"team": "sales"},
         "size": 4096, "messages": 12, "maxMessageLength": 262144, "created": "2026-01-01"},
        {"name": "audit"},
    ]})

    created = ens.create_topic("order-events", max_message_length=262144)
    assert (created.name, created.ern) == ("order-events", TOPIC)
    assert gateway.last().json() == {"name": "order-events", "maxMessageLength": 262144}

    listed = ens.list_topics(prefix="order", page_size=25, sort_direction="desc")
    assert gateway.last().json() == {"prefix": "order", "pageSize": 25, "pageIndex": 0,
                                     "sortColumn": "name", "sortDirection": "desc"}
    assert listed.total == 2
    assert [topic.name for topic in listed.topics] == ["order-events", "audit"]
    assert listed.topics[0].tags == {"team": "sales"} and listed.topics[0].messages == 12
    # A field the server did not send reads as empty rather than raising.
    assert listed.topics[1].owner == "" and listed.topics[1].max_message_length == 0


def test_topic_ern_metadata_and_tags(gateway, ens):
    gateway.answer("ens", "get-topic-ern", {"name": "order-events", "ern": TOPIC})
    gateway.answer("ens", "get-topic-metadata", {"region": "eu-central-1", "accountId": "000000000000",
                                                 "owner": "jens", "nameSpace": "development",
                                                 "name": "order-events", "ern": TOPIC, "size": 4096,
                                                 "messages": 12})
    gateway.answer("ens", "add-topic-tag", {})
    gateway.answer("ens", "set-topic-tag", {})
    gateway.answer("ens", "delete-topic-tag", {})

    assert ens.get_topic_ern("order-events") == TOPIC
    assert gateway.last().json() == {"name": "order-events"}

    metadata = ens.get_topic_metadata(TOPIC)
    assert (metadata.namespace, metadata.messages, metadata.size) == ("development", 12, 4096)

    ens.add_topic_tag(TOPIC, "team", "sales")
    assert gateway.last().json() == {"ern": TOPIC, "key": "team", "value": "sales"}
    ens.set_topic_tag(TOPIC, "team", "ops")
    ens.delete_topic_tag(TOPIC, "team")
    assert gateway.last().json() == {"ern": TOPIC, "key": "team"}


def test_stopping_a_topic_holds_delivery_rather_than_refusing_publishers(gateway, ens):
    """A subscriber being redeployed is a reason to hold what arrives, not to lose it."""
    gateway.answer("ens", "stop-topic", {"ern": TOPIC, "status": "STOPPED", "released": 0})

    stopped = ens.stop_topic(TOPIC)

    assert gateway.last().json() == {"ern": TOPIC}
    assert (stopped.ern, stopped.status, stopped.released) == (TOPIC, STOPPED, 0)


def test_starting_a_topic_delivers_what_it_held(gateway, ens):
    """The backlog goes out as part of the call, oldest first, and the count says how much did."""
    gateway.answer("ens", "start-topic", {"ern": TOPIC, "status": "RUNNING", "released": 137})

    started = ens.start_topic(TOPIC)

    assert gateway.last().json() == {"ern": TOPIC}
    assert (started.status, started.released) == (RUNNING, 137)


def test_resending_hands_the_topics_messages_over_again(gateway, ens):
    """The way back to what a topic still holds, for a subscriber that was down or subscribed late."""
    gateway.answer("ens", "resend-messages", {"ern": TOPIC, "resent": 42, "held": 0})

    result = ens.resend_messages(TOPIC)

    assert gateway.last().json() == {"ern": TOPIC, "messageId": "", "async": False}
    assert (result.ern, result.resent, result.held) == (TOPIC, 42, 0)


def test_resending_one_message_is_what_a_busy_topic_wants(gateway, ens):
    """A resend goes to every subscriber, so replaying one message is usually the right blast radius."""
    gateway.answer("ens", "resend-messages", {"ern": TOPIC, "resent": 1, "held": 0})

    assert ens.resend_messages(TOPIC, message_id="m-7").resent == 1
    assert gateway.last().json() == {"ern": TOPIC, "messageId": "m-7", "async": False}


def test_resending_a_whole_topic_in_the_background(gateway, ens):
    """A fortnight of traffic outlasts the request, so the server counts it and answers at once."""
    gateway.answer("ens", "resend-messages", {"ern": TOPIC, "async": True, "messages": 8_400}, status=202)

    result = ens.resend_messages(TOPIC, background=True)

    assert gateway.last().json() == {"ern": TOPIC, "messageId": "", "async": True}
    # Nothing had happened yet when this was answered, so both counts are zero rather than partial.
    assert (result.messages, result.background, result.resent, result.held) == (8_400, True, 0, 0)


def test_resending_reports_what_it_passed_over_as_held(gateway, ens):
    """Held messages were never delivered at all - start_topic releases those, not this."""
    gateway.answer("ens", "resend-messages", {"ern": TOPIC, "resent": 0, "held": 12})

    result = ens.resend_messages(TOPIC)

    assert (result.resent, result.held) == (0, 12)


def test_starting_a_topic_that_was_never_stopped_releases_nothing(gateway, ens):
    """Not an error: there is nothing held, so there is nothing to hand over."""
    gateway.answer("ens", "start-topic", {"ern": TOPIC, "status": "RUNNING", "released": 0})

    assert ens.start_topic(TOPIC).released == 0


def test_a_topic_says_whether_it_is_delivering_and_how_much_is_held(gateway, ens):
    gateway.answer("ens", "get-topic-metadata", {"region": "eu-central-1", "accountId": "000000000000",
                                                 "owner": "jens", "nameSpace": "development",
                                                 "name": "order-events", "ern": TOPIC, "size": 4096,
                                                 "messages": 12, "status": "STOPPED",
                                                 "retentionPeriod": 604800, "held": 137})
    gateway.answer("ens", "list-topics", {"total": 1, "topics": [
        {"name": "order-events", "ern": TOPIC, "status": "RUNNING", "retentionPeriod": 0}]})

    metadata = ens.get_topic_metadata(TOPIC)
    assert (metadata.status, metadata.held, metadata.retention_period) == (STOPPED, 137, 604800)

    # And a listing carries the same two, so "which of these is stopped" is one call.
    topic = ens.list_topics().topics[0]
    assert topic.status == RUNNING
    # Zero is not "no retention" but "whatever the installation says".
    assert topic.retention_period == INSTALLATION_RETENTION


def test_setting_how_long_a_topic_keeps_its_messages(gateway, ens):
    """Nothing consumes a topic's messages - it is fanned out at publish time - so without this the
    collection only grows, and every topic shares it."""
    gateway.answer("ens", "set-topic-retention", {"ern": TOPIC, "retentionPeriod": 604800})

    result = ens.set_topic_retention(TOPIC, 604800)

    assert gateway.last().json() == {"ern": TOPIC, "retentionPeriod": 604800}
    assert (result.ern, result.retention_period) == (TOPIC, 604800)


def test_a_retention_of_zero_hands_the_topic_back_to_the_installation(gateway, ens):
    gateway.answer("ens", "set-topic-retention", {"ern": TOPIC, "retentionPeriod": 0})

    assert ens.set_topic_retention(TOPIC, INSTALLATION_RETENTION).retention_period == 0
    assert gateway.last().json()["retentionPeriod"] == 0


def test_a_retention_of_minus_one_keeps_everything(gateway, ens):
    """The one negative that means something: the server stores such a message with no expiry at
    all rather than with a very distant one, so nothing ever removes it."""
    gateway.answer("ens", "set-topic-retention", {"ern": TOPIC, "retentionPeriod": -1})

    assert ens.set_topic_retention(TOPIC, RETENTION_FOREVER).retention_period == RETENTION_FOREVER
    assert gateway.last().json()["retentionPeriod"] == -1


def test_a_retention_below_minus_one_says_so_before_the_round_trip(gateway, ens):
    with pytest.raises(ValueError, match="keep messages forever"):
        ens.set_topic_retention(TOPIC, -2)

    assert [r for r in gateway.requests if r.target == "ens"] == []


def test_setting_the_largest_message_a_topic_takes(gateway, ens):
    gateway.answer("ens", "set-topic-max-message-length", {"ern": TOPIC, "maxMessageLength": 262144})

    result = ens.set_topic_max_message_length(TOPIC, 262144)
    assert gateway.last().json() == {"ern": TOPIC, "maxMessageLength": 262144}
    assert (result.ern, result.max_message_length) == (TOPIC, 262144)


def test_a_topic_will_not_take_the_zero_a_queue_does(gateway, ens):
    """Not the same rule as EQS's. A queue reads zero as "follow the installation's default"; a
    topic would read it as one that accepts nothing, and stop_topic is how that is asked for -
    reversibly, and without losing what is published meanwhile."""
    for refused in (0, -1):
        with pytest.raises(ValueError, match="positive number of bytes"):
            ens.set_topic_max_message_length(TOPIC, refused)

    assert [r for r in gateway.requests if r.target == "ens"] == []


def test_purging_and_deleting(gateway, ens):
    gateway.answer("ens", "purge-topic", {})
    gateway.answer("ens", "purge-all-topics", {})
    gateway.answer("ens", "delete-topic", {})

    ens.purge_topic(TOPIC)
    assert gateway.last().json() == {"ern": TOPIC}

    # Defaults to the session's own account, region and namespace.
    ens.purge_all_topics()
    assert gateway.last().json() == {"region": "eu-central-1", "accountId": "000000000000",
                                     "nameSpace": ""}

    # Emptying the namespace deliberately is how every namespace of the account is asked for.
    ens.purge_all_topics(namespace=EVERY_NAMESPACE)
    assert gateway.last().json()["nameSpace"] == ""

    ens.delete_topic(TOPIC)
    assert gateway.last().action == "delete-topic"


# -- messages ------------------------------------------------------------------------------------


def test_publishing_returns_the_id_the_server_gave_the_message(gateway, ens):
    gateway.answer("ens", "publish-message", {"messageId": "message-1"})

    message_id = ens.publish_message(TOPIC, '{"order": 17}', attributes={"tenant": "acme", "retries": 3},
                                     priority=PRIORITY_HIGH)

    assert message_id == "message-1"
    assert gateway.last().json() == {
        "ern": TOPIC, "body": '{"order": 17}', "priority": "HIGH",
        "attributes": {"tenant": {"type": "string", "value": "acme"},
                       "retries": {"type": "long", "value": 3}}}


def test_publishing_without_a_priority_leaves_the_field_out(gateway, ens):
    """So the topic's own default applies rather than an empty string the server would refuse."""
    gateway.answer("ens", "publish-message", {"messageId": "message-1"})

    ens.publish_message(TOPIC, "body")

    assert gateway.last().json() == {"ern": TOPIC, "body": "body", "attributes": {}}


def test_listing_a_topics_messages(gateway, ens):
    gateway.answer("ens", "list-messages", {"total": 1, "messages": [
        {"ern": f"{TOPIC}/message/1", "topicErn": TOPIC, "messageId": "message-1", "status": "SENT",
         "body": '{"order": 17}', "contentType": "application/json",
         "attributes": {"tenant": {"type": "string", "value": "acme"}},
         "created": "2026-01-01"}]})

    listed = ens.list_messages(TOPIC, page_size=50)

    assert gateway.last().json() == {"topicErn": TOPIC, "pageSize": 50, "pageIndex": 0,
                                     "sortColumn": "created", "sortDirection": "asc"}
    assert listed.total == 1
    assert listed.messages[0].topic_ern == TOPIC
    assert listed.messages[0].attributes["tenant"] == Variant("string", "acme")


def test_a_topics_counters_are_not_a_queues(gateway, ens):
    """A topic does not hold a backlog, so it counts delivery: what is on it, what went out, and
    what had to go out again."""
    gateway.answer("ens", "get-message-count", {"ern": TOPIC, "available": 12, "send": 30, "resend": 2})

    count = ens.get_message_count(TOPIC)

    assert (count.available, count.send, count.resend) == (12, 30, 2)


def test_update_message_body_reports_the_size_it_displaced(gateway, ens):
    """``topic_ern``, not ``queue_ern``: the two modules answer the same action with different field
    names, and reading the wrong one would silently produce an empty string."""
    gateway.answer("ens", "update-message-body", {"messageId": "message-1", "topicErn": TOPIC,
                                                  "size": 25, "previousSize": 10,
                                                  "contentType": "text/plain"})

    updated = ens.update_message_body("message-1", "0123456789012345678901234")

    assert gateway.last().action == "update-message-body"
    assert gateway.last().json() == {"messageId": "message-1", "body": "0123456789012345678901234"}
    assert updated.topic_ern == TOPIC
    assert (updated.size, updated.previous_size) == (25, 10)
    assert updated.content_type == "text/plain"


def test_message_attributes_travel_under_the_key_ens_uses(gateway, ens):
    """``key`` throughout ENS, where EQS mostly says ``name`` - the server's own asymmetry."""
    gateway.answer("ens", "get-message-attribute", {"messageId": "message-1", "key": "tenant",
                                                    "value": {"type": "string", "value": "acme"}})
    gateway.answer("ens", "set-message-attribute", {"messageId": "message-1", "key": "retries",
                                                    "value": {"type": "long", "value": 3}})

    attribute = ens.get_message_attribute("message-1", "tenant")
    assert gateway.last().json() == {"messageId": "message-1", "key": "tenant"}
    assert (attribute.key, attribute.value) == ("tenant", Variant("string", "acme"))

    updated = ens.set_message_attribute("message-1", "retries", 3)
    assert gateway.last().json() == {"messageId": "message-1", "key": "retries",
                                     "value": {"type": "long", "value": 3}}
    assert updated.value == Variant("long", 3)


# -- subscriptions ----------------------------------------------------------------------------------


def test_subscribing_a_queue_to_a_topic(gateway, ens):
    gateway.answer("ens", "subscribe", {"ern": "ern:ens:subscription/1", "sourceErn": TOPIC,
                                        "type": "SQS", "targetErn": QUEUE})
    gateway.answer("ens", "list-subscriptions", {"total": 1, "subscriptions": [
        {"ern": "ern:ens:subscription/1", "sourceErn": TOPIC, "type": "SQS", "targetErn": QUEUE,
         "created": "2026-01-01"}]})
    gateway.answer("ens", "unsubscribe", {})

    created = ens.subscribe(TOPIC, QUEUE)

    assert gateway.last().json() == {"sourceErn": TOPIC, "type": "SQS", "targetErn": QUEUE}
    assert created.target_ern == QUEUE

    assert [s.target_ern for s in ens.list_subscriptions(TOPIC)] == [QUEUE]
    assert gateway.last().json() == {"topicErn": TOPIC}

    # The subscription's own ERN, not the topic's and not the queue's.
    ens.unsubscribe(created.ern)
    assert gateway.last().json() == {"ern": "ern:ens:subscription/1"}


def test_the_delivery_protocol_can_be_named(gateway, ens):
    gateway.answer("ens", "subscribe", {"ern": "ern:ens:subscription/1", "type": "SQS"})

    ens.subscribe(TOPIC, QUEUE, target_type=ens_module.QUEUE)

    assert gateway.last().json()["type"] == "SQS"


# -- everything else ----------------------------------------------------------------------------------


def test_ens_is_signed_and_follows_the_session(gateway):
    prepared(gateway)
    gateway.answer("eam", "change-namespace", {})
    gateway.answer("ens", "get-topic-ern", {"ern": TOPIC})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        ens = session.ens()
        ens.get_topic_ern("order-events")
        assert gateway.last().auth == "sigv4"
        assert gateway.last().headers["x-euclid-target"] == "ens"

        session.change_namespace("development")
        ens.get_topic_ern("order-events")
        assert gateway.last().headers["x-euclid-namespace"] == "development"

        assert session.ens() is ens


def test_the_modules_of_one_session_are_separate_clients(gateway):
    """Three modules, three clients, one session - and one call each proves they route to their own
    target rather than to whichever was asked for first."""
    prepared(gateway)
    gateway.answer("ens", "get-topic-ern", {"ern": TOPIC})
    gateway.answer("eqs", "get-queue-ern", {"ern": QUEUE})
    gateway.answer("esm", "get-bucket-ern", {"ern": "ern:esm:bucket/reports"})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        session.ens().get_topic_ern("order-events")
        session.eqs().get_queue_ern("orders")
        session.esm().get_bucket_ern("reports")

    assert [r.target for r in gateway.requests if r.target != "eam"] == ["ens", "eqs", "esm"]
    # Each signed for its own module: the target is signed, so a client signing for another one
    # would have been refused by the gateway rather than answered.
    assert {r.auth for r in gateway.requests if r.target != "eam"} == {"sigv4"}


def test_a_refusal_carries_the_servers_reason(gateway, ens):
    gateway.answer("ens", "publish-message", {"error": "Message too long"}, status=400)

    with pytest.raises(EuclidServiceError) as raised:
        ens.publish_message(TOPIC, "x" * 10)

    assert (raised.value.target, raised.value.action, raised.value.status) == ("ens", "publish-message", 400)
    assert raised.value.reason == "Message too long"


def test_call_reaches_an_ens_action_this_sdk_does_not_wrap(gateway, ens):
    gateway.answer("ens", "some-future-action", {"ok": True})

    assert ens.call("some-future-action", {"x": 1}) == {"ok": True}
    assert gateway.last().json() == {"x": 1}


def test_one_topic_is_described_the_way_a_listing_describes_each(gateway, ens):
    gateway.answer("ens", "get-topic", {"topic": {
        "name": "orders", "ern": TOPIC, "owner": "jens", "messages": 12, "retentionPeriod": 86400}})

    topic = ens.get_topic("orders")

    assert gateway.last().json() == {"name": "orders"}
    assert (topic.ern, topic.messages, topic.retention_period) == (TOPIC, 12, 86400)


def test_a_topic_can_be_asked_for_by_ern_as_well_as_by_name(gateway, ens):
    gateway.answer("ens", "get-topic", {"topic": {"name": "orders", "ern": TOPIC}})

    ens.get_topic(TOPIC)

    assert gateway.last().json() == {"ern": TOPIC}


def test_a_published_message_can_be_read_back_by_id(gateway, ens):
    gateway.answer("ens", "get-message", {"message": {
        "messageId": "m-1", "topicErn": TOPIC, "body": "hello", "status": "PUBLISHED"}})

    message = ens.get_message("m-1")

    assert gateway.last().json() == {"messageId": "m-1"}
    assert (message.message_id, message.body) == ("m-1", "hello")


def test_a_topic_can_drop_a_message_once_every_subscription_has_it(gateway, ens):
    """Off until it is turned on, which is how topics have always behaved."""
    gateway.answer("ens", "set-topic-delete-after-delivery",
                   {"ern": TOPIC, "deleteAfterDelivery": True})

    result = ens.set_topic_delete_after_delivery(TOPIC)

    assert gateway.last().json() == {"ern": TOPIC, "deleteAfterDelivery": True}
    assert (result.ern, result.delete_after_delivery) == (TOPIC, True)


def test_dropping_after_delivery_can_be_turned_back_off(gateway, ens):
    gateway.answer("ens", "set-topic-delete-after-delivery",
                   {"ern": TOPIC, "deleteAfterDelivery": False})

    assert ens.set_topic_delete_after_delivery(TOPIC, False).delete_after_delivery is False
    # Sent rather than left out: false is the instruction to keep messages again.
    assert gateway.last().json()["deleteAfterDelivery"] is False


def test_metadata_says_whether_a_topic_keeps_what_it_delivered(gateway, ens):
    """Which is what decides whether resend_messages has anything to work from."""
    gateway.answer("ens", "get-topic-metadata", {"name": "order-events", "ern": TOPIC,
                                                 "retentionPeriod": 604800,
                                                 "deleteAfterDelivery": True, "held": 0})

    metadata = ens.get_topic_metadata(TOPIC)

    assert metadata.delete_after_delivery is True
    # A topic the server said nothing about reads as keeping them, which is the default.
    gateway.answer("ens", "get-topic-metadata", {"name": "order-events", "ern": TOPIC})
    assert ens.get_topic_metadata(TOPIC).delete_after_delivery is False


def test_counting_topics_is_a_one_row_listing(gateway, ens):
    gateway.answer("ens", "list-topics", {"topics": [], "total": 4})

    assert ens.count_topics("^order", match_type=REGEX) == 4
    sent = gateway.last().json()
    assert (sent["pageSize"], sent["matchType"]) == (1, "regex")


SUBSCRIPTION = "ern:ens:subscription/1"


@pytest.mark.parametrize("target, target_type, wire", [
    ("ern:esm:eu-central-1:0:dev:bucket:archive", ens_module.BUCKET, "ESM"),
    ("ops@example.com", ens_module.EMAIL, "EMAIL")])
def test_a_topic_delivers_to_more_than_queues(gateway, ens, target, target_type, wire):
    gateway.answer("ens", "subscribe", {"ern": SUBSCRIPTION, "sourceErn": TOPIC, "type": wire,
                                        "targetErn": target, "status": "ACTIVE",
                                        "filter": {"kind": "order|refund"}})

    created = ens.subscribe(TOPIC, target, target_type, filter={"kind": "order|refund"})

    assert gateway.last().json() == {"sourceErn": TOPIC, "type": wire, "targetErn": target,
                                     "filter": {"kind": "order|refund"}}
    assert (created.status, created.filter) == ("ACTIVE", {"kind": "order|refund"})


def test_pausing_one_subscription(gateway, ens):
    gateway.answer("ens", "set-subscription-status", {"ern": SUBSCRIPTION, "status": "INACTIVE"})

    assert ens.set_subscription_status(SUBSCRIPTION, ens_module.INACTIVE).status == ens_module.INACTIVE
    assert gateway.last().json() == {"ern": SUBSCRIPTION, "status": "INACTIVE"}


def test_an_empty_filter_is_sent_because_it_removes_the_filter(gateway, ens):
    gateway.answer("ens", "set-subscription-filter", {"ern": SUBSCRIPTION, "filter": {}})

    assert ens.set_subscription_filter(SUBSCRIPTION, {}).filter == {}
    assert gateway.last().json() == {"ern": SUBSCRIPTION, "filter": {}}


def test_listing_the_emails_that_have_not_gone_out(gateway, ens):
    gateway.answer("ens", "list-emails", {"total": 1, "emails": [
        {"emailId": "e-1", "messageId": "m-1", "subscriptionErn": SUBSCRIPTION,
         "recipient": "ops@example.com", "subject": "[euclid] Disk full", "status": "FAILED",
         "attempts": 10, "lastError": "550 no such user", "created": "2026-12-28",
         "expireAt": "2027-01-11"}]})

    failed, = ens.list_emails(TOPIC, status="FAILED", limit=5)

    assert gateway.last().json() == {"topicErn": TOPIC, "status": "FAILED", "limit": 5}
    assert (failed.recipient, failed.attempts, failed.last_error) == ("ops@example.com", 10, "550 no such user")
    # Given up on, so there is no next attempt to report.
    assert failed.next_attempt_at == "" and failed.expire_at == "2027-01-11"

    ens.list_emails(TOPIC)
    assert "status" not in gateway.last().json()
