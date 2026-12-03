"""Bind native development training to reviewed mission authority and its original budget."""
from datetime import datetime
import uuid

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from access_control import mission_records as records
from access_control.models import MissionContractVersion, ProjectDataset, ProjectPolicy
from deployment.scoring_receipts import require_digest
from execution_jobs.mission_workers import mission_jobs, worker_progress  # noqa: F401
from execution_jobs.models import JobEvent, NativeJob

RESERVATION = "mission_reserved"
BINDING_FIELDS = ("grant_id", "grant_sha256", "mission_version_id", "mission_receipt_sha256", "runtime_seconds")


def _conflict(reason):
    from execution_jobs.service import JobConflict

    return JobConflict(reason)


def grant_ref(value):
    if not isinstance(value, dict) or set(value) != {"grant_id", "grant_sha256"}:
        raise ValueError("Supply the exact grant_id and grant_sha256 for the mission.")
    identifier = str(uuid.UUID(str(value["grant_id"])))
    if value["grant_id"] != identifier:
        raise ValueError("Supply a canonical grant UUID.")
    return {"grant_id": identifier, "grant_sha256": require_digest(value["grant_sha256"])}


def lock_policy(file_id):
    """Queue lock first. Lock the policy and dataset before taking project locks."""
    from django.conf import settings

    if settings.DECLARAI_RUNTIME_PROFILE == "private":
        # In private mode project governance already applies without a singleton.
        ProjectPolicy.objects.get_or_create(pk=1)
    try:
        records._lock_installation()
    except records.ContractConflict as exc:
        raise _conflict("mission_governance_unavailable") from exc
    ProjectDataset.objects.select_for_update().get(dataset_id=file_id)


def require_unbound_manual_plan(project_id, dataset_id, plan_sha=None, *, actions=("train",)):
    """Apply authored modeling limits to manual adapters and fence an enrolled exact plan."""
    policy = Q(stream__in=(records.INSTALLATION, records._stream(records.PROJECT, project_id)))
    versions = MissionContractVersion.objects
    if plan_sha:
        stream = records._stream(records.MISSION, project_id)
        if not versions.filter(policy | Q(stream=stream)).exists():
            return
        # The audit event independently records the dataset. A damaged mission
        # document cannot erase enrollment by losing its own plan or dataset ID.
        candidates = versions.select_related("event").filter(stream=stream).filter(
            Q(event__resource__file_id=dataset_id) | Q(receipt__dataset_id=dataset_id)
        )
        for candidate in candidates.iterator():
            try:
                receipt = records._read(candidate)
            except records.ContractConflict as exc:
                raise _conflict("mission_evidence_invalid") from exc
            if receipt.get("dataset_id") != dataset_id or candidate.event.resource.get("file_id") != dataset_id:
                raise _conflict("mission_evidence_invalid")
            if receipt["document"]["training_sha256"] == plan_sha:
                raise _conflict("mission_grant_required")
    if not versions.filter(policy).exists():
        return
    try:
        installation, project = records._policy_pair(project_id)
    except records.ContractConflict as exc:
        raise _conflict("mission_policy_stale") from exc
    if records._stale(installation, project):
        raise _conflict("mission_policy_stale")
    rules = {row["action"]: row for row in project["effective_rules"] if row["stage"] == "modeling"}
    for action in actions:
        if action not in rules or any(origin != "mandatory" for origin in
                                      (*rules[action]["origins"].values(), *project["limit_origins"].values())):
            raise _conflict("mission_grant_required")


def legacy_actions(operation):
    # Legacy SFS/HPO fit candidate models and select among them. The ordinary
    # training and champion adapters only perform their named fits.
    return ("train", "tune") if operation in ("sfs", "hpo") else ("train",)


def read_grant(ref, actor_id, project_id, dataset_id, job_id, *, lock=False):
    from access_control import mission_grants

    try:
        grant = mission_grants.execution_grant(**grant_ref(ref), actor_id=actor_id, project_id=project_id,
                                               dataset_id=dataset_id, job_id=job_id, lock=lock)
    except (records.ContractConflict, ValueError) as exc:
        raise _conflict("mission_grant_unavailable") from exc
    if (grant["stage"] != "modeling" or grant["action"] != "train" or grant["partitions"] != ["development"]
            or grant["issued_to_actor_id"] != actor_id or grant["dataset_id"] != dataset_id):
        raise _conflict("mission_scope_mismatch")
    check_clock(grant)
    return grant


def check_clock(grant):
    now = timezone.now()
    if now >= datetime.fromisoformat(grant["expires_at"]):
        raise _conflict("mission_grant_expired")
    supervision = grant.get("supervision_until")
    if grant["mode"] == "hotl" and (not supervision or now >= datetime.fromisoformat(supervision)):
        raise _conflict("mission_supervision_unavailable")


def verify_plan(grant, plan, plan_sha):
    if (grant["dataset_sha256"] != plan["source"]["sha256"] or grant["training_sha256"] != plan_sha
            or grant["prediction_contract_sha256"] != plan["prediction_contract"]["sha256"]
            or plan["options"]["data_role"] != "development_only"):
        raise _conflict("mission_plan_changed")


def _reservations(project_id, **detail_filters):
    return JobEvent.objects.filter(job__project_id=project_id, event_type=RESERVATION, **detail_filters)


def _verified_history(project_id, mission_id, bindings, limit):
    """A restored reservation must agree with its job and exact historical approval."""
    if len(bindings) > limit:
        return False
    events = _reservations(project_id).filter(Q(detail__mission_version_id=mission_id) | Q(job_id__in=bindings))
    reserved = list(events.order_by().values_list("job_id", "detail")[:limit + 1])
    if len(reserved) != len(bindings) or dict(reserved) != bindings:
        return False
    if not bindings:
        return True
    expected = {}
    for binding in bindings.values():
        if (not isinstance(binding, dict) or set(binding) != set(BINDING_FIELDS)
                or type(binding["runtime_seconds"]) is not int or binding["runtime_seconds"] < 1):
            return False
        try:
            ref = grant_ref({k: binding[k] for k in ("grant_id", "grant_sha256")})
        except ValueError:
            return False
        sha = ref["grant_sha256"]
        if sha in expected and expected[sha] != binding:
            return False
        expected[sha] = binding
    approvals = MissionContractVersion.objects.select_related("event").filter(
        stream__in=["grant:" + entry["grant_id"] for entry in expected.values()],
        receipt_sha256__in=expected, event__project_id=project_id,
    )
    for row in approvals[:limit + 1]:
        try:
            approval = records._read(row)
        except records.ContractConflict:
            return False
        binding = expected.pop(row.receipt_sha256, None)
        if (not binding or approval.get("operation") != "approve"
                or any(approval.get(k) != binding[k] for k in BINDING_FIELDS if k != "grant_sha256")):
            return False
    return not expected


def grant_usage(project_id, grant_id, mission_version_id):
    """Count durable jobs even after cancellation and detect missing or contradictory evidence."""
    from execution_jobs import service

    mission_id = str(mission_version_id)
    limit = records.contracts._LIMITS["max_actions"]
    admitted = NativeJob.objects.filter(project_id=project_id, specification__mission_authority__mission_version_id=mission_id)
    rows = admitted.order_by("-created_at", "-pk").values_list(
        "pk", "specification__mission_authority", "state", "attempts", "reason_code", "revision", "created_at", "finished_at",
    )[:limit + 1]
    jobs, bindings = [], {}
    active = reserved_seconds = used = 0
    for pk, binding, state, attempts, reason, revision, created, finished in rows:
        bindings[pk] = binding
        active += state not in service.TERMINAL
        seconds = binding.get("runtime_seconds")
        if type(seconds) is int and seconds > 0:
            reserved_seconds += seconds
        if binding.get("grant_id") == str(grant_id):
            used += 1
            if len(jobs) < 20:
                jobs.append({"id": str(pk), "state": state, "attempts": attempts, "reason_code": reason,
                             "revision": revision, "created_at": created.isoformat(),
                             "finished_at": finished.isoformat() if finished else None})
    return {"verified": _verified_history(project_id, mission_id, bindings, limit),
            "jobs": jobs, "used": used, "mission_used": len(bindings),
            "mission_active": active, "mission_reserved_seconds": reserved_seconds}


def control_state(project_id, binding):
    from access_control.mission_operations import control_state as current
    return current(project_id, binding["mission_version_id"], binding["mission_receipt_sha256"])


def reserve(grant, project_id):
    state = control_state(project_id, grant)
    if state != "active":
        raise _conflict("mission_paused" if state == "paused" else "mission_cancelled")
    usage = grant_usage(project_id, grant["grant_id"], grant["mission_version_id"])
    if not usage["verified"]:
        raise _conflict("mission_reservation_changed")
    if usage["used"] >= grant["max_uses"] or usage["mission_used"] >= grant["max_actions"]:
        raise _conflict("mission_action_budget_exhausted")
    if usage["mission_active"] >= grant["max_parallel_jobs"]:
        raise _conflict("mission_parallel_limit_reached")
    if usage["mission_reserved_seconds"] + grant["runtime_seconds"] > grant["max_runtime_seconds"]:
        raise _conflict("mission_runtime_budget_exhausted")
    return {key: grant[key] for key in BINDING_FIELDS}


def recheck(job, *, lock=False):
    """Verify independent reservation and live grant before allowing numerical work."""
    from deployment.reviews import digest
    from execution_jobs.service import execution_scope_bindings

    spec = job.specification
    binding = spec.get("mission_authority")
    events = JobEvent.objects.filter(job_id=job.pk, event_type=RESERVATION)
    if "mission_authority" not in spec:
        if job.mission_enrolled:
            raise _conflict("mission_reservation_changed")
        require_unbound_manual_plan(job.project_id, job.dataset_id, spec.get("training_sha256"))
        return None
    if (not isinstance(binding, dict) or set(binding) != set(BINDING_FIELDS)
            or list(events.values_list("detail", flat=True)[:2]) != [binding]):
        raise _conflict("mission_reservation_changed")
    from execution_jobs.mission_workers import verified_scope

    first = JobEvent.objects.filter(job_id=job.pk, revision=1).only("detail").first()
    worker = verified_scope(job, first)
    if worker:
        # A recovered lease must still observe the wall-clock deadline signed on first claim.
        start = JobEvent.objects.filter(job_id=job.pk, event_type="started").values_list("detail", flat=True).first()
        decision = start.get("decision") if isinstance(start, dict) else None
        # Running work always requires its first claim. Its numerical checkpoints
        # can verify that receipt without reading the attempt counter.
        if job.state != "queued" or start is not None or job.attempts:
            if (not isinstance(decision, dict) or start.get("decision_sha256") != digest(decision)
                    or decision.get("worker_id") != worker["worker_id"] or decision.get("attempt") != 1
                    or decision.get("worker_expires_at") != job.expires_at.isoformat()):
                raise _conflict("mission_worker_scope_changed")
    execution_scope_bindings(job)
    grant = read_grant({"grant_id": binding["grant_id"], "grant_sha256": binding["grant_sha256"]},
                       job.authority["actor_id"], job.project_id, job.dataset_id, job.pk, lock=lock)
    if any(grant[key] != value for key, value in binding.items()):
        raise _conflict("mission_reservation_changed")
    if not isinstance(spec.get("training"), dict) or digest(spec["training"]) != spec.get("training_sha256"):
        raise _conflict("mission_plan_changed")
    verify_plan(grant, spec["training"], spec["training_sha256"])
    return grant


def jobs_with_enrollment():
    """Fetch the independent reservation marker in the same indexed read as the job."""
    reserved = JobEvent.objects.filter(job_id=OuterRef("pk"), event_type=RESERVATION)
    return NativeJob.objects.annotate(mission_enrolled=Exists(reserved))


def boundary_grant(job):
    """Fence immutable job enrollment, including restored rows relabelled as another kind."""
    from execution_jobs import legacy_execution, training_search

    if job.specification["kind"] == training_search.KIND:
        lock_policy(job.dataset_id)
        return recheck(job, lock=True)
    if "mission_authority" in job.specification or job.mission_enrolled:
        raise _conflict("mission_reservation_changed")
    if job.specification["kind"] == legacy_execution.KIND:
        plan = job.specification.get("legacy")
        if isinstance(plan, dict) and plan.get("operation") in legacy_execution.OPERATIONS:
            lock_policy(job.dataset_id)
            require_unbound_manual_plan(job.project_id, job.dataset_id, actions=legacy_actions(plan["operation"]))
    return None


def recheck_recovery(job):
    """Only enrolled jobs require decoding their specification to authorize another delivery."""
    if job.mission_enrolled:
        from execution_jobs import training_search

        if not isinstance(job.specification, dict) or job.specification.get("kind") != training_search.KIND:
            raise _conflict("mission_reservation_changed")
        lock_policy(job.dataset_id)
        return recheck(job, lock=True)


def cancel_mission_jobs(project_id, mission_version_id, actor, control_id):
    """Caller holds the queue lock. The control receipt and all affected jobs commit together."""
    identifiers = _reservations(project_id, detail__mission_version_id=str(mission_version_id)).values("job_id")
    _cancel(identifiers, actor, "mission_cancelled", {"mission_control_id": str(control_id)})


def intervene(project_id, grant_id, actor, receipt=None):
    identifiers = _reservations(project_id, detail__grant_id=str(grant_id)).values("job_id")
    detail = {"intervention_id": receipt["version_id"], "intervention_sha256": receipt["receipt_sha256"]} if receipt else {}
    _cancel(identifiers, actor, "mission_grant_revoked", detail)


def _cancel(identifiers, actor, reason, reference):
    """Caller holds queue and policy locks. Noninterruptible fits cannot publish afterward."""
    from execution_jobs import service

    for job in NativeJob.objects.select_for_update().filter(pk__in=identifiers, state__in=("queued", "running")):
        job.state = "cancelled" if job.state == "queued" else "cancel_requested"
        job.reason_code = reason
        if job.state == "cancelled":
            job.finished_at = timezone.now()
        detail = {"reason_code": reason, **reference}
        job.mission_enrolled = True
        service.record(job, job.state, actor=actor, source="project_member", detail=detail,
                       update_fields=["state", "reason_code", "finished_at", "revision"])
