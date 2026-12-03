"""Server-assigned native modeling workers and their bounded lifecycle evidence."""
import uuid
from contextlib import contextmanager

from django.db.models import F, Prefetch, Q

from access_control import mission_records
from deployment.reviews import digest
from execution_jobs import mission_journal
from execution_jobs.models import JobEvent, NativeJob

SOURCE = "execution_jobs/mission_workers.py"
PHASES = ("fitting", "result_prepared")


def conflict(code):
    from execution_jobs.service import JobConflict
    return JobConflict(code)


def make_scope(job_id, project_id, dataset_id, binding, plan_sha, parent_job_id):
    """A worker can perform one reviewed development fit for one job."""
    scope = {
        "job_id": str(job_id), "project_id": str(project_id), "dataset_id": dataset_id,
        "mission_version_id": binding["mission_version_id"], "mission_receipt_sha256": binding["mission_receipt_sha256"],
        "grant_sha256": binding["grant_sha256"], "training_sha256": plan_sha,
        "parent_job_id": parent_job_id, "role": "modeling", "action": "train", "partition": "development",
    }
    return {**scope, "worker_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "declarai:native-worker:" + digest(scope)))}


def verified_scope(job, first):
    """An independent admission decision pins the scope; historical jobs retain missing evidence."""
    spec = job.specification
    runtime = spec.get("runtime")
    sources = runtime.get("sources") if isinstance(runtime, dict) else None
    marker = sources.get(SOURCE) if isinstance(sources, dict) else None
    return verified_scope_fields(job, first, spec.get("worker"), spec.get("mission_authority"),
                                 spec.get("training_sha256"), marker)


def verified_scope_fields(job, first, worker, binding, plan_sha, marker):
    decision = first.detail.get("decision", {}) if first and isinstance(first.detail, dict) else {}
    if not isinstance(decision, dict):
        raise conflict("mission_worker_scope_changed")
    pinned = decision.get("worker_scope_sha256")
    if worker is None and pinned is None and not marker:
        return None
    if (not isinstance(worker, dict) or not isinstance(binding, dict) or not marker
            or pinned != digest(worker) or decision.get("worker_id") != worker.get("worker_id")):
        raise conflict("mission_worker_scope_changed")
    expected = make_scope(job.pk, job.project_id, job.dataset_id, binding, plan_sha, worker.get("parent_job_id"))
    if (worker != expected or first.detail.get("decision_sha256") != digest(decision)
            or decision.get("parent_job_id") != worker["parent_job_id"]):
        raise conflict("mission_worker_scope_changed")
    return worker


def validate_parent(parent_id, project_id, dataset_id, binding, plan_sha):
    if parent_id is None:
        return
    parent = NativeJob.objects.filter(pk=parent_id, project_id=project_id, dataset_id=dataset_id,
                                      state__in=("running", "succeeded")).defer("result").first()
    if not parent or not isinstance(parent.specification, dict):
        raise conflict("mission_parent_unavailable")
    parent_binding = parent.specification.get("mission_authority")
    if (not isinstance(parent_binding, dict)
            or parent_binding.get("mission_receipt_sha256") != binding["mission_receipt_sha256"]
            or parent_binding.get("mission_version_id") != binding["mission_version_id"]
            or parent.specification.get("training_sha256") != plan_sha):
        raise conflict("mission_parent_unavailable")
    progress = worker_progress(parent)
    if progress["worker_id"] is None:
        raise conflict("mission_parent_unavailable")


def worker_progress(job):
    """Project metadata only; never return a lease, training input or candidate payload."""
    events = list(job.events.all()[:mission_journal.MAX_EVENTS + 1])
    worker = verified_scope(job, events[0] if events else None)
    return _progress(job, events, job.specification["mission_authority"],
                     job.specification.get(mission_journal.CONTEXT_KEY), worker,
                     mission_journal._requires_decision(job.specification))


def _progress(job, events, binding, pin, worker, requires_decision):
    if (len(events) != job.revision or len(events) < 2 or events[1].event_type != "mission_reserved"
            or events[1].detail != binding):
        raise conflict("mission_reservation_changed")
    history = mission_journal._history(job, events, pin)
    context = history[0] if history else {}
    if history:
        last = history[2]
        if (last["state"], last["attempt"], last["reason_code"], last["result_sha256"]) != (
                job.state, job.attempts, job.reason_code, job.result_sha256 or None):
            raise conflict("mission_worker_scope_changed")
    if worker and history and history[2].get("worker_expires_at") not in (None, job.expires_at.isoformat()):
        raise conflict("mission_worker_scope_changed")
    if not history and (worker or requires_decision):
        raise mission_journal.JournalUnavailable("The required admission decision is missing.")
    checkpoint = {"mission_reserved": "reserved", "started": "claimed", "succeeded": "published"}.get(
        events[-1].event_type, events[-1].event_type)
    return {"job_id": str(job.pk), "grant_id": binding["grant_id"], "grant_version_id": context.get("approval_id"),
            "parent_job_id": worker["parent_job_id"] if worker else None, "worker_id": worker["worker_id"] if worker else None,
            "role": worker["role"] if worker else "unrecorded", "state": job.state, "attempts": job.attempts,
            "checkpoint": checkpoint if worker else "legacy_unrecorded", "revision": job.revision,
            "reserved_seconds": binding["runtime_seconds"]}


def mission_jobs(project_id, mission_version_id):
    from execution_jobs.mission_execution import BINDING_FIELDS, _verified_history

    mid = str(mission_version_id)
    limit = mission_records.contracts._LIMITS["max_actions"]
    # The operator view does not materialize training plans, model outputs or input files.
    jobs = list(NativeJob.objects.filter(project_id=project_id, specification__mission_authority__mission_version_id=mid)
                .only("id", "dataset_id", "project_id", "revision", "attempts", "state", "reason_code", "result_sha256", "expires_at")
                .annotate(binding=F("specification__mission_authority"), worker=F("specification__worker"),
                          plan=F("specification__training_sha256"), pin=F("specification__decision_context_sha256"),
                          marker=Q(specification__runtime__sources__has_key=SOURCE),
                          journal_marker=Q(specification__runtime__sources__has_key=mission_journal.JOURNAL_SOURCE))
                .prefetch_related(Prefetch("events", queryset=JobEvent.objects.only(
                    "job_id", "revision", "event_type", "created_at", "actor_snapshot", "detail")[:mission_journal.MAX_EVENTS + 1],
                    to_attr="worker_events")).order_by("created_at", "id")[:limit + 1])
    if not _verified_history(project_id, mid, {job.pk: job.binding for job in jobs}, limit):
        raise conflict("mission_reservation_changed")
    rows = []
    for job in jobs:
        if not isinstance(job.binding, dict) or set(job.binding) != set(BINDING_FIELDS):
            raise conflict("mission_reservation_changed")
        worker = verified_scope_fields(job, job.worker_events[0] if job.worker_events else None,
                                       job.worker, job.binding, job.plan, job.marker)
        rows.append(_progress(job, job.worker_events, job.binding, job.pin, worker, job.journal_marker))
    return rows


def record_phase(identifier, token, deadline, phase, result=None):
    from execution_jobs import mission_execution, service

    with service.locked(write=True):
        job = mission_execution.jobs_with_enrollment().select_for_update().defer("result").get(pk=identifier)
        service._checkpoint_guards(job, token, deadline)
        grant = mission_execution.boundary_grant(job)
        # The stage is durable before the fit begins or publication is attempted.
        if phase not in PHASES or not grant:
            raise conflict("mission_worker_scope_changed")
        detail = {"prepared_result_sha256": digest(result)} if phase == "result_prepared" else {}
        service.record(job, phase, live_grant=grant, detail=detail, update_fields=["revision"])
        service._checkpoint_guards(job, token, deadline)


def dispatch_candidates(due):
    """Paused work must not occupy the bounded dispatch page. Claim rechecks under lock."""
    from django.db.models import CharField, Exists, OuterRef, Subquery, Value
    from django.db.models.fields.json import KeyTextTransform
    from django.db.models.functions import Concat
    from access_control.models import MissionContractVersion

    # A reservation is indexed by job ID and records the immutable mission ID.
    # Ordinary recovery can therefore skip opaque job specifications entirely.
    from execution_jobs.mission_execution import RESERVATION

    stream = Concat(Value("control:"), KeyTextTransform("mission_version_id", OuterRef("detail")), output_field=CharField())
    latest = MissionContractVersion.objects.filter(stream=stream).order_by("-sequence").annotate(
        control=KeyTextTransform("state", "receipt")).values("control")[:1]
    held = JobEvent.objects.filter(job_id=OuterRef("pk"), event_type=RESERVATION).alias(
        control=Subquery(latest, output_field=CharField())).filter(control__in=("paused", "cancelled"))
    return list(due.filter(~Exists(held)).values_list("pk", flat=True)[:100])


@contextmanager
def delivery_guard(identifier):
    """Only a mission delivery serializes its bounded broker write with operator controls."""
    from execution_jobs import mission_execution, service

    enrolled = mission_execution.jobs_with_enrollment().filter(pk=identifier).filter(
        Q(mission_enrolled=True) | Q(specification__has_key="mission_authority")).exists()
    if not enrolled:
        yield True  # A submitted job's enrollment is immutable.
        return
    with service.locked(write=True):
        row = NativeJob.objects.filter(pk=identifier, state="queued").values(
            "project_id", "specification__mission_authority").first()
        binding = row and row["specification__mission_authority"]
        allowed = False
        if isinstance(binding, dict) and set(binding) == set(mission_execution.BINDING_FIELDS):
            try:
                allowed = mission_execution.control_state(row["project_id"], binding) == "active"
            except service.JobConflict:
                # A damaged control blocks this mission while other queues remain dispatchable.
                pass
        yield allowed
