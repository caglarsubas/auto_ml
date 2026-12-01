"""Reviewed mission authority follows the real native training job through publication."""
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

import pytest
from django.db import connection, connections
from django.test import Client
from django.utils import timezone

from access_control.models import MissionContractVersion, ProjectMembership
from execution_jobs import mission_execution, service, training_search
from execution_jobs.models import JobEvent, NativeJob
from tests.unit.test_durable_training_search import admission, post, world  # noqa: F401
from tests.unit.test_mission_grants import change, decision, grant_url, new_mission, proposal
from tests.unit.test_project_mission_contracts import body, route

pytestmark = [pytest.mark.unit, pytest.mark.auth_boundary, pytest.mark.django_db(transaction=True)]


def approve(w, mission, type_="exact", uses=1):
    pending = change(w, mission, "developer", proposal(mission, type_, uses))
    return change(w, mission, "reviewer", decision(pending, "approve"))


def governed_request(w, grant):
    return {
        **w.options, "kind": training_search.KIND, "request_id": grant["exact_job_id"] or str(uuid.uuid4()),
        "input_sha256": grant["dataset_sha256"], "training_sha256": grant["training_sha256"],
        "mission_authority": {key: grant[key] for key in ("grant_id", "grant_sha256")},
    }


def submit(w, request, status=202, error=None):
    response = post(w.clients["developer"], f"/api/jobs/datasets/{w.file_id}/", request)
    assert response.status_code == status, response.content
    result = response.json()
    if error:
        assert result["error_code"] == error
    return result


def test_exact_job_computes_once_and_reports_its_binding(world):  # noqa: F811
    mission = new_mission(world)
    grant = approve(world, mission)
    request = governed_request(world, grant)
    job = submit(world, request)
    assert job["id"] == grant["exact_job_id"]
    assert [event["event_type"] for event in job["events"]] == ["submitted", "mission_reserved"]
    assert submit(world, request, 200)["replayed"]
    service.execute(job["id"])
    result = NativeJob.objects.get(pk=job["id"])
    assert result.state == "succeeded", result.reason_code
    assert result.result_sha256 == service.digest(result.result)
    assert result.specification["mission_authority"]["mission_receipt_sha256"] == mission["receipt_sha256"]
    assert result.result["prediction_contract"]["task"] == "classification"
    directory = world.clients["developer"].get(grant_url(world, mission)).json()["grants"][0]
    assert (directory["used"], directory["remaining_uses"], directory["can_execute"]) == (1, 0, False)
    assert directory["jobs"][0]["id"] == job["id"] and directory["jobs"][0]["state"] == "succeeded"
    submit(world, {**request, "request_id": str(uuid.uuid4())}, 409, "mission_grant_unavailable")


def test_dropping_or_changing_the_reviewed_plan_or_using_pending_grant_is_refused(world):  # noqa: F811
    mission = new_mission(world)
    pending = change(world, mission, "developer", proposal(mission))
    manual, _ = admission(world)
    submit(world, manual, 409, "mission_grant_required")
    invalid = {**manual, "request_id": pending["exact_job_id"], "mission_authority": {
        "grant_id": pending["grant_id"], "grant_sha256": pending["receipt_sha256"]}}
    submit(world, invalid, 409, "mission_grant_unavailable")
    grant = change(world, mission, "reviewer", decision(pending, "approve"))
    request = governed_request(world, grant)
    alternate, _ = admission(world, {**world.options, "features": ["x"]})
    submit(world, {**request, "training_sha256": alternate["training_sha256"]}, 409, "mission_plan_changed")
    submit(world, {**request, "features": ["x"]}, 409, "job_training_input_or_plan_changed")
    assert not NativeJob.objects.exists()
    unbound = submit(world, alternate)
    assert "mission_authority" not in unbound["specification"]
    # A subsequent project training restriction also covers a previously queued manual job.
    project_policy = body(world, "project_policy")
    project_policy["document"]["rules"][0]["mode"] = "blocked"
    assert post(world.clients["admin"], route(world), project_policy).status_code == 201
    submit(world, {**alternate, "request_id": str(uuid.uuid4())}, 409, "mission_grant_required")
    service.execute(unbound["id"])
    assert NativeJob.objects.get(pk=unbound["id"]).reason_code == "mission_grant_required"


def test_parallel_limit_consumed_actions_and_budget_span_grants(world):  # noqa: F811
    mission = new_mission(world, actions=2)
    first, second = [approve(world, mission, "bounded", 2) for _ in range(2)]
    req1, req2 = governed_request(world, first), governed_request(world, second)
    job1 = submit(world, req1)
    submit(world, req2, 409, "mission_parallel_limit_reached")
    service.cancel(world.users["developer"], job1["id"], {"action": "cancel"})
    job2 = submit(world, req2)
    service.cancel(world.users["developer"], job2["id"], {"action": "cancel"})
    submit(world, {**req1, "request_id": str(uuid.uuid4())}, 409, "mission_action_budget_exhausted")
    receipt = mission_execution.grant_usage(world.project.pk, second["grant_id"], mission["version_id"])
    assert (receipt["mission_used"], receipt["mission_active"], receipt["mission_reserved_seconds"]) == (2, 0, 30)


@pytest.mark.parametrize("fault", ["revoke", "membership", "remove_binding", "expire_supervision"])
def test_completed_work_cannot_publish_after_authority_loss(world, fault):  # noqa: F811
    hotl = fault == "expire_supervision"
    mission = new_mission(world, mode="hotl" if hotl else "hitl", deadline=20 if hotl else 300)
    grant = approve(world, mission, "standing" if hotl else "exact")
    job = submit(world, governed_request(world, grant))
    claimed, token = service.claim(job["id"])
    if fault == "revoke":
        change(world, mission, "reviewer", decision(grant, "revoke"))
        assert NativeJob.objects.get(pk=job["id"]).state == "cancel_requested"
    elif fault == "membership":
        ProjectMembership.objects.get(project=world.project, actor=world.users["reviewer"]).save()
    elif fault == "remove_binding":
        del claimed.specification["mission_authority"]
        claimed.save(update_fields=["specification"])
        with pytest.raises(service.JobConflict, match="mission_reservation_changed"):
            service.checkpoint(claimed.pk, token, time.monotonic() + 30, mission_expected=True)
    if hotl:
        with patch("access_control.mission_grants.timezone.now", return_value=timezone.datetime.fromisoformat(grant["supervision_until"])):
            service.finish(job["id"], token, "succeeded", result={"discard": True})
    else:
        service.finish(job["id"], token, "succeeded", result={"discard": True})
    finished = NativeJob.objects.get(pk=job["id"])
    assert finished.state in {"blocked", "cancelled"} and finished.result is None and not finished.result_sha256
    if fault == "revoke":
        assert finished.reason_code == "mission_grant_revoked"


def test_recovery_and_checkpoints_revalidate_grant_and_original_running_time(world):  # noqa: F811
    mission = new_mission(world)
    grant = approve(world, mission)
    request = governed_request(world, grant)
    identifier = submit(world, request)["id"]
    claimed, token = service.claim(identifier)
    original_limit = claimed.expires_at
    NativeJob.objects.filter(pk=identifier).update(lease_until=timezone.now() - timedelta(seconds=1))
    assert claimed.pk in service.reconcile()
    again, new_token = service.claim(identifier)
    assert new_token != token and again.expires_at == original_limit
    assert JobEvent.objects.filter(job_id=identifier, event_type=mission_execution.RESERVATION).count() == 1
    ProjectMembership.objects.get(project=world.project, actor=world.users["reviewer"]).save()
    with pytest.raises(service.JobConflict, match="mission_grant_unavailable"):
        service.checkpoint(again.pk, new_token, time.monotonic() + 30)
    service.finish(again.pk, new_token, "succeeded", result={"discard": True})
    assert NativeJob.objects.get(pk=identifier).state == "blocked"


def test_expired_lease_cannot_requeue_after_the_signer_changes(world):  # noqa: F811
    mission = new_mission(world)
    grant = approve(world, mission)
    identifier = submit(world, governed_request(world, grant))["id"]
    job, _ = service.claim(identifier)
    ProjectMembership.objects.get(project=world.project, actor=world.users["reviewer"]).save()
    NativeJob.objects.filter(pk=identifier).update(lease_until=timezone.now() - timedelta(seconds=1))
    assert job.pk not in service.reconcile()
    assert NativeJob.objects.get(pk=identifier).reason_code == "mission_grant_unavailable"


def test_competing_submissions_cannot_double_reserve_the_last_active_slot(world):  # noqa: F811
    mission = new_mission(world, actions=2)
    grant = approve(world, mission, "bounded", 2)
    request = governed_request(world, grant)
    barrier = Barrier(2)
    concurrent = connection.vendor == "postgresql"

    def dispatch(_):
        client = Client()
        client.cookies = world.clients["developer"].cookies.copy()
        try:
            if concurrent:
                barrier.wait(timeout=15)
            return post(client, f"/api/jobs/datasets/{world.file_id}/",
                        {**request, "request_id": str(uuid.uuid4())}).status_code
        finally:
            if concurrent:
                connections.close_all()

    if concurrent:
        with ThreadPoolExecutor(2) as pool:
            responses = list(pool.map(dispatch, range(2)))
    else:
        responses = [dispatch(i) for i in range(2)]
    assert sorted(responses) == [202, 409]
    assert JobEvent.objects.filter(event_type=mission_execution.RESERVATION).count() == 1


def test_unused_runtime_does_not_refresh_the_aggregate_authorization(world):  # noqa: F811
    mission = new_mission(world, actions=2)
    first, second = [approve(world, mission) for _ in range(2)]
    identifier = submit(world, governed_request(world, first))["id"]
    change(world, mission, "reviewer", decision(first, "revoke"))
    assert NativeJob.objects.get(pk=identifier).state == "cancelled"
    submit(world, governed_request(world, second), 409, "mission_runtime_budget_exhausted")

def test_legacy_training_routes_obey_authored_modeling_controls_at_launch_and_publication(world):  # noqa: F811
    from tests.unit.test_durable_legacy_execution import launch, options

    policy = body(world, "project_policy")
    policy["document"]["rules"] = [{"stage": "modeling", "action": "tune", "mode": "blocked"}]
    assert post(world.clients["admin"], route(world), policy).status_code == 201
    # A separate tune restriction still permits a default manual training fit.
    identifier, original, path = launch(world, "training", options(world))
    job, token = service.claim(identifier)
    for operation in ("sfs", "hpo"):
        with pytest.raises(service.JobConflict, match="mission_grant_required"):
            mission_execution.require_unbound_manual_plan(world.project.pk, world.file_id,
                                                         actions=mission_execution.legacy_actions(operation))
    restriction = body(world, "project_policy")
    assert post(world.clients["admin"], route(world), restriction).status_code == 201
    request = {**original, "execution_request": {**original["execution_request"], "request_id": str(uuid.uuid4())}}
    refused = post(world.clients["developer"], path, request)
    assert refused.status_code == 409 and refused.json()["error_code"] == "mission_grant_required"
    service.finish(job.pk, token, "succeeded", result={"discard": True})
    job.refresh_from_db()
    assert job.reason_code == "mission_grant_required" and job.result is None

def test_damaged_mission_receipt_cannot_turn_an_enrolled_plan_into_manual_training(world):  # noqa: F811
    mission = new_mission(world)
    request, _ = admission(world)
    MissionContractVersion.objects.filter(pk=mission["version_id"]).update(receipt={})
    submit(world, request, 409, "mission_evidence_invalid")
    assert not NativeJob.objects.exists()


def test_disabled_broker_cannot_fall_back_to_local_training_under_a_project_restriction(world, settings):
    from unittest.mock import Mock

    from rest_framework.response import Response

    settings.DECLARAI_JOBS_ENABLED = False
    # With no authored restriction the pre-existing standalone development fit
    # remains available. The probe replaces only that expensive local fit.
    fit = Mock(return_value=Response({"standalone": True}))
    with patch("modeling.views.execute_legacy_training", fit):
        manual = post(world.clients["developer"], "/api/modeling/start/", {"file_id": world.file_id})
        assert manual.status_code == 200 and fit.call_count == 1
        policy = body(world, "project_policy")
        assert post(world.clients["admin"], route(world), policy).status_code == 201
        for path in ("start", "sfs/start", "hyperparam/start", "champion"):
            denied = post(world.clients["developer"], f"/api/modeling/{path}/", {"file_id": world.file_id})
            assert denied.status_code == 403
            assert denied.json()["error_code"] == "mission_grant_required"
        assert fit.call_count == 1 and not NativeJob.objects.exists()


def test_damaged_prior_reservation_cannot_restore_action_or_runtime_capacity(world):  # noqa: F811
    mission = new_mission(world, actions=2)
    first, next_grant = [approve(world, mission, "bounded", 2) for _ in range(2)]
    identifier = submit(world, governed_request(world, first))["id"]
    service.cancel(world.users["developer"], identifier, {"action": "cancel"})
    request = governed_request(world, next_grant)
    original = NativeJob.objects.get(pk=identifier).specification
    binding = original["mission_authority"]
    event = JobEvent.objects.get(job_id=identifier, event_type=mission_execution.RESERVATION)
    for changed in ({**binding, "runtime_seconds": 1}, {**binding, "mission_version_id": str(uuid.uuid4())}):
        JobEvent.objects.filter(pk=event.pk).update(detail=changed)
        submit(world, request, 409, "mission_reservation_changed")
    reduced = {**binding, "runtime_seconds": 1}
    JobEvent.objects.filter(pk=event.pk).update(detail=reduced)
    NativeJob.objects.filter(pk=identifier).update(specification={**original, "mission_authority": reduced})
    submit(world, request, 409, "mission_reservation_changed")
    NativeJob.objects.filter(pk=identifier).update(specification=original)
    event.delete()
    submit(world, request, 409, "mission_reservation_changed")
    assert NativeJob.objects.count() == 1
    directory = world.clients["developer"].get(grant_url(world, mission))
    assert directory.status_code == 200
    current = next(row for row in directory.json()["grants"] if row["grant_id"] == next_grant["grant_id"])
    assert not current["can_execute"] and current["remaining_uses"] == 0 and current["reason"]
    assert change(world, mission, "reviewer", decision(next_grant, "revoke"))["status"] == "revoked"
