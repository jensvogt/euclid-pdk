"""ESM, end to end against a fake euclid server.

The JSON actions are checked the way EAM's are - what went on the wire, and what came back off it.
The transfers are checked against a storage stand-in that actually assembles what it is sent
(``fake_storage.py``), because the part of a multipart upload a unit test cannot see is exactly the
part that corrupts an object: a part number off by one, a part size the two ends disagree about, or
a reassembly that depends on the order the parts happened to arrive in.
"""

from __future__ import annotations

import json

import pytest

from euclid import AUTH_SIGNATURE, Euclid, EuclidServiceError, Variant, parse_bucket_event
from euclid.modules import esm as esm_module
from euclid.dto.esm import LifecycleRule
from fake_storage import FakeStorage, bucket_ern
from test_eam import prepared
from euclid.dto import esm as esm_dto
from euclid.match import CONTAINS, PREFIX, REGEX

BUCKET = bucket_ern("reports")


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch):
    """Retries without the waiting. The delays are what make a retry kind to a struggling server,
    and what would make this suite take a minute to tell us the same thing."""
    monkeypatch.setattr(esm_module, "PART_RETRY_BASE_DELAY", 0)


@pytest.fixture
def storage(gateway):
    """A gateway that answers a login, with a storage module behind it."""
    prepared(gateway)
    return FakeStorage().install(gateway)


@pytest.fixture
def esm(gateway, storage):
    """An ESM client on a logged-in session, closed with it."""
    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        yield session.esm()


# -- buckets -----------------------------------------------------------------------------------


def test_create_and_list_buckets(gateway, esm):
    gateway.answer("esm", "create-bucket", {"name": "reports", "ern": BUCKET})
    gateway.answer("esm", "list-buckets", {"total": 2, "buckets": [
        {"name": "reports", "ern": BUCKET, "owner": "jens", "size": 2048, "objects": 3,
         "tags": {"team": "finance"}, "encrypted": True, "encryptionKeyErn": "ern:ekm:key/1",
         "created": "2026-01-01"},
        {"name": "euclid-artifacts", "internal": True},
    ]})

    created = esm.create_bucket("reports")
    assert (created.name, created.ern) == ("reports", BUCKET)
    assert gateway.last().json() == {"name": "reports", "internal": False}

    listed = esm.list_buckets(prefix="rep", page_size=25, include_internal=True)
    assert gateway.last().json() == {"prefix": "rep", "pageSize": 25, "pageIndex": 0,
                                     "sortColumn": "name", "sortDirection": "asc",
                                     "includeInternal": True}
    assert listed.total == 2
    assert [bucket.name for bucket in listed.buckets] == ["reports", "euclid-artifacts"]
    assert listed.buckets[0].tags == {"team": "finance"}
    assert listed.buckets[0].encrypted and listed.buckets[0].encryption_key_ern == "ern:ekm:key/1"
    assert listed.buckets[1].internal
    # A field the server did not send reads as empty rather than raising.
    assert listed.buckets[1].owner == "" and listed.buckets[1].tags == {}


def test_one_bucket_is_described_the_way_a_listing_describes_each(gateway, esm):
    """get-bucket answers with the same Bucket a listing carries, so the two cannot drift."""
    gateway.answer("esm", "get-bucket", {"bucket": {
        "name": "reports", "ern": BUCKET, "owner": "jens", "size": 2048, "objects": 7,
        "tags": {"team": "media"}, "encrypted": True, "encryptionKeyErn": "ern:ekm:key/1"}})

    bucket = esm.get_bucket("reports")

    assert gateway.last().json() == {"name": "reports"}
    assert (bucket.ern, bucket.size, bucket.objects) == (BUCKET, 2048, 7)
    assert bucket.tags == {"team": "media"}
    assert bucket.encrypted and bucket.encryption_key_ern == "ern:ekm:key/1"


def test_a_bucket_can_be_asked_for_by_ern_as_well_as_by_name(gateway, esm):
    """A name is resolved in the session's own namespace and an ERN is not, so which of the two was
    given has to reach the server as the field it is - the caller should not have to say."""
    gateway.answer("esm", "get-bucket", {"bucket": {"name": "reports", "ern": BUCKET}})

    esm.get_bucket(BUCKET)

    assert gateway.last().json() == {"ern": BUCKET}


def test_the_single_value_answers_come_back_as_values(gateway, esm):
    """An ERN, a size and a count are one number or one string; wrapping them would only mean the
    caller unwrapping them again."""
    gateway.answer("esm", "get-bucket-ern", {"ern": BUCKET})
    gateway.answer("esm", "get-bucket-size", {"ern": BUCKET, "size": 4096})
    gateway.answer("esm", "get-object-count", {"ern": BUCKET, "count": 12})

    assert esm.get_bucket_ern("reports") == BUCKET
    assert gateway.last().json() == {"name": "reports"}
    assert esm.get_bucket_size(BUCKET) == 4096
    assert esm.get_object_count(BUCKET) == 12
    assert gateway.last().json() == {"ern": BUCKET}


def test_counting_is_a_different_question_from_the_stored_total(gateway, esm):
    """get-object-count reads the bucket's running total; count-objects counts.

    The two were one call until euclid 1.0.73, which took a prefix and ignored it - so a caller
    asking about part of a bucket was quietly given the whole bucket's figure.
    """
    gateway.answer("esm", "count-objects",
                   {"ern": BUCKET, "prefix": "2026/", "includeDirectories": False, "count": 12})

    assert esm.count_objects(BUCKET, prefix="2026/") == 12
    assert gateway.last().json() == {"ern": BUCKET, "prefix": "2026/", "includeDirectories": False}

    gateway.answer("esm", "count-objects",
                   {"ern": BUCKET, "prefix": "", "includeDirectories": True, "count": 15})

    assert esm.count_objects(BUCKET, include_directories=True) == 15
    assert gateway.last().json() == {"ern": BUCKET, "prefix": "", "includeDirectories": True}


def test_tags_rename_purge_and_the_internal_flag(gateway, esm):
    gateway.answer("esm", "add-bucket-tag", {})
    gateway.answer("esm", "set-bucket-tag", {})
    gateway.answer("esm", "delete-bucket-tag", {})
    gateway.answer("esm", "rename-bucket", {"name": "archive", "ern": bucket_ern("archive"),
                                            "objects": 7, "subscriptions": 1})
    gateway.answer("esm", "set-bucket-internal", {"ern": BUCKET, "name": "reports", "internal": True})
    gateway.answer("esm", "purge-bucket", {"ern": BUCKET, "count": 7})
    gateway.answer("esm", "delete-bucket", {})

    esm.add_bucket_tag(BUCKET, "team", "finance")
    assert gateway.last().json() == {"ern": BUCKET, "key": "team", "value": "finance"}
    esm.set_bucket_tag(BUCKET, "team", "ops")
    esm.delete_bucket_tag(BUCKET, "team")
    assert gateway.last().json() == {"ern": BUCKET, "key": "team"}

    renamed = esm.rename_bucket(BUCKET, "archive")
    assert (renamed.ern, renamed.objects, renamed.subscriptions) == (bucket_ern("archive"), 7, 1)

    assert esm.set_bucket_internal(BUCKET).internal
    assert gateway.last().json() == {"ern": BUCKET, "internal": True}

    assert esm.purge_bucket(BUCKET, prefix="2025/").count == 7
    assert gateway.last().json() == {"ern": BUCKET, "prefix": "2025/", "async": False}
    esm.delete_bucket(BUCKET)


def test_encryption_reports_what_it_did_not_touch(gateway, esm):
    """Both calls say what happens to the next upload; neither rewrites what is already stored, and
    the counts are how a caller finds out."""
    gateway.answer("esm", "enable-encryption", {"ern": BUCKET, "name": "reports",
                                                "keyErn": "ern:ekm:key/7", "keyId": "reports-key",
                                                "algorithm": "AES-256", "keyCreated": True,
                                                "existingObjects": 42})
    gateway.answer("esm", "disable-encryption", {"ern": BUCKET, "name": "reports",
                                                 "previousKeyErn": "ern:ekm:key/7",
                                                 "previousKeyId": "reports-key",
                                                 "encryptedObjects": 43})

    enabled = esm.enable_encryption(BUCKET)
    assert gateway.last().json() == {"bucketErn": BUCKET, "keyId": ""}
    assert (enabled.key_id, enabled.algorithm, enabled.key_created) == ("reports-key", "AES-256", True)
    assert enabled.existing_objects == 42

    disabled = esm.disable_encryption(BUCKET)
    assert disabled.previous_key_id == "reports-key"
    assert disabled.encrypted_objects == 43


# -- objects -----------------------------------------------------------------------------------


def test_copy_move_and_rename_name_both_ends(gateway, esm):
    stored = {"ern": f"{BUCKET}/2026/q3.pdf", "bucketErn": BUCKET, "key": "2026/q3.pdf",
              "size": 12, "status": "STORED", "contentType": "application/pdf"}
    gateway.answer("esm", "copy-object", stored)
    gateway.answer("esm", "move-object", stored)
    gateway.answer("esm", "rename-object", stored)

    assert esm.copy_object(BUCKET, "q3.pdf", BUCKET, "2026/q3.pdf").key == "2026/q3.pdf"
    assert gateway.last().json() == {"sourceBucketErn": BUCKET, "sourceKey": "q3.pdf",
                                     "targetBucketErn": BUCKET, "targetKey": "2026/q3.pdf"}
    assert esm.move_object(BUCKET, "q3.pdf", BUCKET, "2026/q3.pdf").size == 12
    assert gateway.last().action == "move-object"
    assert esm.rename_object(BUCKET, "q3.pdf", "2026/q3.pdf").content_type == "application/pdf"
    assert gateway.last().json() == {"bucketErn": BUCKET, "key": "q3.pdf", "newKey": "2026/q3.pdf"}


def test_deleting_many_objects_reports_asked_and_deleted(gateway, esm):
    """They differ when a key named nothing, which is not an error - so a caller that cares compares
    the two."""
    gateway.answer("esm", "delete-objects", {"ern": BUCKET, "asked": 3, "objects": 2})

    result = esm.delete_objects(BUCKET, ["a", "b", "gone"])

    assert gateway.last().json() == {"ern": BUCKET, "keys": ["a", "b", "gone"], "async": False}
    assert (result.asked, result.objects, result.background) == (3, 2, False)


def test_deleting_a_bucket_in_the_background(gateway, esm):
    """A bucket goes with its objects, and a large one is emptied in the background first."""
    gateway.answer("esm", "delete-bucket", {"ern": BUCKET, "async": True, "jobId": "job-7",
                                            "objects": 40_000}, status=202)

    result = esm.delete_bucket(BUCKET, background=True)

    assert gateway.last().json() == {"ern": BUCKET, "async": True}
    assert (result.count, result.background, result.job_id) == (40_000, True, "job-7")


def test_purging_a_bucket_in_the_background(gateway, esm):
    """Emptying a bucket can take minutes, so the server writes the work down and answers at once."""
    gateway.answer("esm", "purge-bucket", {"ern": BUCKET, "async": True, "jobId": "job-42",
                                           "objects": 120_000}, status=202)

    result = esm.purge_bucket(BUCKET, background=True)

    assert gateway.last().json() == {"ern": BUCKET, "prefix": "", "async": True}
    # "objects" here, "count" when it runs inline: the same figure at two points in the same work,
    # and count reads it either way rather than a zero meaning the other field name was used.
    assert (result.count, result.background, result.job_id) == (120_000, True, "job-42")


def test_touching_a_bucket_in_the_background(gateway, esm):
    gateway.answer("esm", "touch-object", {"ern": BUCKET, "bucketName": "reports", "prefix": "2026/",
                                           "objects": 900, "async": True}, status=202)

    result = esm.touch_object(BUCKET, prefix="2026/", background=True)

    assert gateway.last().json() == {"ern": BUCKET, "prefix": "2026/", "async": True}
    assert (result.objects, result.background, result.bucket_name) == (900, True, "reports")


def test_aborting_an_upload_says_what_was_discarded(gateway, esm):
    gateway.answer("esm", "abort-upload", {"uploadId": "upload-1", "bucketErn": BUCKET,
                                           "key": "onix/big.xml", "parts": 12, "objectRemoved": True})

    result = esm.abort_upload("upload-1")

    assert gateway.last().json() == {"uploadId": "upload-1"}
    assert (result.key, result.parts, result.object_removed) == ("onix/big.xml", 12, True)


def test_aborting_a_re_upload_leaves_the_published_object(gateway, esm):
    """The row is the previous version - still published, still readable - so it is not removed,
    and the difference is what a caller cleaning up after a failure has to be able to see."""
    gateway.answer("esm", "abort-upload", {"uploadId": "upload-1", "parts": 3, "objectRemoved": False})

    assert not esm.abort_upload("upload-1").object_removed


def test_aborting_an_upload_that_is_not_there(gateway, esm):
    # Also what a completed upload answers, since completing it takes the staging with it.
    gateway.answer("esm", "abort-upload", {"error": "Upload not found, id: gone"}, status=404)

    with pytest.raises(EuclidServiceError) as raised:
        esm.abort_upload("gone")

    assert raised.value.status == 404


def test_listing_objects_parses_their_attributes(gateway, esm, storage):
    esm.put_object(BUCKET, "2026/q3.pdf", b"a report")

    listed = esm.list_objects(BUCKET, prefix="2026/")

    assert gateway.last().json() == {"bucketErn": BUCKET, "prefix": "2026/", "pageSize": 10,
                                     "pageIndex": 0, "sortColumn": "name", "sortDirection": "asc",
                                     "includeDirectories": False}
    assert [obj.key for obj in listed.objects] == ["2026/q3.pdf"]
    assert listed.objects[0].size == len(b"a report")
    assert listed.objects[0].status == "STORED"


# -- object attributes -------------------------------------------------------------------------


def test_attributes_are_typed_on_the_way_out_and_back(gateway, esm):
    """A plain Python value is tagged with the type euclid stores it under, so a caller only reaches
    for Variant when it wants a tag other than the obvious one."""
    gateway.answer("esm", "set-object-attribute", {"ern": "ern:esm:object/1", "name": "retries",
                                                   "value": {"type": "long", "value": 3}})
    gateway.answer("esm", "list-object-attributes", {"ern": "ern:esm:object/1", "total": 3,
                                                     "attributes": {
                                                         "tenant": {"type": "string", "value": "acme"},
                                                         "retries": {"type": "long", "value": 3},
                                                         "thumbnail": {"type": "binary", "value": "YWJj"}}})
    gateway.answer("esm", "delete-object-attribute", {})

    attribute = esm.set_object_attribute("ern:esm:object/1", "retries", 3)
    assert gateway.last().json() == {"ern": "ern:esm:object/1", "name": "retries",
                                     "value": {"type": "long", "value": 3}}
    assert attribute.value == Variant("long", 3)

    attributes = esm.list_object_attributes("ern:esm:object/1")
    assert attributes["tenant"].value == "acme"
    assert attributes["retries"] == Variant("long", 3)
    # binary is base64 on the wire and bytes here, so a caller never sees the encoding.
    assert attributes["thumbnail"].value == b"abc"

    esm.delete_object_attribute("ern:esm:object/1", "retries")
    assert gateway.last().json() == {"ern": "ern:esm:object/1", "name": "retries"}


def test_an_explicit_variant_keeps_the_tag_it_was_given(gateway, esm):
    gateway.answer("esm", "add-object-attribute", {"ern": "ern:esm:object/1", "name": "count",
                                                   "value": {"type": "int", "value": 3}})

    esm.add_object_attribute("ern:esm:object/1", "count", Variant("int", 3))

    assert gateway.last().json()["value"] == {"type": "int", "value": 3}


# -- subscriptions -----------------------------------------------------------------------------


def test_subscribing_a_queue_to_a_buckets_events(gateway, esm):
    gateway.answer("esm", "subscribe", {"ern": "ern:esm:subscription/1", "sourceErn": BUCKET,
                                        "type": "SQS", "targetErn": "ern:eqs:queue/reports"})
    gateway.answer("esm", "list-subscriptions", {"total": 1, "subscriptions": [
        {"ern": "ern:esm:subscription/1", "sourceErn": BUCKET, "type": "SQS",
         "targetErn": "ern:eqs:queue/reports", "created": "2026-01-01"}]})
    gateway.answer("esm", "unsubscribe", {})

    created = esm.subscribe(BUCKET, esm_module.QUEUE, "ern:eqs:queue/reports",
                            event_types=[esm_module.OBJECT_CREATED], prefix="2026/")

    assert gateway.last().json() == {"sourceErn": BUCKET, "type": "SQS",
                                     "targetErn": "ern:eqs:queue/reports",
                                     "eventTypes": ["esm.object.created"], "prefix": "2026/",
                                     "directories": False}
    assert created.ern == "ern:esm:subscription/1"

    assert [s.target_ern for s in esm.list_subscriptions(BUCKET)] == ["ern:eqs:queue/reports"]

    # The subscription's own ERN, not the bucket's and not the target's.
    esm.unsubscribe(created.ern)
    assert gateway.last().json() == {"ern": "ern:esm:subscription/1"}


def test_a_delivered_notification_reads_as_a_bucket_event():
    body = json.dumps({"eventType": "esm.object.created", "bucketErn": BUCKET, "key": "q3.pdf",
                       "ern": f"{BUCKET}/q3.pdf", "size": 8, "contentType": "application/pdf",
                       "md5Sum": "d41d8"})

    event = parse_bucket_event(body)

    assert (event.event_type, event.key, event.size) == ("esm.object.created", "q3.pdf", 8)
    assert esm_module.EuclidEsm.parse_bucket_event(body) == event


# -- objects, in bytes ---------------------------------------------------------------------------


def test_put_and_get_an_object(gateway, esm, storage):
    stored = esm.put_object(BUCKET, "q3.pdf", b"a report")

    assert storage.objects[(BUCKET, "q3.pdf")] == b"a report"
    assert (stored.key, stored.size, stored.status) == ("q3.pdf", 8, "STORED")
    # The bytes go over the wire as bytes, not as base64 inside a JSON field.
    assert gateway.last().body == b"a report"
    assert gateway.last().headers["x-euclid-bucket-ern"] == BUCKET
    assert gateway.last().headers["content-type"] == "application/octet-stream"

    assert esm.get_object(BUCKET, "q3.pdf") == b"a report"


def test_put_object_carries_both_attribute_maps(gateway, esm, storage):
    esm.put_object(BUCKET, "q3.pdf", b"a report", attributes={"tenant": "acme", "retries": 3},
                   system_attributes={"priority": "LOW"})

    assert json.loads(storage.attribute_headers[(BUCKET, "q3.pdf")]) == {
        "tenant": {"type": "string", "value": "acme"}, "retries": {"type": "long", "value": 3}}
    # euclid's own envelope, never mixed into the caller's: this is what carries a producer's
    # priority across a hop through a bucket.
    assert json.loads(storage.system_attribute_headers[(BUCKET, "q3.pdf")]) == {
        "priority": {"type": "string", "value": "LOW"}}


def test_a_request_with_no_attributes_says_nothing_about_them(gateway, esm, storage):
    esm.put_object(BUCKET, "q3.pdf", b"a report")

    assert storage.attribute_headers[(BUCKET, "q3.pdf")] is None
    assert "x-euclid-attributes" not in gateway.last().headers


def test_an_object_too_large_for_one_response_says_so(gateway, esm, storage):
    esm.put_object(BUCKET, "big", b"x" * 100)

    with pytest.raises(EuclidServiceError) as raised:
        esm.get_object(BUCKET, "big", max_inline_size=50)

    assert raised.value.status == 413
    assert raised.value.reason == "Object too large for a single response"


def test_uploading_and_downloading_a_file_in_parts(gateway, esm, storage, tmp_path):
    source = tmp_path / "q3.pdf"
    content = bytes(range(256)) * 47  # 12032 bytes: three parts, the last one short
    source.write_bytes(content)

    stored = esm.upload_file(BUCKET, "2026/q3.pdf", source, part_size=5000, concurrency=3)

    assert storage.objects[(BUCKET, "2026/q3.pdf")] == content
    assert stored.size == len(content)
    parts = [r for r in gateway.requests if r.action == "upload-part"]
    assert sorted(int(r.headers["x-euclid-part-number"]) for r in parts) == [1, 2, 3]
    assert [len(r.body) for r in sorted(parts, key=lambda r: int(r.headers["x-euclid-part-number"]))] \
        == [5000, 5000, 2032]
    # The concurrency is declared up front so the gateway's autoscaler can ramp toward it.
    assert storage.declared_concurrency[-1] == "3"

    target = tmp_path / "downloaded" / "q3.pdf"
    written = esm.download_file(BUCKET, "2026/q3.pdf", target, part_size=5000, concurrency=3)

    assert written == len(content)
    assert target.read_bytes() == content
    assert len([r for r in gateway.requests if r.action == "download-part"]) == 3
    assert [r.action for r in gateway.requests][-1] == "complete-download"


def test_a_small_object_is_downloaded_in_one_request(gateway, esm, storage, tmp_path):
    """A download's size is not known before asking, so the single-request path is tried first and
    413 is what says it was not enough."""
    esm.put_object(BUCKET, "small", b"a report")

    written = esm.download_file(BUCKET, "small", tmp_path / "small", part_size=5000)

    assert written == 8
    assert (tmp_path / "small").read_bytes() == b"a report"
    assert [r.action for r in gateway.requests if r.target == "esm"] == ["put-object", "get-object"]


def test_an_empty_file_still_becomes_an_object(gateway, esm, storage, tmp_path):
    empty = tmp_path / "empty"
    empty.write_bytes(b"")

    esm.upload_file(BUCKET, "empty", empty)

    # Zero bytes is below any part size, so it goes the way every other small file goes. It used to
    # create an upload, send one empty part and complete it - three calls to store nothing, and the
    # part had to be manufactured, since reading an empty file produces no parts at all. The object
    # that results is the same either way.
    assert storage.objects[(BUCKET, "empty")] == b""
    assert [r.action for r in gateway.requests if r.target == "esm"] == ["put-object"]


def test_upload_attributes_ride_on_the_call_that_completes_it(gateway, esm, storage, tmp_path):
    """Rather than being added afterwards: the row the server writes when it finishes assembling is
    built from what completing the upload was given, so an attribute added later is overwritten."""
    source = tmp_path / "q3.pdf"
    source.write_bytes(b"a report")

    # part_size=2 against 8 bytes: four parts, so this stays a multipart upload. Left at the
    # default the file goes up whole and there is no complete-upload to assert on.
    esm.upload_file(BUCKET, "q3.pdf", source, part_size=2, attributes={"tenant": "acme"},
                    system_attributes={"priority": "HIGH"})

    complete = [r for r in gateway.requests if r.action == "complete-upload"][-1]
    assert json.loads(complete.headers["x-euclid-attributes"]) == {
        "tenant": {"type": "string", "value": "acme"}}
    assert json.loads(complete.headers["x-euclid-system-attributes"]) == {
        "priority": {"type": "string", "value": "HIGH"}}


# -- retries -------------------------------------------------------------------------------------


def test_a_part_that_fails_transiently_is_sent_again(gateway, esm, storage, tmp_path):
    source = tmp_path / "q3.pdf"
    source.write_bytes(b"a report")
    storage.fail_next("upload-part", times=2)

    # part_size=8 is exactly the file: one part, still multipart, so the count below is about
    # the retry rather than about how many pieces the file was cut into.
    esm.upload_file(BUCKET, "q3.pdf", source, part_size=8, concurrency=1)

    assert storage.objects[(BUCKET, "q3.pdf")] == b"a report"
    assert len([r for r in gateway.requests if r.action == "upload-part"]) == 3


def test_the_calls_bracketing_a_transfer_are_retried_too(gateway, esm, storage, tmp_path):
    """They run once per transfer rather than once per part, but giving up on a transient failure
    there discards the whole file."""
    source = tmp_path / "q3.pdf"
    source.write_bytes(b"a report")
    storage.fail_next("create-upload", times=1)
    storage.fail_next("complete-upload", times=1)

    esm.upload_file(BUCKET, "q3.pdf", source, part_size=2)

    assert storage.objects[(BUCKET, "q3.pdf")] == b"a report"
    assert len([r for r in gateway.requests if r.action == "create-upload"]) == 2


def test_a_part_that_keeps_failing_gives_up_with_the_servers_reason(gateway, esm, storage, tmp_path):
    source = tmp_path / "q3.pdf"
    source.write_bytes(b"a report")
    storage.fail_next("upload-part", times=99)

    with pytest.raises(EuclidServiceError) as raised:
        esm.upload_file(BUCKET, "q3.pdf", source, part_size=8)

    assert (raised.value.target, raised.value.action, raised.value.status) == ("esm", "upload-part", 500)
    assert raised.value.reason == "Storage temporarily unavailable"
    assert len([r for r in gateway.requests if r.action == "upload-part"]) == esm_module.MAX_PART_ATTEMPTS


def test_a_rejected_part_is_not_retried(gateway, esm, storage, tmp_path):
    """A 4xx means the request itself is wrong, and a repeat would be answered identically."""
    source = tmp_path / "q3.pdf"
    source.write_bytes(b"a report")
    storage.fail_next("upload-part", times=99, status=400)

    with pytest.raises(EuclidServiceError) as raised:
        esm.upload_file(BUCKET, "q3.pdf", source, part_size=8)

    assert raised.value.status == 400
    assert len([r for r in gateway.requests if r.action == "upload-part"]) == 1


def test_a_file_below_the_part_size_goes_up_whole(gateway, esm, storage, tmp_path):
    """One part is not a multipart upload.

    create-upload, upload-part and complete-upload are three round trips, and on the server an
    upload directory, a part file, an assembly pass and a separate MD5 - none of which buys
    anything when there is only ever going to be one part. Measured on a development installation
    before this existed: 0.94 parts per upload, so essentially every one was single-part, and
    793,614 objects written in an hour with every one of them under a kilobyte.
    """
    source = tmp_path / "q3.pdf"
    source.write_bytes(b"a report")

    esm.upload_file(BUCKET, "q3.pdf", source, part_size=5000)

    # The whole list, so a stray extra call fails here rather than passing unnoticed.
    assert [r.action for r in gateway.requests if r.target == "esm"] == ["put-object"]
    assert storage.objects[(BUCKET, "q3.pdf")] == b"a report"


def test_a_file_at_exactly_the_part_size_still_uses_multipart(gateway, esm, storage, tmp_path):
    """The boundary, stated rather than left to the reader: strictly below goes whole, equal does not."""
    source = tmp_path / "q3.pdf"
    source.write_bytes(b"a report")

    esm.upload_file(BUCKET, "q3.pdf", source, part_size=8)

    actions = [r.action for r in gateway.requests if r.target == "esm"]
    assert "create-upload" in actions
    assert "put-object" not in actions


def test_a_small_upload_still_carries_its_attributes(gateway, esm, storage, tmp_path):
    """put-object takes attributes on its own headers, so a file that changed route could lose them.

    For the parser that metadata is which datenlieferant a file came from and how urgent it is -
    things the bucket cannot express and a subscriber cannot recover.
    """
    source = tmp_path / "q3.pdf"
    source.write_bytes(b"a report")

    esm.upload_file(BUCKET, "q3.pdf", source, part_size=5000,
                    attributes={"tenant": "acme"}, system_attributes={"priority": "HIGH"})

    put = gateway.last()
    assert put.action == "put-object"
    assert json.loads(put.headers["x-euclid-attributes"]) == {"tenant": {"type": "string", "value": "acme"}}
    assert json.loads(put.headers["x-euclid-system-attributes"]) == {"priority": {"type": "string", "value": "HIGH"}}


def test_a_part_size_of_nothing_is_refused_before_anything_is_sent(gateway, esm, storage, tmp_path):
    """It would otherwise upload the file as one empty part and call it stored, which is a corrupt
    object rather than an error."""
    source = tmp_path / "q3.pdf"
    source.write_bytes(b"a report")

    with pytest.raises(ValueError, match="part_size"):
        esm.upload_file(BUCKET, "q3.pdf", source, part_size=0)
    with pytest.raises(ValueError, match="part_size"):
        esm.download_file(BUCKET, "q3.pdf", tmp_path / "out", part_size=0)

    assert [r for r in gateway.requests if r.target == "esm"] == []


def test_downloading_an_object_that_is_not_there_opens_no_session(gateway, esm, storage, tmp_path):
    """The single-request attempt is also what finds out the object does not exist, and a 404 is not
    the 413 that means "too large for this path"."""
    with pytest.raises(EuclidServiceError) as raised:
        esm.download_file(BUCKET, "missing", tmp_path / "missing")

    assert raised.value.status == 404
    assert [r.action for r in gateway.requests if r.target == "esm"] == ["get-object"]


# -- authentication ------------------------------------------------------------------------------


def test_json_actions_are_signed_and_the_byte_actions_present_the_token(gateway, esm, storage):
    """The one place the three SDKs deliberately agree to use the token: an object's bytes are
    written the same way by euclid-cli, euclid-jdk and this client."""
    esm.list_objects(BUCKET)
    assert gateway.last().auth == "sigv4"
    assert gateway.last().headers["x-euclid-target"] == "esm"

    esm.put_object(BUCKET, "q3.pdf", b"a report")
    assert gateway.last().auth == "bearer"


def test_a_session_that_asked_for_signatures_signs_the_bytes_too(gateway, storage):
    """It asked not to be handed a token quietly, and hashing raw bytes here is exact - so the
    signature covers the object as it went over the wire, which the gateway verifies."""
    with Euclid.for_server(gateway.base_url).login("jens", "secret", auth=AUTH_SIGNATURE) as session:
        session.esm().put_object(BUCKET, "q3.pdf", b"a report")

    assert gateway.last().auth == "sigv4"
    assert gateway.last().subject == "jens"


def test_esm_follows_the_session_it_came_from(gateway, storage):
    """A namespace changed between two calls scopes the second one: the client reads the session
    rather than a copy of it taken when it was created."""
    gateway.answer("eam", "change-namespace", {})

    with Euclid.for_server(gateway.base_url).login("jens", "secret") as session:
        esm = session.esm()
        esm.list_objects(BUCKET)
        assert "x-euclid-namespace" not in gateway.last().headers

        session.change_namespace("development")
        esm.list_objects(BUCKET)
        assert gateway.last().headers["x-euclid-namespace"] == "development"

        # The same client each time, so an application that calls esm() per operation pays for one
        # connection rather than one per call.
        assert session.esm() is esm


# -- escape hatch ---------------------------------------------------------------------------------


def test_call_reaches_an_esm_action_this_sdk_does_not_wrap(gateway, esm):
    gateway.answer("esm", "some-future-action", {"ok": True})

    assert esm.call("some-future-action", {"x": 1}) == {"ok": True}
    assert gateway.last().json() == {"x": 1}
    assert gateway.last().auth == "sigv4"


def test_metrics_come_back_unparsed(gateway, esm):
    gateway.answer("esm", "get-metrics", {"items": [{"name": "esm-objects", "value": 3}]})

    assert esm.metrics() == {"items": [{"name": "esm-objects", "value": 3}]}

def test_set_bucket_priority_sends_it(gateway, esm):
    gateway.answer("esm", "set-bucket-priority", {"ern": BUCKET, "name": "inbox", "priority": "HIGH"})

    result = esm.set_bucket_priority(BUCKET, "HIGH")

    assert result.priority == "HIGH"
    assert gateway.last().json() == {"ern": BUCKET, "priority": "HIGH"}


def test_clearing_a_bucket_priority_still_sends_the_field(gateway, esm):
    # Empty is an instruction here, not an omission: it is the only way back to letting the target
    # queue's own default decide. Leaving the field out would ask the server to change nothing.
    gateway.answer("esm", "set-bucket-priority", {"ern": BUCKET, "name": "inbox", "priority": ""})

    esm.set_bucket_priority(BUCKET)

    assert gateway.last().json() == {"ern": BUCKET, "priority": ""}


def test_create_bucket_only_carries_a_priority_when_there_is_one(gateway, esm):
    gateway.answer("esm", "create-bucket", {"name": "inbox", "ern": BUCKET})

    esm.create_bucket("inbox")
    # Absent rather than empty, so an older installation is not handed a field it has no meaning for.
    assert "priority" not in gateway.last().json()

    esm.create_bucket("inbox", priority="HIGH")
    assert gateway.last().json()["priority"] == "HIGH"


def test_a_bucket_reports_the_priority_its_notifications_carry(gateway, esm):
    gateway.answer("esm", "get-bucket", {"bucket": {"name": "inbox", "ern": BUCKET, "priority": "HIGH"}})

    assert esm.get_bucket(BUCKET).priority == "HIGH"


# -- directories ----------------------------------------------------------------------------------
#
# A bucket has no directories, only keys that share a prefix - so these two are entirely
# client-side, and what they have to get right is the translation between a local path and a key.


def test_uploading_a_directory_turns_each_file_into_one_object(gateway, esm, storage, tmp_path):
    source = tmp_path / "reports"
    (source / "2026" / "q3").mkdir(parents=True)
    (source / "top.txt").write_bytes(b"top")
    (source / "2026" / "q3" / "deep.txt").write_bytes(b"deep")

    # Without recursive, only what is directly inside.
    shallow = esm.upload_directory(BUCKET, source, prefix="archive/")

    assert sorted(shallow) == ["archive/top.txt"]
    assert storage.objects[(BUCKET, "archive/top.txt")] == b"top"

    deep = esm.upload_directory(BUCKET, source, prefix="archive/", recursive=True)

    # Forward slashes whatever the platform uses: a backslash in a key would be a character in the
    # name rather than a level of nesting.
    assert sorted(deep) == ["archive/2026/q3/deep.txt", "archive/top.txt"]
    assert storage.objects[(BUCKET, "archive/2026/q3/deep.txt")] == b"deep"


def test_uploading_something_that_is_not_a_directory_says_so_first(gateway, esm, storage, tmp_path):
    """Before the first upload rather than after a partial one."""
    plain = tmp_path / "q3.pdf"
    plain.write_bytes(b"a report")

    with pytest.raises(ValueError, match="not a directory"):
        esm.upload_directory(BUCKET, plain)

    assert [r for r in gateway.requests if r.action in ("put-object", "create-upload")] == []


def test_downloading_a_bucket_is_the_inverse_of_uploading_a_directory(gateway, esm, storage, tmp_path):
    source = tmp_path / "out"
    (source / "2026").mkdir(parents=True)
    (source / "top.txt").write_bytes(b"top")
    (source / "2026" / "deep.txt").write_bytes(b"deep")
    esm.upload_directory(BUCKET, source, prefix="archive/", recursive=True)

    target = tmp_path / "back"
    written = esm.download_bucket(BUCKET, target, prefix="archive/", recursive=True)

    assert sorted(written) == ["archive/2026/deep.txt", "archive/top.txt"]
    assert (target / "top.txt").read_bytes() == b"top"
    assert (target / "2026" / "deep.txt").read_bytes() == b"deep"
    assert written["archive/top.txt"] == 3


def test_downloading_without_recursive_takes_only_direct_descendants(gateway, esm, storage, tmp_path):
    """Keys matching the prefix with no further slash after it."""
    source = tmp_path / "out"
    (source / "2026").mkdir(parents=True)
    (source / "top.txt").write_bytes(b"top")
    (source / "2026" / "deep.txt").write_bytes(b"deep")
    esm.upload_directory(BUCKET, source, prefix="archive/", recursive=True)

    written = esm.download_bucket(BUCKET, tmp_path / "shallow", prefix="archive/")

    assert sorted(written) == ["archive/top.txt"]
    assert not (tmp_path / "shallow" / "2026").exists()


def test_a_key_that_would_escape_the_target_directory_is_skipped(gateway, esm, storage, tmp_path):
    """The keys come from the server, so a download must not be able to write anywhere the caller
    did not name."""
    gateway.answer("esm", "list-objects", {"total": 1, "objects": [
        {"ern": f"{BUCKET}/../escaped", "bucketErn": BUCKET, "key": "../escaped", "size": 3,
         "status": "STORED"}]})

    written = esm.download_bucket(BUCKET, tmp_path / "safe", recursive=True)

    assert written == {}
    assert not (tmp_path / "escaped").exists()


# -- lifecycle, versioning and verification -------------------------------------------------------


def test_stopping_a_bucket_refuses_writes_without_hiding_what_it_holds(gateway, esm):
    gateway.answer("esm", "stop-bucket", {"ern": BUCKET, "name": "reports", "stopped": True})
    gateway.answer("esm", "start-bucket", {"ern": BUCKET, "name": "reports", "stopped": False})

    assert esm.stop_bucket(BUCKET).stopped is True
    assert gateway.last().json() == {"ern": BUCKET}
    assert esm.start_bucket(BUCKET).stopped is False


def test_versioning_keeps_what_an_overwrite_replaced(gateway, esm):
    gateway.answer("esm", "set-bucket-versioning", {"ern": BUCKET, "name": "reports",
                                                    "versioning": True})
    gateway.answer("esm", "list-object-versions", {
        "bucketErn": BUCKET, "key": "q3.pdf", "versioning": True, "total": 2, "versions": [
            {"versionId": "v2", "latest": True, "size": 200, "modified": "2026-11-02"},
            {"versionId": "v1", "latest": False, "size": 100, "modified": "2026-11-01"}]})

    assert esm.set_bucket_versioning(BUCKET).versioning is True
    assert gateway.last().json() == {"ern": BUCKET, "enabled": True}

    versions = esm.list_object_versions(BUCKET, "q3.pdf")
    assert gateway.last().json() == {"bucketErn": BUCKET, "key": "q3.pdf"}
    assert [v.version_id for v in versions.versions] == ["v2", "v1"]
    assert versions.versions[0].latest and not versions.versions[1].latest


def test_a_bucket_that_never_kept_versions_has_one_per_key(gateway, esm):
    """Which is what the result's own versioning flag explains."""
    gateway.answer("esm", "list-object-versions", {
        "bucketErn": BUCKET, "key": "q3.pdf", "versioning": False, "total": 1,
        "versions": [{"versionId": "", "latest": True, "size": 100}]})

    result = esm.list_object_versions(BUCKET, "q3.pdf")

    assert result.versioning is False and result.total == 1


def test_lifecycle_rules_replace_rather_than_merge(gateway, esm):
    """A rule left out is taken away, which is the only way to remove one short of deleting them
    all."""
    gateway.answer("esm", "set-bucket-lifecycle", {"ern": BUCKET, "name": "reports", "rules": [
        {"id": "cold", "prefix": "2025/", "archiveAfterDays": 90, "restoreDays": 7,
         "enabled": True}]})

    result = esm.set_bucket_lifecycle(BUCKET, [
        LifecycleRule("cold", "2025/", archive_after_days=90, restore_days=7)])

    assert gateway.last().json() == {"ern": BUCKET, "rules": [
        {"id": "cold", "prefix": "2025/", "archiveAfterDays": 90, "restoreDays": 7,
         "enabled": True}]}
    assert result.rules[0].archive_after_days == 90


def test_a_lifecycle_rule_without_an_id_says_so_before_the_round_trip(gateway, esm):
    """The ids are how a rule is named in an answer, so two with none cannot be told apart."""
    with pytest.raises(ValueError, match="needs an id"):
        esm.set_bucket_lifecycle(BUCKET, [LifecycleRule(prefix="2025/", archive_after_days=90)])

    assert [r for r in gateway.requests if r.action == "set-bucket-lifecycle"] == []


def test_reading_and_deleting_a_buckets_lifecycle(gateway, esm):
    gateway.answer("esm", "get-bucket-lifecycle", {"ern": BUCKET, "name": "reports", "rules": []})
    gateway.answer("esm", "delete-bucket-lifecycle", {"ern": BUCKET, "name": "reports",
                                                      "rules": []})

    assert esm.get_bucket_lifecycle(BUCKET).rules == []
    assert esm.delete_bucket_lifecycle(BUCKET).rules == []
    assert gateway.last().json() == {"ern": BUCKET}


def test_archiving_and_restoring_one_object(gateway, esm):
    gateway.answer("esm", "archive-object", {"ern": "o-1", "bucketErn": BUCKET, "key": "q3.pdf",
                                             "lifecycleState": "ARCHIVED",
                                             "archivedAt": "2026-11-06T09:00:00Z",
                                             "archiveFile": "cold/q3.pdf"})
    gateway.answer("esm", "restore-object", {"ern": "o-1", "bucketErn": BUCKET, "key": "q3.pdf",
                                             "lifecycleState": "STANDARD",
                                             "restoredUntil": "2026-11-13T09:00:00Z"})

    archived = esm.archive_object(bucket_ern=BUCKET, key="q3.pdf", days=7)
    assert gateway.last().json() == {"bucketErn": BUCKET, "key": "q3.pdf", "days": 7}
    assert archived.is_archived and archived.archive_file == "cold/q3.pdf"

    # A restore is temporary, and restored_until is when it runs out.
    restored = esm.restore_object(ern="o-1")
    assert gateway.last().json() == {"ern": "o-1"}
    assert not restored.is_archived
    assert restored.restored_until == "2026-11-13T09:00:00Z"


def test_an_object_has_to_be_named_one_way_or_the_other(gateway, esm):
    """Naming it twice over is a mistake in the calling code, and the round trip adds nothing to
    finding it."""
    for call in (esm.archive_object, esm.restore_object):
        with pytest.raises(ValueError, match="either by ern"):
            call()
        with pytest.raises(ValueError, match="either by ern"):
            call(ern="o-1", bucket_ern=BUCKET, key="q3.pdf")

    with pytest.raises(ValueError, match="either by ern"):
        esm.get_object_size()


def test_an_archive_window_outside_what_the_server_takes(gateway, esm):
    with pytest.raises(ValueError, match="between 0 and 36500"):
        esm.archive_object(ern="o-1", days=36501)


def test_an_objects_size_without_fetching_it(gateway, esm):
    gateway.answer("esm", "get-object-size", {"ern": "o-1", "bucketErn": BUCKET, "key": "q3.pdf",
                                              "size": 2048})

    assert esm.get_object_size(bucket_ern=BUCKET, key="q3.pdf") == 2048
    assert gateway.last().json() == {"bucketErn": BUCKET, "key": "q3.pdf"}


def test_verifying_a_bucket_is_paged_and_says_where_to_resume(gateway, esm):
    """The check opens a file per object, so walking a large bucket is paid for a page at a time."""
    gateway.answer("esm", "verify-objects", {
        "bucketErn": BUCKET, "afterKey": "", "scanned": 2, "checked": 1, "skipped": 1,
        "nextKey": "q3.pdf", "problems": [
            {"key": "q2.pdf", "ern": "o-2", "problem": "size-mismatch", "recordedSize": 100,
             "fileSize": 90, "expectedFileSize": 100, "detail": "short file"}]})

    page = esm.verify_objects(BUCKET)

    assert gateway.last().json() == {"bucketErn": BUCKET, "afterKey": "", "limit": 1000}
    # Skipped is not a failure: an archived object has no file where one is expected.
    assert (page.scanned, page.checked, page.skipped) == (2, 1, 1)
    assert page.problems[0].problem == "size-mismatch"
    assert (page.problems[0].file_size, page.problems[0].recorded_size) == (90, 100)
    assert page.problems[0].detail == "short file"
    assert page.next_key == "q3.pdf"


def test_a_verify_limit_outside_the_servers_range(gateway, esm):
    for refused in (0, 100001):
        with pytest.raises(ValueError, match="between 1 and 100000"):
            esm.verify_objects(BUCKET, limit=refused)


def test_a_bucket_and_an_object_carry_the_new_fields(gateway, esm):
    gateway.answer("esm", "get-bucket", {"bucket": {"name": "reports", "ern": BUCKET,
                                                    "stopped": True, "versioning": True}})
    gateway.answer("esm", "list-objects", {"total": 1, "objects": [
        {"key": "q3.pdf", "ern": "o-1", "versionId": "v2", "lifecycleState": "ARCHIVED"}]})

    bucket = esm.get_bucket(BUCKET)
    assert bucket.stopped and bucket.versioning

    stored = esm.list_objects(BUCKET).objects[0]
    assert (stored.version_id, stored.lifecycle_state) == ("v2", "ARCHIVED")


# -- copying a bucket -----------------------------------------------------------------------------


def test_copying_a_bucket_answers_with_the_new_bucket_and_the_job_filling_it(gateway, esm):
    gateway.answer("esm", "copy-bucket", {"name": "reports-2026", "ern": "ern:esm:bucket/reports-2026",
                                          "jobId": "job-1", "sourceObjects": 1200, "sourceSize": 5 << 20},
                   status=202)

    copied = esm.copy_bucket("ern:esm:bucket/reports", "reports-2026")

    assert gateway.last().json() == {"ern": "ern:esm:bucket/reports", "newName": "reports-2026",
                                     "notify": False}
    assert (copied.ern, copied.job_id, copied.source_objects) == ("ern:esm:bucket/reports-2026", "job-1", 1200)


def test_a_copy_job_reports_progress_and_what_it_skipped(gateway, esm):
    gateway.answer("esm", "get-copy-job", {
        "jobId": "job-1", "sourceErn": "ern:a", "targetErn": "ern:b", "state": "RUNNING",
        "copiedObjects": 500, "copiedSize": 1024, "linkedObjects": 498, "skippedObjects": 2,
        "lastKey": "2026/06/x.pdf", "started": "2026-12-01T10:00:00Z", "modified": "2026-12-01T10:01:00Z"})

    job = esm.get_copy_job("job-1")

    assert gateway.last().json() == {"jobId": "job-1"}
    assert job.running and (job.linked_objects, job.skipped_objects, job.last_key) == (498, 2, "2026/06/x.pdf")
    assert job.finished == "" and job.error == ""


def test_a_rename_says_what_outside_esm_was_repointed(gateway, esm):
    gateway.answer("esm", "rename-bucket", {"name": "new", "ern": "ern:new", "objects": 3, "subscriptions": 1,
                                            "applications": 2, "grants": 4, "routes": 1})

    renamed = esm.rename_bucket("ern:old", "new")

    assert (renamed.applications, renamed.grants, renamed.routes) == (2, 4, 1)


# -- whether an object exists ---------------------------------------------------------------------


def test_an_object_that_is_there(gateway, esm):
    gateway.answer("esm", "get-bucket", {"bucket": {"name": "reports"}})
    gateway.answer("esm", "get-object-size", {"size": 12})

    assert esm.exists_object("reports", "2026/q3.pdf") is True
    assert gateway.last().json() == {"bucketErn": "reports", "key": "2026/q3.pdf"}


@pytest.mark.parametrize("status", [404, 409])
def test_an_object_that_is_not_there_or_not_finished_uploading(gateway, esm, status):
    """409 is a record whose upload has not completed: no bytes anybody can read yet."""
    gateway.answer("esm", "get-bucket", {"bucket": {"name": "reports"}})
    gateway.answer("esm", "get-object-size", {"error": "no"}, status=status)

    assert esm.exists_object("reports", "2026/q3.pdf") is False


def test_a_missing_bucket_is_not_a_missing_object(gateway, esm):
    """"No" about a mistyped bucket name would send a caller on to upload on the strength of it."""
    gateway.answer("esm", "get-bucket", {"error": "Bucket not found"}, status=404)

    with pytest.raises(EuclidServiceError) as raised:
        esm.exists_object("reprots", "2026/q3.pdf")

    assert raised.value.status == 404
    assert [r for r in gateway.requests if r.action == "get-object-size"] == []


# -- verifying, and deleting what is found --------------------------------------------------------

PAGE = {"bucketErn": "ern:b", "scanned": 3, "checked": 3, "problems": [
    {"key": "a", "ern": "ern:a", "problem": "missing"},
    {"key": "b", "ern": "ern:b-obj", "problem": "short"},
    {"key": "c", "ern": "ern:c", "problem": "empty"}]}


def test_a_verify_deletes_only_the_kinds_asked_for(gateway, esm):
    gateway.answer("esm", "verify-objects", PAGE)
    deleted = []
    gateway.on("esm", "delete-object", lambda r: (deleted.append(r.json()["ern"]) or (200, {})))

    page = esm.verify_objects("ern:b", delete_kinds=esm_dto.NOTHING_LEFT)

    assert deleted == ["ern:a", "ern:c"]
    assert [p.deleted for p in page.problems] == [True, None, True]


def test_a_delete_that_is_refused_is_recorded_rather_than_raised(gateway, esm):
    gateway.answer("esm", "verify-objects", PAGE)
    gateway.answer("esm", "delete-object", {"error": "Access denied"}, status=403)

    page = esm.verify_objects("ern:b", delete_kinds=["missing"])

    assert page.problems[0].deleted is False
    assert page.problems[0].delete_error == "HTTP 403: Access denied"


def test_a_misspelt_kind_deletes_nothing_and_says_so(gateway, esm):
    with pytest.raises(ValueError, match="unknown problem kinds"):
        esm.verify_objects("ern:b", delete_kinds=["mising"])

    assert [r for r in gateway.requests if r.action == "verify-objects"] == []


# -- listing by level, and counting ---------------------------------------------------------------


def test_listing_one_level(gateway, esm):
    gateway.answer("esm", "list-objects", {"objects": [{"key": "2026/readme.txt"}], "total": 1,
                                           "commonPrefixes": ["2026/q3/", "2026/q4/"]})

    level = esm.list_objects("ern:b", "2026/", delimiter=esm_module.DELIMITER)

    assert gateway.last().json()["delimiter"] == "/"
    assert level.common_prefixes == ["2026/q3/", "2026/q4/"]


@pytest.mark.parametrize("prefix, delimiter, match_type, message", [
    ("2026/", "|", PREFIX, "delimiter must be"),
    ("2026", "/", PREFIX, "must end in '/'"),
    ("2026/", "/", CONTAINS, "match_type must be PREFIX"),
])
def test_a_level_is_a_path_not_a_search(gateway, esm, prefix, delimiter, match_type, message):
    with pytest.raises(ValueError, match=message):
        esm.list_objects("ern:b", prefix, delimiter=delimiter, match_type=match_type)


def test_counting_buckets_is_a_one_row_listing(gateway, esm):
    gateway.answer("esm", "list-buckets", {"buckets": [], "total": 17})

    assert esm.count_buckets("rep", match_type=CONTAINS) == 17
    assert gateway.last().json()["pageSize"] == 1


# -- by pattern -----------------------------------------------------------------------------------


def test_deleting_no_keys_sends_nothing(gateway, esm):
    """To the server, delete-objects without keys or a prefix is the whole bucket."""
    assert esm.delete_objects(BUCKET, []).objects == 0
    assert [r for r in gateway.requests if r.action == "delete-objects"] == []


def test_deleting_what_matches_a_pattern_quietly(gateway, esm):
    gateway.answer("esm", "delete-objects", {"ern": BUCKET, "async": True, "jobId": "j-1", "objects": 9},
                   status=202)

    result = esm.delete_objects_matching(BUCKET, r"\.part$", REGEX, background=True, notify=False)

    assert gateway.last().json() == {"ern": BUCKET, "prefix": r"\.part$", "matchType": "regex",
                                     "async": True, "notify": False}
    assert (result.job_id, result.objects, result.background) == ("j-1", 9, True)


def test_downloading_by_pattern_keeps_the_whole_key(gateway, esm, storage, tmp_path):
    for key in ("a/1.xml", "b/c/1.xml"):
        storage.objects[(BUCKET, key)] = key.encode()
    gateway.answer("esm", "list-objects", {"total": 3, "objects": [
        {"key": "a/1.xml"}, {"key": "b/c/1.xml"}, {"key": "/etc/1.xml"}]})

    written = esm.download_bucket(BUCKET, tmp_path / "xml", r"\.xml$", match_type=REGEX)

    listing = [r for r in gateway.requests if r.action == "list-objects"][-1].json()
    assert (listing["prefix"], listing["matchType"]) == (r"\.xml$", "regex")
    # Two matches of one name do not land on one file, and an absolute key lands nowhere.
    assert sorted(written) == ["a/1.xml", "b/c/1.xml"]
    assert (tmp_path / "xml" / "b" / "c" / "1.xml").read_bytes() == b"b/c/1.xml"
