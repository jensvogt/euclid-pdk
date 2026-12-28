"""The shapes EAP sends back.

Parsed the same defensive way as every other module's. Field names are the server's, converted to
snake_case - and on this module they are worth reading twice, because a request and the response to
it call some of the same things by different names: an application is deployed from a ``bucket`` and
an ``artifact``, and comes back describing a :attr:`Application.bucket_ern` and an
:attr:`Application.artifact_key`. Names are what an operator has in hand; ERNs are what euclid
stores, and the server resolves the one into the other.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import _json

__all__ = ["Application", "Endpoint", "LogLevelResult", "Node", "NodeApplication",
           "ListNodesResult", "NodeStateResult", "RebalanceResult", "Platform",
           "EgressLimits", "EgressSite", "EgressSitesResult", "EgressSiteRemoved",
           "InfrastructureResult", "InfrastructureChange", "InfrastructureKept", "RestartResult",
           "JobRun", "JobRunsResult"]


@dataclass
class Endpoint:
    """One running instance of an application, and where it can be reached.

    A pool's instances are started and stopped as it grows and shrinks, and each is given a port of
    its own when it starts - so this is a snapshot rather than a setting.
    """

    instance_id: str = ""
    pid: int = 0
    http_port: int = 0

    @staticmethod
    def from_json(document: Any) -> "Endpoint":
        return Endpoint(_json.text(document, "instanceId"), _json.number(document, "pid"),
                        _json.number(document, "httpPort"))


@dataclass
class Application:
    """A deployed application: what euclid runs, as what, and how much of it.

    ``desired_state`` is what somebody asked for - see
    :meth:`~euclid.modules.eap.EuclidEap.start_application` - and ``state`` is what is actually
    running, which is ``RUNNING`` exactly when at least one instance answers. The two differing is
    the ordinary picture of an application starting up, and the lasting picture of one that cannot.

    ``user_id`` is the identity the application runs as. Unless one was named at deployment it is a
    technical principal euclid made for it - no password, no login, one access key - so that nothing
    an application leaks is a person's credential.
    """

    application_id: str = ""
    ern: str = ""
    account_id: str = ""
    region: str = ""
    #: The namespace this application was deployed into, and the one its queue, topic and bucket
    #: names are resolved in. Part of what identifies it: an ``application_id`` is unique within
    #: an account and a namespace, so the ID alone does not say which application this is.
    namespace: str = ""
    #: What the process, its socket and its log channel are named after.
    #:
    #: None of those has an account or a namespace to live in, so they cannot be keyed by an
    #: application ID that two namespaces may each have. Issued once when the application is created
    #: and never touched afterwards - deriving it from the account, namespace and ID instead would
    #: make it change whenever those did, and moving an application would orphan its processes.
    runtime_name: str = ""
    #: ``JAVA``, ``JAVA21``, ``JAVA25``, ``PYTHON``, ``NODEJS`` or ``BINARY`` - see
    #: :mod:`euclid.modules.eap`.
    runtime: str = ""
    #: The bucket the artifact was deployed from, as an ERN. Deployed by name.
    bucket_ern: str = ""
    #: The object key of the artifact within that bucket.
    artifact_key: str = ""
    version: str = ""
    #: ESM's checksum of the artifact - the same hash the manager compares the copy on the host
    #: against, and the one a redeploy has to differ from.
    md5_sum: str = ""
    command: str = ""
    arguments: list[str] = field(default_factory=list)
    environment: dict[str, str] = field(default_factory=dict)
    #: The ERNs of the buckets and queues this application was granted, resolved from the names it
    #: was deployed with.
    resources: list[str] = field(default_factory=list)
    user_id: str = ""
    #: The level this application logs at, or empty when it is under the configured default.
    log_level: str = ""
    min_instances: int = 0
    max_instances: int = 0
    ready_timeout_ms: int = 0
    #: How much memory an instance may use, in MiB; zero when it is not capped. Enforced with
    #: cgroups, so an instance that asks for more is killed rather than allowed to take the host
    #: down with it - see :meth:`~euclid.modules.eap.EuclidEap.set_application_limits`.
    memory_limit_mb: int = 0
    #: How many CPUs an instance may use, as a fraction - ``1.5`` is one and a half. Zero when
    #: uncapped. A cap here throttles rather than kills: an instance over it runs slowly.
    cpu_limit: float = 0.0
    #: :data:`~euclid.modules.eap.PROCESS` or :data:`~euclid.modules.eap.JOB` - what this
    #: application is, as opposed to what it is written in. A job is not restarted when it exits 0
    #: and is not autoscaled; a process is held at its instance count.
    type: str = ""
    #: The cron expression a job runs on, in UTC. Empty on a process, and on a job that runs only
    #: when it is started.
    schedule: str = ""
    #: When the schedule next fires, as an ISO 8601 timestamp.
    #:
    #: Empty rather than the epoch when there is no schedule: "no schedule" is stored as the epoch,
    #: and formatting that would read as a job fifty years overdue rather than one that is not
    #: scheduled at all.
    next_run_at: str = ""
    #: ``RUNNING`` or ``STOPPED``, as asked for.
    desired_state: str = ""
    #: ``RUNNING`` or ``STOPPED``, as observed.
    state: str = ""
    #: How many instances are running - the length of :attr:`endpoints`.
    instances: int = 0
    endpoints: list[Endpoint] = field(default_factory=list)
    created: str = ""
    modified: str = ""
    #: The artifact's size in bytes as deployed; zero for one deployed before this was recorded.
    artifact_size: int = 0

    @staticmethod
    def from_json(document: Any) -> "Application":
        environment = document.get("environment") if isinstance(document, dict) else None
        return Application(
            _json.text(document, "applicationId"), _json.text(document, "ern"),
            _json.text(document, "accountId"), _json.text(document, "region"),
            _json.text(document, "namespace"), _json.text(document, "runtimeName"),
            _json.text(document, "runtime"), _json.text(document, "bucketErn"),
            _json.text(document, "artifactKey"), _json.text(document, "version"),
            _json.text(document, "md5Sum"), _json.text(document, "command"),
            _json.strings(document, "arguments"),
            {name: value for name, value in environment.items() if isinstance(value, str)}
            if isinstance(environment, dict) else {},
            _json.strings(document, "resources"), _json.text(document, "userId"),
            _json.text(document, "logLevel"), _json.number(document, "minInstances"),
            _json.number(document, "maxInstances"), _json.number(document, "readyTimeoutMs"),
            _json.number(document, "memoryLimitMb"), _json.real(document, "cpuLimit"),
            _json.text(document, "type"), _json.text(document, "schedule"),
            _json.text(document, "nextRunAt"),
            _json.text(document, "desiredState"), _json.text(document, "state"),
            _json.number(document, "instances"),
            [Endpoint.from_json(e) for e in _json.documents(document, "endpoints")],
            _json.text(document, "created"), _json.text(document, "modified"),
            _json.number(document, "artifactSize"))

    @property
    def is_running(self) -> bool:
        """Whether anything is actually answering, which is not the same as having been started."""
        return self.state == "RUNNING"

    @property
    def is_job(self) -> bool:
        """Whether this runs once and finishes rather than staying up.

        Worth asking before reading :attr:`state`: a job that has finished is ``STOPPED``, which on
        a process would mean something had gone wrong and on a job means it did its work.
        """
        return self.type == "JOB"

    @property
    def is_scheduled(self) -> bool:
        """Whether this job runs on a schedule as well as on demand."""
        return bool(self.schedule)


@dataclass
class RestartResult:
    """What a restart request came to.

    ``restarting`` says the request was recorded, not that anything has happened: the manager stops
    and starts the instances on its next reconcile. ``instances`` is what was running when the
    request was answered, so it is the size of the pool about to be cycled rather than the one that
    came back.
    """

    application_id: str = ""
    restarting: bool = False
    instances: int = 0

    @staticmethod
    def from_json(document: Any) -> "RestartResult":
        return RestartResult(_json.text(document, "applicationId"), _json.flag(document, "restarting"),
                             _json.number(document, "instances"))


@dataclass
class InfrastructureChange:
    """One existing object a declaration brought into line, and what changed on it."""

    ern: str = ""
    #: The settings changed, as the server words them - ``visibility 30 -> 60``.
    changes: list[str] = field(default_factory=list)

    @staticmethod
    def from_json(document: Any) -> "InfrastructureChange":
        return InfrastructureChange(_json.text(document, "ern"), _json.strings(document, "changes"))


@dataclass
class InfrastructureKept:
    """An object a declaration no longer names and that was nevertheless kept, and why."""

    ern: str = ""
    #: ``no longer declared, but`` what it still holds, or that pruning was off.
    reason: str = ""

    @staticmethod
    def from_json(document: Any) -> "InfrastructureKept":
        return InfrastructureKept(_json.text(document, "ern"), _json.text(document, "reason"))


@dataclass
class InfrastructureResult:
    """What applying an infrastructure declaration came to, or would - see ``dry_run``.

    One shape for an application's declaration and a platform's: ``application_id`` is set for the
    first and ``platform`` for the second.

    ``declared`` false means the application has no declaration stored - not that applying one
    failed. Nothing was created, deleted or granted, and the lists are empty; an application that
    provisions its resources by hand reads this way every time and is not in error.

    ``created`` is what did not exist; ``adopted`` what existed untagged and is now this owner's;
    ``updated`` what existed and had a setting the declaration names brought into line. A setting
    the declaration leaves out is left alone.

    ``deleted`` is the half worth reading before trusting a declaration: an object this owner made
    and the declaration no longer names is removed - but **only when empty**. One that still holds
    something - a queue's messages, a bucket's objects, a topic's subscriptions - is in ``kept``
    with the reason, and stays owned so the next apply offers it again. A line removed from a file
    is not a decision to destroy what is in the queue.

    ``granted`` and ``revoked`` name roles rather than permissions, and are made to match the
    declaration rather than replaced: what it asks for and already has is left alone, so a re-apply
    that changes nothing reports nothing, and a grant an operator made by hand survives.
    """

    application_id: str = ""
    declared: bool = False
    created: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    granted: list[str] = field(default_factory=list)
    revoked: list[str] = field(default_factory=list)
    #: Whether this is a plan - nothing was written - rather than what was done.
    dry_run: bool = False
    adopted: list[str] = field(default_factory=list)
    updated: list[InfrastructureChange] = field(default_factory=list)
    kept: list[InfrastructureKept] = field(default_factory=list)
    #: The platform declaration this was, for :meth:`~euclid.modules.eap.EuclidEap.apply_platform`.
    platform: str = ""

    @property
    def changed(self) -> bool:
        """Whether there was - or, for a plan, would be - anything to do."""
        return bool(self.created or self.adopted or self.updated or self.deleted
                    or self.granted or self.revoked)

    @staticmethod
    def from_json(document: Any) -> "InfrastructureResult":
        return InfrastructureResult(_json.text(document, "applicationId"), _json.flag(document, "declared"),
                                    _json.strings(document, "created"), _json.strings(document, "deleted"),
                                    _json.strings(document, "granted"), _json.strings(document, "revoked"),
                                    _json.flag(document, "dryRun"), _json.strings(document, "adopted"),
                                    [InfrastructureChange.from_json(u) for u in _json.documents(document, "updated")],
                                    [InfrastructureKept.from_json(k) for k in _json.documents(document, "kept")],
                                    _json.text(document, "platform"))


@dataclass
class LogLevelResult:
    """What an application logs at now, and the channel it logs on.

    ``log_level`` empty means the level was taken back rather than changed: the application is under
    whatever the installation's logging configuration says again.
    """

    application_id: str = ""
    log_level: str = ""
    channel: str = ""

    @staticmethod
    def from_json(document: Any) -> "LogLevelResult":
        return LogLevelResult(_json.text(document, "applicationId"), _json.text(document, "logLevel"),
                              _json.text(document, "channel"))


@dataclass
class NodeApplication:
    """What one node holds of one application's pool.

    Two counts rather than one, because they come apart and the gap is the thing worth seeing: a
    node holding four slots and running none is a node whose instances will not start, and a single
    number cannot say so.
    """

    application_id: str = ""
    #: What the processes on this node are actually named after - see :attr:`Application.runtime_name`.
    runtime_name: str = ""
    namespace: str = ""
    runtime: str = ""
    #: Slots of this application's pool placed on this node.
    instances: int = 0
    #: How many of those are serving.
    running: int = 0

    @staticmethod
    def from_json(document: Any) -> "NodeApplication":
        return NodeApplication(
            _json.text(document, "applicationId"), _json.text(document, "runtimeName"),
            _json.text(document, "namespace"), _json.text(document, "runtime"),
            _json.number(document, "instances"), _json.number(document, "running"))


@dataclass
class Node:
    """A host that has registered itself as somewhere euclid may place application instances.

    A node is not configured; it registers, renews, and is forgotten when it stops renewing. So
    ``live`` is the field that matters: it says the node's lease has not expired, which is as close
    to "is it there" as anything here gets. A node row that is not live is the record of a host that
    has gone away rather than an error.

    ``drained`` is the deliberate half of the same question - see
    :meth:`~euclid.modules.eap.EuclidEap.drain_node`. A drained node is still live and still running
    what it has; it simply takes nothing new.

    ``applications`` is only ever filled in by :meth:`~euclid.modules.eap.EuclidEap.get_node`. A
    listing leaves it empty, because what a node is running is a question asked one node at a time
    and answering it for every node would cost a pass over every pool.
    """

    name: str = ""
    address: str = ""
    #: The principal that registered this name, which is what stops another re-registering under it
    #: and being handed this node's assignments and credentials.
    principal: str = ""
    labels: dict[str, str] = field(default_factory=dict)
    cpu_count: int = 0
    version: str = ""
    os: str = ""
    arch: str = ""
    #: Taking nothing new, by request rather than by failure.
    drained: bool = False
    #: Whether the registration lease is still current.
    live: bool = False
    last_seen: str = ""
    #: What this node holds of each application - :meth:`get_node` only.
    applications: list[NodeApplication] = field(default_factory=list)

    @staticmethod
    def from_json(document: Any) -> "Node":
        return Node(
            _json.text(document, "name"), _json.text(document, "address"),
            _json.text(document, "principal"), _json.string_map(document, "labels"),
            _json.number(document, "cpuCount"), _json.text(document, "version"),
            _json.text(document, "os"), _json.text(document, "arch"),
            _json.flag(document, "drained"), _json.flag(document, "live"),
            _json.text(document, "lastSeen"),
            [NodeApplication.from_json(a) for a in _json.documents(document, "applications")])

    @property
    def is_available(self) -> bool:
        """Whether this node would be placed on: its lease is current and it is not draining."""
        return self.live and not self.drained


@dataclass
class ListNodesResult:
    """Every node registered in the account, and how many that was.

    Not paged, unlike the other listings in this SDK - the server answers with all of them, because
    the number of hosts an installation runs on is small and a node nobody can see is a node nobody
    places on deliberately.
    """

    nodes: list[Node] = field(default_factory=list)
    total: int = 0

    @staticmethod
    def from_json(document: Any) -> "ListNodesResult":
        return ListNodesResult([Node.from_json(n) for n in _json.documents(document, "nodes")],
                               _json.number(document, "total"))


@dataclass
class NodeStateResult:
    """What a node is called and what was just done to it.

    One shape for draining and for deleting: ``drained`` is what a drain answers with, ``deleted``
    what a removal does, and each reads false in the other's answer because that is the field the
    server did not send.
    """

    node: str = ""
    drained: bool = False
    deleted: bool = False

    @staticmethod
    def from_json(document: Any) -> "NodeStateResult":
        return NodeStateResult(_json.text(document, "node"), _json.flag(document, "drained"),
                               _json.flag(document, "deleted"))


@dataclass
class RebalanceResult:
    """What a rebalance request came to.

    ``rebalancing`` says the request was recorded, not that anything has moved: the manager places
    the instances again on its next reconcile. ``instances`` is the size of the pool about to be
    moved rather than what has been.
    """

    application_id: str = ""
    rebalancing: bool = False
    instances: int = 0

    @staticmethod
    def from_json(document: Any) -> "RebalanceResult":
        return RebalanceResult(_json.text(document, "applicationId"),
                               _json.flag(document, "rebalancing"),
                               _json.number(document, "instances"))


@dataclass
class Platform:
    """A stored infrastructure declaration covering a whole namespace, and what it owns.

    Where an application's declaration says what that application needs, a platform's says what the
    namespace has - the queues, topics and buckets several applications share. ``owns`` is the ERNs
    the declaration is answerable for, which is what a later apply compares against: a resource it
    owns and no longer names is removed.

    ``declaration`` is the document as stored, parsed. It is ``None`` when the stored text could
    not be read back, which is a stored declaration that would not apply rather than an empty one.
    """

    name: str = ""
    namespace: str = ""
    owns: list[str] = field(default_factory=list)
    declaration: Any = None
    modified: str = ""

    @staticmethod
    def from_json(document: Any) -> "Platform":
        held = document.get("declaration") if isinstance(document, dict) else None
        return Platform(_json.text(document, "name"), _json.text(document, "namespace"),
                        _json.strings(document, "owns"), held,
                        _json.text(document, "modified"))


@dataclass
class EgressLimits:
    """How fast an application may call out to one site.

    Three numbers because they bound different things: ``requests_per_second`` is the sustained
    rate, ``burst`` how far above it a short spike may go, and ``concurrent`` how many calls may be
    in flight at once. A slow site needs the last one even when the rate is modest.

    Zero at any of the three means that aspect is not bounded.
    """

    requests_per_second: int = 0
    burst: int = 0
    concurrent: int = 0

    @staticmethod
    def from_json(document: Any) -> "EgressLimits":
        return EgressLimits(_json.number(document, "requestsPerSecond"),
                            _json.number(document, "burst"),
                            _json.number(document, "concurrent"))


@dataclass
class EgressSite:
    """One site an application calls out to, and the limits it is held to there.

    ``limits_set`` is what separates a site with limits of its own from one running under the
    default: the numbers read the same either way, and only this says whether anybody chose them.
    """

    application_id: str = ""
    #: A host name, or ``*`` for every site the application calls.
    site: str = ""
    limits: EgressLimits = field(default_factory=EgressLimits)
    #: Whether a limit was set for this site rather than inherited.
    limits_set: bool = False

    @staticmethod
    def from_json(document: Any) -> "EgressSite":
        held = document.get("limits") if isinstance(document, dict) else None
        return EgressSite(_json.text(document, "applicationId"), _json.text(document, "site"),
                          EgressLimits.from_json(held), _json.flag(document, "limitsSet"))


@dataclass
class EgressSitesResult:
    """The sites applications call out to, and what an unlimited one is held to.

    ``default_limits`` is why this is a result rather than a bare list: a site whose
    :attr:`EgressSite.limits_set` is false reads back the default's numbers, and only this says
    what they are installation-wide. Change the default and every such site moves with it.
    """

    default_limits: EgressLimits = field(default_factory=EgressLimits)
    sites: list[EgressSite] = field(default_factory=list)

    @staticmethod
    def from_json(document: Any) -> "EgressSitesResult":
        held = document.get("defaultLimits") if isinstance(document, dict) else None
        return EgressSitesResult(EgressLimits.from_json(held),
                                 [EgressSite.from_json(s) for s in _json.documents(document, "sites")])


@dataclass
class EgressSiteRemoved:
    """A site an application is no longer tracked against."""

    application_id: str = ""
    site: str = ""
    removed: bool = False

    @staticmethod
    def from_json(document: Any) -> "EgressSiteRemoved":
        return EgressSiteRemoved(_json.text(document, "applicationId"), _json.text(document, "site"),
                                 _json.flag(document, "removed"))


@dataclass
class JobRun:
    """One process of a job, from its start to its end.

    A process rather than a firing of the schedule: a job that fails is started again in the same
    slot, and each attempt is a run of its own sharing the ``instance_id``. ``run_id`` is the only
    field that names one run.
    """

    run_id: str = ""
    instance_id: str = ""
    node: str = ""
    host: str = ""
    #: The process ID on that node; -1 when the worker did not say.
    pid: int = 0
    #: ``RUNNING``, then ``COMPLETED``, ``CRASHED``, ``OOM_KILLED``, ``STOPPED``, or ``LOST`` when
    #: its end was never reported.
    state: str = ""
    started_at: str = ""
    #: Empty while it is still running.
    ended_at: str = ""
    #: How long it took - or, while it runs, how long it has been running.
    elapsed_ms: int = 0
    #: How it ended in the worker's words, such as ``exit code 0``.
    exit: str = ""

    @staticmethod
    def from_json(document: Any) -> "JobRun":
        return JobRun(
            _json.text(document, "runId"), _json.text(document, "instanceId"),
            _json.text(document, "node"), _json.text(document, "host"), _json.number(document, "pid"),
            _json.text(document, "state"), _json.text(document, "startedAt"),
            _json.text(document, "endedAt"), _json.number(document, "elapsedMs"),
            _json.text(document, "exit"))

    @property
    def is_running(self) -> bool:
        return self.state == "RUNNING"


@dataclass
class JobRunsResult:
    """One page of a job's runs, newest first, and how many are on record.

    ``type`` tells an empty history apart: a ``PROCESS`` keeps none, a ``JOB`` has not run.
    """

    application_id: str = ""
    type: str = ""
    runs: list[JobRun] = field(default_factory=list)
    total: int = 0

    @staticmethod
    def from_json(document: Any) -> "JobRunsResult":
        return JobRunsResult(_json.text(document, "applicationId"), _json.text(document, "type"),
                             [JobRun.from_json(r) for r in _json.documents(document, "runs")],
                             _json.number(document, "total"))
