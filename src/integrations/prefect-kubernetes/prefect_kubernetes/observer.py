from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import sys
import threading
import uuid
from collections.abc import Iterator
from contextlib import AbstractAsyncContextManager, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any, cast

import anyio
import kopf
from cachetools import TTLCache
from kubernetes_asyncio import config
from kubernetes_asyncio.client import ApiClient, BatchV1Api, CoreV1Api, V1Job
from kubernetes_asyncio.client.exceptions import ApiException
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from prefect import __version__, get_client
from prefect.client.orchestration import PrefectClient
from prefect.events import Event, RelatedResource
from prefect.events.clients import EventsClient, get_events_client
from prefect.events.filters import (
    EventFilter,
    EventNameFilter,
    EventOccurredFilter,
    EventResourceFilter,
)
from prefect.events.schemas.events import Resource
from prefect.exceptions import Abort, ObjectNotFound, Pause
from prefect.logging.loggers import flow_run_logger
from prefect.settings import get_current_settings
from prefect.states import Crashed, InfrastructurePending, State
from prefect.types import DateTime
from prefect.utilities.engine import propose_state
from prefect.utilities.slugify import slugify
from prefect_kubernetes.diagnostics import diagnose_k8s_pod
from prefect_kubernetes.settings import KubernetesSettings
from prefect_kubernetes.utilities import _is_transient_kubernetes_error

# Cache used to keep track of the last event for a pod. This is used populate the `follows` field
# on events to get correct event ordering. We only hold each pod's last event for 5 minutes to avoid
# holding onto too much memory and 5 minutes is the same as the `TIGHT_TIMING` in `prefect.events.utilities`.
_last_event_cache: TTLCache[str, Event] = TTLCache(
    maxsize=1000, ttl=60 * 5
)  # 5 minutes


@dataclasses.dataclass(slots=True)
class _PodLifecycleState:
    """Deduplication state owned by one observed Kubernetes pod."""

    state_check_completed: bool = False
    diagnosis_key: tuple[str, ...] | None = None


@dataclasses.dataclass(slots=True)
class _PodLifecycleReconciliation:
    """Snapshot and concurrent observations owned by one reconciliation pass."""

    candidates: frozenset[str]
    touched_uids: set[str]


class _PodLifecycleStates:
    """Own pod-scoped deduplication state and its lifecycle cleanup."""

    def __init__(self) -> None:
        self._states: dict[str, _PodLifecycleState] = {}
        self._reconciliation_touches: dict[object, set[str]] = {}

    def observe(self, uid: str, *, phase: str) -> None:
        """Apply lifecycle transitions before processing an observed pod event."""
        for touched_uids in self._reconciliation_touches.values():
            touched_uids.add(uid)

        state = self._states.get(uid)
        if state is None:
            return
        if phase != "Pending":
            state.state_check_completed = False
        self._discard_if_empty(uid, state)

    def clear_diagnosis(self, uid: str) -> None:
        """Release diagnosis deduplication state after a pod recovers."""
        state = self._states.get(uid)
        if state is None:
            return
        state.diagnosis_key = None
        self._discard_if_empty(uid, state)

    def has_completed_state_check(self, uid: str) -> bool:
        state = self._states.get(uid)
        return state is not None and state.state_check_completed

    def mark_state_check_completed(self, uid: str) -> None:
        self._state_for(uid).state_check_completed = True

    def diagnosis_changed(self, uid: str, key: tuple[str, ...]) -> bool:
        state = self._states.get(uid)
        return state is None or state.diagnosis_key != key

    def mark_diagnosis_logged(self, uid: str, key: tuple[str, ...]) -> None:
        self._state_for(uid).diagnosis_key = key

    def release(self, uid: str) -> None:
        """Release all state owned by a pod that left the observed lifecycle."""
        self._states.pop(uid, None)

    def clear(self) -> None:
        """Release all pod state and in-flight reconciliation bookkeeping."""
        self._reconciliation_touches.clear()
        self._states.clear()

    @contextmanager
    def reconciliation(self) -> Iterator[_PodLifecycleReconciliation]:
        """Protect pods observed while a Kubernetes LIST snapshot is collected."""
        reconciliation = _PodLifecycleReconciliation(
            candidates=frozenset(self._states),
            touched_uids=set(),
        )
        if not reconciliation.candidates:
            yield reconciliation
            return

        token = object()
        self._reconciliation_touches[token] = reconciliation.touched_uids
        try:
            yield reconciliation
        finally:
            self._reconciliation_touches.pop(token, None)

    def release_absent(
        self,
        reconciliation: _PodLifecycleReconciliation,
        live_uids: set[str],
    ) -> int:
        """Release candidates absent from a complete, uncontested LIST result."""
        stale_uids = reconciliation.candidates - live_uids - reconciliation.touched_uids
        for uid in stale_uids:
            self.release(uid)
        return len(stale_uids)

    def _state_for(self, uid: str) -> _PodLifecycleState:
        return self._states.setdefault(uid, _PodLifecycleState())

    def _discard_if_empty(self, uid: str, state: _PodLifecycleState) -> None:
        if not state.state_check_completed and state.diagnosis_key is None:
            self._states.pop(uid, None)


_pod_lifecycle_states = _PodLifecycleStates()
_LIST_PAGE_SIZE = 500
_POD_LIFECYCLE_RECONCILIATION_INTERVAL_SECONDS = 5 * 60


def _observed_label_filters() -> dict[str, Any]:
    """Return the label filters shared by pod/job watching and reconciliation."""
    additional_label_filters = cast(
        dict[str, str], settings.observer.additional_label_filters
    )
    return {
        "prefect.io/flow-run-id": kopf.PRESENT,
        **additional_label_filters,
    }


def _observed_label_selector() -> str:
    """Render the observer's label filters as a Kubernetes label selector."""
    return ",".join(
        key if value is kopf.PRESENT else f"{key}={value}"
        for key, value in sorted(_observed_label_filters().items())
    )


async def _reconcile_pod_lifecycle_states(logger: kopf.Logger) -> None:
    """Release lifecycle state for pods absent from a complete Kubernetes list."""
    # Only entries present before the list started are eligible for removal.
    # Concurrent pod events protect their UID from this reconciliation pass.
    with _pod_lifecycle_states.reconciliation() as reconciliation:
        if not reconciliation.candidates:
            return

        live_uids: set[str] = set()
        client = await _get_kubernetes_client()
        try:
            core_client = CoreV1Api(client)
            configured_namespaces = cast(set[str], settings.observer.namespaces)
            namespaces: tuple[str | None, ...] = tuple(
                sorted(configured_namespaces)
            ) or (None,)
            for namespace in namespaces:
                continue_token: str | None = None
                while True:
                    list_kwargs: dict[str, Any] = {
                        "label_selector": _observed_label_selector(),
                        "limit": _LIST_PAGE_SIZE,
                    }
                    if continue_token:
                        list_kwargs["_continue"] = continue_token
                    if namespace is None:
                        pods = await core_client.list_pod_for_all_namespaces(
                            **list_kwargs
                        )
                    else:
                        pods = await core_client.list_namespaced_pod(
                            namespace=namespace, **list_kwargs
                        )
                    for pod in pods.items:
                        uid = pod.metadata.uid
                        if not uid:
                            raise RuntimeError(
                                "Kubernetes pod listing returned an object missing a UID"
                            )
                        if uid in reconciliation.candidates:
                            live_uids.add(uid)
                    continue_token = pods.metadata._continue
                    if not continue_token:
                        break
        finally:
            # A close failure must not replace an active LIST failure or
            # cancellation; preserving cancellation lets observer shutdown finish.
            pending_failure = sys.exc_info()[0] is not None
            try:
                await client.close()
            except Exception:
                if not pending_failure:
                    raise
                logger.debug(
                    "Failed to close the Kubernetes client after pod reconciliation",
                    exc_info=True,
                )

        # Mutate only after every page in every configured namespace succeeds.
        released = _pod_lifecycle_states.release_absent(reconciliation, live_uids)
    logger.debug("Released lifecycle state for %d deleted pods", released)


async def _periodically_reconcile_pod_lifecycle_states(
    logger: kopf.Logger,
) -> None:
    """Reconcile lifecycle state without expiring entries for live pods."""
    while True:
        await asyncio.sleep(_POD_LIFECYCLE_RECONCILIATION_INTERVAL_SECONDS)
        try:
            await _reconcile_pod_lifecycle_states(logger)
        except Exception:
            logger.debug(
                "Failed to reconcile Kubernetes pod lifecycle state",
                exc_info=True,
            )


def _is_completed_flow_run_state(state: State | None) -> bool:
    """Return whether a flow run state means no `InfrastructurePending` proposal is needed."""
    return state is not None and (
        state.is_running()
        or state.is_final()
        or state.is_paused()
        or state.is_cancelling()
        or state.name == "InfrastructurePending"
    )


def _parse_k8s_datetime(value: Any) -> DateTime | None:
    if not isinstance(value, str):
        return None

    try:
        return DateTime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _container_state_times(
    status: kopf.Status,
    state: str,
    timestamp_key: str,
    status_keys: tuple[str, ...] = ("containerStatuses",),
) -> list[DateTime]:
    timestamps: list[DateTime] = []
    for status_key in status_keys:
        for container_status in status.get(status_key, []) or []:
            container_state = container_status.get("state") or {}
            state_details = container_state.get(state) or {}
            timestamp = _parse_k8s_datetime(state_details.get(timestamp_key))
            if timestamp:
                timestamps.append(timestamp)
    return timestamps


def _pod_phase_occurred(
    phase: str, status: kopf.Status, k8s_created_time: DateTime | None
) -> DateTime | None:
    if phase == "Pending":
        return k8s_created_time

    if phase == "Running":
        running_times = _container_state_times(status, "running", "startedAt")
        if running_times:
            return max(running_times)
        return _parse_k8s_datetime(status.get("startTime"))

    if phase in {"Succeeded", "Failed", "evicted"}:
        terminated_times = _container_state_times(
            status,
            "terminated",
            "finishedAt",
            status_keys=("initContainerStatuses", "containerStatuses"),
        )
        if terminated_times:
            return max(terminated_times)

    return None


settings = KubernetesSettings()

events_client: EventsClient | None = None
orchestration_client: PrefectClient | None = None
_startup_event_semaphore: asyncio.Semaphore | None = None
_pod_lifecycle_reconciliation_task: asyncio.Task[None] | None = None


@kopf.on.startup()
def configure(settings: kopf.OperatorSettings, **_):
    settings.scanning.disabled = True
    # Filter server-side so Kubernetes never sends unrelated pods or jobs, and
    # page the initial LIST so large clusters don't produce one huge response.
    label_selector = _observed_label_selector()
    settings.watching.label_selectors["v1", "pods"] = label_selector
    settings.watching.label_selectors["batch", "v1", "jobs"] = label_selector
    settings.watching.chunk_size = _LIST_PAGE_SIZE


@kopf.on.startup()
async def initialize_clients(logger: kopf.Logger, **kwargs: Any):
    logger.info("Initializing clients")
    global events_client
    global orchestration_client
    global _startup_event_semaphore
    global _pod_lifecycle_reconciliation_task
    _startup_event_semaphore = asyncio.Semaphore(
        settings.observer.startup_event_concurrency
    )
    orchestration_client = await get_client().__aenter__()
    events_client = await get_events_client().__aenter__()
    if settings.observer.replicate_pod_events:
        _pod_lifecycle_reconciliation_task = asyncio.create_task(
            _periodically_reconcile_pod_lifecycle_states(logger),
            name="reconcile Kubernetes observer pod lifecycle state",
        )
    logger.info("Clients successfully initialized")


@kopf.on.cleanup()
async def cleanup_fn(logger: kopf.Logger, **kwargs: Any):
    global _pod_lifecycle_reconciliation_task
    logger.info("Cleaning up clients")
    try:
        try:
            if _pod_lifecycle_reconciliation_task is not None:
                _pod_lifecycle_reconciliation_task.cancel()
                try:
                    await _pod_lifecycle_reconciliation_task
                except asyncio.CancelledError:
                    pass
        finally:
            # Reconciliation teardown is newly owned here and must not prevent
            # the observer's existing client cleanup path from running.
            await events_client.__aexit__(None, None, None)
            await orchestration_client.__aexit__(None, None, None)
    finally:
        _pod_lifecycle_reconciliation_task = None
        _pod_lifecycle_states.clear()
    logger.info("Clients successfully cleaned up")


def _cleanup_deleted_pod(handler: Any) -> Any:
    """Ensure a deleted pod releases all lifecycle-owned deduplication state."""

    @wraps(handler)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await handler(*args, **kwargs)
        finally:
            event = kwargs.get("event") or {}
            uid = kwargs.get("uid")
            if event.get("type") == "DELETED" and uid:
                _pod_lifecycle_states.release(uid)

    return wrapper


@_cleanup_deleted_pod
async def _replicate_pod_event(  # pyright: ignore[reportUnusedFunction]
    event: kopf.RawEvent,
    uid: str,
    name: str,
    namespace: str,
    labels: kopf.Labels,
    status: kopf.Status,
    logger: logging.Logger,
    **kwargs: Any,
):
    """
    Replicates a pod event to the Prefect event system.

    This handler is resilient to restarts of the observer and allows
    multiple instances of the observer to coexist without duplicate events.
    """
    global events_client
    global orchestration_client
    event_type = event["type"]
    phase = status["phase"]

    # Observe lifecycle transitions before diagnosis or any await so a
    # concurrent reconciliation cannot prune state for an event in progress.
    _pod_lifecycle_states.observe(uid, phase=phase)

    logger.debug(f"Pod event received - type: {event_type}, phase: {phase}, uid: {uid}")

    # Extract the creation timestamp from the Kubernetes event
    k8s_created_time = None
    if isinstance(event, dict) and "object" in event:
        obj = event["object"]
        if isinstance(obj, dict) and "metadata" in obj:
            metadata = obj["metadata"]
            if "creationTimestamp" in metadata:
                k8s_created_time = DateTime.fromisoformat(
                    metadata["creationTimestamp"].replace("Z", "+00:00")
                )

    # Diagnose pod failures up front so the category can participate in both
    # the event identity and the emitted labels below.
    diagnosis = diagnose_k8s_pod(status)

    # Reconcile lifecycle-owned state before any event-deduplication return.
    # Startup events can observe a phase change or diagnosis recovery that
    # occurred while the observer was offline.
    if not diagnosis:
        _pod_lifecycle_states.clear_diagnosis(uid)

    # Create a deterministic event ID based on the pod's ID, phase, restart
    # count, and diagnosis category.  This ensures that the event ID is the
    # same for the same pod in the same phase and restart count so Prefect's
    # event system can deduplicate events, while still emitting a distinct
    # event when the diagnosis changes without a phase/restart change (e.g. a
    # Pending pod that becomes Unschedulable) so the diagnosis label is not
    # deduplicated away.
    event_id = uuid.uuid5(
        uuid.NAMESPACE_URL,
        json.dumps(
            {
                "uid": uid,
                "phase": phase,
                "restart_count": sum(
                    cs.get("restartCount", 0)
                    for cs in status.get("containerStatuses", [])
                ),
                "diagnosis": diagnosis.category.value if diagnosis else None,
            },
            sort_keys=True,
        ),
    )

    # Check if a corresponding event already exists. If so, we don't need to emit a new one.
    # This handles the case where the observer is restarted and we don't want to emit duplicate events
    # and the case where you're moving from an older version of the worker without the observer to a newer version with the observer.
    if event_type is None:
        if orchestration_client is None:
            raise RuntimeError("Orchestration client not initialized")
        if _startup_event_semaphore is None:
            raise RuntimeError("Startup event semaphore not initialized")

        # Use semaphore to limit concurrent API calls during startup to prevent
        # overwhelming the API server when there are many existing pods/jobs
        async with _startup_event_semaphore:
            # Use the Kubernetes event timestamp for the filter to avoid "Query time range is too large" error
            event_filter = EventFilter(
                event=EventNameFilter(name=[f"prefect.kubernetes.pod.{phase.lower()}"]),
                resource=EventResourceFilter(
                    id=[f"prefect.kubernetes.pod.{uid}"],
                ),
                occurred=EventOccurredFilter(
                    since=(
                        k8s_created_time
                        if k8s_created_time
                        else (datetime.now(timezone.utc) - timedelta(hours=1))
                    )
                ),
            )

            response = await orchestration_client.request(
                "POST",
                "/events/filter",
                json=dict(
                    filter=event_filter.model_dump(exclude_unset=True, mode="json")
                ),
            )
            # If the event already exists, we don't need to emit a new one.
            if response.json()["events"]:
                return

    flow_run_id_label = labels.get("prefect.io/flow-run-id")
    try:
        flow_run_id = uuid.UUID(flow_run_id_label) if flow_run_id_label else None
    except ValueError:
        flow_run_id = None

    # Propose InfrastructurePending for pods still in Pending phase.
    # A completed check is retained per pod so repeated Pending events don't
    # repeat the state lookup and proposal; failures and timeouts are not
    # retained so they are retried on the next event.
    if phase == "Pending" and flow_run_id and orchestration_client:
        if _pod_lifecycle_states.has_completed_state_check(uid):
            logger.debug(
                f"State check already completed for pending pod {uid}, skipping"
            )
        else:
            try:
                flow_run = await orchestration_client.read_flow_run(
                    flow_run_id=flow_run_id
                )
                if _is_completed_flow_run_state(flow_run.state):
                    logger.debug(
                        f"Flow run {flow_run_id} is in state {flow_run.state.name!r}, "
                        f"skipping InfrastructurePending proposal"
                    )
                    _pod_lifecycle_states.mark_state_check_completed(uid)
                else:
                    proposed_state: State | None = None
                    # Use a timeout to prevent propose_state's internal WAIT
                    # loop from blocking the observer's event processing.
                    with anyio.move_on_after(5) as timeout_scope:
                        proposed_state = await propose_state(
                            client=orchestration_client,
                            state=InfrastructurePending(
                                message="Kubernetes pod is pending."
                            ),
                            flow_run_id=flow_run_id,
                        )
                    if timeout_scope.cancelled_caught or proposed_state is None:
                        logger.debug(
                            f"Timed out proposing InfrastructurePending for flow "
                            f"run {flow_run_id}; will retry on the next event"
                        )
                    elif _is_completed_flow_run_state(proposed_state):
                        _pod_lifecycle_states.mark_state_check_completed(uid)
                    else:
                        logger.debug(
                            f"InfrastructurePending proposal for flow run "
                            f"{flow_run_id} was rejected and returned state "
                            f"{proposed_state.name!r}; will retry on the next event"
                        )
            except ObjectNotFound:
                _pod_lifecycle_states.mark_state_check_completed(uid)
                logger.debug(
                    f"Flow run {flow_run_id} does not exist, skipping; "
                    "the check will not be repeated while the pod stays Pending"
                )
            except Pause:
                # `propose_state` raises `Pause` instead of returning the paused
                # replacement state, so the check is complete for this pod.
                logger.debug(
                    f"Flow run {flow_run_id} is paused; skipping "
                    f"InfrastructurePending proposal"
                )
                _pod_lifecycle_states.mark_state_check_completed(uid)
            except (Abort, Exception):
                logger.debug(
                    f"Failed to propose InfrastructurePending for flow run {flow_run_id}",
                    exc_info=True,
                )
    # Emit actionable flow run logs for the diagnosis computed above.
    # Only log when the diagnosis changes to avoid spamming on repeated
    # MODIFIED events for the same failure condition. Recovery clears the
    # diagnosis state so a recurrence is logged again.
    if diagnosis and flow_run_id:
        key = diagnosis._dedupe_key()
        if _pod_lifecycle_states.diagnosis_changed(uid, key):
            try:
                fr_logger = flow_run_logger(flow_run_id=flow_run_id).getChild(
                    "observer"
                )
                fr_logger.log(
                    logging.ERROR
                    if diagnosis.level.value == "error"
                    else logging.WARNING,
                    "%s: %s Resolution: %s",
                    diagnosis.summary,
                    diagnosis.detail,
                    diagnosis.resolution,
                )
            except Exception:  # noqa: BLE001
                logger.debug(
                    f"Failed to log diagnosis for flow run {flow_run_id}; "
                    "will retry on the next pod event",
                    exc_info=True,
                )
            else:
                _pod_lifecycle_states.mark_diagnosis_logged(uid, key)

    resource = {
        "prefect.resource.id": f"prefect.kubernetes.pod.{uid}",
        "prefect.resource.name": name,
        "kubernetes.namespace": namespace,
    }
    # Expose the failure category so automations can match on the specific
    # cause (e.g. distinguish an unschedulable pod from a slow-to-start one).
    if diagnosis:
        resource["kubernetes.diagnosis"] = diagnosis.category.value
    # Add eviction reason if the pod was evicted for debugging purposes
    if event_type == "MODIFIED" and phase == "Failed":
        for container_status in status.get("containerStatuses", []):
            if (
                terminated := container_status.get("state", {}).get("terminated", {})
            ) and (reason := terminated.get("reason")):
                phase = "evicted"
                resource["kubernetes.reason"] = reason
                break

    k8s_occurred = _pod_phase_occurred(phase, status, k8s_created_time)

    # Prefer Kubernetes lifecycle timestamps so replicated events preserve
    # when the pod phase changed instead of when the observer processed it.
    prefect_event = Event(
        event=f"prefect.kubernetes.pod.{phase.lower()}",
        resource=Resource.model_validate(resource),
        id=event_id,
        related=_related_resources_from_labels(labels),
        **({"occurred": k8s_occurred} if k8s_occurred else {}),
    )

    if (prev_event := _last_event_cache.get(uid)) is not None:
        # This check replicates a similar check in `emit_event` in `prefect.events.utilities`
        if (
            -timedelta(minutes=5)
            < (prefect_event.occurred - prev_event.occurred)
            < timedelta(minutes=5)
        ):
            prefect_event.follows = prev_event.id
    if events_client is None:
        raise RuntimeError("Events client not initialized")
    await events_client.emit(event=prefect_event)
    _last_event_cache[uid] = prefect_event


if settings.observer.replicate_pod_events:
    kopf.on.event(
        "pods",
        labels=_observed_label_filters(),
    )(_replicate_pod_event)  # type: ignore


@dataclasses.dataclass(frozen=True)
class _ContainerLogEntry:
    """A batch of log lines from a single container."""

    pod_name: str
    container_name: str
    container_type: str  # "container" or "init container"
    lines: list[str]


async def _fetch_crashed_pod_logs(
    flow_run_id: str,
    job_name: str,
    namespace: str,
    logger: logging.Logger,
) -> list[_ContainerLogEntry] | None:
    """Fetch container logs from crashed pods belonging to a specific job.

    Only fetches logs from pods owned by *job_name* (via the `job-name`
    label that Kubernetes adds automatically), so retries/reschedules that
    create new jobs for the same flow run don't pollute the output.

    Within each pod the primary flow-run container is prioritised.  Logs
    from other containers (sidecars, init containers) are only included
    when the primary container produced no output.

    Returns a list of per-container log entries, or None if fetching is
    disabled, no pods are found, or an error occurs.  The caller is
    responsible for forwarding the entries via `_send_crashed_pod_logs`.
    """
    if not settings.observer.forward_crashed_run_logs:
        return None

    tail_lines = settings.observer.forward_crashed_run_logs_tail_lines
    entries: list[_ContainerLogEntry] = []

    try:
        client = await _get_kubernetes_client()
        core_client = CoreV1Api(client)
        try:
            pods = await core_client.list_namespaced_pod(
                namespace=namespace,
                label_selector=f"job-name={job_name}",
            )
            # Exclude pods that completed successfully — their logs are
            # not crash diagnostics.  We keep Failed pods (restartPolicy:
            # Never) *and* Running/Pending pods because with restartPolicy:
            # OnFailure the pod stays Running while containers crash inside
            # it, and the Job can hit its backoffLimit without the pod ever
            # reaching phase Failed.
            candidate_pods = [
                p for p in pods.items if getattr(p.status, "phase", None) != "Succeeded"
            ]
            # Sort pods newest-first so the final retry attempt's logs
            # appear first and survive truncation.
            sorted_pods = sorted(
                candidate_pods,
                key=lambda p: p.metadata.creation_timestamp or "",
                reverse=True,
            )
            for pod in sorted_pods:
                pod_name = pod.metadata.name
                pod_entries = _fetch_pod_container_logs_ordered(
                    pod,
                    pod_name,
                    namespace,
                    tail_lines,
                    core_client,
                    logger,
                )
                entries.extend([entry async for entry in pod_entries])
        finally:
            await client.close()
    except Exception:
        logger.debug(
            f"Failed to fetch crashed pod logs for flow run {flow_run_id}",
            exc_info=True,
        )

    return entries if entries else None


async def _fetch_pod_container_logs_ordered(
    pod: Any,
    pod_name: str,
    namespace: str,
    tail_lines: int,
    core_client: CoreV1Api,
    logger: logging.Logger,
):
    """Yield log entries for a pod, prioritising the primary flow container.

    The primary container is identified using a best-effort heuristic:
    1. If there is only one regular container it must be the flow container.
    2. Otherwise, prefer the container named `prefect-job` (the default
       name used by the Prefect Kubernetes worker).
    3. If neither applies (custom job manifest), we cannot reliably
       distinguish the flow container from sidecars, so all containers
       are included to avoid suppressing the actual traceback.

    When a primary container is identified and produces non-empty logs,
    those are yielded and other containers are skipped to avoid noise.
    Otherwise, all containers are returned as a fallback so the user
    still gets *something* to diagnose the failure.
    """
    # Identify the primary container
    primary: list[tuple[str, str]] = []
    others: list[tuple[str, str]] = []

    containers = pod.spec.containers or []
    if len(containers) == 1:
        # Only one container — it must be the flow container
        primary.append((containers[0].name, "container"))
    else:
        # Multiple containers: prefer prefect-job
        for c in containers:
            if c.name == "prefect-job":
                primary.append((c.name, "container"))
            else:
                others.append((c.name, "container"))
        if not primary:
            # Custom manifest — we can't reliably identify the flow
            # container, so include all of them rather than guessing.
            others = [(c.name, "container") for c in containers]

    init_containers: list[tuple[str, str]] = []
    if pod.spec.init_containers:
        init_containers = [(c.name, "init container") for c in pod.spec.init_containers]

    # Try the primary container first
    for container_name, container_type in primary:
        entry = await _read_container_log(
            core_client,
            pod_name,
            namespace,
            container_name,
            container_type,
            tail_lines,
            logger,
        )
        if entry:
            yield entry
            return  # primary container had output — skip sidecars

    # Primary container was empty or missing — fall back to all others
    for container_name, container_type in init_containers + others:
        entry = await _read_container_log(
            core_client,
            pod_name,
            namespace,
            container_name,
            container_type,
            tail_lines,
            logger,
        )
        if entry:
            yield entry


async def _read_container_log(
    core_client: CoreV1Api,
    pod_name: str,
    namespace: str,
    container_name: str,
    container_type: str,
    tail_lines: int,
    logger: logging.Logger,
) -> _ContainerLogEntry | None:
    """Read logs from a single container, returning a structured entry or None.

    Tries the previous (crashed) container instance first, then falls back
    to the current instance.  This matters for restartPolicy: OnFailure
    where the pod stays Running while the container is restarted — the
    current instance may be a fresh restart with no useful output, while
    the previous instance holds the actual crash traceback.
    """
    log_text: str | None = None

    # Try previous container instance first (the one that crashed).
    try:
        prev = await core_client.read_namespaced_pod_log(
            name=pod_name,
            namespace=namespace,
            container=container_name,
            tail_lines=tail_lines,
            previous=True,
        )
        if prev and prev.strip():
            log_text = prev
    except Exception:
        # No previous instance (never restarted, or already GC'd) — that's fine.
        pass

    # Fall back to current container logs.
    if not log_text:
        try:
            current = await core_client.read_namespaced_pod_log(
                name=pod_name,
                namespace=namespace,
                container=container_name,
                tail_lines=tail_lines,
            )
            if current and current.strip():
                log_text = current
        except Exception as e:
            logger.debug(
                f"Could not fetch logs for {container_type} "
                f"{container_name!r} in pod {pod_name!r}: {e}"
            )

    if not log_text:
        return None

    lines = [line for line in log_text.splitlines() if line.strip()]
    if not lines:
        return None

    return _ContainerLogEntry(
        pod_name=pod_name,
        container_name=container_name,
        container_type=container_type,
        lines=lines,
    )


def _send_crashed_pod_logs(flow_run_id: str, entries: list[_ContainerLogEntry]) -> None:
    """Forward previously-fetched pod logs as individual flow-run log entries."""
    max_size = get_current_settings().logging.to_api.max_log_size
    fr_logger = flow_run_logger(flow_run_id=uuid.UUID(flow_run_id)).getChild("observer")

    for entry in entries:
        header = (
            f"Container logs from {entry.container_type} {entry.container_name!r} "
            f"in pod {entry.pod_name!r}:"
        )
        fr_logger.error(header)
        for line in entry.lines:
            if len(line) > max_size:
                line = line[: max_size - len("... [truncated]")] + "... [truncated]"
            fr_logger.error(line)


async def _get_kubernetes_client() -> ApiClient:
    """Get a configured Kubernetes client.

    Returns:
        ApiClient: A configured Kubernetes API client
    """
    try:
        # Try to load in-cluster configuration
        config.load_incluster_config()  # type: ignore
        client = ApiClient()
    except config.ConfigException:
        # If in-cluster config fails, load the local kubeconfig
        client = await config.new_client_from_config()  # type: ignore
    return client


async def _get_k8s_jobs(
    flow_run_id: str, namespace: str, logger: kopf.Logger
) -> list[V1Job] | None:
    """List jobs for the flow run, returning `None` if the lookup failed."""
    client: ApiClient | None = None
    try:
        client = await _get_kubernetes_client()
        batch_client = BatchV1Api(client)
        # Kopf doesn't retry raw events. A failed final lookup could otherwise
        # leave an orphaned run pending until another event arrives.
        async for attempt in AsyncRetrying(
            retry=retry_if_exception(_is_transient_kubernetes_error),
            wait=_JOB_LOOKUP_RETRY_WAIT,
            stop=stop_after_attempt(3),
            reraise=True,
        ):
            with attempt:
                jobs = await batch_client.list_namespaced_job(  # type: ignore
                    namespace=namespace,
                    label_selector=f"prefect.io/flow-run-id={flow_run_id}",
                    _request_timeout=_JOB_LOOKUP_REQUEST_TIMEOUT,
                )
        return jobs.items  # type: ignore
    except Exception as e:
        logger.error(f"Failed to get jobs for flow run {flow_run_id}: {e}")
        return None
    finally:
        if client is not None:
            await client.close()  # type: ignore


_JOB_LOOKUP_REQUEST_TIMEOUT = 30
_JOB_LOOKUP_RETRY_WAIT = wait_exponential_jitter(initial=1, max=60)


async def _read_job_uid(name: str, namespace: str) -> str | None:
    """Return the UID of the named job, or `None` if it doesn't exist."""
    client = await _get_kubernetes_client()
    try:
        job = await BatchV1Api(client).read_namespaced_job(  # type: ignore
            name=name,
            namespace=namespace,
            _request_timeout=_JOB_LOOKUP_REQUEST_TIMEOUT,
        )
    except ApiException as e:
        if e.status == 404:
            return None
        raise
    finally:
        await client.close()  # type: ignore
    return job.metadata.uid  # type: ignore


async def _job_still_exists(
    name: str, namespace: str, uid: str | None, logger: kopf.Logger
) -> bool | None:
    """Return whether the job behind a DELETED watch event still exists.

    A server-side label selector reports a job whose labels stop matching as
    DELETED even though the job still exists. Only a missing job, or a new job
    with the same name, confirms the deletion. Kopf doesn't retry raw event
    handlers, so transient lookup failures are retried here until the lookup
    succeeds or the handler is cancelled. Returns `None` if the lookup fails
    permanently, since that proves neither existence nor absence.
    """

    def log_retry(retry_state: RetryCallState) -> None:
        assert retry_state.outcome is not None
        assert retry_state.next_action is not None
        logger.warning(
            f"Failed to confirm deletion of job {name} (attempt"
            f" {retry_state.attempt_number}): {retry_state.outcome.exception()}."
            f" Retrying in {retry_state.next_action.sleep:.0f}s."
        )

    try:
        async for attempt in AsyncRetrying(
            retry=retry_if_exception(_is_transient_kubernetes_error),
            wait=_JOB_LOOKUP_RETRY_WAIT,
            before_sleep=log_retry,
            reraise=True,
        ):
            with attempt:
                current_uid = await _read_job_uid(name, namespace)
    except Exception as e:
        logger.warning(f"Failed to confirm deletion of job {name}: {e}")
        return None
    return current_uid is not None and current_uid == uid


def _flow_run_state_is_settled(state: State) -> bool:
    """Return whether the observer should leave a flow run in `state` alone."""
    return (
        state.is_final()
        or state.is_scheduled()
        or state.is_paused()
        or state.is_cancelling()
    )


async def _job_matches_pending_attempt(
    client: PrefectClient,
    flow_run_id: uuid.UUID,
    state: State,
    created_at: datetime,
    completed_at: datetime | None = None,
) -> bool:
    """
    Check that the job was created during the current PENDING attempt.

    Pending substates (e.g. `InfrastructurePending`) can be proposed after the job
    starts or completes, so trace newer substates back to the first PENDING state.
    """
    if not state.is_pending():
        return False
    # Kubernetes truncates creation timestamps to seconds. Allow a worker to
    # submit in the same second, but ignore a previous job that finished late.
    # Pendulum's `DateTime` (Python < 3.13) drops the tzinfo on arithmetic.
    cutoff = datetime.fromtimestamp(created_at.timestamp() + 1, tz=timezone.utc)
    if completed_at is not None:
        cutoff = min(completed_at, cutoff)
    if state.timestamp < cutoff:
        return True

    entered_at = state.timestamp
    history = await client.read_flow_run_states(flow_run_id)
    for previous in sorted(history, key=lambda s: s.timestamp, reverse=True):
        if not previous.is_pending():
            break
        entered_at = min(entered_at, previous.timestamp)
    return entered_at < cutoff


def _is_replacement_job(job: V1Job) -> bool:
    """Return whether another job for the flow run may still run it."""
    status = job.status
    if status is None or status.active:
        return True
    # A job between pod retries has no active pod but isn't finished. A finished
    # job can't take over: with the run still PENDING, it didn't start the flow.
    if status.succeeded or status.completion_time:
        return False
    return not any(
        condition.type in ("Complete", "Failed") and condition.status == "True"
        for condition in status.conditions or []
    )


@kopf.on.event(
    "batch",
    "v1",
    "jobs",
    labels=_observed_label_filters(),
)  # type: ignore
async def _mark_flow_run_as_crashed(  # pyright: ignore[reportUnusedFunction]
    event: kopf.RawEvent,
    name: str,
    labels: kopf.Labels,
    status: kopf.Status,
    logger: logging.Logger,
    spec: kopf.Spec,
    **kwargs: Any,
):
    """
    Marks a flow run as crashed if the corresponding job has failed, was deleted, or
    completed before the flow run started, and no other active jobs exist.
    """
    global orchestration_client
    if not (flow_run_id := labels.get("prefect.io/flow-run-id")):
        return

    logger.debug(
        f"Job event received - name: {name}, flow_run_id: {flow_run_id}, status: {status}"
    )
    backoff_limit = spec.get("backoffLimit", 6)

    # Check current job status from the event
    current_job_failed = status.get("failed", 0) > backoff_limit
    # A deleted job never retries, so nothing else finalizes the run. A deleted job
    # that succeeded (TTL sweeps land here) is handled as a succeeded job below.
    # Cancellation deletes jobs too, but leaves the run `CANCELLING`, which the check
    # below skips, as it now also does for a job that failed while cancelling.
    job_deleted = event["type"] == "DELETED" and not status.get("succeeded")
    # A succeeded job usually means the run is terminal, but the process can exit
    # 0 without ever starting the flow, leaving the run PENDING with nothing behind
    # it. Check the job's lifetime against the current pending attempt below.
    job_succeeded = bool(status.get("succeeded")) and not current_job_failed
    job_created_at = _parse_k8s_datetime(
        kwargs.get("meta", {}).get("creationTimestamp")
    )
    job_completed_at = _parse_k8s_datetime(status.get("completionTime"))

    # If the job is still active, don't mark as crashed
    if not (current_job_failed or job_deleted or job_succeeded):
        logger.debug(f"Job {name} is still active, skipping")
        return

    async def should_skip(state: State) -> bool:
        if _flow_run_state_is_settled(state):
            return True
        if not job_succeeded:
            return False
        if job_created_at is None or job_completed_at is None:
            return True
        assert orchestration_client is not None
        return not await _job_matches_pending_attempt(
            orchestration_client,
            uuid.UUID(flow_run_id),
            state,
            job_created_at,
            job_completed_at,
        )

    if orchestration_client is None:
        raise RuntimeError("Orchestration client not initialized")

    # Initial list events arrive for every existing job on startup, so limit
    # concurrent API calls for the initial check as the pod handler does.
    startup_limit: AbstractAsyncContextManager[Any] = nullcontext()
    if event["type"] is None:
        if _startup_event_semaphore is None:
            raise RuntimeError("Startup event semaphore not initialized")
        startup_limit = _startup_event_semaphore

    # Get the flow run to check its state
    async with startup_limit:
        try:
            flow_run = await orchestration_client.read_flow_run(
                flow_run_id=uuid.UUID(flow_run_id)
            )
        except ObjectNotFound:
            logger.debug(f"Flow run {flow_run_id} not found, skipping")
            return

        assert flow_run.state is not None, "Expected flow run state to be set"

        if await should_skip(flow_run.state):
            logger.debug(
                f"Flow run {flow_run_id} is in {flow_run.state.name!r}, skipping"
            )
            return

    uid = kwargs.get("uid")
    if event["type"] == "DELETED":
        job_exists = await _job_still_exists(name, kwargs["namespace"], uid, logger)
        if job_exists is not False:
            if job_exists:
                logger.debug(f"Job {name} still exists, skipping DELETED event")
            return

        # Lookup retries may have taken a while, so re-check the flow run.
        try:
            flow_run = await orchestration_client.read_flow_run(
                flow_run_id=uuid.UUID(flow_run_id)
            )
        except ObjectNotFound:
            logger.debug(f"Flow run {flow_run_id} not found, skipping")
            return
        assert flow_run.state is not None, "Expected flow run state to be set"
        if await should_skip(flow_run.state):
            logger.debug(
                f"Flow run {flow_run_id} is in {flow_run.state.name!r}, skipping"
            )
            return

    # Eagerly fetch pod logs while the flow run is still in a pre-connectivity
    # state (Pending / InfrastructurePending).  We capture them *before* the
    # 30-second reschedule-wait loop below because cluster GC (e.g.
    # ttlSecondsAfterFinished) may delete the failed pods in the meantime.
    # The captured logs are only forwarded later if we actually mark the run
    # as crashed (i.e. no replacement job appears). Pods of a succeeded job are
    # not crash diagnostics, so there is nothing to fetch for them.
    captured_pod_logs: list[_ContainerLogEntry] | None = None
    if flow_run.state.is_pending() and not job_succeeded:
        captured_pod_logs = await _fetch_crashed_pod_logs(
            flow_run_id=flow_run_id,
            job_name=name,
            namespace=kwargs["namespace"],
            logger=logger,
        )

    # In the case where a flow run is rescheduled due to a SIGTERM, it will show up as another active job if the
    # rescheduling was successful. If this is the case, we want to find the other active job so that we don't mark
    # the flow run as crashed.
    #
    # If the flow run is PENDING, it's possible that the job hasn't been created yet, so we'll wait and query new state
    # to make a determination.
    async def find_other_active_job() -> bool | None:
        # Check if there are any other jobs with this flow run label
        k8s_jobs = await _get_k8s_jobs(
            flow_run_id, namespace=kwargs["namespace"], logger=logger
        )
        if k8s_jobs is None:
            return None

        # Filter out the current job from the list. Compare by UID when
        # available, since a replacement job can reuse the same name.
        other_jobs = [
            job
            for job in k8s_jobs
            if (job.metadata.uid != uid if uid else job.metadata.name != name)  # type: ignore
        ]

        replacements = [job for job in other_jobs if _is_replacement_job(job)]
        if not job_succeeded or not replacements:
            return bool(replacements)

        # A previous attempt can still be winding down when this one exits.
        # Only the newest candidate needs checking. If its creation predates
        # this attempt, all the others do too. Treat unknown ages as active.
        created = [job.metadata.creation_timestamp for job in replacements]
        if None in created:
            return True
        assert orchestration_client is not None
        assert flow_run.state is not None
        return await _job_matches_pending_attempt(
            orchestration_client, uuid.UUID(flow_run_id), flow_run.state, max(created)
        )

    has_other_active_job: bool | None = None
    with anyio.move_on_after(30) as wait_scope:
        while True:
            has_other_active_job = await find_other_active_job()

            flow_run = await orchestration_client.read_flow_run(
                flow_run_id=uuid.UUID(flow_run_id)
            )
            assert flow_run.state is not None, "Expected flow run state to be set"
            if (
                not flow_run.state.is_pending()
                or has_other_active_job
                or await should_skip(flow_run.state)
            ):
                break

            logger.info(
                f"Flow run {flow_run_id} in state {flow_run.state!r} with no other active jobs, waiting for 5 seconds before checking again"
            )
            await anyio.sleep(5)

    if wait_scope.cancelled_caught:
        # The deadline can fire mid-sleep, so don't act on stale checks.
        has_other_active_job = await find_other_active_job()
        flow_run = await orchestration_client.read_flow_run(
            flow_run_id=uuid.UUID(flow_run_id)
        )
    assert flow_run.state is not None, "Expected flow run state to be set"
    if await should_skip(flow_run.state):
        logger.debug(f"Flow run {flow_run_id} is in {flow_run.state.name!r}, skipping")
        return

    if has_other_active_job is False:
        if job_succeeded:
            job_outcome = "completed before the flow run started"
            crash_message = "Kubernetes job completed before the flow run started"
        elif job_deleted:
            job_outcome = "was deleted"
            crash_message = "Kubernetes job was deleted"
        else:
            job_outcome = "has failed"
            crash_message = "No active or succeeded pods found for any job"
        logger.warning(
            f"Job {name} {job_outcome} and no other active jobs found for flow run {flow_run_id}, marking as crashed"
        )

        # A concurrent transition (another worker replica or an API call) may
        # move the run to a terminal state between our checks and this proposal,
        # in which case the server rejects the Crashed transition with an Abort.
        # Abort inherits from BaseException, so it bypasses kopf's Exception
        # handling and stops the Jobs watcher for this process. Treat it as an
        # expected no-op; let ordinary exceptions surface for kopf to retry.
        try:
            result_state = await propose_state(
                client=orchestration_client,
                state=Crashed(message=crash_message),
                flow_run_id=uuid.UUID(flow_run_id),
            )
        except Abort:
            logger.debug(
                f"Crash proposal for flow run {flow_run_id} aborted; run is already terminal",
                exc_info=True,
            )
            return

        # Only forward pod logs if the crash transition was accepted.
        # If the run advanced beyond Pending (e.g. to Running) during the
        # wait loop, propose_state will be rejected and we must not attach
        # stale crash logs to a live run.
        if captured_pod_logs and result_state.is_crashed():
            _send_crashed_pod_logs(
                flow_run_id=flow_run_id,
                entries=captured_pod_logs,
            )


def _related_resources_from_labels(labels: kopf.Labels) -> list[RelatedResource]:
    """Convert labels to related resources"""
    related: list[RelatedResource] = []
    if flow_run_id := labels.get("prefect.io/flow-run-id"):
        related.append(
            RelatedResource.model_validate(
                {
                    "prefect.resource.id": f"prefect.flow-run.{flow_run_id}",
                    "prefect.resource.role": "flow-run",
                    "prefect.resource.name": labels.get("prefect.io/flow-run-name"),
                }
            )
        )
    if deployment_id := labels.get("prefect.io/deployment-id"):
        related.append(
            RelatedResource.model_validate(
                {
                    "prefect.resource.id": f"prefect.deployment.{deployment_id}",
                    "prefect.resource.role": "deployment",
                    "prefect.resource.name": labels.get("prefect.io/deployment-name"),
                }
            )
        )
    if flow_id := labels.get("prefect.io/flow-id"):
        related.append(
            RelatedResource.model_validate(
                {
                    "prefect.resource.id": f"prefect.flow.{flow_id}",
                    "prefect.resource.role": "flow",
                    "prefect.resource.name": labels.get("prefect.io/flow-name"),
                }
            )
        )
    if work_pool_id := labels.get("prefect.io/work-pool-id"):
        related.append(
            RelatedResource.model_validate(
                {
                    "prefect.resource.id": f"prefect.work-pool.{work_pool_id}",
                    "prefect.resource.role": "work-pool",
                    "prefect.resource.name": labels.get("prefect.io/work-pool-name"),
                }
            )
        )
    if worker_name := labels.get("prefect.io/worker-name"):
        related.append(
            RelatedResource.model_validate(
                {
                    "prefect.resource.id": f"prefect.worker.kubernetes.{slugify(worker_name)}",
                    "prefect.resource.role": "worker",
                    "prefect.resource.name": worker_name,
                    "prefect.worker-type": "kubernetes",
                    "prefect.version": __version__,
                }
            )
        )
    return related


_observer_thread: threading.Thread | None = None
_stop_flag: threading.Event | None = None
_ready_flag: threading.Event | None = None


def _observer_thread_entry():
    global _stop_flag
    global _ready_flag
    _stop_flag = threading.Event()
    _ready_flag = threading.Event()

    namespaces = settings.observer.namespaces

    if namespaces:
        asyncio.run(
            kopf.operator(
                namespaces=namespaces,
                stop_flag=_stop_flag,
                ready_flag=_ready_flag,
                standalone=True,
                identity=uuid.uuid4().hex,
            )
        )
    else:
        asyncio.run(
            kopf.operator(
                clusterwide=True,
                stop_flag=_stop_flag,
                ready_flag=_ready_flag,
                standalone=True,
                identity=uuid.uuid4().hex,
            )
        )


def start_observer():
    """
    Start the observer in a separate thread.
    """
    global _observer_thread
    global _ready_flag

    # Suppress the warning about running the observer in a non-main thread. The starter of the observer
    # will handle the OS signals.
    class ThreadWarningFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            return (
                "OS signals are ignored: running not in the main thread"
                not in record.getMessage()
            )

    logging.getLogger("kopf._core.reactor.running").addFilter(ThreadWarningFilter())

    # Configure kopf logging to match Prefect's logging format
    from prefect.logging.configuration import PROCESS_LOGGING_CONFIG

    if PROCESS_LOGGING_CONFIG:
        console_formatter = (
            PROCESS_LOGGING_CONFIG.get("handlers", {})
            .get("console", {})
            .get("formatter")
        )
        if console_formatter == "json":
            # Configure kopf to use its own JSON formatter instead of Prefect's
            # which cannot serialize kopf internal objects
            from prefect_kubernetes._logging import KopfObjectJsonFormatter

            kopf_logger = logging.getLogger("kopf")
            kopf_handler = logging.StreamHandler(sys.stderr)
            kopf_handler.setFormatter(KopfObjectJsonFormatter())
            kopf_logger.addHandler(kopf_handler)
            # Turn off propagation to prevent kopf logs from being propagated to Prefect's JSON formatter
            # which cannot serialize kopf internal objects
            kopf_logger.propagate = False

    if _observer_thread is not None:
        return
    _observer_thread = threading.Thread(
        target=_observer_thread_entry, name="prefect-kubernetes-observer", daemon=True
    )
    _observer_thread.start()
    if _ready_flag:
        _ready_flag.wait()
        _ready_flag = None


def stop_observer():
    """
    Stop the observer thread.
    """
    global _stop_flag
    global _observer_thread
    if _stop_flag:
        _stop_flag.set()
    if _observer_thread:
        _observer_thread.join()
    _observer_thread = None
    _stop_flag = None
