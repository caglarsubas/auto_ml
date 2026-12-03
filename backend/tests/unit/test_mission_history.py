"""Real project, grant, job and authority records are replayed in stable, redacted pages."""
from datetime import timedelta
import json

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from access_control import mission_history_evidence, projects
from access_control.models import MissionContractVersion, ProjectAuthorityEvent
from deployment.reviews import digest
from execution_jobs import service
from execution_jobs.models import JobEvent
from tests.unit.test_durable_training_search import world  # noqa: F401
from tests.unit.test_mission_grants import change, decision, new_mission, proposal
from tests.unit.test_mission_job_execution import approve, governed_request, submit

pytestmark = [pytest.mark.unit, pytest.mark.auth_boundary, pytest.mark.django_db(transaction=True)]


def url(w, m):
    return f"/api/projects/{w.project.pk}/mission-contracts/{m['version_id']}/history/"


def read(w, m, role="reviewer", status=200, **params):
    response = w.clients[role].get(url(w, m), params)
    assert response.status_code == status, response.content
    assert "no-store" in response["Cache-Control"]
    return response.json()


def test_replay_pins_approval_runtime_and_verifier_without_source_payloads(world):  # noqa: F811
    m = new_mission(world)
    private_note = "Unpublished internal rationale"
    grant = change(world, m, "developer", {**proposal(m), "proposal_context": {
        "rationale": private_note, "expected_effect": "internal expected effect", "alternatives": ["private alternative"]}})
    approved = change(world, m, "reviewer", decision(grant, "approve"))
    r = governed_request(world, approved)
    submit(world, {**r, "input_sha256": "f"*64}, 409, "mission_plan_changed")
    job = submit(world, r)
    service.execute(job["id"])
    with CaptureQueriesContext(connection) as queries:
        history = read(world, m)
    events = history["events"]
    assert [e["operation"] for e in events] == ["publish", "propose", "approve", "refuse_admission", "submitted",
                                                 "mission_reserved", "started", "fitting", "result_prepared", "succeeded"]
    assert all(e["mission_version_id"] == m["version_id"] and e["evidence"]["mission_receipt_sha256"] == m["receipt_sha256"]
               and e["evidence"]["runtime_sha256"] == m["data_binding"]["runtime_sha256"] for e in events)
    assert all(e["verifier_id"] == world.users["reviewer"].pk for e in events[2:])
    assert events[1]["details"]["alternatives_count"] == 1
    assert events[-1]["evidence"]["approval_sha256"] == approved["grant_sha256"]
    assert events[-1]["evidence"]["model_sha256"] and events[-1]["evidence"]["result_sha256"]
    prepared, published = events[-2:]
    assert prepared["evidence"]["prepared_result_sha256"] == published["evidence"]["result_sha256"]
    assert prepared["evidence"]["worker_scope_sha256"] == published["evidence"]["worker_scope_sha256"]
    assert prepared["details"]["worker_id"] == published["details"]["worker_id"]
    assert published["details"]["parent_job_id"] is None
    assert events[-1]["details"]["findings"] == ["native_development_candidate_published"]
    output = json.dumps(history)
    for secret in (private_note, "internal expected effect", "private alternative", world.users["developer"].username,
                   "model_json", "actor_snapshot", "supervisor_epoch", "training_options", str(world.path)):
        assert secret not in output
    assert not any('"execution_jobs_nativejob"."result",' in q["sql"] for q in queries)
    assert not history["has_more"] and history["can_correct"] and not read(world, m, "developer")["can_correct"]


def test_frozen_pages_survive_disconnect_and_tail_observes_new_appends(world):  # noqa: F811
    m = new_mission(world)
    p = change(world, m, "developer", proposal(m))
    all_before = read(world, m)["events"]
    first = read(world, m, limit=1)
    approved = change(world, m, "reviewer", decision(p, "approve"))
    submit(world, governed_request(world, approved))
    second = read(world, m, limit=1, cursor=first["next_cursor"])
    assert first["has_more"] and not second["has_more"] and first["events"]+second["events"] == all_before
    third = read(world, m, cursor=second["next_cursor"], limit=50)
    assert [e["operation"] for e in third["events"]] == ["approve", "submitted", "mission_reserved"]
    assert not third["has_more"] and read(world, m, cursor=third["next_cursor"])["events"] == []
    replay = read(world, m)["events"]
    assert all_before+third["events"] == replay
    assert len({e["event_id"] for e in replay}) == len(replay)


def test_stale_cursor_restarts_after_earlier_event_and_never_crosses_scope(world):  # noqa: F811
    m = new_mission(world)
    g = change(world, m, "developer", proposal(m))
    tail = read(world, m)["next_cursor"]
    read(world, m, role="developer", status=400, cursor=tail)
    read(world, m, status=400, cursor="broken")
    read(world, m, status=400, limit=51)
    m2 = new_mission(world)
    read(world, m2, status=400, cursor=tail)
    earlier = ProjectAuthorityEvent.objects.get(pk=m["version_id"]).recorded_at - timedelta(seconds=1)
    # Simulate a backdated indexed row. The prefix check precedes private projection.
    approved = change(world, m, "reviewer", decision(g, "approve"))
    ProjectAuthorityEvent.objects.filter(pk=approved["version_id"]).update(recorded_at=earlier)
    read(world, m, status=409, cursor=tail)
    read(world, m, role="outsider", status=403)
    projects.change_member(world.project, world.users["reviewer"], "none")
    read(world, m, status=403, cursor=tail)


@pytest.mark.parametrize("damage", ["empty_job", "wrong_actor", "missing_contract"])
def test_missing_or_corrupt_source_evidence_fails_closed(world, damage):  # noqa: F811
    m = new_mission(world)
    grant = approve(world, m)
    j = submit(world, governed_request(world, grant))
    if damage == "empty_job":
        JobEvent.objects.filter(job_id=j["id"]).delete()
    elif damage == "missing_contract":
        MissionContractVersion.objects.filter(pk=grant["version_id"]).delete()
    else:
        e = JobEvent.objects.get(job_id=j["id"], event_type="submitted")
        JobEvent.objects.filter(pk=e.pk).update(actor_snapshot={"id": world.users["reviewer"].pk})
    response = world.clients["reviewer"].get(url(world, m))
    assert response.status_code in {409, 503} and "events" not in response.json()


def test_closed_proposal_and_withdrawal_are_distinct_history(world):  # noqa: F811
    m = new_mission(world)
    for role, op in (("reviewer", "reject"), ("developer", "abandon")):
        p = change(world, m, "developer", proposal(m))
        change(world, m, role, {**decision(p, op), "decision_rationale": "private note"})
    timeline = read(world, m)["events"]
    assert [e["outcome"] for e in timeline] == ["recorded", "pending", "rejected", "pending", "abandoned"]
    assert all(e["details"]["rationale_recorded"] for e in timeline if e["operation"] in ("reject", "abandon"))


def test_genuine_time_tie_restarts_tail_and_replays_both_grants(world, monkeypatch):  # noqa: F811
    m = new_mission(world)
    field = ProjectAuthorityEvent._meta.get_field("recorded_at")
    stamp = ProjectAuthorityEvent.objects.get(pk=m["version_id"]).recorded_at + timedelta(seconds=1)
    monkeypatch.setattr(field, "_get_default", lambda: stamp)
    p = change(world, m, "developer", {**proposal(m), "request_id": "eeeeeeee-1111-4444-8000-000000000002"})
    tail = read(world, m)["next_cursor"]
    other = change(world, m, "developer", {**proposal(m), "request_id": "eeeeeeee-1111-4444-8000-000000000001"})
    read(world, m, status=409, cursor=tail)
    rebuilt = read(world, m)["events"]
    assert [e["event_id"] for e in rebuilt[1:]] == ["authority:"+other["grant_id"], "authority:"+p["grant_id"]]
    assert rebuilt[1]["recorded_at"] == rebuilt[2]["recorded_at"] == stamp.isoformat()


def test_historical_proposal_and_later_disposition_disclose_missing_context(world, monkeypatch):  # noqa: F811
    from access_control import mission_records as records
    from access_control.mission_contracts import contract_digest

    m = new_mission(world)
    append = records._append

    def legacy_append(identifier, request_sha, envelope, prior, **kwargs):
        old = {k: v for k, v in envelope.items()
               if k not in {"decision_record_version", "proposal_context", "proposal_evidence", "decision_rationale", "sha256"}}
        old["sha256"] = contract_digest(old)
        return append(identifier, request_sha, old, prior, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(records, "_append", legacy_append)
        p = change(world, m, "developer", proposal(m))
    change(world, m, "developer", {**decision(p, "abandon"), "decision_rationale": "Replace old scope"})
    rows = read(world, m)["events"]
    assert [e["provenance"] for e in rows] == ["recorded", "historical_partial", "historical_partial"]
    assert "alternatives_count" not in rows[1]["details"] and rows[-1]["outcome"] == "abandoned"


def test_recovery_check_in_intervention_and_partial_work_replay_without_eligibility(world):  # noqa: F811
    from django.utils import timezone
    from execution_jobs.models import NativeJob

    m = new_mission(world, mode="hotl")
    grant = approve(world, m, "standing")
    job = submit(world, governed_request(world, grant))
    job_id = job["id"]
    service.claim(job_id)
    check = change(world, m, "reviewer", decision(grant, "check_in"))
    NativeJob.objects.filter(pk=job_id).update(lease_until=timezone.now()-timedelta(seconds=1))
    service.reconcile()
    _, token = service.claim(job_id)
    revoke = change(world, m, "reviewer", decision(check, "revoke"))
    service.finish(job_id, token, "succeeded", result={"discarded": True})
    rows = read(world, m)["events"]
    assert [e["operation"] for e in rows][-6:] == ["check_in", "requeued", "started", "revoke", "cancel_requested", "cancelled"]
    assert rows[-5]["evidence"]["supervision_event_sha256"] == check["receipt_sha256"]
    assert rows[-2]["evidence"]["intervention_sha256"] == revoke["receipt_sha256"]
    assert rows[-1]["details"]["attempt"] == 2 and "result_sha256" not in rows[-1]["evidence"]


def test_correction_cannot_survive_the_loss_of_its_referenced_event_as_complete(world):  # noqa: F811
    from tests.unit.test_mission_history_corrections import body, submit as append

    m = new_mission(world)
    p = change(world, m, "developer", proposal(m))
    target = read(world, m)["events"][-1]
    result = append(world, m, body(target), 201)
    assert result["event"]["details"]["target_sha256"] == target["event_sha256"]
    # A damaged restore that lost both the selected proposal and its authority
    # marker must still be detected by the independent correction that cites it.
    MissionContractVersion.objects.filter(pk=p["version_id"]).delete()
    ProjectAuthorityEvent.objects.filter(pk=p["version_id"]).delete()
    read(world, m, status=409)


def test_worker_block_records_safe_reason_and_correction_binding_survives_display_change(world, monkeypatch):  # noqa: F811
    m = new_mission(world)
    grant = approve(world, m)
    job = submit(world, governed_request(world, grant))
    _, token = service.claim(job["id"])
    service.finish(job["id"], token, "blocked", "job_output_budget_exceeded")
    row = read(world, m)["events"][-1]
    assert row["operation"] == "blocked" and row["details"]["reason_code"] == "job_output_budget_exceeded"
    binding = {"schema": "mission_history_event_v1", "project_id": str(world.project.pk),
               "mission_version_id": m["version_id"], "mission_receipt_sha256": m["receipt_sha256"],
               "event_id": row["event_id"], "recorded_at": row["recorded_at"], "actor_id": row["actor_id"],
               "job_id": job["id"], "source_sha256": row["source_sha256"]}
    assert row["event_digest_version"] == 1 and row["event_sha256"] == digest(binding)
    assert row["event_sha256"] != digest({**binding, "source_sha256": "0"*64})
    for code in ("job_training_csv_profile_invalid", "job_training_spec_budget_exceeded",
                 "job_training_task_unsupported", "job_training_numeric_features_required"):
        assert mission_history_evidence.reason(code) == code
    assert mission_history_evidence.reason("job_private_customer_reason") == "reason_withheld"
    monkeypatch.setattr(mission_history_evidence, "reason", lambda code: "reason_withheld")
    redacted = read(world, m)["events"][-1]
    assert redacted["details"]["reason_code"] == "reason_withheld" and redacted["event_sha256"] == row["event_sha256"]
