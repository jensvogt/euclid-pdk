"""EAP - euclid's application platform: what euclid runs, from what, and as whom.

One object, :class:`EuclidEap`, built from a session that has already logged in::

    eap = Euclid.for_server(url).login("jens", "secret").eap()

    eap.create_application("order-service", JAVA, bucket="artifacts",
                           artifact="order-service-1.4.0.jar", queues=["orders"])
    eap.start_application("order-service")

An application is deployed from an artifact already in a bucket - ESM puts it there, and EAP names
it. The deployment says which buckets and queues it may reach, and euclid grants those to the
identity it runs as: a technical principal it creates for the application unless one is named, with
no password, no login and one access key. Nothing an application leaks is then a person's credential.

Two names for the same things, and the asymmetry is the server's: a deployment names a ``bucket``
and an ``artifact``, and the application that comes back describes a ``bucket_ern`` and an
``artifact_key``. Likewise the ``buckets`` and ``queues`` it is granted come back resolved into
``resources``.

Every action here is administrator-only, server-side. :attr:`~euclid.EuclidSession.is_admin` says
whether the logged-in user is one, though the server enforces it regardless.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from ..dto.eap import (Application, EgressSite, EgressSiteRemoved, EgressSitesResult,
                       InfrastructureResult, JobRunsResult,
                       ListNodesResult, LogLevelResult, Node, NodeStateResult, Platform,
                       RebalanceResult, RestartResult)
from ..match import PREFIX, with_match
from .base import ModuleClient

__all__ = ["EuclidEap", "TARGET", "JAVA", "JAVA21", "JAVA25", "PYTHON", "NODEJS", "BINARY",
           "RUST", "PROCESS", "JOB", "EVERY_SITE", "DEFAULT_PLATFORM",
           "TRACE", "DEBUG", "INFO", "WARNING", "ERROR", "FATAL", "OFF",
           "DEFAULT_MIN_INSTANCES", "DEFAULT_MAX_INSTANCES", "DEFAULT_READY_TIMEOUT_MS"]

TARGET = "eap"

#: What an artifact is handed to. Matched exactly, in upper case, and anything else is refused with
#: What an application *is*, as opposed to what it is written in: something that stays up.
#:
#: Held at its instance count for as long as it is wanted, restarted when it exits, and autoscaled
#: between its bounds. The default, and what every application deployed before this setting existed
#: reads back as.
PROCESS = "PROCESS"

#: Something that runs once and finishes.
#:
#: Not restarted when it exits 0 - finishing is the point rather than a failure - and not autoscaled,
#: since there is no steady state to scale. A job with no ``schedule`` runs when it is started and
#: not otherwise; one with a schedule runs on it as well. See
#: :meth:`EuclidEap.create_application`.
JOB = "JOB"

#: HTTP 400 - :data:`JAVA21` is a runtime, ``java21`` and ``JAVA 21`` are typos.
#:
#: :data:`JAVA` is whichever java the host calls java, which is what every application deployed
#: before the versioned ones said. :data:`JAVA21` and :data:`JAVA25` name a version and are started
#: with the executable that host has configured for it - a jar built for 25 does not start on 21,
#: and leaving it to whichever java resolved first made the version an accident of the manager's
#: PATH.
JAVA = "JAVA"
JAVA21 = "JAVA21"
JAVA25 = "JAVA25"

#: A compiled Rust binary, started directly as :data:`BINARY` is - named separately so that a
#: listing can say what an application is rather than only that it is a binary.
RUST = "RUST"

#: What an egress limit means by "every site this application calls", rather than one host.
EVERY_SITE = "*"

#: The platform declaration a namespace has unless another is named - see
#: :meth:`EuclidEap.get_platform`.
DEFAULT_PLATFORM = "platform"
PYTHON = "PYTHON"
NODEJS = "NODEJS"
#: Anything already executable, which is where C++ and Rust applications land.
BINARY = "BINARY"

#: The levels :meth:`EuclidEap.set_log_level` accepts. An unrecognised one is refused rather than
#: defaulted: "warnign" quietly meaning "info" is an application logging more than somebody asked
#: for, and quietly meaning "off" is silence nobody asked for at all.
TRACE = "trace"
DEBUG = "debug"
INFO = "info"
WARNING = "warning"
ERROR = "error"
FATAL = "fatal"
OFF = "off"

#: What a pool is sized at unless the deployment says otherwise.
DEFAULT_MIN_INSTANCES = 1
DEFAULT_MAX_INSTANCES = 1

#: How long an instance has to become ready before the manager gives up on it, in milliseconds.
DEFAULT_READY_TIMEOUT_MS = 30000


def _pruning(payload: dict[str, Any], prune: bool) -> dict[str, Any]:
    """Says ``prune: false`` when that is what is meant, and nothing otherwise - pruning is the
    server's default, so the request that asks for nothing new is the one it always understood."""
    if not prune:
        payload["prune"] = False
    return payload


class EuclidEap(ModuleClient):
    """EAP's operations, on the credentials of the session that created it.

    Built by :meth:`euclid.EuclidSession.eap` rather than directly, so that it shares that
    session's identity, namespace and connection settings - and follows them as they change.
    """

    target = TARGET

    # -- deploying ---------------------------------------------------------------------------

    def create_application(self, application_id: str, runtime: str, bucket: str, artifact: str,
                           version: str = "", command: str = "", arguments: Iterable[str] = (),
                           environment: Mapping[str, str] | None = None,
                           buckets: Iterable[str] = (), queues: Iterable[str] = (), user: str = "",
                           min_instances: int = DEFAULT_MIN_INSTANCES,
                           max_instances: int = DEFAULT_MAX_INSTANCES,
                           ready_timeout_ms: int = DEFAULT_READY_TIMEOUT_MS,
                           type: str = "", schedule: str = "",
                           memory_limit_mb: int = 0, cpu_limit: float = 0.0) -> Application:
        """Deploys an application, stopped, and returns it as it was stored.

        Nothing runs yet: a new application's desired state is ``STOPPED``, so
        :meth:`start_application` is what puts it in service. Refused with HTTP 409 if the ID is
        taken, and with 404 if the bucket, the artifact, a named resource or a named user is not
        there - a deployment pointing at nothing would otherwise become an application that fails
        to start for a reason nobody can see.

        The application ID is unique within the account and the namespace it is deployed into,
        rather than across the installation: two namespaces may each deploy a "billing".

        :param runtime: :data:`JAVA`, :data:`JAVA21`, :data:`JAVA25`, :data:`PYTHON`,
            :data:`NODEJS`, :data:`RUST` or :data:`BINARY`.
        :param bucket: the name of the bucket holding the artifact - a name, not an ERN.
        :param artifact: the artifact's object key within that bucket.
        :param version: what to record as the deployed version. Left empty, the server reads it out
            of the artifact's name, and refuses the deployment if it cannot.
        :param command: what to run, when the runtime's own interpreter is not it. Empty means the
            runtime decides, resolved through PATH.
        :param arguments: what follows the command.
        :param environment: the environment the process is given.
        :param buckets: the buckets this application may reach, by name; euclid resolves them and
            grants them to the identity it runs as.
        :param queues: likewise for queues.
        :param user: an existing user to run as. Left empty, euclid creates a technical principal
            for the application - which is the better answer, and why this is not required.
        :param min_instances: the smallest the pool goes; at least 1.
        :param max_instances: the largest it goes; never below ``min_instances``.
        :param ready_timeout_ms: how long an instance has to become ready; at least 1000.
        :param type: :data:`PROCESS`, the default, for something that stays up, or :data:`JOB` for
            something that runs once and finishes. Left empty, the field is not sent at all and the
            server's own default - ``PROCESS`` - applies, so an older installation is not handed a
            field it has no meaning for.
        :param schedule: a cron expression a :data:`JOB` runs on, in UTC - ``"0 2 * * *"``, or one
            of the ``@daily`` shorthands. Only meaningful on a job.
        :param memory_limit_mb: MiB an instance may use; 0 leaves it uncapped. See
            :meth:`set_application_limits` for how the two caps differ in what they do when
            reached.
        :param cpu_limit: CPUs an instance may use, fractional; 0 leaves it uncapped.
        :raises ValueError: if a schedule is given without ``type=JOB``, which the server refuses
            anyway - a schedule on a process is a setting that would never fire.

        The server refuses a type it does not recognise rather than reading it as ``PROCESS``:
        ``"job"`` in the wrong case would otherwise deploy something that stays up forever, which
        is the opposite of what was asked for.
        """
        if schedule and type != JOB:
            raise ValueError(f"schedule is only valid on a {JOB}; pass type={JOB!r} as well")
        payload: dict[str, Any] = {
            "applicationId": application_id, "runtime": runtime, "bucket": bucket,
            "artifact": artifact, "version": version, "command": command,
            "arguments": list(arguments), "environment": dict(environment or {}),
            "buckets": list(buckets), "queues": list(queues), "user": user,
            "minInstances": min_instances, "maxInstances": max_instances,
            "readyTimeoutMs": ready_timeout_ms}
        # Left out entirely when not asked for, so that a server older than these fields is not
        # handed one, and the type it already defaults to is the one that applies.
        if type:
            payload["type"] = type
        if schedule:
            payload["schedule"] = schedule
        # Left out when uncapped, for the same reason as the two above: the server already defaults
        # both to nothing, and an installation older than cgroup limits should not be handed one.
        if memory_limit_mb:
            payload["memoryLimitMb"] = memory_limit_mb
        if cpu_limit:
            payload["cpuLimit"] = cpu_limit
        return self._application("create-application", payload)

    def update_application(self, application_id: str, runtime: str | None = None,
                           artifact: str | None = None, version: str | None = None,
                           command: str | None = None, arguments: Iterable[str] | None = None,
                           environment: Mapping[str, str] | None = None,
                           buckets: Iterable[str] | None = None, queues: Iterable[str] | None = None,
                           min_instances: int | None = None, max_instances: int | None = None,
                           ready_timeout_ms: int | None = None,
                           namespace: str | None = None,
                           type: str | None = None,
                           schedule: str | None = None,
                           memory_limit_mb: int | None = None,
                           cpu_limit: float | None = None) -> Application:
        """Changes a deployed application. Only what this names changes.

        The distinction the server draws is between a field being sent and not being sent, rather
        than between its values - so leaving ``command`` as None leaves the stored command alone,
        while passing ``""`` clears it and hands the artifact back to the runtime's own interpreter.

        ``buckets`` and ``queues`` are re-resolved together whenever either is named, so naming one
        and not the other revokes what the other used to grant. Pass both, or neither.

        Naming a ``namespace`` is a move rather than a field change: the namespace is part of what
        identifies an application, and it is where the buckets and queues it may reach are resolved.
        So the resources are re-resolved in the namespace it is moving *to*, and the move is refused
        with HTTP 409 if an application of this ID already lives there.

        Changing the artifact is a change of what will run next; :meth:`redeploy_application` is
        what a new build of the same application usually wants.

        ``type`` turns a process into a job or back. ``schedule`` is sent even when empty, because
        there an empty one is the instruction to *unschedule* - which is how a job goes back to
        running only when it is started. That is the difference from :meth:`create_application`,
        where an empty schedule means "nothing to say".
        """
        payload: dict[str, Any] = {"applicationId": application_id}
        if runtime is not None:
            payload["runtime"] = runtime
        if artifact is not None:
            payload["artifact"] = artifact
        if version is not None:
            payload["version"] = version
        if command is not None:
            payload["command"] = command
        if arguments is not None:
            payload["arguments"] = list(arguments)
        if environment is not None:
            payload["environment"] = dict(environment)
        if buckets is not None:
            payload["buckets"] = list(buckets)
        if queues is not None:
            payload["queues"] = list(queues)
        if min_instances is not None:
            payload["minInstances"] = min_instances
        if max_instances is not None:
            payload["maxInstances"] = max_instances
        if ready_timeout_ms is not None:
            payload["readyTimeoutMs"] = ready_timeout_ms
        if namespace is not None:
            payload["namespace"] = namespace
        if type is not None:
            payload["type"] = type
        if schedule is not None:
            payload["schedule"] = schedule
        if memory_limit_mb is not None:
            payload["memoryLimitMb"] = memory_limit_mb
        if cpu_limit is not None:
            payload["cpuLimit"] = cpu_limit
        return self._application("update-application", payload)

    def copy_application(self, application_id: str, target_namespace: str,
                         target_application_id: str | None = None) -> Application:
        """Defines the same application again in another namespace, leaving the original running.

        The sibling of moving one with ``update_application(namespace=...)``, and the difference is
        the point: a move takes the definition with it, so what ran in the old namespace stops
        running there. A copy is how a build is promoted - development to integration, integration
        to production - while the namespace it came from goes on serving.

        The copy runs the same artifact, down to the checksum, so it is the same bytes rather than
        a rebuild that happens to share a version. It is given its own runtime name and its own
        technical principal with its own access key, both being installation-wide and unshareable,
        so revoking the copy's credentials leaves the original running. An application told to run
        as a named user keeps that user.

        What it may reach is re-resolved rather than copied: a bucket or queue ERN carries the
        namespace it was resolved in, so copying the list would point the new application at the
        old namespace's data. The same names are looked up in the target namespace, and one with no
        counterpart there fails the copy with HTTP 404 rather than quietly leaving the application
        with less access than the original.

        The copy is created stopped whatever the original is doing - a copy that started itself
        would put a second consumer on the target namespace's queues the moment this returned.

        :param application_id: the application to copy, in the namespace this session works in
        :param target_namespace: the namespace to copy it into; it has to exist already
        :param target_application_id: the name the copy is defined under, or None for the
            original's. Naming it is how an application is copied beside itself in one namespace.
        """
        payload: dict[str, Any] = {"applicationId": application_id,
                                   "targetNamespace": target_namespace}
        if target_application_id is not None:
            payload["targetApplicationId"] = target_application_id
        return self._application("copy-application", payload)

    def scale_application(self, application_id: str, min_instances: int | None = None,
                          max_instances: int | None = None) -> Application:
        """Changes how many instances an application runs, without restarting the ones it has.

        :meth:`update_application` can set the same two fields, but it writes the whole definition
        and stamps the modification date - and the manager restarts a pool whose application
        changed since it started it. Scaling that way stops every running instance and starts it
        again, which is the opposite of what asking for capacity means and worst at the moment it
        is asked for.

        What is set is the range the autoscaler works within, not a count: the manager scales
        toward it on its next reconcile, adding instances one at a time and stopping idle ones as
        the load allows. Nothing is started or stopped by this call. Passing the same number for
        both pins the pool at that size and leaves the autoscaler nothing to decide.

        A bound left as None is left as it stands, so a ceiling can be raised without touching the
        floor. The two are checked against each other as they *will* stand rather than as they are,
        so raising only the floor is refused with HTTP 400 when it would pass the stored ceiling. A
        floor of zero is refused for its own reason: an application desired RUNNING with no
        instances reads everywhere as a pool that failed to start, and :meth:`stop_application` is
        how one is taken out of service.

        :param application_id: the application to scale
        :param min_instances: smallest number of instances to keep running, or None to leave it
        :param max_instances: largest number the autoscaler may run, or None to leave it
        """
        payload: dict[str, Any] = {"applicationId": application_id}
        if min_instances is not None:
            payload["minInstances"] = min_instances
        if max_instances is not None:
            payload["maxInstances"] = max_instances
        return self._application("scale-application", payload)

    def redeploy_application(self, application_id: str, artifact: str = "",
                             version: str = "") -> Application:
        """Points an application at a new build of itself.

        The artifact defaults to the one already deployed - which is what a rebuilt artifact stored
        under the same key wants - and the version to whatever the artifact's name says. A redeploy
        that would change neither the version nor the checksum is refused with HTTP 409: it would
        restart the instances for nothing, and usually means the new artifact never reached the
        bucket.
        """
        payload: dict[str, Any] = {"applicationId": application_id}
        if artifact:
            payload["artifact"] = artifact
        if version:
            payload["version"] = version
        return self._application("redeploy-application", payload)

    def delete_application(self, application_id: str) -> None:
        """Removes an application. Stop it first - this does not."""
        self._call("delete-application", {"applicationId": application_id})

    # -- running -----------------------------------------------------------------------------

    def start_application(self, application_id: str) -> Application:
        """Asks for an application to run, and returns it as it stands.

        Asking is all this does: the desired state changes here and the manager acts on it, so the
        application in the answer is usually still ``STOPPED`` - it says what was asked for, not
        what has happened yet.
        """
        return self._application("start-application", {"applicationId": application_id})

    def stop_application(self, application_id: str) -> Application:
        """Asks for an application to stop, and returns it as it stands."""
        return self._application("stop-application", {"applicationId": application_id})

    def restart_application(self, application_id: str) -> RestartResult:
        """Asks for a running application's instances to be started again.

        The manager stops the whole pool on its next reconcile and starts it straight back up from
        the current definition - the same thing it does after a redeploy, with nothing new to pick
        up. The artifact, the environment and the credentials all come back as they were, so this
        is for an instance that has to do its startup again rather than a way to deploy anything.

        Deliberately not :meth:`stop_application` followed by :meth:`start_application`: between
        those two the desired state is ``STOPPED``, so a caller that fails in between leaves the
        application down. Here it stays ``RUNNING`` throughout, and one that is already stopped is
        refused with HTTP 400 rather than started.
        """
        return RestartResult.from_json(self._call("restart-application", {"applicationId": application_id}))

    # -- infrastructure ----------------------------------------------------------------------

    def apply_infrastructure(self, application_id: str, prune: bool = True) -> InfrastructureResult:
        """Makes the installation match the application's own infrastructure declaration.

        The declaration is a file the application has already stored beside its artifact -
        ``<application_id>.euclid.json`` in the bucket it deploys from - naming the queues, topics
        and buckets it owns and the ones belonging to others that it uses. This applies it:
        creates what is missing with the settings the file names, brings what exists into line,
        adopts an untagged object of the right name, makes its access grants exactly the ones it
        asks for, and removes what it owned and no longer declares - **when that is empty**. See
        :class:`~euclid.dto.eap.InfrastructureResult` for how each of those is reported.

        Applying is idempotent and changes nothing about the running instances - the modification
        date is deliberately not stamped, so the manager does not read it as a new revision and
        cycle the pool. It happens on its own whenever the application is created, updated or
        redeployed; this is for reconciling without a deploy.

        :param prune: ``False`` keeps everything no longer declared, even what is empty; each is
            then in ``kept`` and stays owned.

        An application with no declaration stored is answered rather than refused, with
        :attr:`InfrastructureResult.declared` false. A declaration that cannot be applied is an
        error: one that names a resource belonging to another application, or uses one that does
        not exist, raises with HTTP 400 rather than being partly applied.
        """
        return InfrastructureResult.from_json(
            self._call("apply-infrastructure", _pruning({"applicationId": application_id}, prune)))

    def list_applications(self, prefix: str = "", match_type: str = PREFIX,
                          type: str = "") -> list[Application]:
        """The applications whose ID matches; an empty ``prefix`` lists them all.

        :param match_type: how ``prefix`` is matched - :data:`~euclid.match.PREFIX`,
            :data:`~euclid.match.ENDS_WITH`, :data:`~euclid.match.CONTAINS` or
            :data:`~euclid.match.REGEX`. See :mod:`euclid.match`.
        :param type: only :data:`PROCESS` or only :data:`JOB` applications; empty for both.
        """
        payload = with_match({"prefix": prefix}, match_type)
        if type:
            payload["type"] = type
        applications = self._call("list-applications", payload).get("applications")
        return [Application.from_json(a) for a in applications] if isinstance(applications, list) else []

    def get_application(self, application_id: str) -> Application:
        """One application, by its ID, with the instances that are answering for it."""
        return self._application("get-application", {"applicationId": application_id})

    def list_job_runs(self, application_id: str, page_size: int = 50, page_index: int = 0) -> JobRunsResult:
        """When a job ran, how long it took and how it ended, newest first.

        Runs are kept for the installation's retention period, 90 days unless configured
        otherwise, and go with the application when it is deleted.

        :param page_size: runs per page; 0 for every one on record.
        """
        return JobRunsResult.from_json(self._call("list-job-runs", {
            "applicationId": application_id, "pageSize": page_size, "pageIndex": page_index}))

    def delete_job_run(self, application_id: str, run_id: str) -> None:
        """Removes one run from a job's history. One still running is refused with HTTP 409.

        :param run_id: the run's own :attr:`~euclid.dto.eap.JobRun.run_id`, not its instance's.
        """
        self._call("delete-job-run", {"applicationId": application_id, "runId": run_id})

    def clear_job_history(self, application_id: str) -> int:
        """Removes every run of a job that has ended, and says how many. One still running stays."""
        return self._number("clear-job-history", {"applicationId": application_id}, "removed")

    def plan_infrastructure(self, application_id: str, declaration: Mapping[str, Any] | None = None,
                            prune: bool = True) -> InfrastructureResult:
        """Says what :meth:`apply_infrastructure` would do, without doing any of it.

        The same answer, from the same comparison, with nothing written and ``dry_run`` set - so
        ``deleted`` and ``kept`` are the halves to read here. Seeing those before the apply rather
        than after is the whole point.

        An action of its own rather than a flag on the apply: an EAP that predates dry runs would
        ignore a flag it did not know and apply for real, removals included, where an action it does
        not know it refuses.

        :param declaration: a declaration to plan with instead of the stored one - what
            ``euclid-cli eap apply --dry-run`` does with a folder before storing it. The merged
            document, as a mapping; reading and merging an ``euclid/`` folder is the CLI's. It has to
            name this application or none, and is refused with HTTP 400 otherwise. There is no
            counterpart on the apply: one applied without being stored would be undone by the next
            deploy, which applies the stored one.
        :param prune: as for :meth:`apply_infrastructure`.
        """
        payload = _pruning({"applicationId": application_id}, prune)
        if declaration is not None:
            payload["declaration"] = dict(declaration)
        return InfrastructureResult.from_json(self._call("plan-infrastructure", payload))

    def set_application_limits(self, application_id: str, memory_limit_mb: int | None = None,
                               cpu_limit: float | None = None) -> Application:
        """Caps how much memory and CPU each of an application's instances may use.

        **The two caps fail differently, and that is the point.** Memory is enforced with cgroups,
        so an instance that asks for more than its share is killed - which is a pool that restarts
        rather than a host that runs out of memory and takes every other application with it. CPU
        throttles instead: an instance over its share runs slowly and keeps running.

        :param memory_limit_mb: MiB per instance; 0 removes the cap.
        :param cpu_limit: CPUs per instance, fractional - ``1.5`` is one and a half; 0 removes it.
        :raises ValueError: if neither is given. The server refuses that too: a call that changes
            nothing is a call that meant something it did not say.

        Takes effect as instances are replaced rather than at once, since a cgroup is set when a
        process is placed into it - :meth:`restart_application` is what applies it now.
        """
        if memory_limit_mb is None and cpu_limit is None:
            raise ValueError("give memory_limit_mb, cpu_limit or both; 0 removes a limit")
        payload: dict[str, Any] = {"applicationId": application_id}
        if memory_limit_mb is not None:
            payload["memoryLimitMb"] = memory_limit_mb
        if cpu_limit is not None:
            payload["cpuLimit"] = cpu_limit
        return self._application("set-application-limits", payload)

    def rebalance_application(self, application_id: str) -> RebalanceResult:
        """Asks for an application's instances to be placed again, across the nodes as they now are.

        What a pool wants after a node joins or is drained: the instances were placed against the
        nodes that existed when they started, and nothing moves them on its own. Like a restart
        this is a request rather than an act - the manager does the moving on its next reconcile -
        and like a restart it cycles the instances, so it is not free.
        """
        return RebalanceResult.from_json(self._call("rebalance-application",
                                                    {"applicationId": application_id}))

    # -- platforms ---------------------------------------------------------------------------

    def get_platform(self, name: str = DEFAULT_PLATFORM) -> Platform:
        """One stored platform declaration: what a namespace has, rather than what one application
        needs.

        Where :meth:`apply_infrastructure` applies the declaration an application carries, a
        platform's covers the whole namespace - the queues, topics and buckets several applications
        share. ``owns`` is what the declaration is answerable for, and is what a later apply
        compares against: a resource it owns and no longer names is removed.
        """
        return Platform.from_json(self._call("get-platform", {"name": name}))

    def list_platforms(self) -> list[Platform]:
        """Every stored platform declaration in the account."""
        platforms = self._call("list-platforms", {}).get("platforms")
        return [Platform.from_json(p) for p in platforms] if isinstance(platforms, list) else []

    def apply_platform(self, declaration: Mapping[str, Any], name: str = DEFAULT_PLATFORM,
                       prune: bool = True) -> InfrastructureResult:
        """Applies a platform declaration: the shared objects no one application owns.

        The bucket an FTP server writes into, a topic several services publish to. Applied by the
        same engine as :meth:`apply_infrastructure`, with three differences: the declaration is
        handed over here rather than read from beside an artifact, since a platform has none; it
        owns and never uses, having no principal to grant to; and what it owns is tagged
        ``platform:<name>``. Applications reach those objects with ``uses`` in their own
        declarations. The declaration applied is stored, and is what :meth:`get_platform` returns.

        :param declaration: the merged declaration document, as ``euclid-cli eap apply --platform``
            builds it from a folder. It must name no application and use nothing - both refused
            with HTTP 400.
        :param prune: as for :meth:`apply_infrastructure`.
        """
        return InfrastructureResult.from_json(self._call(
            "apply-platform", _pruning({"name": name, "declaration": dict(declaration)}, prune)))

    def plan_platform(self, declaration: Mapping[str, Any], name: str = DEFAULT_PLATFORM,
                      prune: bool = True) -> InfrastructureResult:
        """Says what :meth:`apply_platform` would do, and does none of it - nothing is stored."""
        return InfrastructureResult.from_json(self._call(
            "plan-platform", _pruning({"name": name, "declaration": dict(declaration)}, prune)))

    # -- egress ------------------------------------------------------------------------------

    def list_egress_sites(self, application_id: str = "") -> EgressSitesResult:
        """The sites applications call out to, and the limits they are held to.

        A site appears here once an application has called it, so this is a record of what was
        reached rather than a list somebody wrote. ``limits_set`` on each entry says whether a
        limit was chosen for it or it is running under the result's ``default_limits``.

        :param application_id: one application's sites; empty lists every application's.
        """
        payload = {"applicationId": application_id} if application_id else {}
        return EgressSitesResult.from_json(self._call("list-egress-sites", payload))

    def set_egress_limit(self, application_id: str, site: str = EVERY_SITE,
                         requests_per_second: int | None = None, burst: int | None = None,
                         concurrent: int | None = None) -> EgressSite:
        """Bounds how fast an application may call out to a site.

        :param site: a host name, or :data:`EVERY_SITE` for all of the application's sites.
        :param requests_per_second: the sustained rate.
        :param burst: how far above that rate a short spike may go.
        :param concurrent: how many calls may be in flight at once - the one a slow site needs
            even when the rate is modest.
        :raises ValueError: if none of the three is given, which the server refuses too.

        Answered with HTTP 503 when the egress state is momentarily busy, which is a retry rather
        than a failure.
        """
        if requests_per_second is None and burst is None and concurrent is None:
            raise ValueError("give at least one of requests_per_second, burst or concurrent")
        payload: dict[str, Any] = {"applicationId": application_id, "site": site}
        if requests_per_second is not None:
            payload["requestsPerSecond"] = requests_per_second
        if burst is not None:
            payload["burst"] = burst
        if concurrent is not None:
            payload["concurrent"] = concurrent
        return EgressSite.from_json(self._call("set-egress-limit", payload))

    def delete_egress_limit(self, application_id: str, site: str = EVERY_SITE) -> EgressSite:
        """Takes away a site's own limit, putting it back under the default.

        The site stays listed - it is still somewhere the application calls - and the limits in the
        answer are the default's. :meth:`delete_egress_site` is what removes the entry itself.
        """
        return EgressSite.from_json(self._call("delete-egress-limit", {
            "applicationId": application_id, "site": site}))

    def delete_egress_site(self, application_id: str, site: str = EVERY_SITE) -> EgressSiteRemoved:
        """Forgets a site an application called, and whatever limit it had.

        The record is of what was reached, so this is housekeeping: a site the application calls
        again simply reappears, under the default.
        """
        return EgressSiteRemoved.from_json(self._call("delete-egress-site", {
            "applicationId": application_id, "site": site}))

    # -- nodes -------------------------------------------------------------------------------

    def list_nodes(self) -> ListNodesResult:
        """The hosts registered as somewhere euclid may place application instances.

        Not paged and not filtered: a node registers itself and is forgotten when it stops
        renewing, so the list is as long as the installation is wide, and a host nobody can see is
        a host nobody places on deliberately.

        ``applications`` is empty on every node here - see :meth:`get_node`.
        """
        return ListNodesResult.from_json(self._call("list-nodes", {}))

    def get_node(self, node: str) -> Node:
        """One node, and what it is running.

        The only call that fills in :attr:`~euclid.dto.eap.Node.applications`, because what a node
        holds is not on the node's own record - it is read back out of every pool's instance list,
        which is a pass worth making for one host and not for all of them.
        """
        return Node.from_json(self._call("get-node", {"node": node}))

    def drain_node(self, node: str, drained: bool = True) -> NodeStateResult:
        """Stops new instances being placed on a node, without stopping the ones it has.

        Not a stop, deliberately: the node keeps running what it holds and keeps renewing its
        registration, and its instances leave as they are replaced. A node that downed tools on
        being drained would make draining an outage, which is the opposite of what it is for.

        ``drained=False`` puts it back into service. Taking a host out for good is this, then
        stopping the worker, then :meth:`delete_node` - in that order, since deleting alone does
        not stop anything.
        """
        return NodeStateResult.from_json(self._call("drain-node", {"node": node, "drained": drained}))

    def delete_node(self, node: str) -> NodeStateResult:
        """Removes a node's registration, freeing the name for another principal.

        Administrator-only, unlike the rest of these, and for a specific reason: a worker able to
        delete another's registration could re-register under its name and be handed its
        assignments and its credentials. Binding the name to the principal that claimed it is what
        closes that, and only an administrator may break the binding.

        **It does not stop the node.** A worker still running finds itself unregistered at its next
        renewal and simply registers again. :meth:`drain_node` is how one is taken out of service.
        """
        return NodeStateResult.from_json(self._call("delete-node", {"node": node}))

    # -- logging -----------------------------------------------------------------------------

    def set_log_level(self, application_id: str, level: str) -> LogLevelResult:
        """Sets what one application logs at, without restarting or redeploying it.

        :param level: :data:`TRACE`, :data:`DEBUG`, :data:`INFO`, :data:`WARNING`, :data:`ERROR`,
            :data:`FATAL` or :data:`OFF`. An empty one takes the setting back - see
            :meth:`reset_log_level`, which says that in a word.
        """
        return LogLevelResult.from_json(self._call("set-log-level", {
            "applicationId": application_id, "level": level}))

    def reset_log_level(self, application_id: str) -> LogLevelResult:
        """Puts an application back under the installation's own logging configuration.

        Which is not the same as setting it to whatever that configuration says: this removes the
        override, so the application follows the configuration as it changes from here on.
        """
        return self.set_log_level(application_id, "")

    # -- monitoring --------------------------------------------------------------------------

    def metrics(self) -> dict[str, Any]:
        """EAP's own metrics, as the server collects them. Returned unparsed - the shape belongs to
        the monitoring module rather than to EAP."""
        return self._call("get-metrics")

    def _application(self, action: str, payload: Mapping[str, Any]) -> Application:
        """The actions that answer with one application, which is most of them."""
        return Application.from_json(self._call(action, payload))
