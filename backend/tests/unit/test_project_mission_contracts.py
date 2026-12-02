"""The scoped contract journey uses a real declaration preview and never queues a model."""
import io
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connection, connections
from django.test import Client

from access_control import mission_records as records, projects
from access_control.models import MissionContractVersion, Project, ProjectAuthorityEvent, ProjectMembership, ProjectPolicy
from access_control.session_authority import revoke_sessions
from execution_jobs.models import NativeJob
from tests.unit.test_durable_training_search import admission, post, world  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.auth_boundary, pytest.mark.django_db(transaction=True)]


def route(w):
    return f"/api/projects/{w.project.pk}/mission-contracts/"


def ref(pack):
    return {"version_id": pack["version_id"], "sha256": pack["sha256"]}


def policies(w):
    response = w.clients["reviewer"].get(route(w))
    assert response.status_code == 200, response.content
    return response.json()


def body(w, kind, snapshot=None):
    snapshot = snapshot or policies(w)
    installation = ref(snapshot["installation_policy"])
    project = ref(snapshot["project_policy"])
    data = {"request_id": str(uuid.uuid4()), "kind": kind, "expected_installation": installation,
            "expected_project_policy": project}
    if kind == "project_policy":
        return {**data, "document": {**snapshot["project_policy"]["document"],
                                     "installation_sha256": installation["sha256"],
                                     "rules": [{"stage": "modeling", "action": "train", "mode": "hitl"}]}}
    _, preview = admission(w)
    return {**data, "dataset_id": w.file_id, "training_options": w.options,
            "expected_training_sha256": preview["training_sha256"], "document": {
                "schema_version": 1, "project_id": str(w.project.pk), "dataset_id": w.file_id,
                "training_sha256": preview["training_sha256"],
                "dataset_sha256": preview["input_sha256"], "prediction_contract_sha256": preview["prediction_contract"]["sha256"],
                "installation_sha256": installation["sha256"], "project_policy_sha256": project["sha256"],
                "actions": [{"stage": "modeling", "action": "train"}],
                "limits": {"max_actions": 1, "max_parallel_jobs": 1, "max_runtime_seconds": 30},
            }}


def test_first_mission_before_training_and_historical_evidence(world):  # noqa: F811
    w = world
    assert policies(w)["mission_specs"] == []
    project_request = body(w, "project_policy")
    published = post(w.clients["admin"], route(w), project_request)
    assert published.status_code == 201, published.content
    policy = published.json()
    assert policy["publication_authority"]["role"] == "admin"
    assert policy["sequence"] == 1 and policy["version_id"] == project_request["request_id"]
    assert post(w.clients["admin"], route(w), project_request).json()["replayed"] is True

    requested = body(w, "mission_spec")
    created = post(w.clients["developer"], route(w), requested)
    assert created.status_code == 201, created.content
    saved = created.json()
    rule, = saved["effective_rules"]
    assert (rule["mode"], rule["origins"]["mode"]) == ("hitl", "project")
    assert saved["execution_authorized"] is False
    assert saved["publication_authority"]["actor_id"] == w.users["developer"].pk
    assert policies(w)["mission_specs"][0]["receipt_sha256"] == saved["receipt_sha256"]
    assert records.contracts.contract_digest({k: v for k, v in saved.items() if k not in {"receipt_sha256", "replayed"}}) == saved["receipt_sha256"]
    assert saved["data_binding"]["prediction_contract"]["sha256"] == requested["document"]["prediction_contract_sha256"]
    assert saved["data_binding"]["input_sha256"] == requested["document"]["dataset_sha256"]
    assert saved["data_binding"]["training_sha256"] == requested["expected_training_sha256"]
    assert saved["project_policy_ref"] == ref(policy)
    assert not NativeJob.objects.exists()
    assert policies(w)["mission_specs"][0]["version_id"] == saved["version_id"]
    url = route(w) + saved["version_id"] + "/"
    reviewed = w.clients["reviewer"].get(url)
    assert reviewed.status_code == 200 and reviewed["Cache-Control"] == "private, no-store"
    assert reviewed.json() == {k: v for k, v in saved.items() if k != "replayed"}

    # Replacing the working upload cannot change the sealed evidence or cause a retry to reopen it.
    w.path.write_bytes(b"changed")
    new_policy = body(w, "project_policy")
    assert post(w.clients["admin"], route(w), new_policy).status_code == 201
    replay = post(w.clients["developer"], route(w), requested)
    assert replay.status_code == 200 and replay.json() == {**saved, "replayed": True}
    assert w.clients["reviewer"].get(url).json() == reviewed.json()
    assert MissionContractVersion.objects.count() == 3
    assert ProjectAuthorityEvent.objects.get(pk=saved["version_id"]).actor_id == w.users["developer"].pk


def test_project_roles_csrf_cross_project_and_restricted_operations(world):  # noqa: F811
    w = world
    project_request = body(w, "project_policy")
    mission_request = body(w, "mission_spec")
    other = Project.objects.create(name="Other project")
    other_route = f"/api/projects/{other.pk}/mission-contracts/"
    for client in [w.clients["anonymous"], w.clients["outsider"]]:
        assert client.get(route(w)).status_code in (401, 403)
    for role in ("admin", "developer", "reviewer"):
        assert w.clients[role].get(other_route).status_code == 403
    for role in ("developer", "reviewer", "outsider"):
        assert post(w.clients[role], route(w), project_request).status_code == 403
    for role in ("admin", "reviewer", "outsider"):
        assert post(w.clients[role], route(w), mission_request).status_code == 403
    csrf = Client(enforce_csrf_checks=True)
    csrf.force_login(w.users["admin"])
    assert post(csrf, route(w), project_request).status_code == 403
    assert post(w.clients["admin"], route(w), {**project_request, "kind": "installation_policy"}).status_code == 403
    assert post(w.clients["admin"], route(w), {**project_request, "installation_policy": {}}).status_code == 400
    assert not MissionContractVersion.objects.exists()
    published = post(w.clients["developer"], route(w), mission_request)
    assert published.status_code == 201, published.content
    # Even a member of both projects must not reference a source/receipt belonging to the other.
    ProjectMembership.objects.create(project=other, actor=w.users["developer"], role="developer")
    other_versions = w.clients["developer"].get(other_route).json()
    other_request = {**mission_request, "request_id": str(uuid.uuid4()),
                     "expected_project_policy": ref(other_versions["project_policy"]),
                     "document": {**mission_request["document"], "project_id": str(other.pk),
                                  "project_policy_sha256": other_versions["project_policy"]["sha256"]}}
    assert post(w.clients["developer"], other_route, other_request).status_code == 403
    assert w.clients["developer"].get(other_route + published.json()["version_id"] + "/").status_code == 404


def test_installation_change_fences_and_explicit_rebinding(world, tmp_path):  # noqa: F811
    w = world
    update = body(w, "project_policy")
    assert post(w.clients["admin"], route(w), update).status_code == 201
    before = policies(w)
    mission = body(w, "mission_spec", before)
    out = io.StringIO()
    call_command("mission_installation_policy", "show", stdout=out)
    initial = json.loads(out.getvalue())
    assert ref(initial) == ref(before["installation_policy"])
    payload = {"expected_installation": ref(initial),
               "document": {**initial["document"], "limits": {"max_actions": 3}}}
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(payload))
    identifier = str(uuid.uuid4())
    args = ["mission_installation_policy", "publish", "--request-file", str(path), "--request-id", identifier,
            "--operator-label", "qualification operator"]
    out = io.StringIO()
    call_command(*args, stdout=out)
    installed = json.loads(out.getvalue())
    assert installed["version_id"] == identifier and installed["replayed"] is False
    event = ProjectAuthorityEvent.objects.get(pk=identifier)
    assert event.actor_id is None and event.authority_source == "installation_operator"
    out = io.StringIO()
    call_command(*args, stdout=out)
    assert json.loads(out.getvalue())["replayed"] is True
    stale = policies(w)
    assert stale["policy_conflict"] and not stale["project_policy"]["effective_rules"]
    assert post(w.clients["developer"], route(w), mission).status_code == 409
    rebound = post(w.clients["admin"], route(w), body(w, "project_policy", stale))
    assert rebound.status_code == 201, rebound.content
    assert policies(w)["policy_conflict"] is None

    # An authorized operator can publish the old contents with a fresh revision,
    # without reviving a reviewed request bound to the original version.
    restored, _ = records.publish_installation(uuid.uuid4(), "qualification operator", ref(installed), initial["document"])
    assert restored["sha256"] == initial["sha256"] and restored["version_id"] != initial["version_id"]
    assert policies(w)["policy_conflict"]
    assert post(w.clients["developer"], route(w), mission).status_code == 409


@pytest.mark.parametrize("changed", ["dataset_sha256", "prediction_contract_sha256", "expected_training_sha256", "training_sha256", "dataset_id"])
def test_declared_version_mismatch_or_changed_plan_prevents_publication(world, changed):  # noqa: F811
    w = world
    requested = body(w, "mission_spec")
    if changed == "expected_training_sha256":
        # These options still resolve to the same bytes and business contract.
        requested["training_options"] = {**requested["training_options"], "features": ["x"]}
    elif changed == "dataset_id":
        requested["document"]["dataset_id"] += 1
    else:
        requested["document"][changed] = "c" * 64
    response = post(w.clients["developer"], route(w), requested)
    assert response.status_code == 409, response.content
    assert not MissionContractVersion.objects.exists()
    assert not NativeJob.objects.exists()


def test_concurrent_policy_requests_consume_only_reviewed_revision(world):  # noqa: F811
    w = world
    data = body(w, "project_policy")
    barrier = Barrier(2)

    def publish(i):
        client = Client()
        client.cookies = w.clients["admin"].cookies.copy()
        try:
            if connection.vendor == "postgresql":
                barrier.wait(timeout=15)
            payload = {**data, "request_id": str(uuid.uuid4())}
            return post(client, route(w), payload).status_code
        finally:
            if connection.vendor == "postgresql":
                session = connection.connection
                connections.close_all()
                assert session is None or session.closed

    if connection.vendor == "postgresql":
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(publish, range(2)))
    else:
        results = [publish(i) for i in range(2)]
    assert sorted(results) == [201, 409]
    assert MissionContractVersion.objects.count() == 1


def test_receipt_integrity_stale_session_and_failed_audit(world, monkeypatch):  # noqa: F811
    w = world
    project_policy = body(w, "project_policy")
    def unavailable(*args, **kwargs):
        raise OperationalError("unavailable")
    with monkeypatch.context() as patched:
        patched.setattr(MissionContractVersion.objects, "create", unavailable)
        assert post(w.clients["admin"], route(w), project_policy).status_code == 503
    assert not ProjectAuthorityEvent.objects.filter(operation=records.PROJECT).exists()

    request = body(w, "mission_spec")
    bind = records._data_binding
    def revoke_after_preview(actor, project_id, data):
        result = bind(actor, project_id, data)
        revoke_sessions(actor, request_id=uuid.uuid4(), operator_label="qualification")
        return result
    with monkeypatch.context() as patched:
        patched.setattr(records, "_data_binding", revoke_after_preview)
        assert post(w.clients["developer"], route(w), request).status_code == 403
    assert not MissionContractVersion.objects.exists()
    created = post(w.clients["admin"], route(w), project_policy)
    assert created.status_code == 201
    changed = post(w.clients["admin"], route(w), {**project_policy, "document": {**project_policy["document"], "rules": []}})
    assert changed.status_code == 409
    MissionContractVersion.objects.filter(pk=created.json()["version_id"]).update(receipt={})
    assert w.clients["reviewer"].get(route(w)).status_code == 409


def test_operator_oversight_does_not_activate_portable_project_governance(settings, tmp_path):
    settings.DECLARAI_RUNTIME_PROFILE = "portable"
    initial = records.installation_head()
    path = tmp_path / "installation.json"
    path.write_text(json.dumps({"expected_installation": ref(initial), "document": initial["document"]}))
    with pytest.raises(CommandError, match="Initialize project governance"):
        call_command("mission_installation_policy", "publish", "--operator-label", "qualification operator",
                     "--request-id", str(uuid.uuid4()), "--request-file", str(path))
    assert not ProjectPolicy.objects.exists()
    assert not projects.governed()


def test_unsupported_or_stale_mission_stops_before_development_input_admission(world):  # noqa: F811
    w = world
    request = body(w, "mission_spec")
    admissions = ProjectAuthorityEvent.objects.filter(operation="development_input_admitted")
    initial = admissions.count()
    invalid = {**request, "document": {**request["document"], "actions": [{"stage": "modeling", "action": "missing"}]}}
    assert post(w.clients["developer"], route(w), invalid).status_code == 400
    altered = {**request, "expected_installation": {**request["expected_installation"], "version_id": str(uuid.uuid4())}}
    assert post(w.clients["developer"], route(w), altered).status_code == 409
    assert admissions.count() == initial
    assert not MissionContractVersion.objects.exists()


def test_missing_previously_reviewed_input_reports_conflict_without_path(world):  # noqa: F811
    request = body(world, "mission_spec")
    world.path.unlink()
    response = post(world.clients["developer"], route(world), request)
    assert response.status_code == 409 and response.json()["error_code"] == "mission_contract_conflict"
    assert "input is unavailable" in response.json()["error"] and str(world.path) not in response.json()["error"]
    assert not MissionContractVersion.objects.exists()
