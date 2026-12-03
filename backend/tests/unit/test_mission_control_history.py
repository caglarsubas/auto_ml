"""Mission interventions and affected job revisions share durable, correctable evidence."""
import uuid

import pytest

from access_control.models import MissionContractVersion
from tests.unit.test_durable_training_search import post, world  # noqa: F401
from tests.unit.test_mission_grants import new_mission
from tests.unit.test_mission_history import read
from tests.unit.test_mission_history_corrections import body, submit as correct
from tests.unit.test_mission_job_execution import approve, governed_request, submit

pytestmark = [pytest.mark.unit, pytest.mark.auth_boundary, pytest.mark.django_db(transaction=True)]


def test_replay_control_links_job_and_keeps_reviewer_correction(world):  # noqa: F811
    mission = new_mission(world)
    job = submit(world, governed_request(world, approve(world, mission)))
    before = read(world, mission)
    operator = world.clients["developer"]
    url = f"/api/projects/{world.project.pk}/mission-contracts/{mission['version_id']}/execution/"
    snapshot = operator.get(url).json()
    for operation in ("pause", "cancel"):
        response = post(operator, url, {"request_id": str(uuid.uuid4()), "operation": operation,
                                        "expected_snapshot_sha256": snapshot["snapshot_sha256"]})
        assert response.status_code == 201, response.content
        snapshot = response.json()

    tail = read(world, mission, cursor=before["next_cursor"])["events"]
    controls = [e for e in tail if e["kind"] == "control"]
    assert [e["operation"] for e in controls] == ["pause", "cancel"]
    pause, cancel = controls
    assert cancel["details"]["changed_jobs"] == 1 and cancel["details"]["published"] == 0
    assert cancel["evidence"]["previous_control_sha256"] == pause["source_sha256"]
    assert cancel["evidence"]["expected_snapshot_sha256"] == snapshot["receipt"]["expected_snapshot_sha256"]
    assert cancel["source_sha256"] == snapshot["receipt"]["receipt_sha256"]
    effect, = [e for e in tail if e["kind"] == "job"]
    assert effect["operation"] == "cancelled" and effect["details"]["job_id"] == job["id"]
    assert effect["evidence"]["mission_control_sha256"] == cancel["source_sha256"]
    assert effect["actor_id"] == cancel["actor_id"] == world.users["developer"].pk
    correction = correct(world, mission, body(cancel, effect), 201)["event"]
    assert read(world, mission)["events"] == before["events"] + tail + [correction]
    assert correction["details"]["target_sha256"] == cancel["event_sha256"]
    assert correction["details"]["evidence_sha256"] == effect["event_sha256"]

    # A surviving authority event cannot stand in for its missing signed control version.
    MissionContractVersion.objects.filter(pk=snapshot["receipt"]["version_id"]).delete()
    read(world, mission, status=409)
