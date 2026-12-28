"""ESM - euclid's storage module: buckets, objects, attributes, subscriptions and transfers.

One object, :class:`EuclidEsm`, built from a session that has already logged in::

    esm = Euclid.for_server(url).login("jens", "secret").esm()
    bucket = esm.create_bucket("reports")
    esm.upload_file(bucket.ern, "2026/q3.pdf", "q3.pdf")

Most of what it does is the same JSON action every other module speaks. Four actions are not:
``put-object``, ``get-object``, ``upload-part`` and ``download-part`` carry the object's bytes
themselves, with the bucket, the key and the part number riding as headers instead of in a body -
which is what keeps a 5 MiB part 5 MiB on the wire rather than a third larger as base64 inside
JSON.

Those four also authenticate differently: they present the session's bearer token rather than a
signature, which is what euclid-cli and euclid-jdk do for the same four actions, so all three
clients write objects the same way. A session that asked for :data:`~euclid.AUTH_SIGNATURE` signs
them anyway - it asked not to be handed a token silently, and a signature over raw bytes is exact
here in a way it is not in every language.
"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterable, Iterator, Mapping, Sequence

from ..dto.com import Variant
from ..dto.esm import (AbortUploadResult, Bucket, BucketEvent, BucketLifecycleResult,
                       BucketStoppedResult, BucketVersioningResult, CopyBucketResult, CopyJob,
                       CreateBucketResult, PROBLEM_KINDS,
                       CreateDownloadResult, CreateUploadResult, DeleteBucketResult,
                       DeleteObjectsResult, DisableEncryptionResult, EnableEncryptionResult,
                       EsmObject, LifecycleRule, ListBucketsResult, ListObjectsResult,
                       ListObjectVersionsResult, ObjectAttribute, ObjectLifecycleResult,
                       PurgeBucketResult, RenameBucketResult, SetBucketInternalResult,
                       SetBucketPriorityResult, StoredObject, SubscribeResult, Subscription,
                       TouchObjectResult, VerifyObjectsResult)
from ..exceptions import EuclidServiceError
from ..http.client import Response
from ..match import PREFIX, with_bulk_match, with_match
from .base import ModuleClient
from .eam import EuclidSession

__all__ = ["EuclidEsm", "parse_bucket_event", "TARGET", "QUEUE", "TOPIC",
           "OBJECT_CREATED", "OBJECT_UPDATED", "OBJECT_DELETED",
           "DEFAULT_PART_SIZE", "DEFAULT_CONCURRENCY", "DELIMITER"]

TARGET = "esm"

#: A subscription's target is a queue...
QUEUE = "SQS"
#: ...or a topic. The two name different modules, and this is what says which.
TOPIC = "SNS"

#: The object events a subscription can ask for. Asking for none asks for all of them.
OBJECT_CREATED = "esm.object.created"
OBJECT_UPDATED = "esm.object.updated"
OBJECT_DELETED = "esm.object.deleted"

#: The one delimiter :meth:`EuclidEsm.list_objects` accepts - the separator a key's parent path is
#: cut at. Anything else is refused by the server.
DELIMITER = "/"

#: How much of a file goes into one part. Larger parts mean fewer round trips and more memory in
#: flight; 5 MiB is what euclid-cli and euclid-jdk use, which is what makes a file uploaded by one
#: of the three arrive in the same pieces as one uploaded by another.
DEFAULT_PART_SIZE = 5 * 1024 * 1024

#: How many parts travel at once.
DEFAULT_CONCURRENCY = 4

#: How many attempts one step of a transfer gets. Transfers are long and made of many steps, so a
#: transient failure in any of them would otherwise throw away everything already transferred.
MAX_PART_ATTEMPTS = 4

#: The delay before retrying, multiplied by the attempt number.
PART_RETRY_BASE_DELAY = 0.5

#: What ``get-object`` answers when the object is at or above the size the caller said it would
#: accept. Not an error in :meth:`EuclidEsm.download_file`: it is the server saying the object
#: needs the multipart path.
PAYLOAD_TOO_LARGE = 413

#: The actions that carry raw bytes rather than JSON - see this module's docstring.
BYTE_ACTIONS = frozenset({"put-object", "get-object", "upload-part", "download-part"})


def parse_bucket_event(message_body: str | bytes) -> BucketEvent:
    """The notification a bucket subscription delivered, out of the message that carried it.

    A subscription puts its notification into a queue or a topic as an ordinary message, so nothing
    about receiving it is special::

        for message in eqs.receive_messages(queue_ern).messages:
            event = parse_bucket_event(message.body)
            ...
            eqs.delete_message(message.receipt_handle)

    :raises ValueError: if the body is not JSON at all.
    """
    return BucketEvent.from_json(json.loads(message_body))


class EuclidEsm(ModuleClient):
    """ESM's operations, on the credentials of the session that created it.

    Built by :meth:`euclid.EuclidSession.esm` rather than directly, so that it shares that
    session's identity, namespace and connection settings - and follows them as they change.
    """

    target = TARGET
    byte_actions = BYTE_ACTIONS

    def __init__(self, session: EuclidSession) -> None:
        super().__init__(session)

        #: How long the byte-carrying actions may take, in seconds, or None for the session's own
        #: timeout. Worth raising: the session's default is sized for an action that answers from a
        #: database, and a 5 MiB part on a slow link is not that.
        self.transfer_timeout: float | None = None

    # -- buckets -----------------------------------------------------------------------------

    def create_bucket(self, name: str, internal: bool = False, priority: str = "") -> CreateBucketResult:
        """Creates a bucket, and returns the ERN everything else names it by.

        ``internal`` marks it as euclid's own plumbing rather than somebody's bucket, which leaves
        it out of an ordinary listing - see :meth:`set_bucket_internal`, which is how a bucket that
        already exists changes its mind about that.

        ``priority`` is for the notifications a subscription of this bucket produces, not for the
        bucket - see :meth:`set_bucket_priority`. Left empty it is not sent at all, so a create says
        exactly what it always said and an older installation is not handed a field it has no
        meaning for.
        """
        request: dict[str, Any] = {"name": name, "internal": internal}
        if priority:
            request["priority"] = priority
        return CreateBucketResult.from_json(self._call("create-bucket", request))

    def delete_bucket(self, ern: str, background: bool = False) -> DeleteBucketResult:
        """Deletes a bucket, and its objects with it.

        Nothing else ever would: an object is only ever reached through its bucket, so a row left
        behind would be unreachable for good and the file it names would be disk nothing accounts
        for. :meth:`purge_bucket` is the one that empties a bucket and keeps it.

        ``background`` is what a bucket of any size wants: emptying one can take minutes, and
        holding a request open for all of it is a request that times out while the removal carries
        on invisibly behind it. The server then answers as soon as it has written the work down.

        The bucket goes when the emptying finishes, so until then it stays listed - and still
        deletable. A caller watching for it to disappear is watching the right thing.

        Deleting inline answers with nothing, since the bucket is gone by then; the result is only
        worth reading when ``background`` is true.
        """
        return DeleteBucketResult.from_json(self._call("delete-bucket", {"ern": ern, "async": background}))

    def list_buckets(self, prefix: str = "", page_size: int = 10, page_index: int = 0,
                     sort_column: str = "name", sort_direction: str = "asc",
                     include_internal: bool = False, match_type: str = PREFIX) -> ListBucketsResult:
        """One page of buckets, and how many exist in total.

        euclid's own buckets are left out unless ``include_internal`` asks for them, so a listing
        shows what a person would recognise rather than the artifact bucket applications are
        deployed from. Only an administrator is answered; for anybody else the ask is dropped.

        :param match_type: how ``prefix`` is matched - :data:`~euclid.match.PREFIX`,
            :data:`~euclid.match.ENDS_WITH`, :data:`~euclid.match.CONTAINS` or
            :data:`~euclid.match.REGEX`. See :mod:`euclid.match`.
        """
        return ListBucketsResult.from_json(self._call("list-buckets", with_match({
            "prefix": prefix, "pageSize": page_size, "pageIndex": page_index,
            "sortColumn": sort_column, "sortDirection": sort_direction,
            "includeInternal": include_internal}, match_type)))

    def count_buckets(self, prefix: str = "", include_internal: bool = False,
                      match_type: str = PREFIX) -> int:
        """How many buckets there are, optionally only those whose name matches.

        The total of a one-row :meth:`list_buckets`, which is how ``euclid-cli esm get-bucket-count``
        answers it too.
        """
        return self.list_buckets(prefix, page_size=1, include_internal=include_internal,
                                 match_type=match_type).total

    def get_bucket(self, name_or_ern: str) -> Bucket:
        """One bucket, by name or by ERN.

        What comes back is exactly what :meth:`list_buckets` describes each of its own with - the
        ERN, the account and namespace, the size and object count, encryption, tags and timestamps
        - so this is the single-bucket form of a listing rather than another view of one.

        A value starting with ``ern:`` is taken as an ERN and names one bucket in the installation;
        anything else is a name and is resolved in the session's own account and namespace, the way
        :meth:`get_bucket_ern` resolves one. A bucket that exists only in another namespace is a
        404 when asked for by name.
        """
        payload = {"ern": name_or_ern} if name_or_ern.startswith("ern:") else {"name": name_or_ern}
        return Bucket.from_json(self._call("get-bucket", payload).get("bucket"))

    def get_bucket_ern(self, name: str) -> str:
        """The ERN of the bucket of this name, in the session's account and namespace."""
        return self._text("get-bucket-ern", {"name": name}, "ern")

    def exists_bucket(self, name: str) -> bool:
        """Whether a bucket exists.

        Three answers, not two. ``True`` and ``False`` are the ones a caller expects; the third is
        an :class:`~euclid.exceptions.EuclidServiceError`, and it is the one that matters. An
        expired session, an unreachable gateway or a refused permission is not the same as "not
        there", and returning ``False`` for them would have callers deleting and recreating things
        over an outage. Only HTTP 404 - the answer that actually says it is absent - becomes
        ``False``; everything else is raised.

        Asks about the bucket, not about anything in it: an empty bucket exists.

        :param name: name of the bucket, resolved in the session's account and namespace.
        :raises EuclidServiceError: if the question could not be answered.
        """
        try:
            self.get_bucket_ern(name)
        except EuclidServiceError as error:
            if error.status == 404:
                return False
            raise
        return True

    def get_bucket_size(self, ern: str) -> int:
        """How many bytes a bucket holds."""
        return self._number("get-bucket-size", {"ern": ern}, "size")

    def rename_bucket(self, ern: str, new_name: str) -> RenameBucketResult:
        """Renames a bucket, and with it everything that named the old one.

        The objects and subscriptions in ESM, and outside it the applications, grants and API
        gateway upload routes that named it by ERN - see :class:`~euclid.dto.esm.RenameBucketResult`.
        The ERN changes too, and nothing answers to the old one afterwards, so the one in the
        result is what later calls have to use.

        Refused with HTTP 409 when a bucket of the new name already exists, and when the bucket is
        declared by an application's ``euclid/`` folder: EAP finds it there by name, so renamed here
        the next apply would create the old one again, empty. It is renamed in the folder instead.

        A rename whose references could not all be moved is answered with HTTP 500 although the
        bucket itself *was* renamed - the message says so, and running it again finds nothing left
        under the old name in ESM.
        """
        return RenameBucketResult.from_json(self._call("rename-bucket", {"ern": ern, "newName": new_name}))

    def copy_bucket(self, ern: str, new_name: str, notify: bool = False) -> CopyBucketResult:
        """A new bucket configured like an existing one, and its objects copied into it.

        The bucket is created at once, beside the source in its namespace, with the source's
        encryption key, versioning, lifecycle rules, priority, tags and internal flag; the objects
        follow in the background, as a job any instance can resume - so the answer is HTTP 202 and
        a ``job_id`` for :meth:`get_copy_job`. The target's own counters move as the copy goes, so
        :meth:`get_bucket_size` on it shows progress too.

        What is copied is what the source holds now, not how it came to hold it: no versions, and
        no archived objects - those are skipped rather than restored, and counted as skipped. A key
        already in the target is never overwritten. Where both buckets' files are on one file
        system an object costs no bytes, being a hard link to the source's file.

        :param notify: raise an object-created event for each object placed, so subscriptions on
            the new bucket see the copy as uploads. Off by default: a copy of a million objects is a
            million events.
        """
        return CopyBucketResult.from_json(self._call("copy-bucket", {"ern": ern, "newName": new_name,
                                                                     "notify": notify}))

    def get_copy_job(self, job_id: str) -> CopyJob:
        """How a bucket copy is getting on, or how it went - for a week after it finished.

        A job whose target is in another account, or which this caller may not see, is a 404 like
        one that does not exist: a job id is not a credential.
        """
        return CopyJob.from_json(self._call("get-copy-job", {"jobId": job_id}))

    def set_bucket_internal(self, ern: str, internal: bool = True) -> SetBucketInternalResult:
        """Marks a bucket as euclid's own plumbing, or stops doing so.

        Separate from creating one because the bucket this exists for usually predates anybody
        thinking about it, and reversible for the same reason: a flag that can only be set is one
        nobody dares set.
        """
        return SetBucketInternalResult.from_json(self._call("set-bucket-internal", {
            "ern": ern, "internal": internal}))

    def set_bucket_priority(self, ern: str, priority: str = "") -> SetBucketPriorityResult:
        """Sets the priority the notifications this bucket sends are given.

        The bucket does nothing with it. A bucket is not consumed from and has no queue of its own,
        so there is nothing here for a priority to mean - it exists to be handed on, to the messages
        a subscription of this bucket turns an object event into. "Everything that lands in this
        bucket is urgent" is the statement it makes, and the queue on the other side of the
        subscription is where that statement finally has an effect.

        **Which priority wins.** Four statements can be in play about one message, least specific
        first: the target queue's own default, this, the priority in the object's own system
        attributes, and a priority a message already had when a topic passed it on. The object's
        beats the bucket's because it is the narrower claim - which is what lets a bucket set a floor
        without taking away the ability to say more about a particular object.

        **Empty is not MEDIUM.** An empty ``priority`` clears it, and is the only way back to letting
        the queue decide. A bucket that says nothing leaves a queue created with ``LOW`` delivering
        at ``LOW``, where a bucket saying ``MEDIUM`` would override it. Sent even when empty, unlike
        :meth:`create_bucket`, because here it is an instruction rather than an omission.

        :param ern: the bucket, by name or by ERN.
        :param priority: ``"LOW"``, ``"MEDIUM"`` or ``"HIGH"``, or empty to clear it. Case is not
            significant; anything else is refused rather than ignored.
        :raises EuclidServiceError: if the bucket does not exist or the priority is not one of the
            three.
        """
        return SetBucketPriorityResult.from_json(self._call("set-bucket-priority", {
            "ern": ern, "priority": priority}))

    def purge_bucket(self, ern: str, prefix: str = "", background: bool = False,
                     match_type: str = PREFIX) -> PurgeBucketResult:
        """Deletes a bucket's objects, leaving the bucket itself in place.

        A prefix narrows it to the keys that start with that; an empty one purges everything.

        ``background`` is what a bucket of any size wants: emptying one can take minutes, and
        holding a request open for all of it is a request that times out while the removal carries
        on invisibly behind it. The server then answers as soon as it has written the work down,
        and the result's ``count`` is what the bucket held rather than what has gone.

        Written down is the point: the job survives the instance that took it on being stopped -
        which the autoscaler does to an instance it sees no requests on - and another picks it up
        and carries on from where it got to.

        :param match_type: how ``prefix`` is matched against the key - see :mod:`euclid.match`. An
            older server ignores this and reads the text as a prefix.
        :raises ValueError: for a match type other than :data:`~euclid.match.PREFIX` with no text,
            rather than taking a pattern that went missing for the whole bucket.
        """
        return PurgeBucketResult.from_json(self._call("purge-bucket", with_bulk_match({
            "ern": ern, "prefix": prefix, "async": background}, match_type)))

    def enable_encryption(self, bucket_ern: str, key_id: str = "") -> EnableEncryptionResult:
        """Encrypts every object written to this bucket from now on, under an EKM key.

        What it does not do is touch the objects already there: their bytes stay as they were
        stored, each one records the key it is under, and the result says how many such objects
        there are. Re-encrypting them is a decision for whoever owns the data.

        A named key has to exist and be usable for encryption. An unnamed one is created here as
        AES-256 and belongs to EKM from that moment on - which means deleting it there is what
        makes this bucket's objects unrecoverable.
        """
        return EnableEncryptionResult.from_json(self._call("enable-encryption", {
            "bucketErn": bucket_ern, "keyId": key_id}))

    def disable_encryption(self, bucket_ern: str) -> DisableEncryptionResult:
        """Stops encrypting new objects written to a bucket.

        The mirror image of :meth:`enable_encryption` in one respect and no other: it says what
        happens to the next upload, and it is not an undo. Nothing already stored is decrypted or
        rewritten, and the key is left alone rather than revoked - those objects are still under it.
        """
        return DisableEncryptionResult.from_json(self._call("disable-encryption", {"bucketErn": bucket_ern}))

    def add_bucket_tag(self, bucket_ern: str, key: str, value: str) -> None:
        """Tags a bucket. A key that is already tagged keeps its value - :meth:`set_bucket_tag`
        overwrites."""
        self._call("add-bucket-tag", {"ern": bucket_ern, "key": key, "value": value})

    def set_bucket_tag(self, bucket_ern: str, key: str, value: str) -> None:
        """Tags a bucket, overwriting any value the key already had."""
        self._call("set-bucket-tag", {"ern": bucket_ern, "key": key, "value": value})

    def delete_bucket_tag(self, bucket_ern: str, key: str) -> None:
        """Removes a tag from a bucket."""
        self._call("delete-bucket-tag", {"ern": bucket_ern, "key": key})

    def stop_bucket(self, bucket_ern: str) -> BucketStoppedResult:
        """Stops a bucket accepting writes, without stopping it being read.

        What it already holds stays readable and downloadable; what is refused is a write. For
        taking a bucket out of use before deleting it, or holding a producer off while something
        downstream is repaired - a refusal is a producer that retries, where a deleted bucket is a
        producer that fails for good.
        """
        return BucketStoppedResult.from_json(self._call("stop-bucket", {"ern": bucket_ern}))

    def start_bucket(self, bucket_ern: str) -> BucketStoppedResult:
        """Lets a bucket accept writes again."""
        return BucketStoppedResult.from_json(self._call("start-bucket", {"ern": bucket_ern}))

    def set_bucket_versioning(self, bucket_ern: str, enabled: bool = True,
                              max_versions: int | None = None) -> BucketVersioningResult:
        """Makes an overwrite keep the version it replaced, and says how many to keep.

        Off until it is turned on, which is how buckets have always behaved: writing a key that
        exists overwrites it and the bytes that were there are gone. With this on, the old version
        is kept and :meth:`list_object_versions` is what reads them back.

        Applies to writes from here on. Turning it on does not recover a version overwritten
        before, and turning it off does not delete the versions already kept - what it stops is new
        ones being made.

        :param enabled: whether to keep versions at all.
        :param max_versions: how many versions of a key to keep before the oldest is pruned. Left
            out, the bucket's own limit stays as it is. Zero keeps every one - a bucket that grows
            with every overwrite, which is worth choosing on purpose.
        :raises ValueError: if the limit is negative, which the server refuses anyway.

        :meth:`set_bucket_max_versions` changes only the limit, for a bucket whose versioning
        setting should be left alone.
        """
        if max_versions is not None and max_versions < 0:
            raise ValueError("max_versions must be 0 (keep every version) or more")
        payload: dict[str, Any] = {"ern": bucket_ern, "enabled": enabled}
        if max_versions is not None:
            payload["maxVersions"] = max_versions
        return BucketVersioningResult.from_json(self._call("set-bucket-versioning", payload))

    def set_bucket_max_versions(self, bucket_ern: str, max_versions: int) -> BucketVersioningResult:
        """Changes how many versions of a key a bucket keeps, without touching whether it keeps
        any.

        The same action as :meth:`set_bucket_versioning` with only the limit sent, which is what
        the server reads as "leave the setting alone" - so this cannot turn versioning on by
        accident while capping it.

        :param max_versions: the limit; 0 keeps every version.
        :raises ValueError: if the limit is negative.
        """
        if max_versions < 0:
            raise ValueError("max_versions must be 0 (keep every version) or more")
        return BucketVersioningResult.from_json(self._call("set-bucket-versioning", {
            "ern": bucket_ern, "maxVersions": max_versions}))

    def list_object_versions(self, bucket_ern: str, key: str) -> ListObjectVersionsResult:
        """Every version stored under one key, newest first.

        The result's ``versioning`` is the bucket's setting rather than the key's, and it is what
        explains a single version coming back: a bucket that never kept them has one per key
        whatever its history.
        """
        return ListObjectVersionsResult.from_json(self._call("list-object-versions", {
            "bucketErn": bucket_ern, "key": key}))

    def set_bucket_lifecycle(self, bucket_ern: str,
                             rules: Iterable[LifecycleRule]) -> BucketLifecycleResult:
        """Replaces a bucket's lifecycle rules, which say when its objects are archived.

        Replaces rather than merges: a rule left out is taken away, which is the only way to remove
        one short of :meth:`delete_bucket_lifecycle`. Read them with
        :meth:`get_bucket_lifecycle` first if the intent is to add one.

        Where several rules match a key the longest prefix wins, so a general rule can be given an
        exception without being rewritten. The server refuses a duplicate rule id, a malformed
        rule, and any rule at all on one of euclid's own internal buckets - those are read straight
        off the disk by the modules that use them, which know nothing of an archive.

        :raises ValueError: if a rule has no id. The ids are how a rule is identified in an answer,
            and two rules with none cannot be told apart.
        """
        entries = [rule.to_json() for rule in rules]
        if any(not entry["id"] for entry in entries):
            raise ValueError("every lifecycle rule needs an id")
        return BucketLifecycleResult.from_json(self._call("set-bucket-lifecycle", {
            "ern": bucket_ern, "rules": entries}))

    def get_bucket_lifecycle(self, bucket_ern: str) -> BucketLifecycleResult:
        """A bucket's lifecycle rules. Empty on a bucket that has none."""
        return BucketLifecycleResult.from_json(self._call("get-bucket-lifecycle", {"ern": bucket_ern}))

    def delete_bucket_lifecycle(self, bucket_ern: str) -> BucketLifecycleResult:
        """Removes every lifecycle rule from a bucket, leaving its objects where they are.

        Objects already archived stay archived: the rules say what the sweep does from here on, not
        where the bytes currently live. :meth:`restore_object` is what brings one back.
        """
        return BucketLifecycleResult.from_json(self._call("delete-bucket-lifecycle",
                                                          {"ern": bucket_ern}))

    # -- an object's bytes, and where they live ----------------------------------------------

    def archive_object(self, ern: str = "", bucket_ern: str = "", key: str = "",
                       days: int = 0) -> ObjectLifecycleResult:
        """Moves one object's bytes to the archive, on demand.

        What a lifecycle rule does on a schedule, done now - for an object known to be cold before
        any rule would have said so. The row stays where it is and the object keeps its key; what
        moves is the bytes, so a read has to wait for :meth:`restore_object`.

        Name the object either by its own ``ern``, or by ``bucket_ern`` and ``key``. The server
        refuses both-or-neither, and refuses an object in one of euclid's own internal buckets.

        :param days: how long a later restore should keep it readable, 0 to 36500. Zero leaves it
            to whatever the matching lifecycle rule says.
        :raises ValueError: if the object is not named, or ``days`` is outside that range.
        """
        return ObjectLifecycleResult.from_json(
            self._call("archive-object", self._object_lifecycle_payload(ern, bucket_ern, key, days)))

    def restore_object(self, ern: str = "", bucket_ern: str = "", key: str = "",
                       days: int = 0) -> ObjectLifecycleResult:
        """Brings an archived object's bytes back, for a while.

        **A restore is temporary.** The result's ``restored_until`` is when it expires, and the
        object goes back to the archive then - so a reader that needs it for longer asks for more
        days rather than assuming the first restore holds.

        :param days: how long to keep it readable, 0 to 36500. Zero follows the matching lifecycle
            rule's ``restore_days``.
        :raises ValueError: if the object is not named, or ``days`` is outside that range.
        """
        return ObjectLifecycleResult.from_json(
            self._call("restore-object", self._object_lifecycle_payload(ern, bucket_ern, key, days)))

    @staticmethod
    def _object_lifecycle_payload(ern: str, bucket_ern: str, key: str, days: int) -> dict[str, Any]:
        """One object, named either way, with the window a restore gets.

        The either-or is checked here rather than left to the server, because naming an object two
        ways at once is a mistake in the calling code and the round trip adds nothing to finding it.
        """
        if bool(ern) == bool(bucket_ern and key):
            raise ValueError("name the object either by ern, or by bucket_ern and key")
        if not 0 <= days <= 36500:
            raise ValueError("days must be between 0 and 36500")
        payload: dict[str, Any] = {"ern": ern} if ern else {"bucketErn": bucket_ern, "key": key}
        if days:
            payload["days"] = days
        return payload

    def get_object_size(self, ern: str = "", bucket_ern: str = "", key: str = "") -> int:
        """How many bytes one object holds, without fetching it.

        Name it either by its own ``ern``, or by ``bucket_ern`` and ``key`` - the bucket by name or
        ERN. An object whose upload has not completed is refused with HTTP 409 rather than answered:
        it has no final size yet.

        :raises ValueError: if the object is not named either way.
        """
        if bool(ern) == bool(bucket_ern and key):
            raise ValueError("name the object either by ern, or by bucket_ern and key")
        payload = {"ern": ern} if ern else {"bucketErn": bucket_ern, "key": key}
        return self._number("get-object-size", payload, "size")

    def exists_object(self, bucket: str, key: str) -> bool:
        """Whether an object exists, by bucket and key.

        The same three answers as :meth:`exists_bucket`: ``True``, ``False``, or an
        :class:`~euclid.exceptions.EuclidServiceError` when the question could not be answered. A
        bucket that is not there is that third answer rather than ``False`` - "no" about a mistyped
        bucket name would send a caller on to upload, or to report a file missing, on the strength
        of it. So the bucket is looked up first, which is what ``euclid-cli esm exists-object``
        does too.

        The key is matched exactly. An object still being uploaded counts as not there: it has no
        bytes anybody can read yet, which is what a caller asking is almost always about.

        :param bucket: the bucket's name or ERN.
        :raises EuclidServiceError: if the question could not be answered - including HTTP 404 for
            the bucket.
        """
        self.get_bucket(bucket)
        try:
            self.get_object_size(bucket_ern=bucket, key=key)
        except EuclidServiceError as error:
            # 409: the record is there, the upload is not finished.
            if error.status in (404, 409):
                return False
            raise
        return True

    def verify_objects(self, bucket_ern: str, after_key: str = "",
                       limit: int = 1000, delete_kinds: Iterable[str] = ()) -> VerifyObjectsResult:
        """Checks that a page of a bucket's objects still have the bytes their rows describe.

        One page, deliberately: the check opens a file per object, so walking a large bucket is
        paid for a page at a time rather than in one request that times out. The result's
        ``next_key`` is where the next call starts, and an empty one means the bucket has been
        walked to the end::

            after = ""
            while True:
                page = esm.verify_objects(bucket_ern, after_key=after)
                report(page.problems)
                if not page.next_key:
                    break
                after = page.next_key

        ``skipped`` is not a failure: an archived object has no file where one is expected, which is
        exactly where its bytes are supposed to be.

        What to do with an object reported here is to delete it and have it sent again - the bytes
        are gone. ``delete_kinds`` does that as the page comes in, through :meth:`delete_object`
        one object at a time, so the bucket's counters, its versions and the delete event are what
        any other delete gives. :data:`~euclid.dto.esm.NOTHING_LEFT` is what ``euclid-cli esm
        verify-objects --delete`` removes by default. Each problem of a kind asked for then says
        whether it was deleted; one that could not be is recorded on it rather than raised, so one
        refusal does not stop a walk of the bucket.

        :param limit: objects per page, 1 to 100000.
        :param delete_kinds: the problems to delete - any of :data:`~euclid.dto.esm.PROBLEM_KINDS`.
            Empty, the default, deletes nothing.
        :raises ValueError: if the limit is outside that range, which the server refuses anyway, or
            a kind is unknown - a misspelt one would match nothing, and a walk of hours would end
            having deleted none of what it was meant to.
        """
        if not 1 <= limit <= 100000:
            raise ValueError("limit must be between 1 and 100000")
        kinds = set(delete_kinds)
        if unknown := kinds - set(PROBLEM_KINDS):
            raise ValueError(f"unknown problem kinds {sorted(unknown)}; known: {', '.join(PROBLEM_KINDS)}")
        result = VerifyObjectsResult.from_json(self._call("verify-objects", {
            "bucketErn": bucket_ern, "afterKey": after_key, "limit": limit}))
        for problem in result.problems:
            if problem.problem not in kinds:
                continue
            try:
                self.delete_object(problem.ern)
                problem.deleted = True
            except EuclidServiceError as error:
                problem.deleted = False
                problem.delete_error = f"HTTP {error.status}: {error.reason}"
        return result

    # -- objects -----------------------------------------------------------------------------

    def list_objects(self, bucket_ern: str, prefix: str = "", page_size: int = 10, page_index: int = 0,
                     sort_column: str = "name", sort_direction: str = "asc",
                     include_directories: bool = False, match_type: str = PREFIX,
                     delimiter: str = "") -> ListObjectsResult:
        """One page of a bucket's objects, and how many it holds in total.

        Keys are opaque strings, so a bucket only has "directories" in the sense that keys share a
        prefix; the markers for them are left out unless ``include_directories`` asks for them.

        Two different questions, and ``delimiter`` is which one is asked. Without it ``prefix`` is
        matched against every key and the answer is the whole subtree. With :data:`DELIMITER` it
        names one level: the answer is the keys at that level, and what is below it comes back as
        :attr:`~euclid.dto.esm.ListObjectsResult.common_prefixes` rather than as the keys inside.
        A level is a path, so it then has to end in ``/`` (or be empty, for the top), and
        ``match_type`` has to stay :data:`~euclid.match.PREFIX`.

        :param match_type: how ``prefix`` is matched against the key. An expression starting with
            ``^`` and a literal is narrowed by the key index; any other looks at every key in the
            bucket, which is slow on a large one. ``total`` counts the matching keys. See
            :mod:`euclid.match`.
        :param delimiter: :data:`DELIMITER` to list one level; empty for the subtree.
        :raises ValueError: for a delimiter other than ``/``, a level not ending in it, or a level
            combined with a match type - all three of which the server refuses too.
        """
        if delimiter:
            if delimiter != DELIMITER:
                raise ValueError(f"delimiter must be {DELIMITER!r} - the separator a key's parent path is cut at")
            if prefix and not prefix.endswith(DELIMITER):
                raise ValueError("with a delimiter, prefix names a level and must end in '/'")
            if match_type != PREFIX:
                raise ValueError("a level is a path, not a search: match_type must be PREFIX with a delimiter")
        payload: dict[str, Any] = {
            "bucketErn": bucket_ern, "prefix": prefix, "pageSize": page_size, "pageIndex": page_index,
            "sortColumn": sort_column, "sortDirection": sort_direction,
            "includeDirectories": include_directories}
        if delimiter:
            payload["delimiter"] = delimiter
        return ListObjectsResult.from_json(self._call("list-objects", with_match(payload, match_type)))

    def get_object_count(self, bucket_ern: str) -> int:
        """The bucket's stored object count, without counting.

        That figure is a running total, moved as objects are written and removed rather than counted
        on demand, so this costs one document read whatever the bucket holds. It is always the whole
        bucket, and only as current as the last time euclid's monitoring module recomputed it. Use
        :meth:`count_objects` when the answer has to be exact, or has to be about part of a bucket.

        This took a ``prefix`` until euclid 1.0.73 and the server ignored it, answering the whole
        bucket's figure regardless. The parameter is gone rather than fixed, because the stored
        total is a property of the bucket and there is no per-prefix one to read.
        """
        return self._number("get-object-count", {"ern": bucket_ern}, "count")

    def count_objects(self, bucket_ern: str, prefix: str = "", include_directories: bool = False,
                      match_type: str = PREFIX) -> int:
        """Counts a bucket's objects, optionally only those whose key matches.

        With a ``prefix`` this runs a query, so the figure is right at the moment of asking and
        costs what counting those objects costs - a regular expression that cannot use the key
        index looks at every key in the bucket. Without one it is the whole bucket, and the server
        answers from the bucket's own running totals instead of counting: one document read rather
        than seconds on a bucket of millions. Those totals are moved by every write and recounted on
        a schedule, so they are exact in practice, but a figure that has to be beyond doubt is the
        one :meth:`list_objects` counts.

        Unlike :meth:`get_object_count`, ``include_directories`` counts the zero-byte markers that
        stand for "directories" here too.

        :param match_type: how ``prefix`` is matched against the key - see :mod:`euclid.match`.
            Literal unless :data:`~euclid.match.REGEX`, so ``a.b`` does not count ``aXb``.
        """
        return self._number("count-objects", with_match({"ern": bucket_ern, "prefix": prefix,
                                                         "includeDirectories": include_directories},
                                                        match_type), "count")

    def delete_object(self, ern: str, version_id: str = "") -> None:
        """Deletes one object, by its own ERN.

        :param version_id: one version to delete rather than the key. Left empty on a bucket that
            keeps versions, this deletes the key as a whole; naming a version removes only that
            one and leaves the others, which is how a bad overwrite is undone rather than
            compounded.
        """
        payload: dict[str, Any] = {"ern": ern}
        if version_id:
            payload["versionId"] = version_id
        self._call("delete-object", payload)

    def delete_objects(self, bucket_ern: str, keys: Sequence[str],
                       background: bool = False) -> DeleteObjectsResult:
        """Deletes several named objects from a bucket in one call.

        A key that names no object is not an error, so the result reports both how many keys were
        asked for and how many objects went. Deleting by prefix or pattern is
        :meth:`delete_objects_matching` or :meth:`purge_bucket` rather than a variant of this - the
        server refuses keys and a prefix in the same request, since answering both would delete
        more than either.

        No keys deletes nothing and sends nothing: to the server, a request naming no keys means
        the whole bucket.

        ``background`` has the server answer as soon as it has taken the work on rather than when it
        has finished, in which case the count is what it took on.
        """
        named = list(keys)
        if not named:
            return DeleteObjectsResult(bucket_ern)
        return DeleteObjectsResult.from_json(self._call("delete-objects", {
            "ern": bucket_ern, "keys": named, "async": background}))

    def delete_objects_matching(self, bucket_ern: str, prefix: str, match_type: str = PREFIX,
                                background: bool = False, notify: bool = True) -> DeleteObjectsResult:
        """Deletes every object whose key matches.

        What :meth:`purge_bucket` does, with two differences: it can be done without announcing the
        deletions, and it never means the whole bucket.

        :param prefix: the text to match, which may not be empty.
        :param match_type: how it is matched against the key - see :mod:`euclid.match`. An older
            server ignores this and reads the text as a prefix.
        :param background: has the server answer once it has written the work down, in which case
            ``objects`` is how many matched then and ``job_id`` names the job.
        :param notify: whether listeners hear of each deletion.
        :raises ValueError: if ``prefix`` is empty.
        """
        if not prefix:
            raise ValueError("prefix is required; purge_bucket is what empties a whole bucket")
        payload: dict[str, Any] = {"ern": bucket_ern, "prefix": prefix, "async": background}
        if not notify:
            payload["notify"] = False
        return DeleteObjectsResult.from_json(
            self._call("delete-objects", with_bulk_match(payload, match_type)))

    def copy_object(self, source_bucket_ern: str, source_key: str, target_bucket_ern: str,
                    target_key: str) -> EsmObject:
        """Copies an object, leaving the source in place.

        The copy gets its own bytes on disk and its own ERN, so the two are independent from here
        on. Both ends are permission-checked, and an existing object at the target is refused with
        HTTP 409 rather than silently replaced.
        """
        return self._transfer_object("copy-object", source_bucket_ern, source_key,
                                     target_bucket_ern, target_key)

    def move_object(self, source_bucket_ern: str, source_key: str, target_bucket_ern: str,
                    target_key: str) -> EsmObject:
        """Moves an object to another bucket or key, removing the source.

        The bytes are not copied - the same file answers to a different key from now on - so this
        costs the same whatever the object's size. Refuses an existing target exactly as
        :meth:`copy_object` does.
        """
        return self._transfer_object("move-object", source_bucket_ern, source_key,
                                     target_bucket_ern, target_key)

    def rename_object(self, bucket_ern: str, key: str, new_key: str) -> EsmObject:
        """Renames an object within its bucket - a :meth:`move_object` that cannot leave it, which
        is the whole difference between the two."""
        return EsmObject.from_json(self._call("rename-object", {
            "bucketErn": bucket_ern, "key": key, "newKey": new_key}))

    def touch_object(self, bucket_ern: str, prefix: str = "", background: bool = False,
                     match_type: str = PREFIX) -> TouchObjectResult:
        """Re-announces objects already in a bucket, so a listener that missed their creation events
        hears about them now.

        Nothing about the objects changes - not a byte, not their modified time. "Touch" here means
        what it does to listeners, not what it does to storage: a timestamp is something consumers
        compare against, and moving it would make this destructive in exactly the way it is trying
        not to be.

        ``background`` is what a bucket of any size wants: the announcement is per object, and
        holding a request open for all of them is a request that times out.

        :param match_type: how ``prefix`` is matched against the key - see :mod:`euclid.match`.
        :raises ValueError: for a match type other than :data:`~euclid.match.PREFIX` with no text.
        """
        return TouchObjectResult.from_json(self._call("touch-object", with_bulk_match({
            "ern": bucket_ern, "prefix": prefix, "async": background}, match_type)))

    def _transfer_object(self, action: str, source_bucket_ern: str, source_key: str,
                         target_bucket_ern: str, target_key: str) -> EsmObject:
        """copy-object and move-object take the same request and differ only in whether the source
        survives."""
        return EsmObject.from_json(self._call(action, {
            "sourceBucketErn": source_bucket_ern, "sourceKey": source_key,
            "targetBucketErn": target_bucket_ern, "targetKey": target_key}))

    # -- object attributes -------------------------------------------------------------------

    def add_object_attribute(self, ern: str, name: str, value: Any) -> ObjectAttribute:
        """Adds a user-defined attribute to an object. One of that name already there keeps its
        value - :meth:`set_object_attribute` overwrites.

        The value is a :class:`~euclid.dto.com.Variant` or a plain Python value to be tagged as one.
        """
        return self._object_attribute("add-object-attribute", ern, name, value)

    def set_object_attribute(self, ern: str, name: str, value: Any) -> ObjectAttribute:
        """Sets a user-defined attribute on an object, overwriting any value it already had."""
        return self._object_attribute("set-object-attribute", ern, name, value)

    def list_object_attributes(self, ern: str) -> dict[str, Variant]:
        """Every user-defined attribute of an object, keyed by name."""
        return Variant.map_from_json(self._call("list-object-attributes", {"ern": ern}).get("attributes"))

    def delete_object_attribute(self, ern: str, name: str) -> None:
        """Deletes one user-defined attribute from an object."""
        self._call("delete-object-attribute", {"ern": ern, "name": name})

    def _object_attribute(self, action: str, ern: str, name: str, value: Any) -> ObjectAttribute:
        return ObjectAttribute.from_json(self._call(action, {
            "ern": ern, "name": name, "value": Variant.of(value).to_json()}))

    # -- subscriptions -----------------------------------------------------------------------

    def subscribe(self, bucket_ern: str, target_type: str, target_ern: str,
                  event_types: Iterable[str] = (), prefix: str = "",
                  directories: bool = False) -> SubscribeResult:
        """Announces a bucket's object events to a queue or a topic from now on.

        What lands there is a :class:`~euclid.dto.esm.BucketEvent`, carried as the body of an
        ordinary message - see :func:`parse_bucket_event`. The filters are applied by the server as
        it publishes, so a subscription only ever delivers what it asked for rather than the target
        receiving everything and discarding most of it.

        Not idempotent: a second call registers a second subscription and the target then receives
        every matching event twice, so a caller that may run twice checks
        :meth:`list_subscriptions` first.

        :param target_type: :data:`QUEUE` or :data:`TOPIC`, which is also what decides how a bare
            target name is resolved.
        :param event_types: :data:`OBJECT_CREATED`, :data:`OBJECT_UPDATED`, :data:`OBJECT_DELETED`,
            or none of them for all of them.
        :param directories: whether the zero-byte directory markers are delivered too.
        """
        return SubscribeResult.from_json(self._call("subscribe", {
            "sourceErn": bucket_ern, "type": target_type, "targetErn": target_ern,
            "eventTypes": list(event_types), "prefix": prefix, "directories": directories}))

    def unsubscribe(self, ern: str) -> None:
        """Removes a subscription, by the ERN :meth:`subscribe` returned - not the bucket's, and not
        the target's."""
        self._call("unsubscribe", {"ern": ern})

    def list_subscriptions(self, bucket_ern: str) -> list[Subscription]:
        """Every subscription currently registered on a bucket."""
        subscriptions = self._call("list-subscriptions", {"bucketErn": bucket_ern}).get("subscriptions")
        return [Subscription.from_json(s) for s in subscriptions] if isinstance(subscriptions, list) else []

    #: :func:`parse_bucket_event`, reachable from the client so that the call that reads a
    #: subscription's messages is found next to the call that created the subscription.
    parse_bucket_event = staticmethod(parse_bucket_event)

    # -- objects, in bytes -------------------------------------------------------------------

    def put_object(self, bucket_ern: str, key: str, data: bytes, attributes: Mapping[str, Any] | None = None,
                   system_attributes: Mapping[str, Any] | None = None) -> StoredObject:
        """Uploads an object in a single request, skipping the multipart sequence entirely.

        Two attribute maps, and they are not the same one. ``attributes`` are the caller's own,
        listed back by :meth:`list_object_attributes` and meaningless to euclid. ``system_attributes``
        are euclid's envelope: they travel with the object across every hop and are never mixed into
        the caller's. The one euclid acts on is ``priority`` - an object written with
        ``system_attributes={"priority": "LOW"}`` produces a notification carrying it, which is how a
        producer's decision survives a hop through a bucket.
        """
        headers = {"x-euclid-bucket-ern": bucket_ern, "x-euclid-key": key}
        headers.update(self._attribute_headers(attributes, system_attributes))
        # Answers with JSON even though the request carried bytes: the same payload complete-upload
        # answers with, so a caller that needs the ERN does not have to take the multipart path.
        response = self._post_bytes("put-object", data, headers)
        return StoredObject.from_json(self._result("put-object", response))

    def get_object(self, bucket_ern: str, key: str, max_inline_size: int = DEFAULT_PART_SIZE,
                   version_id: str = "") -> bytes:
        """Downloads an object's bytes in a single request.

        The size limit is the server's to enforce rather than this client's: a download's size is
        not known until the server is asked, unlike an upload's, so the caller declares how large a
        response it is willing to take and an object at or above that comes back as HTTP 413.
        :meth:`download_file` uses exactly that to decide whether an object needs the multipart path.

        :param version_id: one version to read rather than whatever the key now holds - the way
            back to what an overwrite replaced, on a bucket that keeps versions.
        """
        response = self._get_object(bucket_ern, key, max_inline_size, version_id)
        if not response.ok:
            raise EuclidServiceError(TARGET, "get-object", response.status, response.text)
        return response.content

    def upload_file(self, bucket_ern: str, key: str, file: str | Path, part_size: int = DEFAULT_PART_SIZE,
                    concurrency: int = DEFAULT_CONCURRENCY, attributes: Mapping[str, Any] | None = None,
                    system_attributes: Mapping[str, Any] | None = None) -> StoredObject:
        """Uploads a local file in parts, several at a time.

        The file is read a part at a time rather than into memory, and no more than ``concurrency``
        parts are ever in flight, so the memory this costs is bounded by the two together whatever
        the file's size.

        A file below ``part_size`` goes up whole, in a single :meth:`put_object`, because one part
        is not a multipart upload: create-upload, upload-part and complete-upload are three round
        trips, and on the server an upload directory, a part file, an assembly pass and a separate
        MD5 - none of which buys anything when there is only ever going to be one part. An empty
        file takes that route too, and the object it leaves is the same zero bytes at the key.
        Measured on a development installation before this existed: 0.94 parts per upload, and
        793,614 objects written in an hour with every one of them under a kilobyte.

        Attributes belong on the upload rather than added afterwards: completing an upload is
        finished off in the background, and the object row written at the end carries what this call
        supplied - an attribute added between here and there is overwritten and silently lost. See
        :meth:`put_object` for what separates the two maps.

        :raises EuclidServiceError: if a part or one of the calls bracketing them failed for good.
        :raises ValueError: if ``part_size`` is less than a byte, which the server rejects too.
        """
        _check_part_size(part_size)
        concurrency = max(1, concurrency)

        # stat rather than read: a file too large for this branch must not be pulled into memory
        # to discover that it was.
        path = Path(file)
        if path.stat().st_size < part_size:
            return self.put_object(bucket_ern, key, path.read_bytes(), attributes, system_attributes)

        upload = self._create_upload(bucket_ern, key, concurrency)
        with open(file, "rb") as source:
            _run_bounded(self._upload_parts(upload.upload_id, source, part_size), concurrency)
        return self._complete_upload(upload.upload_id, attributes, system_attributes)

    def download_file(self, bucket_ern: str, key: str, file: str | Path, part_size: int = DEFAULT_PART_SIZE,
                      concurrency: int = DEFAULT_CONCURRENCY, version_id: str = "") -> int:
        """Downloads an object to a local file, fetching its parts several at a time.

        An object that fits in one part skips multipart entirely. Unlike an upload - whose source
        this client has already stat'd - a download's size is not known before asking, so the
        single-request path is tried first and HTTP 413 is what says the object was too large for it.

        Missing parent directories are created. Returns the number of bytes written.

        :param version_id: one version to fetch rather than whatever the key now holds.
        :raises ValueError: if ``part_size`` is less than a byte, which the server rejects too.
        """
        _check_part_size(part_size)
        concurrency = max(1, concurrency)
        path = Path(file)
        path.parent.mkdir(parents=True, exist_ok=True)

        inline = self._get_object(bucket_ern, key, part_size, version_id)
        if inline.status != PAYLOAD_TOO_LARGE:
            if not inline.ok:
                raise EuclidServiceError(TARGET, "get-object", inline.status, inline.text)
            path.write_bytes(inline.content)
            return len(inline.content)

        download = self._create_download(bucket_ern, key, concurrency, version_id)
        # Sized up front so that each part can be written at its own offset whatever order the parts
        # arrive in - the download's answer to upload_file() reading its source in order while
        # letting the parts themselves complete out of order.
        with open(path, "wb") as sink:
            sink.truncate(download.size)

        _run_bounded(self._download_parts(download.download_id, download.size, part_size, path), concurrency)
        self._complete_download(download.download_id)
        return download.size

    def upload_directory(self, bucket_ern: str, directory: str | Path, prefix: str = "",
                         recursive: bool = False, part_size: int = DEFAULT_PART_SIZE,
                         concurrency: int = DEFAULT_CONCURRENCY) -> dict[str, StoredObject]:
        """Uploads every file in a local directory, one object per file.

        Each object's key is ``prefix`` followed by the file's path relative to ``directory``, with
        forward slashes whatever the platform uses - a key is an opaque string and ``\\`` in one
        would be a character in the name rather than a level of nesting.

        Without ``recursive`` only the files directly inside the directory go up; with it,
        subdirectories are walked. Directories themselves are never uploaded - a bucket has no
        directories, only keys that share a prefix.

        One file at a time, each through :meth:`upload_file`, so ``concurrency`` is the parts of one
        file rather than files at once. Returns the objects by key, in the order they were sent.

        :raises ValueError: if ``directory`` is not one, which is worth saying before the first
            upload rather than after a partial one.
        """
        root = Path(directory)
        if not root.is_dir():
            raise ValueError(f"{root} is not a directory")

        files = sorted(p for p in (root.rglob("*") if recursive else root.iterdir()) if p.is_file())
        uploaded: dict[str, StoredObject] = {}
        for path in files:
            key = prefix + path.relative_to(root).as_posix()
            uploaded[key] = self.upload_file(bucket_ern, key, path, part_size, concurrency)
        return uploaded

    def download_bucket(self, bucket_ern: str, directory: str | Path, prefix: str = "",
                        recursive: bool = False, part_size: int = DEFAULT_PART_SIZE,
                        concurrency: int = DEFAULT_CONCURRENCY,
                        page_size: int = 100, match_type: str = PREFIX) -> dict[str, int]:
        """Downloads a bucket's objects to a local directory, one file per object.

        Each local path is ``directory`` followed by the object's key with ``prefix`` taken off, so
        a download and an :meth:`upload_directory` of the same prefix are each other's inverse.
        Missing parent directories are created.

        Without ``recursive`` only an object's direct descendants come down - keys matching
        ``prefix`` with no further ``/`` after it; with it, every key matching ``prefix`` however
        deeply nested. The zero-byte directory markers are never fetched.

        The listing is paged through rather than asked for in one go, since a bucket may hold more
        objects than fit in one answer. Returns the bytes written per key.

        With another ``match_type`` every match comes down however deeply nested, each to its
        *whole* key under ``directory``: there is no prefix to take off, and two matches in
        different places must not land on one file. See :mod:`euclid.match`.

        A key that would land outside ``directory`` - an absolute one, or one containing ``..`` -
        is skipped rather than written: the keys come from the server, and a download should not be
        able to write anywhere the caller did not name.
        """
        whole_key = match_type != PREFIX
        root = Path(directory)
        root.mkdir(parents=True, exist_ok=True)

        written: dict[str, int] = {}
        page_index = 0
        while True:
            page = self.list_objects(bucket_ern, prefix=prefix, page_size=page_size,
                                     page_index=page_index, match_type=match_type)
            if not page.objects:
                break
            for stored in page.objects:
                key = stored.key
                relative = key if whole_key else key[len(prefix):]
                if not relative or key.endswith("/"):
                    continue
                if not recursive and not whole_key and "/" in relative:
                    continue
                if Path(relative).is_absolute() or ".." in Path(relative).parts:
                    continue
                written[key] = self.download_file(bucket_ern, key, root / relative,
                                                  part_size, concurrency)
            page_index += 1
            if len(page.objects) < page_size:
                break
        return written

    # -- monitoring --------------------------------------------------------------------------

    def metrics(self) -> dict[str, Any]:
        """ESM's own metrics, as the server collects them. Returned unparsed - the shape belongs to
        the monitoring module rather than to ESM."""
        return self._call("get-metrics")

    # -- the multipart sequence --------------------------------------------------------------

    def _create_upload(self, bucket_ern: str, key: str, concurrency: int) -> CreateUploadResult:
        """Opens a multipart upload, declaring the concurrency it is about to use so that the
        gateway's autoscaler can ramp storage instances toward it rather than discover the load.

        Retried on 5xx: the object row the server seeds is keyed on the bucket and key, so a second
        attempt updates the same row, and the only cost of a repeat is the scratch directory the
        abandoned upload ID left behind.
        """
        return CreateUploadResult.from_json(self._call_with_retry(
            "create-upload", {"bucketErn": bucket_ern, "key": key},
            {"x-euclid-expected-concurrency": str(concurrency)}))

    def _upload_parts(self, upload_id: str, source: BinaryIO,
                      part_size: int) -> Iterator[Callable[[], None]]:
        """One callable per part, produced as the file is read.

        A generator rather than a list because the runner acquires its slot before pulling the next
        one: a list would read the whole file into memory before the first part had gone out.
        """
        number = 0
        while True:
            chunk = source.read(part_size)
            if not chunk and number:
                return
            number += 1
            yield partial(self._upload_part, upload_id, number, chunk)
            if not chunk:
                return

    def _upload_part(self, upload_id: str, number: int, data: bytes) -> None:
        self._with_retry("upload-part", lambda: self._post_bytes("upload-part", data, {
            "x-euclid-upload-id": upload_id, "x-euclid-part-number": str(number)}))

    def _complete_upload(self, upload_id: str, attributes: Mapping[str, Any] | None,
                         system_attributes: Mapping[str, Any] | None) -> StoredObject:
        """Assembles the parts into the object.

        The attributes ride on this request because the background pass that finishes the upload
        builds the object row from what this call was given. Retried on 5xx like the create: failing
        here discards every part already uploaded, and an upload the server did accept fails a retry
        with 404 rather than being assembled twice.
        """
        return StoredObject.from_json(self._call_with_retry(
            "complete-upload", {"uploadId": upload_id},
            self._attribute_headers(attributes, system_attributes)))

    def abort_upload(self, upload_id: str) -> AbortUploadResult:
        """Throws away a multipart upload that will not be finished.

        Discards the parts staged under ``upload_id`` and - for a first upload - the object row
        that was seeded for bytes which never arrived. A *re-upload*'s object row is left exactly
        as it is: that row is the previous version of the object, still published and still
        readable, and not this upload's to delete. ``AbortUploadResult.object_removed`` says which
        happened.

        :meth:`upload_file` does not need this - it completes or it fails within one call. What
        needs it is an upload nothing is driving any more: one whose client was killed, or one the
        API gateway abandoned. The id comes from a log or from whatever started the upload, which
        is why this takes one rather than being folded into the multipart helpers.

        An upload that has already completed answers 404, because there is no longer any such
        upload.
        """
        return AbortUploadResult.from_json(self._call("abort-upload", {"uploadId": upload_id}))

    def _create_download(self, bucket_ern: str, key: str, concurrency: int,
                         version_id: str = "") -> CreateDownloadResult:
        """Opens a multipart download, which stages the object and says how large it is.

        Retried on 5xx: the session it opens is scratch state keyed by a fresh download ID, so a
        retried attempt starts a new one and the abandoned session is simply never used.
        """
        payload: dict[str, Any] = {"bucketErn": bucket_ern, "key": key}
        if version_id:
            payload["versionId"] = version_id
        return CreateDownloadResult.from_json(self._call_with_retry(
            "create-download", payload,
            {"x-euclid-expected-concurrency": str(concurrency)}))

    def _download_parts(self, download_id: str, total: int, part_size: int,
                        path: Path) -> Iterator[Callable[[], None]]:
        for number, _ in enumerate(range(0, total, part_size), start=1):
            yield partial(self._download_part, download_id, number, part_size, path)

    def _download_part(self, download_id: str, number: int, part_size: int, path: Path) -> None:
        response = self._with_retry("download-part", lambda: self._post_bytes("download-part", b"", {
            "x-euclid-download-id": download_id, "x-euclid-part-number": str(number),
            "x-euclid-part-size": str(part_size)}))
        # Its own handle rather than one shared between the parts: each writes its own
        # non-overlapping range, so sharing a file position would only mean contending for it.
        with open(path, "r+b") as sink:
            sink.seek((number - 1) * part_size)
            sink.write(response.content)

    def _complete_download(self, download_id: str) -> None:
        """Releases the download's server-side scratch state. Retried on 5xx for the same reason
        completing an upload is: failing here throws away every part already fetched."""
        self._call_with_retry("complete-download", {"downloadId": download_id})

    def _get_object(self, bucket_ern: str, key: str, max_inline_size: int,
                    version_id: str = "") -> Response:
        """The raw response, so a caller can tell an object that was too large from one that failed."""
        headers = {"x-euclid-bucket-ern": bucket_ern, "x-euclid-key": key,
                   "x-euclid-part-size": str(max_inline_size)}
        if version_id:
            headers["x-euclid-version-id"] = version_id
        return self._post_bytes("get-object", b"", headers)

    # -- transport ---------------------------------------------------------------------------

    def _call_with_retry(self, action: str, payload: Mapping[str, Any] | None = None,
                         headers: Mapping[str, str] | None = None) -> dict[str, Any]:
        """One of the JSON actions bracketing a transfer, retried the way the parts between them are.

        They run once per transfer rather than once per part, but giving up on a transient failure
        in one of them discards the whole file, which is what makes them worth the same treatment.
        """
        response = self._with_retry(action, lambda: self._post(action, payload, headers))
        return self._result(action, response)

    def _with_retry(self, action: str, send: Callable[[], Response]) -> Response:
        """Sends one step of a transfer, retrying while it looks transient.

        A 4xx means the request itself is wrong and a repeat would be answered identically, so only
        a 5xx and a request that never got an answer are tried again.
        """
        for attempt in range(1, MAX_PART_ATTEMPTS + 1):
            last = attempt == MAX_PART_ATTEMPTS
            try:
                response = send()
            except OSError:
                if last:
                    raise
            else:
                if response.status < 500 or last:
                    if not response.ok:
                        raise EuclidServiceError(TARGET, action, response.status, response.text)
                    return response
            time.sleep(PART_RETRY_BASE_DELAY * attempt)
        raise AssertionError("unreachable: the last attempt either returns or raises")  # pragma: no cover

    def _post_bytes(self, action: str, data: bytes, headers: Mapping[str, str] | None = None,
                    timeout: float | None = None) -> Response:
        """One of the four actions that carry bytes, on this client's transfer timeout rather than
        the session's - a 5 MiB part on a slow link is not an action that answers from a database."""
        return super()._post_bytes(action, data, headers, self.transfer_timeout)

    def _attribute_headers(self, attributes: Mapping[str, Any] | None,
                           system_attributes: Mapping[str, Any] | None) -> dict[str, str]:
        """The two attribute maps, as the headers that carry them.

        Headers rather than body fields because the actions that take them are the ones whose body
        is either the object's bytes or nothing at all. An empty map is left out entirely, so a
        request that has nothing to say about attributes says nothing.
        """
        headers = {}
        if attributes:
            headers["x-euclid-attributes"] = json.dumps(Variant.map_to_json(attributes))
        if system_attributes:
            headers["x-euclid-system-attributes"] = json.dumps(Variant.map_to_json(system_attributes))
        return headers


def _check_part_size(part_size: int) -> None:
    """Refused here rather than on arrival: a part size of zero would otherwise upload a file as one
    empty part and call it stored, which is a corrupt object rather than an error."""
    if part_size < 1:
        raise ValueError("part_size must be at least 1 byte")


def _run_bounded(tasks: Iterator[Callable[[], None]], concurrency: int) -> None:
    """Runs each task on a pool of ``concurrency`` threads, no more than that many outstanding.

    The bound is a semaphore taken before the next task is pulled rather than the pool's queue,
    because the tasks are produced as a file is read: an unbounded queue would hold the whole file
    in memory as parts waiting for a thread.

    The first failure is raised to the caller, after the pool has drained - a part still in flight
    when another one failed is one the server is already writing, and abandoning the thread would
    not stop it.
    """
    slots = threading.Semaphore(concurrency)

    def guarded(task: Callable[[], None]) -> None:
        try:
            task()
        finally:
            slots.release()

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = []
        for task in tasks:
            slots.acquire()
            futures.append(pool.submit(guarded, task))
        for future in futures:
            future.result()
