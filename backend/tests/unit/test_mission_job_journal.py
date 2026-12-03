"""A governed job and its attributable evidence have exactly one database outcome."""
import time
import uuid
from contextlib import nullcontext
from copy import copy
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import DatabaseError
from django.utils import timezone

from access_control import projects
from access_control.models import Project, ProjectAuthorityEvent, ProjectMembership
from declaration.models import Declaration
from execution_jobs import mission_execution, mission_journal, mission_workers, service
from execution_jobs.models import JobEvent, NativeJob
from tests.unit.test_durable_training_search import admission, world  # noqa: F401
from tests.unit.test_mission_grants import change, decision, new_mission
from tests.unit.test_mission_job_execution import approve, governed_request, submit

pytestmark = [pytest.mark.unit, pytest.mark.auth_boundary, pytest.mark.django_db(transaction=True)]


def history(job):
    return [event["detail"]["decision"] for event in job["events"] if "decision" in event["detail"]]


def record_prepared(identifier, token, result):
    deadline = time.monotonic() + 30
    mission_workers.record_phase(identifier, token, deadline, "fitting")
    mission_workers.record_phase(identifier, token, deadline, "result_prepared", result)


def state_and_events(pk):
    return (NativeJob.objects.filter(pk=pk).values().first(),
            list(JobEvent.objects.filter(job_id=pk).values()))


def test_live_supervision_and_actual_fit_follow_the_frozen_proposal(world):  # noqa: F811
    m = new_mission(world, mode="hotl")
    grant = approve(world, m, "standing")
    request = governed_request(world, grant)
    first = submit(world, request)
    receipt = change(world, m, "reviewer", decision(grant, "check_in"))
    service.execute(first["id"])
    result = submit(world, request, 200)
    assert result["replayed"] and result["revision"] == 6
    rows = history(result)
    assert [(r["state"], r["previous_state"], r["source"]) for r in rows] == [
        ("queued", None, "developer"), ("running", "queued", "native_worker"),
        ("running", "running", "native_worker"), ("running", "running", "native_worker"),
        ("succeeded", "running", "native_worker"),
    ]
    assert rows[0]["actor_id"] == world.users["developer"].pk and rows[1]["actor_id"] is None
    assert all(r["proposal_sha256"] == grant["proposal_sha256"] and r["approval_sha256"] == grant["grant_sha256"]
               and r["approving_actor_id"] == world.users["reviewer"].pk for r in rows)
    assert [r["supervision_event_sha256"] for r in rows] == [grant["receipt_sha256"]] + [receipt["receipt_sha256"]]*4
    admission = result["events"][0]["detail"]["decision_context"]
    assert admission["dataset_sha256"] == grant["dataset_sha256"] and admission["plan_sha256"] == grant["training_sha256"]
    assert admission["resolution_sha256"] == m["resolution_sha256"] and admission["runtime_sha256"]
    assert rows[-1]["attempt"] == 1 and rows[-1]["elapsed_since_submission_ms"] >= rows[0]["elapsed_since_submission_ms"]
    assert rows[-1]["result_sha256"] == result["result_sha256"]
    assert rows[-1]["model_sha256"] and rows[-1]["selected_max_depth"] == result["result"]["selected_max_depth"]
    assert rows[-1]["findings"] == ["native_development_candidate_published"]
    assert "model_json" not in str(rows)
    assert result["review_approved"] is False and result["production_use_approved"] is False


@pytest.mark.parametrize("fail_at", ["submitted", "mission_reserved", "started", "fitting", "result_prepared", "cancelled", "blocked", "failed", "succeeded", "requeued"])
def test_audit_failure_rolls_back_every_material_path(world, fail_at):  # noqa: F811
    m = new_mission(world)
    grant = approve(world, m)
    request = governed_request(world, grant)
    identifier = request["request_id"]
    actor = world.users["developer"]
    if fail_at not in {"submitted", "mission_reserved"}:
        submit(world, request)
    if fail_at in {"blocked", "succeeded", "requeued", "fitting", "result_prepared"}:
        _, token = service.claim(identifier)
    if fail_at == "result_prepared":
        mission_workers.record_phase(identifier, token, time.monotonic() + 30, "fitting")
    if fail_at == "succeeded":
        record_prepared(identifier, token, {"fixture": True})
    if fail_at == "failed":
        NativeJob.objects.filter(pk=identifier).update(expires_at=timezone.now()-timedelta(seconds=1))
    if fail_at == "requeued":
        NativeJob.objects.filter(pk=identifier).update(lease_until=timezone.now()-timedelta(seconds=1))
    before = state_and_events(identifier)
    original = JobEvent.save

    def fail_after_write(event, *args, **kwargs):
        original(event, *args, **kwargs)
        if event.event_type == fail_at:
            raise DatabaseError("fixture decision store failure")

    with patch.object(JobEvent, "save", fail_after_write):
        if fail_at in {"submitted", "mission_reserved"}:
            submit(world, request, 503, "job_storage_unavailable")
        else:
            with pytest.raises(DatabaseError, match="decision store"):
                if fail_at in {"started", "failed"}:
                    service.claim(identifier)
                elif fail_at == "cancelled":
                    service.cancel(actor, identifier, {"action": "cancel"})
                elif fail_at == "requeued":
                    service.reconcile()
                elif fail_at in {"fitting", "result_prepared"}:
                    mission_workers.record_phase(identifier, token, time.monotonic() + 30, fail_at, {"fixture": True})
                else:
                    service.finish(identifier, token, fail_at, "job_training_or_budget_invalid" if fail_at == "blocked" else "",
                                   result={"fixture": True} if fail_at == "succeeded" else None)
    assert state_and_events(identifier) == before


def test_refusals_are_attributable_idempotent_and_never_reserve_an_action(world):  # noqa: F811
    m = new_mission(world)
    grant = approve(world, m)
    request = governed_request(world, grant)
    resource = ProjectAuthorityEvent.objects.filter(operation="mission_job_admission")
    wrong = {**request, "training_sha256": "a"*64}
    submit(world, wrong, 409, "mission_plan_changed")
    submit(world, wrong, 409, "mission_plan_changed")
    rejection = resource.get()
    assert rejection.actor_id == world.users["developer"].pk and rejection.outcome == "blocked"
    assert rejection.resource["decision_context"]["approval_sha256"] == grant["grant_sha256"]
    assert not NativeJob.objects.exists()
    revocation = change(world, m, "reviewer", decision(grant, "revoke"))
    submit(world, request, 409, "mission_grant_unavailable")
    event = resource.get(reason_code="mission_grant_unavailable")
    assert event.resource["decision_context"]["supervision_event_sha256"] == revocation["receipt_sha256"]
    assert event.resource["decision_context"]["grant_event_operation"] == "revoke"
    assert resource.count() == 2
    submit(world, {**request, "mission_authority": {"grant_id": str(uuid.uuid4()), "grant_sha256": "f"*64}},
           409, "mission_grant_unavailable")
    assert resource.count() == 2 and not NativeJob.objects.exists()


def test_intervention_recovery_and_terminal_outcomes_retain_their_causes(world):  # noqa: F811
    m = new_mission(world, mode="hotl")
    grant = approve(world, m, "standing")
    job = submit(world, governed_request(world, grant))
    identifier = job["id"]
    service.claim(identifier)
    fresh = change(world, m, "reviewer", decision(grant, "check_in"))
    NativeJob.objects.filter(pk=identifier).update(lease_until=timezone.now()-timedelta(seconds=1))
    service.reconcile()
    _, token = service.claim(identifier)
    revoked = change(world, m, "reviewer", decision(fresh, "revoke"))
    service.finish(identifier, token, "succeeded", result={"discard": True})
    result = service.read(world.users["reviewer"], identifier)
    rows = history(result)
    assert [r["state"] for r in rows] == ["queued", "running", "queued", "running", "cancel_requested", "cancelled"]
    assert rows[2]["transition_reason_code"] == "worker_lease_expired"
    assert rows[2]["source"] == "queue_recovery" and rows[2]["supervision_event_sha256"] == fresh["receipt_sha256"]
    assert rows[-2]["actor_id"] == world.users["reviewer"].pk
    assert rows[-2]["intervention_sha256"] == revoked["receipt_sha256"]
    assert rows[-1]["reason_code"] == "mission_grant_revoked" and not rows[-1]["result_sha256"]
    assert result["result"] is None and rows[-1]["attempt"] == 2


@pytest.mark.parametrize("fault", ["stale_state", "event_actor", "missing_admission", "altered_result"])
def test_inconsistent_restored_state_or_attribution_cannot_be_reported(world, fault):  # noqa: F811
    m = new_mission(world)
    grant = approve(world, m)
    identifier = submit(world, governed_request(world, grant))["id"]
    original = JobEvent.objects.get(job_id=identifier, event_type="submitted")
    if fault == "missing_admission":
        original.delete()
        with pytest.raises(mission_journal.JournalUnavailable):
            service.claim(identifier)
        assert NativeJob.objects.get(pk=identifier).state == "queued"
    elif fault == "stale_state":
        NativeJob.objects.filter(pk=identifier).update(state="succeeded")
    elif fault == "event_actor":
        JobEvent.objects.filter(pk=original.pk).update(actor_snapshot={"id": world.users["reviewer"].pk})
    else:
        _, token = service.claim(identifier)
        record_prepared(identifier, token, {"fixture": True})
        service.finish(identifier, token, "succeeded", result={"fixture": True})
        other_result = {"different": True}
        # Both job fields agree. The reservation's independently recorded result does not.
        NativeJob.objects.filter(pk=identifier).update(result=other_result, result_sha256=service.digest(other_result))
    response = world.clients["reviewer"].get(f"/api/jobs/{identifier}/")
    assert response.status_code == 503 and response.json()["error_code"] == "job_storage_unavailable"


def test_terminal_window_is_checked_after_result_and_journal_write(world):  # noqa: F811
    m = new_mission(world)
    grant = approve(world, m)
    identifier = submit(world, governed_request(world, grant))["id"]
    _, token = service.claim(identifier)
    record_prepared(identifier, token, {"discard": True})
    original = JobEvent.save
    expired = False
    current = timezone.now()
    cutoff = timezone.datetime.fromisoformat(grant["expires_at"])

    def delayed(event, *args, **kwargs):
        nonlocal expired
        original(event, *args, **kwargs)
        if event.event_type == "succeeded":
            expired = True

    with patch.object(JobEvent, "save", delayed), patch("django.utils.timezone.now", side_effect=lambda: cutoff if expired else current):
        service.finish(identifier, token, "succeeded", result={"discard": True})
    job = NativeJob.objects.get(pk=identifier)
    assert job.state != "succeeded" and job.result is None
    assert not job.events.filter(event_type="succeeded").exists()


def test_legacy_events_remain_inspectable_without_manufactured_decisions(world):  # noqa: F811
    m = new_mission(world)
    grant = approve(world, m)
    identifier = submit(world, governed_request(world, grant))["id"]
    job = NativeJob.objects.get(pk=identifier)
    spec = dict(job.specification)
    del spec[mission_journal.CONTEXT_KEY]
    NativeJob.objects.filter(pk=identifier).update(specification=spec)
    JobEvent.objects.filter(job_id=identifier, event_type="submitted").update(detail={})
    with pytest.raises(mission_journal.JournalUnavailable):
        service.read(world.users["reviewer"], identifier)
    # The actual pre-D26 runtime did not pin the decision journal implementation.
    del spec["runtime"]["sources"]["execution_jobs/mission_journal.py"]
    del spec["runtime"]["sources"][mission_workers.SOURCE]
    del spec["worker"]
    NativeJob.objects.filter(pk=identifier).update(specification=spec)
    result = service.read(world.users["reviewer"], identifier)
    assert result["state"] == "queued" and not history(result)
    # The historical reservation keeps its original representation.
    assert set(result["events"][1]["detail"]) == set(mission_execution.BINDING_FIELDS)


def test_failed_job_write_rolls_back_its_already_appended_event(world):  # noqa: F811
    grant = approve(world, new_mission(world))
    identifier = submit(world, governed_request(world, grant))["id"]
    before = state_and_events(identifier)
    with patch.object(NativeJob, "save", side_effect=DatabaseError("fixture state write failure")):
        with pytest.raises(DatabaseError, match="state write"):
            service.cancel(world.users["developer"], identifier, {"action": "cancel"})
    assert state_and_events(identifier) == before


def test_expired_recovery_requires_the_admission_for_current_governed_runtime(world):  # noqa: F811
    grant = approve(world, new_mission(world))
    identifier = submit(world, governed_request(world, grant))["id"]
    spec = NativeJob.objects.get(pk=identifier).specification
    del spec[mission_journal.CONTEXT_KEY]
    NativeJob.objects.filter(pk=identifier).update(specification=spec, expires_at=timezone.now()-timedelta(seconds=1))
    JobEvent.objects.filter(job_id=identifier, event_type="submitted").update(detail={})
    before = state_and_events(identifier)
    with pytest.raises(mission_journal.JournalUnavailable):
        service.reconcile()
    assert state_and_events(identifier) == before


@pytest.mark.parametrize("terminal,reason", [("failed", "job_expired"), ("blocked", "job_training_or_budget_invalid")])
def test_unsuccessful_work_preserves_cause_and_measured_attempts(world, terminal, reason):  # noqa: F811
    grant = approve(world, new_mission(world))
    identifier = submit(world, governed_request(world, grant))["id"]
    if terminal == "failed":
        NativeJob.objects.filter(pk=identifier).update(expires_at=timezone.now()-timedelta(seconds=1))
        service.reconcile()
    else:
        _, token = service.claim(identifier)
        service.finish(identifier, token, terminal, reason)
    result = service.read(world.users["reviewer"], identifier)
    row = history(result)[-1]
    assert (row["state"], row["reason_code"], row["attempt"]) == (terminal, reason, int(terminal == "blocked"))
    assert row["source"] == ("native_worker" if terminal == "blocked" else "queue_recovery")
    assert row["result_sha256"] is None and result["result"] is None


@pytest.mark.parametrize("change_source,code", [("bytes", "job_prediction_contract_invalid"), ("options", "job_request_invalid")])
def test_native_validation_refusal_records_only_its_code(world, change_source, code):  # noqa: F811
    grant = approve(world, new_mission(world))
    request = governed_request(world, grant)
    if change_source == "bytes":
        world.frame.drop(columns="outcome").to_csv(world.path, index=False)
    else:
        request["features"] = ["missing-private-predictor"]
    responses = [submit(world, request, 400, code) for _ in range(2)]
    event = ProjectAuthorityEvent.objects.get(operation="mission_job_admission")
    assert event.reason_code == code and event.actor_id == world.users["developer"].pk
    assert event.resource["decision_context"]["approval_sha256"] == grant["grant_sha256"]
    assert "missing-private-predictor" not in str(event.resource)
    if change_source == "bytes":
        assert responses[0]["error"] and responses[0]["error"] not in str(event.resource)
    assert not NativeJob.objects.exists() and not JobEvent.objects.exists()


@pytest.mark.parametrize("grant_state", ["approved", "revoked", "expired"])
def test_changed_request_reuse_records_only_a_scoped_verified_refusal(world, grant_state):  # noqa: F811
    mission = new_mission(world)
    grant = approve(world, mission)
    request = governed_request(world, grant)
    submit(world, request)
    head = change(world, mission, "reviewer", decision(grant, "revoke")) if grant_state == "revoked" else grant
    before = state_and_events(request["request_id"])
    expired_at = timezone.datetime.fromisoformat(grant["expires_at"]) + timedelta(seconds=1)
    clock = patch("django.utils.timezone.now", return_value=expired_at) if grant_state == "expired" else nullcontext()
    with clock:
        edited = {**request, "features": ["z"]}
        for _ in range(2):
            submit(world, edited, 409, "job_request_reused")
        unknown = {"grant_id": str(uuid.uuid4()), "grant_sha256": "f"*64}
        submit(world, {**edited, "mission_authority": unknown}, 409, "job_request_reused")
    event = ProjectAuthorityEvent.objects.get(operation="mission_job_admission")
    context = event.resource["decision_context"]
    assert event.reason_code == "job_request_reused" and context["approval_sha256"] == grant["grant_sha256"]
    assert context["supervision_event_sha256"] == head["receipt_sha256"]
    assert event.actor_id == world.users["developer"].pk
    assert state_and_events(request["request_id"]) == before


@pytest.mark.parametrize("foreign_scope", ["actor", "project"])
def test_collision_with_foreign_job_cannot_be_linked_to_valid_grant(world, foreign_scope):  # noqa: F811
    other = copy(world)
    if foreign_scope == "project":
        other.project = Project.objects.create(name="Other development project")
        ProjectMembership.objects.create(project=other.project, actor=world.users["developer"], role="developer")
        other.path = world.path.with_name("other.csv")
        world.frame.to_csv(other.path, index=False)
        dataset = Declaration.objects.create(name="Other development dataset", original_name="other.csv",
                                             file=other.path.relative_to(world.root).as_posix())
        projects.bind_dataset(dataset, other.project.pk)
        other.file_id = dataset.pk
    else:
        ProjectMembership.objects.create(project=world.project, actor=world.users["outsider"], role="developer")
        other.clients = {**world.clients, "developer": world.clients["outsider"]}
    grant = approve(world, new_mission(world))
    request = governed_request(world, grant)
    # A different reviewed manual plan on the other scope owns this UUID first.
    manual, _ = admission(other, {**other.options, "validation": {"strategy": "random", "n_splits": 2}})
    submit(other, {**manual, "request_id": request["request_id"]})
    before = state_and_events(request["request_id"])
    submit(world, request, 409, "job_request_reused")
    assert not ProjectAuthorityEvent.objects.filter(operation="mission_job_admission").exists()
    assert state_and_events(request["request_id"]) == before
