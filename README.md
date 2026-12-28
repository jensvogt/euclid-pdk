# euclid-pdk

![Release](https://img.shields.io/github/v/release/jensvogt/euclid-pdk)
![Downloads](https://img.shields.io/pepy/dt/euclid-pdk?label=downloads)
![License](https://img.shields.io/github/license/jensvogt/euclid-pdk)
![Language](https://img.shields.io/github/languages/top/jensvogt/euclid-pdk)
![CI](https://img.shields.io/github/actions/workflow/status/jensvogt/euclid-pdk/python.yml)

Python client library for the [euclid](https://github.com/jensvogt/euclid) server.

It covers the three things everything else needs - the connection, request signing, and EAM,
euclid's access management module - and the thirteen modules an application spends its time in: ESM
(storage), EQS (queues), ENS (topics), EES (events), EKM (keys), ESS (secrets), EKV (key-value
tables), EAG (the API gateway), EAP (the applications behind it), ETS (FTP and SFTP onto a bucket),
EMO (monitoring), EAD (the audit trail) and EDS (the domain name service). Every command
`euclid-cli` has is wrapped here, except `eap logs`: it follows an application's output over a
WebSocket, which the standard library has no client for. EMM and
EMD are deliberately not: no role can name their actions - EMM reaches every module's live process
pool, EMD is the document store itself - so both are reached by an installation administrator
rather than by an application.

Requires Python 3.10 or newer, and **has no dependencies**. Installing this SDK does not bring a
TLS stack, an HTTP client and a JSON parser along with it: the wire protocol is JSON over HTTP and
the signatures are HMAC-SHA256, all of which the standard library already covers.

## Installation

```bash
pip install euclid-pdk
```

From a checkout:

```bash
pip install -e ".[dev]"
```

## Usage

Log in once and reuse the session:

```python
from euclid import Euclid

session = Euclid.for_server("https://euclid.example.com").login("jens", "secret")

for user in session.list_users(prefix="j", page_size=25).users:
    print(user.user_id, user.email)
```

Every other module hangs off that session, one client each and one connection each:

```python
esm, eqs, ess = session.esm(), session.eqs(), session.ess()

bucket = esm.create_bucket("reports")
esm.upload_file(bucket.ern, "2026/q3.pdf", "q3.pdf")

queue = eqs.create_queue("orders")
eqs.send_message(queue.ern, '{"order": 17}')

for message in eqs.receive_messages(queue.ern, wait_time=20).messages:
    handle(message.body)
    eqs.delete_message(message.receipt_handle)

connect(password=ess.get_secret("db-password").value)
```

The builder form takes the same options one at a time, which reads better when there are several:

```python
from euclid import Euclid, SigningScheme

session = (Euclid.for_server("https://euclid.example.com")
           .access()
           .credentials("jens", "secret")
           .namespace("development")
           .signing_scheme(SigningScheme.RFC9421)
           .ca_cert_path("/etc/euclid/euclid_cert.crt")
           .login())
```

A session holds a connection, so close it when you are done - or use it as a context manager:

```python
with Euclid.for_server(url).login("jens", "secret") as session:
    session.create_account("111", "acme", "an account")
```

### Accounts and namespaces

Every named thing in euclid lives in an account and a namespace, and is unique only within that
pair: two namespaces may each have an `orders` queue, a `suppliers` table, a `billing` application
or an `orders` route, and they have nothing to do with each other. A bare name always means *yours* —
`get_queue_ern("orders")`, a bucket named in a deployment, a queue named in a grant — and the server
resolves it in the account the session logged into and the namespace it is scoped to. It cannot
reach into another namespace's resource of the same name.

That scope is the session's, and `change_namespace` moves it:

```python
session.change_namespace("development")
orders = session.eqs().get_queue_ern("orders")   # development's orders queue
```

Two consequences worth knowing. Resources that run as processes — EAP applications and ETS transfer
servers — also carry a `runtime_name`, because a process, its socket and its log channel have no
namespace to live in and so cannot be keyed by an ID two namespaces may share; it is issued once and
never changes, so moving an application does not orphan what is already running. And for EAP,
changing an application's namespace is a *move* rather than a field change: the buckets and queues it
may reach are re-resolved in the namespace it moves to, and the move is refused if an application of
that ID already lives there.

The two calls that empty a whole namespace — `eqs.purge_all_queues()` and `ens.purge_all_topics()` —
default to the session's own, which is the scope the caller can see. Emptying the field asks for
every namespace of the account, which is a much larger thing to ask for, so it has a name:

```python
from euclid.modules.eqs import EVERY_NAMESPACE

eqs.purge_all_queues()                          # this namespace
eqs.purge_all_queues(namespace=EVERY_NAMESPACE) # all of them, deliberately
```

### The credentials cache

`login()` writes `~/.euclid/credentials` and reads it back on the next call, so logging in twice
costs one round trip. It is the same file `euclid-cli` and `euclid-jdk` use, with the same field
names, so a login from any of the three is picked up by the others. `EUCLID_CREDENTIALS_FILE`
overrides the path, which is also how euclid hands a managed application its own credentials.

Pass `use_cache(False)` to force a fresh login and leave the file alone.

### Signing

A login returns two credentials: a bearer token, and - when the user has one - an access key and
secret. By default a session signs with the access key when it has one and presents the token
otherwise, which is what `AUTH_AUTO` means. euclid accepts either for every action.

```python
from euclid import AUTH_BEARER, AUTH_SIGNATURE, SigningScheme

session = Euclid.for_server(url).login("jens", "secret", auth=AUTH_BEARER)
```

Two signing schemes are implemented, both keyed by the same access key and secret:

| Scheme | Where the signature travels | Notes |
| --- | --- | --- |
| `SigningScheme.SIGV4` | `Authorization`, plus `x-amz-date` and `x-amz-content-sha256` | The default, and what euclid has understood from the start |
| `SigningScheme.RFC9421` | `Signature` and `Signature-Input`, plus `Content-Digest` | [RFC 9421](https://www.rfc-editor.org/rfc/rfc9421.html) HTTP Message Signatures, the standard scheme meant to replace it |

Both cover a **fixed** set of headers rather than a set the request declares: the method, path and
authority, the body digest, and the `x-euclid-account-id`, `x-euclid-action`, `x-euclid-region`,
`x-euclid-target` and `x-euclid-user-id` headers that carry what the request is asking for and on
whose behalf. euclid's server compares that list against its own for exact equality, so a signature
covering more, fewer, or the same components in another order is rejected. `x-euclid-namespace` is
*not* covered - a real gap rather than a simplification, and one that has to be closed on both
sides at once.

Verification is implemented too, not just signing, and is what the test suite's fake gateway uses:

```python
from euclid.auth import SignableRequest, SigningScheme

request = SignableRequest("POST", "/")
request.headers_from(incoming_headers).set_body(incoming_body).set_scheme("https")

scheme = SigningScheme.of(request)
key_id = scheme.verify(request, lookup_secret) if scheme else None
```

### TLS

`https://` URLs are verified against the system trust store. A euclid deployment usually presents
its own certificate, so `/etc/euclid/euclid_cert.crt` is trusted *alongside* the system store when
that file exists - the same default `euclid-cli --ca-cert` uses. Point `ca_cert_path` elsewhere, or
pass `verify(False)` for a development server whose certificate nothing vouches for.

### Errors

| Exception | Raised when |
| --- | --- |
| `EuclidAuthenticationError` | a login was refused |
| `EuclidServiceError` | a module refused or failed an action; carries `target`, `action`, `status` and `reason` |
| `EuclidError` | base class for both |

`reason` is the server's own message, pulled out of the `{"error": "..."}` body every euclid module
answers failures with.

### Retries

Two, both narrow on purpose:

* A request that failed because the connection was closed while it sat idle is sent again once, on
  a fresh connection. Only failures that produced no response at all qualify.
* A 401 whose body says the credentials had expired is sent again once with rebuilt headers, if
  rebuilding them produces something different. A wrong password or a missing permission is
  answered once, as before.

For a process that outlives its token, set `session.token_provider` to something that re-reads the
credentials file; the retry then has a fresh token to use.

### Searching a listing

Every list method that takes a `prefix` also takes a `match_type`, which says what the text is:

```python
from euclid.match import CONTAINS, REGEX

session.eqs().list_queues("orders", match_type=CONTAINS)
session.esm().list_objects(bucket_ern, r"^2026/q[34]/.*\.pdf$", match_type=REGEX)
session.eqs().list_messages(queue_ern, body="order 17", match_type=CONTAINS)
```

`PREFIX` (the default), `ENDS_WITH` and `CONTAINS` take the text literally, so `a.b` does not also
find `aXb`; `REGEX` reads it as MongoDB's (PCRE) dialect, unanchored unless it starts with `^` or
ends with `$`. The server refuses an expression it cannot compile with a 400 rather than answering
an empty page, which would read as "nothing matched". `total` on a page counts the matches. The
default is left out of the request rather than sent, so a listing that asks for nothing new is the
one an older server already understood.

That covers users, groups, accounts, namespaces and roles in EAM, and applications, routes, keys,
certificates, tables, topics, queues, a queue's messages (by body), buckets, objects and their
count, secrets and transfer servers. `count_queues`, `count_topics` and `count_buckets` are the
total of a one-row listing, which is how `euclid-cli` counts them too.

## What EAM covers

| Method | Action |
| --- | --- |
| `list_users`, `get_user`, `register`, `delete_user`, `change_userid` | users |
| `copy_user`, `copy_user_group` | a new user who stands where another stands; a group with another's members and grants |
| `change_email`, `list_my_accounts` | a user's address; the accounts this session may work in |
| `change_password`, `reset_password` | your own password, given the current one; or somebody else's, as an administrator |
| `create_access_key`, `list_access_keys`, `delete_access_key` | the caller's own signing credentials |
| `create_user_group`, `list_user_groups`, `get_user_group`, `delete_user_group`, `add_user_to_user_group`, `remove_user_from_user_group` | groups |
| `create_account`, `list_accounts`, `get_account`, `delete_account` | accounts |
| `create_namespace`, `get_namespace`, `list_namespaces`, `delete_namespace` | namespaces |
| `create_role`, `update_role`, `get_role`, `list_roles`, `delete_role` | what a set of permissions is called |
| `grant_role`, `revoke_role`, `list_grants` | who may do what, and where |
| `check_permission`, `list_permissions` | why a call was allowed or refused, and what can be granted at all |
| `change_namespace` | which namespace this session is scoped to |
| `metrics` | EAM's own metrics |
| `call(action, payload)` | anything the server gained that this SDK has not wrapped yet |

Several of these are administrator-only server-side; `session.is_admin` says whether the logged-in
user is one, though the server enforces it regardless. `list_permissions` is the exception among
the role actions: it is the vocabulary rather than anybody's access, so anyone logged in may read it.

`copy_user` brings the original's account, region, grants and group memberships, and leaves behind
what is a way of *being* the original - access keys, a federated identity, sessions. The copy needs
its own password and its own email, since an email is unique across users. `copy_user_group` copies
every member and grant; what it cannot copy is what a name means, so a copy of the administrators
group makes nobody an administrator.

### Roles and grants

**A permission is the pair already on the wire** — `<module>:<action>`, exactly what
`x-euclid-target` and `x-euclid-action` carry. A *role* is a named set of them; a *grant* gives one
role to one principal, scoped to an account, its namespaces and — where it matters — its resource
ERNs. What a user may do is the union of the grants held by them and by every group they are in.
Nothing subtracts: there are no deny rules, which is what keeps "why can they do that" a question
you read rather than evaluate.

```python
from euclid.modules.eam import ALL_NAMESPACES, BUILTIN_ROLES, EVERY_PERMISSION

session.create_role("topic-publisher", ["ens:publish-message", "ens:list-topics"])

grant = session.grant_role("topic-publisher", user.ern, namespaces=["production"],
                           resources=["ern:ens:eu-central-1:000000000000:production:topic:order-*"])

session.list_grants(principal=user.ern)      # what may they do
session.list_grants(role="topic-publisher")  # who can do this
session.list_grants()                        # everything granted in the account
session.list_grants(page_size=50)            # ...one page of it; total counts them all

session.revoke_role(grant.grant_id)
```

Seven roles exist without anybody creating them — `BUILTIN_ROLES`, from `account-administrator`
down to `transfer`. The first three are *computed* from the permission vocabulary by rule, so a
module that gains an action gains it in `reader` and `operator` on the next server build; that is
why none of the seven can be created, changed or deleted. There is deliberately no `administrator`
role: installation administration is membership of the `administrator` user group, which is not a
grant and is not scoped to an account.

`list_permissions()` is the whole vocabulary, generated from what the modules actually dispatch —
so a permission cannot be granted for an action that does not exist. It also names the modules that
can never be granted at all (`emm`, `emd`), rather than leaving them silently missing; `*:*`
(`EVERY_PERMISSION`) does not reach them either.

`check_permission(user_id, target, action)` is the one that earns its place. It answers `allowed`,
the `reason`, and the `role` whose grant decided — counting the groups the user belongs to, which
`list_grants` on the user alone does not:

```python
answer = session.check_permission("order-service", "ens", "publish-message", namespace="production")
if not answer.allowed:
    print(answer.reason)   # e.g. no role granted here holds 'ens:publish-message'
```

**This replaced `accountGrants`.** `User` no longer carries an `account_grants` list, and
`grant_namespace_access` / `revoke_namespace_access` are gone: a namespace grant is now a role
binding scoped to that namespace, which is the same statement with the "what may they do there"
part filled in rather than assumed. Listing what users may do is now one `list_grants()` for the
account rather than a field on each user.

## What ESM covers

`session.esm()` returns the storage client, on the session's credentials and namespace - and it
follows them, so a `change_namespace` between two calls scopes the second one. It is the same
client each time, which is what keeps an application that asks for it per operation to one
connection.

| Method | Action |
| --- | --- |
| `create_bucket`, `list_buckets`, `count_buckets`, `get_bucket_ern`, `get_bucket_size`, `rename_bucket`, `delete_bucket` | buckets |
| `copy_bucket`, `get_copy_job` | a new bucket configured like another, filled in the background |
| `exists_bucket`, `exists_object` | whether something is there - and an exception, not `False`, when that could not be told |
| `add_bucket_tag`, `set_bucket_tag`, `delete_bucket_tag` | bucket tags |
| `set_bucket_internal` | whether a bucket is euclid's own plumbing, and so left out of listings |
| `enable_encryption`, `disable_encryption` | encryption at rest, under an EKM key |
| `put_object`, `get_object`, `upload_file`, `download_file`, `abort_upload` | an object's bytes |
| `upload_directory`, `download_bucket` | a local directory tree, one object per file |
| `get_object_size`, `verify_objects` | one object's size; checking a bucket's bytes against its rows, and deleting what lost them |
| `stop_bucket`, `start_bucket` | refusing writes without hiding what is stored |
| `set_bucket_versioning`, `set_bucket_max_versions`, `list_object_versions` | keeping what an overwrite replaced |
| `set_bucket_lifecycle`, `get_bucket_lifecycle`, `delete_bucket_lifecycle` | when objects are archived |
| `archive_object`, `restore_object` | moving one object's bytes, on demand |
| `list_objects`, `copy_object`, `move_object`, `rename_object` | objects - the whole subtree, or one level with `delimiter="/"` |
| `count_objects`, `get_object_count` | how many there are, under a prefix or matching an expression; or the bucket's stored running total |
| `delete_object`, `delete_objects`, `delete_objects_matching`, `purge_bucket` | deleting them |
| `touch_object` | re-announcing objects to listeners that missed their creation |
| `add_object_attribute`, `set_object_attribute`, `list_object_attributes`, `delete_object_attribute` | user-defined attributes |
| `subscribe`, `unsubscribe`, `list_subscriptions`, `parse_bucket_event` | announcing a bucket's events to a queue or a topic |
| `metrics` | ESM's own metrics |
| `call(action, payload)` | anything the server gained that this SDK has not wrapped yet |

`copy_bucket` answers at once with the new bucket and a job id: the bucket is created there and
then, with the source's key, versioning, lifecycle rules, priority and tags, and its objects follow
in the background as a job any instance can resume. `get_copy_job` follows it. What is copied is
what the source holds now - no versions, and archived objects skipped rather than restored - and an
object costs no bytes where both buckets' files share a file system, being a hard link. `rename_bucket`
now moves what outside ESM named the bucket as well - applications, grants and upload routes - and
says how many of each; a bucket an application's `euclid/` folder declares is renamed there instead.

`purge_bucket`, `delete_objects_matching`, `touch_object` and `download_bucket` take a `match_type`
like the listings do. For the three that change what they match, a pattern with no text raises
`ValueError`: it is a pattern that went missing on the way, and would otherwise mean the whole
bucket. `delete_objects` with no keys sends nothing, for the same reason. A download by anything but
a prefix keeps each object's whole key as its path:

```python
esm.delete_objects_matching(bucket_ern, r"^tmp/.*\.part$", match_type=REGEX, notify=False)
esm.download_bucket(bucket_ern, "xml", r"\.xml$", match_type=REGEX)
```

`verify_objects(..., delete_kinds=NOTHING_LEFT)` deletes what it finds of the kinds named, as the
page comes in and through `delete_object`, so counters, versions and events are what any delete
gives. Each problem then says whether it was deleted; one that could not be is recorded rather than
raised, so one refusal does not end a walk of the bucket.

`upload_file` splits the file into 5 MiB parts and sends four at a time by default, reading it a
part at a time rather than into memory; `download_file` tries a single request first and falls back
to fetching parts when the server says the object is too large for one. Both retry a part that
failed transiently - a 5xx, or a request that got no answer - four times before giving up, because
a transfer is long and made of many steps and failing one of them throws away all the others.

**Lifecycle, versioning and integrity.** Three things a bucket can now do that it could not
before, and each has one asymmetry worth knowing.

```python
from euclid.dto.esm import LifecycleRule

esm.set_bucket_versioning(bucket_ern)                    # an overwrite keeps the old version
esm.list_object_versions(bucket_ern, "q3.pdf")

esm.set_bucket_lifecycle(bucket_ern, [
    LifecycleRule("cold", prefix="2025/", archive_after_days=90, restore_days=7)])

esm.archive_object(bucket_ern=bucket_ern, key="q3.pdf")  # now, rather than on the sweep
esm.restore_object(bucket_ern=bucket_ern, key="q3.pdf", days=7)
```

Versioning applies to writes from here on: turning it on recovers nothing already overwritten, and
turning it off deletes none of the versions already kept — what it stops is new ones being made. A
listing's `versioning` flag is the bucket's rather than the key's, which is what explains a single
version coming back.

`max_versions` caps how many versions of a key are kept before the oldest is pruned; zero keeps
every one, which is a bucket that grows with every overwrite. `set_bucket_max_versions` sends only
the cap, which the server reads as "leave the versioning setting alone" — so capping a bucket
cannot turn versioning on by accident.

A version can be read, downloaded and deleted individually: `get_object(..., version_id=)`,
`download_file(..., version_id=)` and `delete_object(ern, version_id=)`. Deleting without one
removes the key as a whole; naming one removes that version and leaves the others, which is how a
bad overwrite is undone rather than compounded.

**`StoredObject.unchanged` is worth branching on.** On a bucket that keeps versions, writing the
bytes a key already holds stores nothing and answers with the version that was already there — so a
caller counting versions, or logging what it wrote, would otherwise record a write that never
happened.

Lifecycle rules **replace** rather than merge, and where several match a key the longest prefix
wins, so a general rule can be given an exception without being rewritten. `delete_bucket_lifecycle`
removes the rules and leaves the bytes where they are — objects already archived stay archived, and
`restore_object` is what brings one back. A restore is *temporary*: `restored_until` is when it
expires, and a reader needing longer asks for more days rather than assuming the first restore holds.

`stop_bucket` refuses writes without hiding what is stored, which is what taking a bucket out of use
before deleting it wants — a refusal is a producer that retries, where a deleted bucket is one that
fails for good.

`verify_objects` checks that a page of objects still have the bytes their rows describe. It is paged
deliberately, because it opens a file per object; `next_key` is where the next call resumes and an
empty one is the end. `skipped` is not a failure — an archived object has no file where one is
expected, which is exactly where its bytes are supposed to be.

`upload_directory` and `download_bucket` are the same two a file at a time, and are entirely
client-side: a bucket has no directories, only keys that share a prefix. Each object's key is the
prefix plus the file's path relative to the directory, with forward slashes whatever the platform
uses - a backslash in a key would be a character in the name rather than a level of nesting. Without
`recursive` only the files directly inside are uploaded, and only an object's direct descendants
downloaded; with it, the tree is walked either way, so the two are each other's inverse. A key
containing `..` is skipped on download rather than written, because the keys come from the server and
a download should not be able to write anywhere the caller did not name.

Attributes belong on the write rather than on a call after it. Completing an upload is finished off
in the background on the server, and the object row it writes at the end carries what the upload
supplied, so an attribute added in between is overwritten and silently lost:

```python
from euclid import Variant

esm.upload_file(bucket_ern, "2026/q3.pdf", "q3.pdf",
                attributes={"tenant": "acme", "revision": 3, "checksum": Variant("binary", b"\x01\x02")},
                system_attributes={"priority": "LOW"})
```

The two maps are not the same one. `attributes` are the caller's own, listed back by
`list_object_attributes` and meaningless to euclid; `system_attributes` are euclid's envelope,
which travel with the object across every hop. The one euclid acts on is `priority`: it is what
carries a producer's decision through a bucket into the queue subscribed to it. Plain Python values
are tagged with the type euclid stores them under, so `Variant` is only needed for a tag other than
the obvious one - a 32-bit `int` rather than a `long`, say.

Four actions carry an object's bytes rather than JSON - `put-object`, `get-object`, `upload-part`
and `download-part` - and those present the session's bearer token rather than a signature, which is
what euclid-cli and euclid-jdk do for the same four, so all three clients write objects the same
way. A session created with `auth=AUTH_SIGNATURE` signs them anyway: it asked not to be handed a
token quietly, and hashing raw bytes is exact here in a way it is not in every language.

## What EQS covers

`session.eqs()` returns the queue client.

| Method | Action |
| --- | --- |
| `create_queue`, `list_queues`, `count_queues`, `get_queue_ern`, `get_queue_metadata`, `delete_queue` | queues |
| `add_queue_tag`, `set_queue_tag`, `delete_queue_tag` | queue tags |
| `stop_queue`, `start_queue`, `set_queue_visibility`, `purge_queue`, `purge_all_queues` | what a queue does |
| `set_queue_delay`, `set_queue_max_message_length` | how long a send is held back, and how large it may be |
| `set_queue_max_retries` | how often a message may be received before the dead letter queue |
| `send_message`, `receive_messages`, `receive_all_messages`, `delete_message`, `delete_message_by_id` | messages |
| `list_messages`, `get_message_count`, `get_message_metadata`, `set_message_visibility` | inspecting them - `list_messages` searching by body |
| `get_message_attribute`, `set_message_attribute` | message attributes |
| `redrive_dlq` | moving messages out of a dead letter queue |
| `metrics`, `as_internal` | EQS's own metrics, and marking a caller's traffic as euclid's own |
| `call(action, payload)` | anything the server gained that this SDK has not wrapped yet |

Receiving is a lease, not a read. A message a consumer takes is invisible to every other consumer
until its visibility timeout expires, and `delete_message(receipt_handle)` is what says the work was
done - so the delete belongs after the work, since a consumer that dies instead simply stops holding
the lease and the message comes back. `list_messages` is the other thing: it reads a queue without
touching it, and nothing it returns can be deleted by receipt handle.

`receive_messages(ern, wait_time=20)` is a long poll, and the waiting is the server's: it holds the
request open until a message lands or the window runs out, so an idle queue costs one request rather
than one per poll tick and a message comes back the instant it is sent. That request gets its own
timeout - the session's is sized for an answer that comes straight back. Two cases the client
handles for you: with no wait asked for, an empty queue costs no receive at all (a receive is a
write); and a server with no long-poll slot free answers immediately rather than queueing behind the
waiters, which is a pause and another ask rather than an empty result.

**A queue's visibility, delay and size limit can be changed while it is in service**, and all three
apply to what is sent or received from here on:

```python
from euclid.modules.eqs import INSTALLATION_MAX_MESSAGE_LENGTH, MAX_DELAY, MAX_VISIBILITY

eqs.set_queue_visibility(queue_ern, 120)           # seconds, 0 to MAX_VISIBILITY (43200)
eqs.set_queue_delay(queue_ern, 30)                 # seconds, 0 to MAX_DELAY (900)

limits = eqs.set_queue_max_message_length(queue_ern, 262144)
limits.max_message_length                          # what the queue holds
limits.effective_max_message_length                # what a send is measured against
```

Only the queue's default visibility changes: messages already in flight keep the window they were
given when they were received, so this can neither expire a lease a consumer is still working on nor
hold back a message its consumer has already given up on. `MAX_VISIBILITY` is twelve hours, the
bound AWS SQS holds `VisibilityTimeout` to, and it is one range for both `set_queue_visibility` and
`set_message_visibility` — a queue default outside what a single message may be given would be a
figure no message could ever take.

A message already waiting was given its due time when it arrived, so lowering the delay does not
bring it forward and raising it does not push it back — which is what keeps this from disturbing work
already in the queue. `MAX_DELAY` is the bound AWS SQS holds `DelaySeconds` to and euclid keeps it: a
delay smooths a burst, and anything longer is a schedule rather than a queue. A delay outside that
range raises `ValueError` here rather than costing a round trip to be refused.

Two numbers come back from the size limit because they can differ.
`INSTALLATION_MAX_MESSAGE_LENGTH` (zero) stores nothing of the queue's own and follows the
installation's default as that changes, and the effective limit is what that default currently is —
reporting the stored zero alone would read as a queue that accepts nothing. A negative limit raises
`ValueError`. Messages already on the queue were accepted under the rule in force when they arrived,
and a lowered limit is not a reason to lose them.

`as_internal()` returns a second view whose requests carry `x-euclid-internal`. Some calls observe
the system rather than use it - the same `get_message_count` is a user's question one moment and a
metric collector's poll the next - and euclid scales a module on the traffic it sees, so
instrumentation that polls every few seconds would otherwise keep a pool permanently awake.

## What ENS covers

`session.ens()` returns the topic client.

| Method | Action |
| --- | --- |
| `create_topic`, `list_topics`, `count_topics`, `get_topic_ern`, `get_topic_metadata`, `delete_topic` | topics |
| `add_topic_tag`, `set_topic_tag`, `delete_topic_tag` | topic tags |
| `stop_topic`, `start_topic` | holding delivery, and letting it go again |
| `resend_messages` | handing what the topic still holds to its subscribers again |
| `set_topic_retention`, `set_topic_max_message_length` | how long a published message is kept, and how large it may be |
| `set_topic_delete_after_delivery` | dropping a message once every subscription has it |
| `publish_message`, `list_messages`, `get_message_count`, `purge_topic`, `purge_all_topics` | messages |
| `get_message_attribute`, `set_message_attribute` | message attributes |
| `subscribe`, `unsubscribe`, `list_subscriptions` | delivering a topic's messages to a queue, a bucket or an email address |
| `set_subscription_status`, `set_subscription_filter` | pausing one subscription; choosing what it gets |
| `list_emails` | emails still to be sent, or given up on |
| `call(action, payload)` | anything the server gained that this SDK has not wrapped yet |

The difference from EQS is what happens to a message once it is there. A queue holds a message until
a consumer takes it; a topic hands each message to every subscriber and keeps it as a record of
having done so. So there is no receive and no receipt handle here - a subscriber consumes from its
own queue, which is where the message was delivered:

```python
ens.subscribe(topic_ern, eqs.get_queue_ern("orders"))
ens.publish_message(topic_ern, '{"order": 17}', priority="HIGH")
```

A target is a queue unless `target_type` says otherwise: `BUCKET` stores each message as an object,
and `EMAIL` sends it to an address, where the installation has email enabled. A `filter` names
message attributes and the expression each has to match *as a whole*; a message without one of them
is not delivered:

```python
from euclid.modules.ens import BUCKET, EMAIL, INACTIVE

ens.subscribe(topic_ern, archive_bucket_ern, BUCKET)
sub = ens.subscribe(topic_ern, "ops@example.com", EMAIL, filter={"kind": "order|refund"})

ens.set_subscription_filter(sub.ern, {})            # everything again
ens.set_subscription_status(sub.ern, INACTIVE)      # what is published meanwhile is not held
```

Subscribing the same target again is the same subscription: it keeps its ERN and status, and its
filter unless a new one is named.

**Stopping a topic holds delivery without refusing publishers.** A stopped topic still accepts what
is published to it and keeps it; it simply does not fan it out — which is what a subscriber being
redeployed, or a downstream system taken down for the evening, actually wants. `start_topic` hands
over the whole backlog, oldest first, as part of the call, and says how much went:

```python
ens.stop_topic(topic_ern)                        # publishers carry on; delivery does not
...
released = ens.start_topic(topic_ern).released   # the backlog goes out here, oldest first
```

That backlog is real work: a topic that collected a fortnight of traffic is a fortnight of fan-out
in that one call. The server pages through it and marks each message as it goes, so a start that is
interrupted has delivered a prefix rather than nothing and running it again resumes.
`get_topic_metadata(...).held` is how much is waiting, which is what says whether starting it is a
moment's work.

**Retention is worth setting.** A topic is fanned out at publish time, so nothing ever consumes its
messages and nothing else removes them — without a period the collection only grows, and every topic
shares it:

```python
from euclid.modules.ens import INSTALLATION_RETENTION, RETENTION_FOREVER

ens.set_topic_retention(topic_ern, 7 * 24 * 3600)          # a week, in seconds
ens.set_topic_retention(topic_ern, INSTALLATION_RETENTION) # 0: follow the installation's own
ens.set_topic_retention(topic_ern, RETENTION_FOREVER)      # -1: keep everything
```

Zero is not "keep nothing" but "whatever `euclid.modules.ens.retention-period` says", followed as it
changes rather than frozen on the day the topic was made. `RETENTION_FOREVER` is not a very long
period either: the server stores such a message with no expiry at all, which is what its TTL index
ignores, so nothing ever removes it — the topic then grows without limit and only `purge_topic`
empties it. The change applies to messages published afterwards; the ones already stored keep the
expiry they were stamped with. A period below `-1` raises `ValueError` here rather than costing a
round trip to be refused.

**A topic's size limit is not a queue's rule.** `set_topic_max_message_length(topic_ern, 262144)`
sets the largest message the topic accepts, and one number comes back rather than two — because a
topic will not take a zero, so what it holds and what a publish is measured against cannot come
apart the way a queue's can. Zero here is not "follow the installation's default" but a topic that
accepts nothing, which the server refuses and this SDK refuses first; taking nothing for a while is
what `stop_topic` is for, and that says so reversibly and without losing what is published meanwhile.
As with retention, the change applies to what is published afterwards.

**A topic can drop a message once every subscription has it** rather than keeping it for the
retention period. Off until `set_topic_delete_after_delivery(topic_ern)` turns it on, which is how
topics have always behaved.

"Handed to" is not "consumed": a publish fans a message out to the subscriptions at once — one event
per subscription, written to the event bus, which holds it until EQS has turned it into a queue
message. With this on, the topic's own copy goes right after that, and the queue messages are what
remain. A message published while the topic is stopped is held rather than handed on and goes when
`start_topic` delivers it; a message on a topic with *no* subscription has been handed to nobody, so
it is kept for the retention period rather than quietly lost undelivered.

What it costs is `resend_messages`, which works from the topic's record of what was published — so a
message this deletes cannot be sent again, and a subscriber that was down or failed to process what
it received has no way back to it. A topic that does not grow against a topic that can be replayed,
and worth choosing deliberately. `get_topic_metadata(...).delete_after_delivery` says which a topic
is.

Two field names are the server's own asymmetry rather than a typo here: a message attribute travels
as `key` throughout ENS and as `name` in most of EQS, and this SDK reproduces both rather than
papering over either, so a request built from this documentation matches what euclid-cli sends.

## What EES covers

`session.ees()` returns the event client — euclid's event bus, for consumers that are not euclid
modules.

| Method | Action |
| --- | --- |
| `subscribe_events`, `unsubscribe_events`, `list_subscriptions` | what a name is interested in |
| `receive_events`, `ack_event`, `ack_events` | claiming events and deleting them |
| `metrics` | EES's own metrics |
| `call(action, payload)` | anything the server gained that this SDK has not wrapped yet |

A subscriber registers a durable *name* and pulls. Nothing is pushed and no queue has to be created:
`receive_events` claims what is waiting and `ack_events` deletes it, and an event claimed but never
acknowledged becomes claimable again when its visibility timeout runs out — so a consumer that dies
mid-work loses nothing, and the acknowledgement belongs after the work rather than before it.

The name decides fan-out. Two *instances* of one application share a name and compete for each
event; two *different* applications use different names and each get their own copy.

```python
from euclid.modules.ees import OBJECT_CREATED

ees.subscribe_events("invoice-indexer", [OBJECT_CREATED], {"prefix": "invoices/2026/"})

while True:
    for event in ees.receive_events("invoice-indexer", wait_time=20).events:
        index(event["bucketErn"], event["key"])       # an Event reads its payload like a mapping
        ees.ack_event("invoice-indexer", event.event_id)
```

The filter is evaluated where the event is published rather than where it is read, so a subscriber
accumulates what it asked for rather than everything of that type in the installation. ESM's object
events — `OBJECT_CREATED`, `OBJECT_UPDATED`, `OBJECT_DELETED` — carry a flat payload of strings,
numbers and booleans precisely so a filter can match it by equality: `{"bucketErn": ...}` for one
bucket, `{"prefix": "invoices/2026/"}` for one "directory" (a key is a path by convention only, and
`prefix` is that convention spelled out by the server rather than by every subscriber), and
`{"directory": False}` to skip directory markers.

An event's `payload` and a subscription's `filter` stay plain dictionaries. Their shape belongs to
the event type, so parsing them would mean this SDK knowing what every module publishes — and going
out of date the first time one of them adds a field.

`receive_events` long-polls, with a request timeout of its own; `wait_time` is clamped by the server
to 20 seconds, and a server with no long-poll slot free answers at once with whatever is there,
which a consumer loop simply asks about again.

This is the richer, server-side-filtered path. ESM's own `subscribe` puts a notification into a
queue or topic instead — see `parse_bucket_event` — and the `esm.subscription.*` events are the
plumbing behind it rather than something to subscribe to.

## What EKM covers

`session.ekm()` returns the key client.

| Method | Action |
| --- | --- |
| `create_key`, `list_keys`, `get_key`, `set_key_description`, `add_key_tag`, `delete_key_tag` | keys |
| `revoke_key`, `delete_key` | ending one |
| `encrypt`, `decrypt` | using one |
| `import_certificate`, `create_certificate`, `get_certificate`, `list_certificates`, `delete_certificate` | certificates |
| `call(action, payload)` | anything the server gained that this SDK has not wrapped yet |

Key material never leaves the server: `encrypt` and `decrypt` send the bytes to the key rather than
fetching the key to the bytes, and nothing in `euclid.dto.ekm` has a field for it. `encrypt` returns
`IV || ciphertext || tag`, which is exactly what `decrypt` takes back.

A key is named two ways and they are not interchangeable — the server's own split, which the SDK
reproduces. The ID (`Key.name`, what `create_key` returns) encrypts, decrypts and deletes; the ERN
revokes, describes and tags.

Ending a key has two forms, and the difference is what happens to what it wrote. `revoke_key` stops
it encrypting anything further and still decrypts, so it is what to reach for when the key should no
longer be used but the data under it is still wanted. `delete_key` schedules it — seven days by
default — and when that date passes, everything under it becomes unreadable: a bucket's objects, a
secret's value. That window is the only chance anybody gets to notice, which is why the key is not
deleted outright.

```python
key = ekm.create_key(description="customer exports")   # AES-256 unless told otherwise
sealed = ekm.encrypt(key.name, b"account 4711")
assert ekm.decrypt(key.name, sealed) == b"account 4711"
```

`create_certificate` generates a self-signed one, for an installation that has to serve HTTPS before
anybody has bought it a real one — `Certificate.generated` says nobody vouched for it.
`import_certificate` takes a real one plus the private key that proves it, and the server checks the
two against each other rather than letting a mismatch surface later as a handshake that fails for
every caller. The private key goes in and is never handed back.

## What ESS covers

`session.ess()` returns the secret client.

| Method | Action |
| --- | --- |
| `create_secret`, `get_secret`, `list_secrets`, `delete_secret` | secrets |
| `rotate_secret`, `update_secret` | changing one |
| `add_secret_tag`, `delete_secret_tag` | secret tags |
| `metrics` | ESS's own metrics |
| `call(action, payload)` | anything the server gained that this SDK has not wrapped yet |

A value is encrypted with EKM before it is stored, so a secret's life is tied to a key's: deleting
that key is what makes the value unrecoverable, whatever ESS still says about the secret.
`create_secret(..., key_ern=...)` is how a set of secrets is made revocable together, and
`update_secret(name, key_ern=...)` re-encrypts one onto another key — how a secret is moved off a key
that is being retired.

Only `get_secret` returns a value; everything else answers with metadata alone, so a listing, a
rotation or a tag change can be logged without being the thing that leaks it:

```python
password = ess.get_secret("db-password").value
ess.rotate_secret("db-password", new_password)         # bumps version, records `rotated`
```

`update_secret` distinguishes a field being sent from a field being empty, because the server does:
leaving `description` as `None` leaves the stored one alone, while passing `""` clears it - and the
same for `value`, since an empty string is a value somebody may legitimately store. An update that
names none of the three raises `ValueError` here rather than costing a round trip to be refused.

## What EKV covers

`session.ekv()` returns the key-value client.

| Method | Action |
| --- | --- |
| `create_table`, `get_table`, `list_tables`, `delete_table` | tables |
| `put_item`, `get_item`, `find_item`, `delete_item` | items, one at a time |
| `query` | the items of one partition, in sort-key order |
| `scan` | a table's items without regard to their key |
| `metrics` | EKV's own metrics |
| `call(action, payload)` | anything the server gained that this SDK has not wrapped yet |

A table name is unique within an account and a namespace: two namespaces may each have a `suppliers`
table, and their items are nothing to do with each other.

A table is keyed on one attribute or on two: a partition key that identifies an item, and optionally
a sort key that orders the items sharing a partition key - which is what makes a partition readable
as a range. Both have declared types (`STRING`, `NUMBER`, `BINARY`), fixed at creation, and the type
is what a comparison is made under: a `NUMBER` sort key orders 2, 9, 10, 100 rather than putting
"10" before "9".

An item's other attributes are free-form documents - scalars, lists, nested maps - and are not
declared anywhere. They are also not the tagged `Variant` that EQS, ENS and ESM attributes use: EKV
stores what JSON can express.

```python
from euclid.modules.ekv import GE, NUMBER

ekv.create_table("sessions", "userId", sort_key="startedAt", sort_key_type=NUMBER)
ekv.put_item("sessions", {"userId": "jens", "startedAt": 1757462400, "host": "laptop"})

for item in ekv.query("sessions", "jens", GE, 1757462400).items:
    print(item["host"])                       # an Item reads like a mapping
```

Three things this SDK does rather than pass straight through:

* **`put_item` replaces rather than merges**, so changing one field means reading the item, changing
  it and writing the whole thing back. `Item` therefore keeps the server's `_created` and
  `_modified` out of `.attributes` and exposes them as `.created` and `.modified` - left in, they
  would be written back as two attributes of the caller's own, and stick.
* **`get_item` raises on a miss** (HTTP 404), because "there is no such item" and "here is an item
  with nothing in it" are different. `find_item` is its miss-tolerant twin, returning `None` — 
  `dict.get` to its `dict[...]`. Only a 404 becomes `None`; a malformed key still raises.
* **`query` always sends `forward`**, since the server reads an absent flag as descending rather
  than as unspecified. Asking for `BETWEEN` without both bounds raises `ValueError` here rather than
  costing a round trip to be refused.

`query` addresses a partition by key; `scan` reads the table. The second is fine for a small table
or an export and is the wrong tool for a lookup - `ScanResult.total` says how much there is to get
through.

## What EAP covers

`session.eap()` returns the application client. Administrator-only server-side, all of it.

| Method | Action |
| --- | --- |
| `create_application`, `update_application`, `redeploy_application`, `delete_application` | deploying |
| `type=JOB`, `schedule=` on a create or update | something that runs once and finishes |
| `start_application`, `stop_application` | running |
| `list_applications`, `get_application` | what is deployed, and what is answering |
| `list_job_runs`, `delete_job_run`, `clear_job_history` | when a job ran, how long it took and how it ended |
| `copy_application`, `scale_application`, `restart_application` | moving, sizing and cycling one |
| `apply_infrastructure` | the resources an application declares it needs |
| `list_nodes`, `get_node`, `drain_node`, `delete_node` | the hosts instances are placed on |
| `set_application_limits`, `rebalance_application` | memory and CPU caps; placing a pool again |
| `plan_infrastructure`, `get_platform`, `list_platforms` | a dry run, and a namespace's own declaration |
| `list_egress_sites`, `set_egress_limit`, `delete_egress_limit`, `delete_egress_site` | how fast it may call out |
| `set_log_level`, `reset_log_level` | what one application logs at |
| `metrics` | EAP's own metrics |
| `call(action, payload)` | anything the server gained that this SDK has not wrapped yet |

An application is deployed from an artifact already in a bucket — ESM puts it there, EAP names it —
and the deployment says which buckets and queues it may reach. euclid grants those to the identity
it runs as: a technical principal it creates for the application unless one is named, with no
password, no login and one access key, so nothing an application leaks is a person's credential.

```python
from euclid.modules.eap import JAVA

eap.create_application("order-service", JAVA, bucket="artifacts",
                       artifact="order-service-1.4.0.jar", queues=["orders"],
                       min_instances=2, max_instances=5)
eap.start_application("order-service")
```

A few things this SDK reproduces rather than smooths over:

* **Deploying names things; the answer describes ERNs.** A deployment takes a `bucket` name and an
  `artifact` key, and the `Application` that comes back has `bucket_ern` and `artifact_key`; the
  `buckets` and `queues` granted come back resolved into `resources`, in the namespace the
  application is deployed into. Names are what an operator has in hand, ERNs are what euclid stores.
* **An application is identified by its namespace as well as its ID.** `Application.namespace` says
  which one — two namespaces may each deploy a `billing` — and `runtime_name` is what the process,
  its socket and its log channel are named after, since none of those has a namespace to live in.
  Naming a `namespace` in `update_application` is a *move*: the grants are re-resolved there, and it
  is refused if that namespace already has an application of this ID.
* **`desired_state` is what was asked for and `state` is what is running.** `start_application`
  changes the first and the manager acts on it, so the application in the answer is usually still
  `STOPPED`. The two differing is an application starting up; the two differing for long is one that
  cannot.
* **`update_application` sends only what it names** — but `buckets` and `queues` are re-resolved
  together whenever *either* is named, so the SDK leaves both out unless you pass them. Passing
  either alone revokes what the other used to grant; passing both empty revokes everything,
  deliberately.

`redeploy_application` is what a new build of the same application usually wants: the artifact
defaults to the one already deployed and the version to whatever the artifact's name says. A
redeploy that would change neither the version nor the checksum is refused with HTTP 409 — it would
restart the instances for nothing, and usually means the new artifact never reached the bucket.

### Processes and jobs

An application is a `PROCESS` unless it says otherwise — something that stays up, held at its
instance count, restarted when it exits and autoscaled between its bounds. A `JOB` runs once and
finishes: it is not restarted when it exits 0, because finishing is the point rather than a failure,
and it is not autoscaled, because there is no steady state to scale.

```python
from euclid.modules.eap import JAVA21, JOB

eap.create_application("nightly-report", JAVA21, "artifacts", "report.jar",
                       type=JOB, schedule="0 2 * * *")      # cron, in UTC

eap.update_application("nightly-report", schedule="")        # unschedule; on demand only
```

A job with no `schedule` runs when it is started and not otherwise; one with a schedule runs on it
as well. `Application.is_job` and `is_scheduled` are the two questions worth asking before reading
`state`, since a job that has finished is `STOPPED` — which on a process would mean something had
gone wrong and on a job means it did its work. `next_run_at` is when the schedule next fires, and is
empty rather than 1970 when there is no schedule.

`list_job_runs` is the history, newest first and one row per process, so a job that needed three
tries shows two failures and a success sharing an `instance_id`:

```python
for run in eap.list_job_runs("nightly-report").runs:
    print(run.started_at, run.state, run.elapsed_ms, run.exit)

eap.list_applications(type=JOB)                      # only the jobs
```

A run still going has an empty `ended_at`, and neither `delete_job_run` nor `clear_job_history`
removes it.

Two asymmetries, both deliberate. `create_application` leaves `type` and `schedule` out of the
request entirely when they are not given, so an installation older than these fields is not handed
one and the server's own `PROCESS` default applies; `update_application` sends an empty `schedule`,
because there it is the instruction to *unschedule*. And a schedule without `type=JOB` raises
`ValueError` here rather than costing a round trip — a schedule on something that stays up is a
setting that would never fire. The server refuses a type it does not recognise rather than reading
it as `PROCESS`: `"job"` in the wrong case would otherwise deploy something that never stops.

### Limits, platforms and egress

**The two resource caps fail differently, and that is the point.** `set_application_limits` enforces
memory with cgroups, so an instance over its share is killed — a pool that restarts rather than a
host that runs out of memory and takes every other application with it. CPU throttles instead: an
instance over its share runs slowly and keeps running. Both take effect as instances are replaced,
since a cgroup is set when a process is placed into it, so `restart_application` is what applies one
now. `create_application` and `update_application` take them too, and leave them out of the request
when uncapped.

`rebalance_application` places a pool's instances again across the nodes as they now are — what a
pool wants after a node joins or is drained, since the instances were placed against the nodes that
existed when they started and nothing moves them on its own. Like a restart it is a request rather
than an act, and like a restart it cycles the instances.

`plan_infrastructure` is `apply_infrastructure` with nothing written, and can be handed a
declaration not yet stored — what `euclid-cli eap apply --dry-run` does with a folder. An apply
creates what is missing, brings what exists into line with the settings the declaration names,
adopts an untagged object of the right name, and makes the access grants exactly the ones asked for.
What the application owned and no longer declares is removed **only when empty**: a queue with
messages or a bucket with objects is in `kept`, with the reason, and stays owned so the next apply
offers it again. `prune=False` keeps all of them. `deleted` and `kept` are the halves to read before
the apply rather than after.

`apply_platform` and `plan_platform` do the same for a *namespace's* declaration rather than one
application's — the queues, topics and buckets several applications share, which applications then
reach with `uses`. A platform owns and never uses, and its declaration travels with the request
since there is no artifact to store it beside. `get_platform` and `list_platforms` read what was
applied; `owns` is what a later apply compares against. Reading and merging an `euclid/` folder is
the CLI's — these take the merged document.

**Egress limits bound three different things**, which is why there are three numbers:
`requests_per_second` is the sustained rate, `burst` how far above it a short spike may go, and
`concurrent` how many calls may be in flight at once — the one a slow site needs even when the rate
is modest.

```python
from euclid.modules.eap import EVERY_SITE

eap.set_egress_limit("order-service", "api.example.com", requests_per_second=10, concurrent=2)
eap.set_egress_limit("order-service", EVERY_SITE, concurrent=20)

sites = eap.list_egress_sites("order-service")
sites.default_limits          # what a site with limits_set False is held to
```

A site appears in the listing once the application has called it, so it is a record of what was
reached rather than a list somebody wrote. `limits_set` is what separates a site with limits of its
own from one under the default — the numbers read the same either way. `delete_egress_limit` puts a
site back under the default and leaves it listed; `delete_egress_site` forgets the entry, and a site
the application calls again simply reappears.

### Nodes

A node is a host that has registered itself as somewhere euclid may place instances. Nothing
configures one: it registers, renews, and is forgotten when it stops renewing — so `live`, which
says the lease is still current, is as close to "is it there" as anything here gets, and a node row
that is not live is the record of a host that has gone away rather than an error.

```python
for node in eap.list_nodes().nodes:
    print(node.name, node.cpu_count, node.live, node.drained, node.is_available)

node = eap.get_node("box-1")          # the only call that fills in node.applications
```

`get_node` is the only one that says what a node is running, because that is not on the node's own
record — it is read back out of every pool's instance list, a pass worth making for one host and not
for all of them. Each entry carries both `instances` and `running`: a node holding four slots and
serving none is a node whose instances will not start, and one number cannot say so.

**Draining and deleting are different things, and the order matters.** `drain_node` stops new
instances being placed while leaving the ones it has alone — the node keeps running and keeps
renewing, and its instances leave as they are replaced. A node that downed tools on being drained
would make draining an outage. `delete_node` only removes the *registration*: a worker still running
finds itself unregistered at its next renewal and registers again. So taking a host out for good is
`drain_node`, then stopping the worker, then `delete_node`:

```python
eap.drain_node("box-1")                  # takes nothing new; keeps what it has
...                                      # stop the worker process on the host
eap.delete_node("box-1")                 # frees the name, administrators only
eap.drain_node("box-1", drained=False)   # or put it back into service instead
```

`delete_node` is administrator-only where the other node calls are not, for a specific reason: a
worker able to delete another's registration could re-register under its name and be handed its
assignments and its credentials. Binding the name to the principal that claimed it closes that, and
only an administrator may break the binding.

## What EAG covers

`session.eag()` returns the API gateway client. Every action here is administrator-only
server-side; `session.is_admin` says whether the logged-in user is one, though the server enforces
it regardless.

| Method | Action |
| --- | --- |
| `create_route`, `create_module_route`, `get_route`, `list_routes`, `count_routes`, `delete_route` | routes, listed and counted by route ID |
| `create_upload_route` | a path whose request bodies are written into a bucket |
| `timeout=` on a create or update | how long the gateway waits for this route's target |
| `update_route`, `set_route_active` | changing one |
| `list_allowed_sources`, `add_allowed_sources`, `remove_allowed_sources` | the networks a route may be called from |
| `copy_route`, `rename_route` | a new route made from another, with what differs; another name for one |
| `list_listeners` | the ports the gateway answers on, and whether it is answering |
| `metrics` | EAG's own metrics |
| `call(action, payload)` | anything the server gained that this SDK has not wrapped yet |

A route ID is unique within an account and a namespace rather than across the installation, so two
namespaces may each publish an `orders` route - and `namespace` on a create says which one it
publishes in, defaulting to the session's.

A route publishes a path prefix and says where everything beneath it goes: to an application euclid
runs, or to one action of a euclid module. It is one or the other, never both and never neither -
those are reached in entirely different ways, and a route naming both would leave which one wins up
to the proxy. This SDK raises `ValueError` for that rather than costing a round trip to be refused.

```python
from euclid.modules.eag import EUCLID_AUTH

eag.create_route("orders", "/api/orders", "order-service",
                 methods=["GET", "POST"], authentication=EUCLID_AUTH)

# The way in for something outside euclid that needs euclid itself.
eag.create_module_route("login", "/euclid/login", "eam", "login")
```

Module routes are what a browser needs to log in before it can call anything: without one, a front
end talks to the API gateway for the application and to euclid's own gateway for its credentials -
two ports, two origins, and CORS between them.

`authentication` is `NO_AUTH` (proxied as it arrives, the application enforcing whatever it
requires), `EUCLID_AUTH` (a euclid credential — token, RFC 9421 signature or SigV4 — verified before
anything is forwarded), or `BASIC_AUTH` (HTTP Basic against a euclid user's password, for the
callers a euclid credential does not suit).

An **upload route** goes to neither: it is the endpoint, and streams each request body into a
bucket as an object — how something outside euclid hands over a file with nothing but HTTP. It must
authenticate (`EUCLID_AUTH` or `BASIC_AUTH`; a public write endpoint into somebody's bucket is
refused), and can confine keys to a prefix, cap the size and restrict content types:

```python
eag.create_upload_route("partner-drop", "/upload", inbox_bucket_ern, authentication=BASIC_AUTH,
                        key_prefix="partner/", max_bytes=50 << 20, content_types=["application/pdf"])
```

**A route can be restricted to networks**, with `allowed_sources` on a create or update. They are
checked before authentication and against the connection's own address, so behind another proxy it
is the proxy that has to be listed. An empty list means *anywhere*, which gives the partial changes
two edges: the first source added to an open route closes it to everybody else, and removing the
last one is refused with a 409 unless `open_route=True` says that opening it is what is wanted.

```python
eag.update_route("orders", allowed_sources=["10.0.0.0/8"])
eag.add_allowed_sources("orders", "192.168.1.7")
eag.remove_allowed_sources("orders", "10.0.0.0/8")
```

`copy_route` takes everything the source has and changes what it names, exactly as `update_route`
would — the same path for another namespace without restating the rest. `rename_route` changes the
name and nothing else, in one write, so the gateway never serves the route twice or not at all; a
route an application's `euclid/` folder declares is renamed there instead.

`set_route_active(route_id, False)` is how something stops being exposed in a hurry: the route stays
exactly as it was and comes back the same, which deleting and recreating it would not guarantee.
`update_route` changes only what it names, and `namespace`/`region` are left out of a create
entirely unless you name them — the server reads an empty string as the empty namespace rather than
as "unspecified", so sending one would scope the route to nothing.

`list_listeners` reports what the gateway was configured to serve and whether it is serving it. A
listener whose port was taken, or whose certificate could not be loaded, is still listed — it is the
one somebody is looking for — and `serving` is what says whether anything is bound. An HTTPS
listener's certificate arrives flat, as a dozen `certificate*` fields, which the SDK gathers into
`Listener.certificate` (or `None` where there is none to report):

```python
for listener in eag.list_listeners().listeners:
    seal = listener.certificate
    print(listener.port, listener.protocol,
          "self-signed" if seal and seal.generated else "issued" if seal else "no certificate")
```

## What ETS covers

`session.ets()` returns the transfer server client. Administrator-only server-side, all of it.

| Method | Action |
| --- | --- |
| `create_server`, `update_server`, `get_server`, `list_servers`, `delete_server` | definitions |
| `start_server`, `stop_server` | running |
| `metrics` | ETS's own metrics |
| `call(action, payload)` | anything the server gained that this SDK has not wrapped yet |

ETS never speaks FTP or SFTP itself. It owns the definitions — which protocol, which port, which
EAM users and groups may log in, which ESM bucket the files really live in — and starting one is
nothing more than writing a desired state onto a definition; euclid's manager turns that into a
running process, which reads its own definition back from here.

So a file uploaded over FTP is an object in a bucket, with the events and the lifecycle every other
object has. This is a protocol somebody's existing tooling already speaks, put in front of storage,
rather than a second place files live.

```python
from euclid.modules.ets import SFTP

ets.create_server("partner-drop", bucket="invoices", port=2222, protocol=SFTP,
                  user_groups=["partners"], home_directory="incoming/")
ets.start_server("partner-drop")
```

`home_directory` is the key prefix a logged-in user lands in, which is what lets one bucket serve
several servers without either seeing the other's files. `host_key` is SFTP's, generated on first
start when left empty — set it only to keep a key clients already trust. `pasv_min`/`pasv_max` are
FTP's passive range, which whatever sits in front of euclid has to let through as well as the
control port.

`TransferServer.namespace` says which namespace a server was defined in — a `server_id` is unique
within an account and a namespace, not across the installation — and `runtime_name` is what its
process, socket and log channel are named after, for the same reason EAP has one.

As in EAP, `desired_state` is what was asked for and `state` is what is observed, and
`update_server` sends only what it names — a named list replaces the stored one rather than adding
to it. The protocol is not updatable and so is not a parameter: which one a server speaks decides
which process runs it, so changing it would be a different server.

**`update_server` restarts a running server.** The process reads its definition once, as it comes
up, and nothing can tell it afterwards — so the manager applies a change by starting it again,
within a few seconds. That disconnects the clients on it and loses the transfers under way; a client
that retries succeeds. An update that changes nothing is still free, because the comparison is on
the definition a starting process would read rather than on the fact that something was written.

**Admitting a client is not the same as allowing it anything.** `user_ids` and `user_groups` decide
who may log in; what a client may then *do* — list, download, upload, rename, delete — is decided by
the roles granted to it, and it is deny by default. A newly listed user can log in and do nothing:

```python
from euclid.modules.ets import TRANSFER_PERMISSIONS, TRANSFER_ROLE

session.grant_role(TRANSFER_ROLE, group.ern, namespaces=["production"])
```

`TRANSFER_PERMISSIONS` is the seven, one per kind of command rather than per verb — so
`ets:list-directory` covers FTP's LIST, NLST, CWD, CDUP, SIZE and MDTM as well as SFTP's OPENDIR,
STAT and LSTAT. Grant fewer than all seven to narrow what a client may do. Narrowing *where* is by
the transfer server's ERN rather than by path: a client is already confined to its home prefix, and
a second path-shaped access model would be one too many to reason about.

The `transfer` role spans two modules on purpose — the seven `ets:` permissions plus
`esm:list-objects`, `esm:get-object`, `esm:put-object` and `esm:delete-object`. A transfer server
stores nothing of its own and every call it makes to ESM carries the client's own token, so ESM's
own check applies underneath this one; a role holding only the `ets:` half passes the FTP check and
is refused one layer down. The same goes for scoping a grant: the two halves are matched against
different resources, so name both the server's ERN and the bucket's. Many clients need nothing
granted specially, since `reader` already covers listing and downloading and `operator` covers
everything but the deletes.

Note that none of this is `session.ets()`'s own administrator-only rule, and the separation is
deliberate: somebody who may upload through a server must not be able to stop the server they
upload through. A refused client is never told why — it gets `550 Permission denied` or
`SSH_FX_PERMISSION_DENIED`, and the reason, which names roles and grants, goes to euclid's log.

## What EMO covers

`session.emo()` returns the monitoring client.

| Method | Action |
| --- | --- |
| `push_metrics` | adding an application's own measurements to the installation's |
| `list_metrics`, `average` | reading them back |
| `describe_metrics` | the catalogue: which series exist, and what labels split them |
| `create_alert_rule`, `update_alert_rule`, `delete_alert_rule`, `list_alert_rules` | thresholds |
| `list_alerts`, `list_alert_history` | where each one stands, and what it has been through |
| `registry` | a `MeterRegistry` publishing through this client |
| `call(action, payload)` | anything the server gained that this SDK has not wrapped yet |

euclid's own modules push their samples here on their own schedule rather than being polled, because
a module the autoscaler is tearing down cannot answer a poll — it simply stops pushing. An
application is in the same position, and pushing puts the decision about what is worth publishing
where it belongs: in the application, which is the only thing that knows. What lands here lands in
the same rows EMO's own collectors write, and therefore in the same rollups, the same retention and
the same graphs as CPU, memory and the module gauges.

**The type is not decoration.** EMO rolls five-minute rows into hourly ones and hourly into daily,
and the type is what says whether that is a sum or a mean — so a counter pushed as a gauge is
averaged into nonsense, and a gauge pushed as a rate is summed into more of it. `Metric.rate` and
`Metric.gauge` are how that is said:

```python
from euclid.dto.emo import Metric

emo.push_metrics("invoice-parser", [Metric.rate("invoices.parsed", 41),
                                    Metric.gauge("queue.depth", 7, {"queue": "orders"})])
```

`list_metrics` and `average` are administrator-only server-side: an application publishes its own
numbers without special rights, and reading everybody's is a different question. A `MetricQuery`
leaves out every field it does not narrow by, since the server reads an absent field as "do not
narrow by this" and an empty string as a name that matches nothing. Note `since`/`until` rather than
the wire's `from`/`to` — `from` is a Python keyword and could not be a field name here.

### Alerting

`describe_metrics()` is the catalogue — which series exist, how each is rolled up, and which labels
split it — which is what you need before a rule can name a threshold. It is to `list_metrics` what a
schema is to a table. (The two names are one letter apart on the wire, `list-metrics` and `list`;
`describe_` here only because `list_metrics` was already taken by the one that reads rows.)

```python
from euclid.dto.emo import ABOVE, MAX, AlertRule

emo.create_alert_rule(AlertRule(
    rule_id="queue-backlog", name="eqs.messages.available", labels={"queue": "orders"},
    statistic=MAX, comparison=ABOVE, warning=1000, critical=10000,
    for_periods=3, clear_periods=2))

for alert in emo.list_alerts(active_only=True):
    print(alert.rule_id, alert.labels, alert.state, alert.value, alert.since)
```

`warning` and `critical` are both optional and a rule may carry either or both — a rule with only a
critical threshold is one nobody wants a warning about. `None` means "no threshold at this level",
and is kept distinct from `0`, which is a threshold somebody may well mean: a rate that should never
drop to nothing. A rule with neither raises `ValueError` here, since it could never fire;
`enabled=False` is how a rule is suspended.

The three period counts are what keep one bad sample from paging somebody: `for_periods` is how many
consecutive intervals must breach before it fires, `clear_periods` how many must be clean before it
clears, and `no_data_after_periods` how many empty intervals read as `NODATA` rather than as calm —
zero meaning a series that stops reporting is simply quiet. **`NODATA` counts as firing**
(`Alert.is_firing`), because a series nobody is sending is not a series that is healthy.

A rate is the exception to "silence": it writes no row for a period in which nothing happened, and
that absence is a zero. So a rule on `instance-restarts` above 0 — EAP's count of instances that
ended unasked, labelled `application` — fires on the period with a restart and clears by itself.
`database-replica-healthy` and `database-replica-lag-seconds`, labelled `member`, are gauges: with
`no_data_after_periods` set, a member that drops out of the replica set goes `NODATA`.

`list_alerts` answers one entry per label combination per rule, not per rule, which is the
granularity an alert actually fires at. `list_alert_history` is the transitions rather than the
states — `OK` to `CRITICAL` is a page and the reverse is the all-clear — and is where "how long was
it broken" is answered after the fact, since `list_alerts` only knows about now.

### Measuring rather than pushing

`push_metrics` takes numbers that are already final. An application that wants to *count* requests
and *time* them wants a `MeterRegistry`, which accumulates meters in the process and pushes them on
a step — what a Micrometer registry does in euclid-jdk, and what euclid's own C++ modules do with
`Core::Monitoring`:

```python
with session.emo().registry("invoice-parser", common_labels={"host": hostname}) as metrics:
    parsed = metrics.counter("invoices.parsed")
    failed = metrics.counter("invoices.parsed", {"outcome": "failed"})
    duration = metrics.timer("invoice.parse")
    metrics.gauge_from("queue.depth", lambda: float(len(queue)))

    for invoice in incoming:
        with duration:
            parsed.increment() if parse(invoice) else failed.increment()
```

A counter and a timer report what accumulated since the last publish and start again, which is what
makes them rates to EMO — the thing a rollup sums. A gauge reports what it reads at the moment of
publishing and is not reset. Every registered meter is published every step, including the ones that
did not move: a zero is a fact, and a gap in a graph is not.

A timer records three ways — `record(seconds)`, `with timer:`, and `@timer` on a function — and the
last two are the point: a timing written by hand at the end of a function is a timing that is not
taken when the function returns early or raises. It publishes the three series euclid-jdk's
Micrometer registry publishes, under the same names, so a Python application's timings graph beside a
Java one's: `<name>.count` and `<name>.total` as rates and `<name>.max` as a gauge. **Durations go
in as seconds and out as milliseconds** — seconds because that is what `time.perf_counter` and
`timedelta.total_seconds` deal in, milliseconds because that is euclid-jdk's base unit and two SDKs
reporting the same operation in different units would not be comparable. There are no percentiles,
which follows from where this goes: EMO stores one value per series per interval, so a p99 would have
to be computed here and pushed as a series of its own.

`step=0` starts no thread at all and leaves publishing to whoever calls `publish()` — for an
application with a loop of its own, and for a test. Otherwise a daemon thread publishes every step
(a minute by default) and `close()`, which the `with` form calls, stops it and sends the step in
hand.

Two things worth knowing before this is switched on in anger. **Every meter is one stored row per
step, forever**, so the number of label combinations is the number of series — a label carrying a
request id or a customer name is how a monitoring database is filled up, and the labels are decided
where the meter is created because that is the one place that can. And **a push that fails is
counted in `failed_publishes` and dropped, not retried**: a rate sent twice is counted twice, and a
monitoring system that lies about throughput is worse than one with a gap in it. Nothing here raises
at the application — a process does not stop because it could not say how it was doing — so
`publishes` and `failed_publishes` are the only answer to "is the monitoring working", since a metric
about pushing metrics cannot be pushed.

## What EAD covers

`session.ead()` returns the audit client.

| Method | Action |
| --- | --- |
| `list_events` | one page of the trail, newest first |
| `count_events` | how many match, exactly |
| `purge_events` | pruning it by age |
| `metrics` | EAD's own metrics |
| `call(action, payload)` | anything the server gained that this SDK has not wrapped yet |

Nothing writes through this client. euclid's own modules record what they were asked to do as they
do it, and EAD is the way back to those records — so the three actions read, count and prune, and
there is no way to add an entry.

```python
for event in ead.list_events(module="esm", command="delete-bucket", page_size=50).events:
    print(event.created, event.user_id, event.parameters, event.status)
```

Every filter is optional and they combine; `status` is on each entry because an audit that kept only
the successes would be the wrong half — a refused delete is more interesting than a granted one.

**A read is confined to the caller's own account**, always, whatever the request says. An audit one
account could read of another would hand over the shape of somebody else's installation — which
buckets they keep, who works there, what they do — through the one module built to be read by people
looking for exactly that.

**`total` on a listing is capped, not exact.** An exact total means reading an index entry per
matching event, and on a trail of tens of millions that is seconds of database time spent beside a
page of fifty — paid again on every page somebody turns. So the server stops counting at
`LIST_TOTAL_LIMIT`, and `total_exact` is what makes the capped answer honest rather than wrong:
false means "at least this many", which is all a pager needs in order to know there is a next page.
`count_events` is the real number, for when it is the answer rather than a scrollbar.

`purge_events(older_than_days)` needs a window and refuses a non-positive one here before the round
trip, because a purge with no window would remove the whole trail. Unlike the reads it is *not*
confined to one account — the server prunes by age across the installation — and the purge is itself
recorded, its entry landing in the trail it just pruned.

## What EDS covers

`session.eds()` returns the domain name client.

| Method | Action |
| --- | --- |
| `create_zone`, `get_zone`, `list_zones`, `update_zone`, `delete_zone` | the domains EDS answers for |
| `put_record`, `update_record`, `delete_record`, `list_records` | the records in them |
| `get_answer` | what the name server would say, without a DNS client |
| `metrics` | EDS's own metrics |
| `call(action, payload)` | anything the server gained that this SDK has not wrapped yet |

**EDS is two servers in one process, and only one of them is this client.** The Unix socket every
module has is what `session.eds()` talks to: zones and records are managed with the usual
credentials and grants. The other is a DNS server on a UDP and a TCP port, which answers *anybody*
who asks — DNS carries no credentials — from these zones, from the names euclid gives what it runs,
and by forwarding everything else upstream for the networks allowed to recurse.

That split decides two things worth knowing up front. A grant can stop somebody *changing* a zone
and cannot stop anybody *resolving* a name in it. And `get_answer` is deliberately not
resource-checked: it gives exactly what the DNS port gives, and the DNS port gives it to everyone.

```python
from euclid.dto.eds import A, CNAME, MX
from euclid.modules.eds import ZONE_APEX

eds.create_zone("example.com", description="the public zone")

eds.put_record("example.com", "www", A, ["10.0.0.1", "10.0.0.2"])
eds.put_record("example.com", ZONE_APEX, MX, ["10 mail.example.com"])
eds.put_record("example.com", "shop", CNAME, ["www.example.com"])

answer = eds.get_answer("www.example.com")
answer.is_answered, [r.value for r in answer.answers]
```

**`put_record` replaces rather than adds.** A record *set* — every value at one name for one type —
is what DNS actually stores, so three A records at one name are one call with three values, and a
later call with one value leaves one, not four. `update_record` is the one that adds and removes
values — removals first, so one call swaps an address for another, and each value to remove has to
be there, since a typo that removed nothing would leave the address being served.
`delete_record` removes the whole set. `update_zone` changes a zone's TTL and description and
nothing else; its TTL is 1 or more there, because 0 means "the default" only on a create.

A **CNAME is the only record at its name** (RFC 1034 §3.6.2) — it says "this name is that other
one", which nothing else at the name could then be about. So a CNAME beside other records, other
records beside a CNAME, and a CNAME at the apex (which holds the zone's SOA and NS) are all HTTP
409. Giving a CNAME more than one value raises `ValueError` here first.

Names are normalised: lower case, no trailing dot. An owner name can be `ZONE_APEX`, the empty
string, a bare label like `www`, or the whole name — all four mean something unambiguous and all
read back as the whole name. A name outside the zone is refused rather than silently rehomed, and a
`list_records` filtered by one is a 400 rather than an empty page, since empty would read as "no
such record" for a question about another zone.

**Two refusals that look like bugs and are not.** A zone of another account answers 404, exactly as
one that does not exist — the caller may not touch it either way, and "it exists, but not for you"
would say who else is using the installation. And a zone name already served anywhere in the
installation is a 409 even from a different account, because a name can be authoritative in one
zone only; it is one of the few things in euclid that is not scoped to an account. Zones inside the
domain euclid gives the things it runs are refused too: those names are made rather than stored, so
a zone there would either hide them or be hidden by them depending on which was more specific.

`get_answer` resolves over the catalogue the DNS side serves, not the database — which is the point,
since it shows what a record *does* rather than what was stored. It also means **a write is not
instantly visible everywhere**: a record written here is answered within a moment on this instance
and within `euclid.modules.eds.refresh-seconds` on any other, so a test that writes a record and
immediately expects another instance to resolve it will flake. `authoritative` false with
`rcode` `REFUSED` means no zone here covers the name at all — what the DNS port would forward
upstream, reported rather than guessed at.

## Writing a module of your own

`euclid.ModuleClient` is what the three above are built on: it knows euclid's request shape, the
session's credentials and how to turn a refusal into a `EuclidServiceError`, and nothing else. A
module this SDK has not wrapped needs a target and its actions:

```python
from euclid import ModuleClient

class Ees(ModuleClient):
    target = "ees"

    def list_rules(self, prefix=""):
        return self.call("list-rules", {"prefix": prefix})

Ees(session).list_rules()
```

Set `byte_actions` on the subclass for any action of that module whose body is raw bytes rather than
JSON; `_post_bytes` sends one, and those actions then authenticate the way ESM's and EKM's do.

## Development

```bash
pip install -e ".[dev]"
pytest
```

The suite runs against a fake euclid gateway (`tests/fake_gateway.py`) that authenticates requests
with the same rules `Core::HttpActionServer::Authenticate` applies, so a client that signs one
thing and sends another fails there rather than in production. The SigV4 canonicalisation is
additionally pinned by AWS's own published test vectors, which is what makes this SDK, euclid's C++
and euclid-jdk agree rather than merely each agree with itself.

Behind that gateway sit two stand-ins that do the work rather than stub it. `tests/fake_storage.py`
assembles an upload's parts in part order and hands back the byte range a download asked for;
`tests/fake_queues.py` leases messages out with receipt handles and either honours a long poll or
declines it the way a server short of slots does. Both are deliberate: the part of a multipart
transfer a stubbed test cannot see is exactly the part that corrupts an object, and a queue whose
server always answers immediately cannot tell a client that abandons a long poll from one that
does not.

### Releasing

Every merge into `main` is a release; there is nothing to do by hand.
`.github/workflows/release.yml` runs the tests, works out the next version from the commits merged
since the last tag, writes it into `pyproject.toml` and `src/euclid/__init__.py`, commits
`chore(release): <version>`, tags `v<version>`, creates the GitHub release with the merged commits
as its notes, and starts `publish.yml` at the tag.

The version follows the conventional-commit prefix of what was merged:

| Merged | Release |
| --- | --- |
| `feat!:`, `fix(eam)!:`, or a `BREAKING CHANGE:` footer | major - minor while on 0.x |
| `feat:` | minor |
| anything else - `fix:`, `docs:`, `chore:`, no prefix | patch |

So a pull request's commit messages (or its title, when squash-merging) decide the number. Releases
run one at a time in merge order, so two merges close together get two consecutive versions.

`publish.yml` runs the tests again, checks the tag against the version in `pyproject.toml`, builds
the wheel and the sdist, checks them with `twine check --strict`, and uploads to PyPI. A `v*` tag
pushed by hand still publishes, and `workflow_dispatch` publishes whatever the chosen ref says.

Publishing uses PyPI's trusted publishing rather than an API token: PyPI verifies the workflow's
own OIDC identity, so there is no secret to rotate or leak. It has to be configured once, under the
project's *Publishing* settings on PyPI - owner `jensvogt`, repository `euclid-pdk`, workflow
`publish.yml`, environment `pypi` - and for a project that does not exist there yet, as a pending
publisher.

## Licence

Apache License 2.0.
