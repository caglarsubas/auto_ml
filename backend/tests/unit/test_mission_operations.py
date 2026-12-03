"""Review and apply mission interventions using the same authenticated queue path as native workers."""
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import pytest
from django.db import DatabaseError, connection, connections
from django.test import Client

from access_control import mission_operations as operations
from access_control.models import MissionContractVersion, ProjectAuthorityEvent, ProjectDataset, ProjectMembership
from execution_jobs import service
from execution_jobs.models import JobEvent, NativeJob
from tests.unit.test_durable_training_search import post, world  # noqa: F401
from tests.unit.test_mission_grants import new_mission
from tests.unit.test_mission_job_execution import approve, governed_request, submit
from tests.unit.test_project_mission_contracts import route

pytestmark = [pytest.mark.unit, pytest.mark.auth_boundary, pytest.mark.django_db(transaction=True)]


def url(w, mission):
    return route(w) + mission["version_id"] + "/execution/"


def inspect(w, mission, role="developer"):
    response = w.clients[role].get(url(w, mission))
    assert response.status_code == 200, response.content
    assert "no-store" in response["Cache-Control"]
    return response.json()


def request(snapshot, operation):
    return {"request_id": str(uuid.uuid4()), "operation": operation, "expected_snapshot_sha256": snapshot["snapshot_sha256"]}


def command(w, m, data, status=201, role="developer"):
    response = post(w.clients[role], url(w, m), data)
    assert response.status_code == status, response.content
    assert "no-store" in response["Cache-Control"]
    return response.json()


def test_versioned_control_binds_exact_view_and_replays_authorized_request(world):
    w, m = world, new_mission(world)
    novel = new_mission(w)
    original = inspect(w, m)
    assert original["state"] == "active" and original["revision"] == 0 and original["last_control"] is None
    assert original["control_sha256"] == m["receipt_sha256"] and original["allowed_operations"] == ["pause", "cancel"]
    assert inspect(w, m, "reviewer")["allowed_operations"] == []
    data = request(original, "pause")
    command(w, novel, data, 409)
    first = command(w, m, data)
    receipt = first["receipt"]
    assert first["state"] == "paused" and first["allowed_operations"] == ["resume", "cancel"]
    assert receipt["version_id"] == data["request_id"] and receipt["publication_authority"]["actor_id"] == w.users["developer"].pk
    assert first["control_sha256"] == receipt["receipt_sha256"] and first["revision"] == 1
    assert receipt["previous_control_sha256"] == m["receipt_sha256"] and receipt["job_changes"] == []
    assert command(w, m, data, 200) == {**first, "replayed": True}
    command(w, m, {**data, "operation": "cancel"}, 409)
    command(w, m, request(original, "cancel"), 409)
    command(w, m, data, 409, "admin")
    command(w, m, request(first, "pause"), 409)
    assert command(w, m, request(inspect(w, m, "admin"), "resume"), role="admin")["state"] == "active"
    latest = command(w, m, data, 200)
    assert latest["receipt"] == receipt and latest["revision"] == 2 and latest["state"] == "active"
    final = command(w, m, request(latest, "cancel"))
    assert final["revision"] == 3 and final["allowed_operations"] == []
    for operation in ("resume", "pause", "cancel"):
        command(w, m, request(final, operation), 409)
    assert inspect(w, novel)["state"] == "active"
    assert [row["state"] for row in operations.control_history(w.project.pk, m["version_id"])] == ["paused", "active", "cancelled"]


def test_operator_role_current_dataset_and_session_are_required_even_for_retry(world):
    w, m = world, new_mission(world)
    data = request(inspect(w, m), "pause")
    project_members = ProjectMembership.objects.filter(project=w.project)
    project_members.create(actor=w.users["outsider"], role="developer", project=w.project)
    for role in ("outsider", "reviewer", "anonymous"):
        command(w, m, data, 403, role)
    assert inspect(w, m, "outsider")["allowed_operations"] == []
    csrf = Client(enforce_csrf_checks=True)
    csrf.force_login(w.users["developer"])
    assert post(csrf, url(w, m), data).status_code == 403
    for bad in ({"operation": {}}, {"request_id": "invalid"}, {"expected_snapshot_sha256": None}, {"unreviewed": True}):
        command(w, m, {**data, **bad}, 400)
    assert w.clients["developer"].get(url(w, m) + "?extra=1").status_code == 400
    applied = command(w, m, data)
    project_members.filter(actor=w.users["developer"]).update(role="reviewer")
    command(w, m, data, 403)
    assert inspect(w, m)["allowed_operations"] == []
    ProjectDataset.objects.filter(dataset_id=w.file_id).update(revision=uuid.uuid4())
    command(w, m, request(applied, "cancel"), 403, "admin")
    assert MissionContractVersion.objects.filter(stream="control:" + m["version_id"]).count() == 1


def test_cancellation_commits_with_job_evidence_and_preserves_published_results(world):
    w, m = world, new_mission(world, actions=3)
    grant = approve(w, m, "bounded", uses=3)
    first = submit(w, governed_request(w, grant))["id"]
    service.execute(first)
    published = NativeJob.objects.get(pk=first)
    assert published.state == "succeeded"
    admission = inspect(w, m)
    second = submit(w, governed_request(w, grant))["id"]
    command(w, m, request(admission, "cancel"), 409)
    before_claim = inspect(w, m)
    claimed, token = service.claim(second)
    assert claimed is not None
    command(w, m, request(before_claim, "cancel"), 409)
    review = inspect(w, m)
    assert review["effects"]["published"] == review["effects"]["running"] == review["effects"]["started_unpublished"] == 1
    data = request(review, "cancel")
    original = ProjectAuthorityEvent.save

    def fail_control_receipt(self, *args, **kwargs):
        original(self, *args, **kwargs)
        if self.operation == operations.OPERATION:
            raise DatabaseError("synthetic receipt failure")

    with patch.object(ProjectAuthorityEvent, "save", fail_control_receipt):
        command(w, m, data, 503)
    assert inspect(w, m) == review
    assert not JobEvent.objects.filter(detail__mission_control_id=data["request_id"]).exists()
    result = command(w, m, data)
    assert result["receipt"]["reviewed_jobs"] == review["jobs"]
    assert {row["job_id"] for row in result["receipt"]["reviewed_jobs"] if row["state"] == "succeeded"} == {first}
    changed, = result["receipt"]["job_changes"]
    assert changed == {"job_id": second, "previous_state": "running", "state": "cancel_requested",
                       "previous_revision": claimed.revision, "revision": claimed.revision + 1}
    assert result["effects"]["cancellation_requested"] == 1
    assert result["budget"]["actions_used"] == 2 and result["budget"]["active_jobs"] == 1
    assert result["budget"]["reserved_seconds"] == review["budget"]["reserved_seconds"]
    assert command(w, m, data, 200)["receipt"] == result["receipt"]
    service.finish(second, token, "succeeded", result={"should_not_publish": True})
    current = inspect(w, m)
    assert current["effects"]["cancelled"] == 1 and current["effects"]["published"] == 1
    assert current["budget"]["active_jobs"] == 0 and current["budget"]["actions_used"] == 2
    assert current["budget"]["reserved_seconds"] == review["budget"]["reserved_seconds"]
    assert not NativeJob.objects.get(pk=second).result_sha256
    assert NativeJob.objects.get(pk=first).result_sha256 == published.result_sha256
    assert command(w, m, data, 200)["receipt"] == result["receipt"]
    transition = JobEvent.objects.get(job_id=second, revision=changed["revision"])
    JobEvent.objects.filter(pk=transition.pk).update(detail={**transition.detail, "mission_control_id": str(uuid.uuid4())})
    assert w.clients["reviewer"].get(url(w, m)).status_code == 409


@pytest.mark.parametrize("corrupt", ["missing_version", "moved_stream", "authority", "request"])
def test_missing_or_divergent_control_history_never_resets_execution(world, corrupt):
    w, m = world, new_mission(world)
    data = request(inspect(w, m), "pause")
    command(w, m, data)
    event = ProjectAuthorityEvent.objects.get(pk=data["request_id"])
    if corrupt == "missing_version":
        MissionContractVersion.objects.filter(event=event).delete()
    elif corrupt == "moved_stream":
        MissionContractVersion.objects.filter(event=event).update(stream="lost")
    elif corrupt == "authority":
        ProjectAuthorityEvent.objects.filter(pk=event.pk).update(actor_snapshot={"id": w.users["reviewer"].pk})
    else:
        ProjectAuthorityEvent.objects.filter(pk=event.pk).update(request_sha256="0" * 64)
    assert w.clients["reviewer"].get(url(w, m)).status_code == 409
    command(w, m, data, 409)
    with pytest.raises(service.JobConflict, match="mission_control_invalid"):
        operations.control_state(w.project.pk, m["version_id"], m["receipt_sha256"])


def test_concurrent_controls_cannot_apply_to_the_same_stale_view(world):
    w, m = world, new_mission(world)
    original = inspect(w, m)
    data = request(original, "pause")

    def race(requests):
        barrier = Barrier(2)
        def send(payload):
            client = Client()
            client.cookies = w.clients["developer"].cookies.copy()
            try:
                if connection.vendor == "postgresql":
                    barrier.wait(timeout=15)
                return post(client, url(w, m), payload).status_code
            finally:
                connections.close_all()
        if connection.vendor == "postgresql":
            with ThreadPoolExecutor(2) as pool:
                return sorted(pool.map(send, requests))
        return sorted(map(send, requests))

    assert race([data, data]) == [200, 201]
    paused = inspect(w, m)
    assert race([request(paused, "resume"), request(paused, "cancel")]) == [201, 409]
    assert len(operations.control_history(w.project.pk, m["version_id"])) == 2


def test_a_missing_control_and_authority_event_cannot_orphan_a_job_intervention(world):
    w, mission = world, new_mission(world)
    grant = approve(w, mission)
    job = submit(w, governed_request(w, grant))
    data = request(inspect(w, mission), "cancel")
    result = command(w, mission, data)
    assert result["effects"]["cancelled"] == 1 and result["budget"]["active_jobs"] == 0
    assert result["receipt"]["job_changes"][0]["job_id"] == job["id"]
    MissionContractVersion.objects.filter(pk=data["request_id"]).delete()
    ProjectAuthorityEvent.objects.filter(pk=data["request_id"]).delete()
    assert w.clients["reviewer"].get(url(w, mission)).status_code == 409
    with pytest.raises(service.JobConflict, match="mission_control_invalid"):
        operations.control_state(w.project.pk, mission["version_id"], mission["receipt_sha256"])
