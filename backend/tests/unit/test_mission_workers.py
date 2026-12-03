"""Exercise worker lineage, retry budgets and operator fencing through native admission."""
import time
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from execution_jobs import mission_execution, mission_journal, mission_workers, service
from execution_jobs.models import JobEvent, NativeJob
from tests.unit.test_durable_training_search import world  # noqa: F401
from tests.unit.test_mission_grants import new_mission
from tests.unit.test_mission_job_execution import approve, governed_request, submit
from tests.unit.test_mission_operations import command, inspect, request

pytestmark = [pytest.mark.unit, pytest.mark.auth_boundary, pytest.mark.django_db(transaction=True)]


def child(w, grant, parent):
    data = governed_request(w, grant)
    data["mission_authority"]["parent_job_id"] = parent
    return data


def test_real_parent_and_child_have_distinct_workers_and_one_consumed_mission_budget(world):
    mission = new_mission(world, actions=2)
    first, second = [approve(world, mission, "bounded", 2) for _ in range(2)]
    root = submit(world, governed_request(world, first))["id"]
    service.execute(root)
    data = child(world, second, root)
    job = submit(world, data)["id"]
    service.execute(job)
    assert submit(world, data, 200)["replayed"]
    directory = inspect(world, mission)
    parent, leaf = directory["jobs"]
    assert (parent["parent_job_id"], leaf["parent_job_id"]) == (None, root)
    assert parent["worker_id"] != leaf["worker_id"] and leaf["job_id"] == job
    assert {i["checkpoint"] for i in (parent, leaf)} == {"published"}
    assert {i["role"] for i in (parent, leaf)} == {"modeling"}
    assert directory["budget"]["actions_used"] == 2 and directory["budget"]["reserved_seconds"] == 30
    evidence = NativeJob.objects.get(pk=job)
    assert evidence.result["prediction_contract"]["task"] == "classification"
    decisions = [event.detail["decision"] for event in evidence.events.exclude(event_type="mission_reserved")]
    assert [d["event_type"] for d in decisions] == ["submitted", "started", "fitting", "result_prepared", "succeeded"]
    assert all(d["worker_id"] == leaf["worker_id"] and d["parent_job_id"] == root for d in decisions)
    assert decisions[-2]["prepared_result_sha256"] == decisions[-1]["result_sha256"] == evidence.result_sha256
    submit(world, child(world, first, job), 409, "mission_action_budget_exhausted")


def test_child_needs_matching_parent_and_cannot_supply_its_own_worker_scope(world):
    first = new_mission(world)
    foreign = submit(world, governed_request(world, approve(world, first)))["id"]
    service.execute(foreign)
    m = new_mission(world)
    grant = approve(world, m)
    submit(world, child(world, grant, foreign), 409, "mission_parent_unavailable")
    submit(world, child(world, grant, str(uuid.uuid4())), 409, "mission_parent_unavailable")
    invalid = governed_request(world, grant)
    invalid["mission_authority"]["worker_id"] = str(uuid.uuid4())
    submit(world, invalid, 400)
    assert not inspect(world, m)["jobs"]


def test_pause_fences_inflight_delivery_and_resume_preserves_the_reservation(world):
    m = new_mission(world, actions=2)
    grant = approve(world, m, "bounded", 2)
    job = submit(world, governed_request(world, grant))["id"]
    due = service.reconcile()
    assert uuid.UUID(job) in due
    command(world, m, request(inspect(world, m), "pause"))
    assert uuid.UUID(job) not in service.reconcile()
    with patch.object(service, "reconcile", return_value=due), patch("execution_jobs.tasks.run_native_job.apply_async") as publish:
        assert service.dispatch_once() == {"delivered": 0, "broker_unavailable": 0}
        publish.assert_not_called()
    assert service.claim(job) is None
    submit(world, governed_request(world, grant), 409, "mission_paused")
    paused = inspect(world, m)
    assert paused["budget"]["actions_used"] == 1 and paused["jobs"][0]["attempts"] == 0
    command(world, m, request(paused, "resume"))
    assert uuid.UUID(job) in service.reconcile()
    service.execute(job)
    assert inspect(world, m)["jobs"][0]["checkpoint"] == "published"


def test_recovery_preserves_identity_deadline_and_prevents_stale_checkpoint_or_publication(world):
    m = new_mission(world)
    grant = approve(world, m)
    identifier = submit(world, governed_request(world, grant))["id"]
    first, token = service.claim(identifier)
    deadline = time.monotonic() + 30
    mission_workers.record_phase(identifier, token, deadline, "fitting")
    command(world, m, request(inspect(world, m), "pause"))
    NativeJob.objects.filter(pk=identifier).update(lease_until=timezone.now() - timedelta(seconds=1))
    assert first.pk not in service.reconcile()
    paused = inspect(world, m)
    assert paused["jobs"][0]["checkpoint"] == "requeued"
    command(world, m, request(paused, "resume"))
    second, fresh = service.claim(identifier)
    assert fresh != token and second.expires_at == first.expires_at
    with pytest.raises(service.JobStopped):
        mission_workers.record_phase(identifier, token, deadline, "result_prepared", {"stale": True})
    service.finish(identifier, token, "succeeded", result={"stale": True})
    progress = inspect(world, m)
    assert progress["budget"]["reserved_seconds"] == grant["runtime_seconds"]
    assert progress["jobs"][0]["attempts"] == 2
    assert progress["jobs"][0]["worker_id"] == paused["jobs"][0]["worker_id"]
    with pytest.raises(mission_journal.JournalUnavailable, match="checkpoint"):
        service.finish(identifier, fresh, "succeeded", result={"unstaged": True})
    NativeJob.objects.filter(pk=identifier).update(expires_at=first.expires_at + timedelta(minutes=1))
    with pytest.raises(service.JobConflict, match="mission_worker_scope_changed"):
        service.checkpoint(identifier, fresh, deadline, mission_expected=True)


def test_worker_identity_and_old_evidence_cannot_be_reconstructed_from_a_modified_spec(world):
    m = new_mission(world)
    grant = approve(world, m)
    identifier = submit(world, governed_request(world, grant))["id"]
    job = NativeJob.objects.get(pk=identifier)
    spec = job.specification
    spec["worker"] = {**spec["worker"], "partition": "protected"}
    NativeJob.objects.filter(pk=identifier).update(specification=spec)
    assert service.claim(identifier) is None
    job.refresh_from_db()
    assert job.state == "blocked" and job.reason_code == "mission_worker_scope_changed"
    with pytest.raises(service.JobConflict, match="mission_worker_scope_changed"):
        mission_execution.mission_jobs(world.project.pk, m["version_id"])
    # An original pre-worker job has neither the runtime marker nor a signed worker identity.
    spec.pop("worker")
    spec.pop(mission_journal.CONTEXT_KEY)
    spec["runtime"]["sources"].pop(mission_workers.SOURCE)
    NativeJob.objects.filter(pk=identifier).update(specification=spec, revision=2, state="queued", reason_code="")
    JobEvent.objects.filter(job_id=identifier, revision__gt=2).delete()
    JobEvent.objects.filter(job_id=identifier, revision=1).update(detail={})
    with pytest.raises(mission_journal.JournalUnavailable, match="required admission"):
        mission_execution.mission_jobs(world.project.pk, m["version_id"])
    spec["runtime"]["sources"].pop(mission_journal.JOURNAL_SOURCE)
    NativeJob.objects.filter(pk=identifier).update(specification=spec)
    historical, = mission_execution.mission_jobs(world.project.pk, m["version_id"])
    assert historical["worker_id"] is None and historical["checkpoint"] == "legacy_unrecorded"
    assert historical["reserved_seconds"] == grant["runtime_seconds"]


def test_damaged_mission_does_not_stop_broker_delivery_to_an_unrelated_job(world):
    m = new_mission(world)
    job = submit(world, governed_request(world, approve(world, m)))["id"]
    # A second, legitimately unbound plan remains eligible for manual execution.
    from tests.unit.test_durable_training_search import admission
    from access_control.models import MissionContractVersion

    alternate, _ = admission(world, {**world.options, "features": ["x"]})
    manual = submit(world, alternate)["id"]
    MissionContractVersion.objects.filter(pk=m["version_id"]).update(receipt={})
    with patch("execution_jobs.tasks.run_native_job.apply_async") as broker:
        assert service.dispatch_once() == {"delivered": 1, "broker_unavailable": 0}
        broker.assert_called_once_with(args=[manual], retry=False)
    assert NativeJob.objects.get(pk=job).attempts == 0


@pytest.mark.parametrize("corruption", ["missing", "altered"])
def test_missing_or_changed_first_start_cannot_expand_the_active_worker_budget(world, corruption):
    m = new_mission(world)
    identifier = submit(world, governed_request(world, approve(world, m)))["id"]
    job, token = service.claim(identifier)
    start = JobEvent.objects.get(job_id=identifier, event_type="started")
    if corruption == "altered":
        later = job.expires_at + timedelta(minutes=10)
        detail = {**start.detail, "decision": {**start.detail["decision"], "worker_expires_at": later.isoformat()}}
        JobEvent.objects.filter(pk=start.pk).update(detail=detail)
        NativeJob.objects.filter(pk=identifier).update(expires_at=later)
    else:
        start.delete()
    with pytest.raises(service.JobConflict, match="mission_worker_scope_changed"):
        service.checkpoint(identifier, token, time.monotonic() + 30, mission_expected=True)
