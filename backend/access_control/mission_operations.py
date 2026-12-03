"""Reviewed mission-level interventions. All queue effects and their authorization commit together."""
import uuid

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Q

from access_control import mission_records as records, projects
from access_control.mission_contracts import contract_digest
from access_control.models import ProjectAuthorityEvent, ProjectDataset
from deployment.scoring_receipts import require_digest
from execution_jobs import mission_execution, service
from execution_jobs.models import JobEvent

OPERATION = "mission_control"
TRANSITIONS = {"active": {"pause": "paused", "cancel": "cancelled"},
               "paused": {"resume": "active", "cancel": "cancelled"}, "cancelled": {}}
EFFECT_KEY = {"queued": "queued", "running": "running", "cancel_requested": "cancellation_requested",
              "cancelled": "cancelled", "succeeded": "published", "blocked": "blocked", "failed": "failed"}
_INSPECT = object()


def _require(condition):
    if not condition:
        raise records.ContractConflict("The mission execution evidence is missing or inconsistent.")


def _mission(project_id, mission_id):
    row = records._rows(records.MISSION, project_id).get(pk=mission_id)
    try:
        mission = records._read(row)
        event, authority = row.event, mission["publication_authority"]
        _require(str(event.project_id) == str(project_id) == mission["document"]["project_id"]
                 and mission["dataset_id"] == event.resource.get("file_id") == mission["document"]["dataset_id"]
                 and mission["sha256"] == contract_digest(mission["document"])
                 and event.authority_source == authority["source"] == "browser_session"
                 and authority["role"] == "developer" and type(authority["actor_id"]) is int
                 and event.actor_snapshot.get("id") == authority["actor_id"]
                 and event.actor_id in (None, authority["actor_id"]))
        return mission
    except (KeyError, TypeError, AttributeError) as exc:
        raise records.ContractConflict("The mission declaration or its authority record is incomplete.") from exc


def _request_digest(data, actor_id, project_id, mission):
    return contract_digest({"request": data, "actor_id": actor_id, "project_id": str(project_id),
                            "mission_receipt_sha256": mission["receipt_sha256"]})


def _validate(data):
    if not isinstance(data, dict) or set(data) != {"request_id", "operation", "expected_snapshot_sha256"}:
        raise ValueError("Supply the request ID, operation and displayed execution fingerprint.")
    identifier = data["request_id"]
    if not isinstance(identifier, str) or len(identifier) != 36 or str(uuid.UUID(identifier)) != identifier:
        raise ValueError("Supply a canonical request UUID.")
    if not isinstance(data["operation"], str) or data["operation"] not in {"pause", "resume", "cancel"}:
        raise ValueError("Choose pause, resume or cancel.")
    require_digest(data["expected_snapshot_sha256"])


def _can_control(actor_id, role, mission):
    return role == "admin" or (role == "developer" and actor_id == mission["publication_authority"]["actor_id"])


def _verify_changes(project_id, mission, controls, *, entire_history=True):
    # Both the native transition and the control receipt must survive a restore.
    # Use the immutable event revision even after a running worker acknowledges cancellation.
    expected = {}
    for control in controls:
        for change in control["job_changes"]:
            key = (control["version_id"], change["job_id"], change["revision"])
            _require(key not in expected and control["operation"] == "cancel"
                     and change["revision"] == change["previous_revision"] + 1
                     and (change["previous_state"], change["state"]) in
                     {("queued", "cancelled"), ("running", "cancel_requested")})
            expected[key] = (change["state"], control["publication_authority"]["actor_id"])
    links = Q(detail__mission_control_id__in=[item["version_id"] for item in controls])
    if entire_history:
        # Detect the independent job-side link even if both the authorization
        # event and its version were omitted from a restore.
        links |= Q(job__specification__mission_authority__mission_version_id=mission["version_id"],
                   detail__has_key="mission_control_id")
    events = JobEvent.objects.filter(links, job__project_id=project_id)
    for event in events.values("detail", "job_id", "revision", "actor_snapshot", "event_type",
                               "job__specification__mission_authority__mission_version_id").iterator():
        key = (event["detail"]["mission_control_id"], str(event["job_id"]), event["revision"])
        _require(event["job__specification__mission_authority__mission_version_id"] == mission["version_id"]
                 and expected.pop(key, None) == (event["event_type"], event["actor_snapshot"].get("id"))
                 and event["detail"].get("reason_code") == "mission_cancelled")
        decision = event["detail"].get("decision")
        if decision is not None:
            _require(decision["mission_control_id"] == key[0] and decision["source"] == "project_member"
                     and decision["reason_code"] == "mission_cancelled" and decision["state"] == event["event_type"]
                     and decision["actor_id"] == event["actor_snapshot"]["id"]
                     and contract_digest(decision) == event["detail"]["decision_sha256"])
    _require(not expected)


def _controls(project_id, mission):
    """Verify the complete predecessor chain and its independently indexed authority events."""
    mid = mission["version_id"]
    state, previous, last = "active", mission["receipt_sha256"], None
    # Include both independent links. A missing version or a damaged stream must
    # never reset a previously paused or cancelled mission to the initial state.
    events = ProjectAuthorityEvent.objects.filter(
        Q(project_id=project_id, operation=OPERATION, resource__mission_version_id=mid)
        | Q(missioncontractversion__stream="control:" + mid)
    ).select_related("missioncontractversion").order_by("missioncontractversion__sequence")
    try:
        for sequence, event in enumerate(events.iterator(chunk_size=32), 1):
            row = event.missioncontractversion
            item = records._read(row)
            actor = item["publication_authority"]
            data = {k: item[k] for k in ("request_id", "operation", "expected_snapshot_sha256")}
            _validate(data)
            _require(item["kind"] == OPERATION and item["schema_version"] == 1
                     and item["mission_version_id"] == mid == event.resource.get("mission_version_id")
                     and str(event.project_id) == str(project_id) == item["project_id"]
                     and item["mission_receipt_sha256"] == mission["receipt_sha256"]
                     and item["dataset_id"] == event.resource["file_id"] == mission["dataset_id"]
                     and item["request_id"] == item["version_id"] and item["sequence"] == sequence
                     and item["previous_control_sha256"] == previous == event.resource["previous_control_sha256"]
                     and item["previous_state"] == state and item["operation"] == event.resource["operation"]
                     and item["state"] == TRANSITIONS[state].get(item["operation"]) == event.resource["state"]
                     and item["recorded_at"] == event.recorded_at.isoformat()
                     and actor["source"] == event.authority_source == "browser_session"
                     and type(actor["actor_id"]) is int and actor["actor_id"] == event.actor_snapshot["id"]
                     and event.actor_id in (None, actor["actor_id"]) and _can_control(actor["actor_id"], actor["role"], mission)
                     and item["sha256"] == event.resource["document_sha256"] == event.request_sha256
                     == _request_digest(data, actor["actor_id"], project_id, mission))
            _verify_review(mission, last, item)
            state, previous, last = item["state"], item["receipt_sha256"], item
            yield item
        # Cancellation is terminal; it is the only operation that changes jobs.
        _verify_changes(project_id, mission, [last] if state == "cancelled" else [])
    except (KeyError, ValueError, TypeError, ObjectDoesNotExist, AttributeError) as exc:
        raise records.ContractConflict("The mission execution evidence is missing or inconsistent.") from exc


def control_history(project_id, mission_version_id):
    return list(_controls(project_id, _mission(project_id, mission_version_id)))


def _head_and_retry(project_id, mission, identifier=None):
    # Exhaust the verifier before exposing the result. Queue checks retain only
    # the head and an optional exact retry, irrespective of the number of pauses.
    last = retry = None
    for last in _controls(project_id, mission):
        if last["version_id"] == identifier:
            retry = last
    return last, retry


def control_state(project_id, mission_id, mission_sha256):
    """Check the original mission receipt and control history under the caller's queue lock."""
    try:
        mission = _mission(project_id, mission_id)
        _require(mission["receipt_sha256"] == mission_sha256)
        last, _ = _head_and_retry(project_id, mission)
        return last["state"] if last else "active"
    except (ObjectDoesNotExist, KeyError, ValueError, TypeError, AttributeError) as exc:
        raise service.JobConflict("mission_control_invalid") from exc


def _view(mission, last, jobs):
    effects = dict.fromkeys(EFFECT_KEY.values(), 0)
    for job in jobs:
        _require(job["state"] in EFFECT_KEY and type(job["attempts"]) is int and job["attempts"] >= 0
                 and type(job["reserved_seconds"]) is int and job["reserved_seconds"] > 0)
        effects[EFFECT_KEY[job["state"]]] += 1
    effects["started_unpublished"] = sum(job["attempts"] > 0 and job["state"] != "succeeded" for job in jobs)
    budget = {**mission["limits"], "actions_used": len(jobs),
              "active_jobs": sum(job["state"] not in service.TERMINAL for job in jobs),
              "reserved_seconds": sum(job["reserved_seconds"] for job in jobs)}
    _require(budget["actions_used"] <= budget["max_actions"] and budget["active_jobs"] <= budget["max_parallel_jobs"]
             and budget["reserved_seconds"] <= budget["max_runtime_seconds"])
    return {"mission_version_id": mission["version_id"], "mission_receipt_sha256": mission["receipt_sha256"],
            "revision": last["sequence"] if last else 0, "state": last["state"] if last else "active",
            "control_sha256": last["receipt_sha256"] if last else mission["receipt_sha256"],
            "budget": budget, "effects": effects, "jobs": jobs}


def _fingerprint(view, authority, binding_revision):
    return contract_digest({"snapshot": view, "actor_id": authority["actor_id"], "role": authority["role"],
                            "membership_revision": authority["membership_revision"],
                            "dataset_binding_revision": binding_revision})


def _snapshot(project_id, scope, dataset, mission, last):
    view = _view(mission, last, mission_execution.mission_jobs(project_id, mission["version_id"]))
    fingerprint = _fingerprint(view, scope, dataset["binding_revision"])
    operations = list(TRANSITIONS[view["state"]]) if _can_control(scope["actor_id"], scope["role"], mission) else []
    return {**view, "snapshot_sha256": fingerprint, "allowed_operations": operations, "last_control": last}


def _changes(before, after, operation):
    changes = []
    by_id = {job["job_id"]: job for job in after["jobs"]}
    _require(len(by_id) == len(before["jobs"]))
    for prior in before["jobs"]:
        job_id = prior["job_id"]
        _require(job_id in by_id)
        current = by_id[job_id]
        target = {"queued": "cancelled", "running": "cancel_requested"}.get(prior["state"]) if operation == "cancel" else None
        if target:
            _require(current["state"] == target and current["revision"] == prior["revision"] + 1)
            changes.append({"job_id": job_id, "previous_state": prior["state"], "state": target,
                            "previous_revision": prior["revision"], "revision": current["revision"]})
        else:
            _require(prior == current)
    return changes


def _verify_review(mission, last, receipt):
    """Recreate the exact reviewed scope, budget, jobs and checkpoint revisions from sealed evidence."""
    jobs = receipt["reviewed_jobs"]
    before = _view(mission, last, jobs)
    binding = receipt["dataset_binding_revision"]
    _require(binding == mission["data_binding"]["binding_revision"]
             and before["budget"] == receipt["budget_before"] and before["effects"] == receipt["effects_before"]
             and _fingerprint(before, receipt["publication_authority"], binding) == receipt["expected_snapshot_sha256"])
    after_jobs = [dict(job) for job in jobs]
    changes = {change["job_id"]: change for change in receipt["job_changes"]}
    for job in after_jobs:
        if job["job_id"] in changes:
            change = changes[job["job_id"]]
            job.update(state=change["state"], revision=change["revision"])
    after = _view(mission, last, after_jobs)
    _require(_changes(before, after, receipt["operation"]) == receipt["job_changes"]
             and after["budget"] == receipt["budget_after"] and after["effects"] == receipt["effects_after"])


def _apply(actor, project_id, scope, dataset, mission, last, before, data):
    operation = data["operation"]
    if data["expected_snapshot_sha256"] != before["snapshot_sha256"]:
        raise records.ContractConflict("Mission execution changed. Refresh the jobs and effects before confirming.")
    if operation not in TRANSITIONS[before["state"]]:
        raise records.ContractConflict("This operation is unavailable in the current mission state.")
    if operation == "cancel":
        mission_execution.cancel_mission_jobs(project_id, mission["version_id"], actor, data["request_id"])
        after = _snapshot(project_id, scope, dataset, mission, last)
    else:
        after = before
    request_sha = _request_digest(data, actor.pk, project_id, mission)
    envelope = {**data, "schema_version": 1, "kind": OPERATION, "sha256": request_sha, "project_id": str(project_id),
                "dataset_id": mission["dataset_id"], "mission_version_id": mission["version_id"],
                "mission_receipt_sha256": mission["receipt_sha256"], "previous_control_sha256": before["control_sha256"],
                "previous_state": before["state"], "state": TRANSITIONS[before["state"]][operation],
                "effects_before": before["effects"], "effects_after": after["effects"],
                "budget_before": before["budget"], "budget_after": after["budget"], "reviewed_jobs": before["jobs"],
                "dataset_binding_revision": dataset["binding_revision"],
                "job_changes": _changes(before, after, operation)}
    return records._append(data["request_id"], request_sha, envelope, last, project_id=project_id, actor=actor, scope=scope)


def execution(actor, project_id, mission_id, data=_INSPECT):
    write = data is not _INSPECT
    if write:
        _validate(data)
    scope = projects.membership(actor.pk, project_id)
    with service.locked(write=write):
        mission = _mission(project_id, mission_id)
        if write and not ProjectDataset.objects.select_for_update().filter(
                project_id=project_id, dataset_id=mission["dataset_id"]).exists():
            raise projects.ProjectDenied("mission_dataset_binding_changed")
        records._lock_actor_scope(actor, project_id, "read", scope)
        dataset = projects.dataset_authority(actor.pk, mission["dataset_id"])
        if dataset["project_id"] != scope["project_id"] or dataset["binding_revision"] != mission["data_binding"]["binding_revision"]:
            raise projects.ProjectDenied("mission_dataset_binding_changed")
        if write and not _can_control(actor.pk, scope["role"], mission):
            raise projects.ProjectDenied("mission_operator_required")
        last, receipt = _head_and_retry(project_id, mission, data["request_id"] if write else None)
        result = _snapshot(project_id, scope, dataset, mission, last)
        if write:
            replayed = receipt is not None
            if replayed:
                if receipt["sha256"] != _request_digest(data, actor.pk, project_id, mission):
                    raise records.ContractConflict("The request ID already identifies a different operation.")
            else:
                if ProjectAuthorityEvent.objects.filter(pk=data["request_id"]).exists():
                    raise records.ContractConflict("The request ID already identifies a different operation.")
                receipt = _apply(actor, project_id, scope, dataset, mission, last, result, data)
                _verify_changes(project_id, mission, [receipt], entire_history=False)
                result = _snapshot(project_id, scope, dataset, mission, receipt)
            result.update(receipt=receipt, replayed=replayed)
        projects.recheck(dataset)
        records._lock_actor_scope(actor, project_id, "read", scope)
        return result
