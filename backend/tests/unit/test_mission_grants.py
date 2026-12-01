"""The native mission right is explicit, version-bound and live until its cutoff."""
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

import pytest
from django.db import close_old_connections, connection
from django.test import Client
from django.utils import timezone

from access_control import mission_grants as grants
from access_control.models import MissionContractVersion, Project, ProjectMembership, SessionAuthority
from execution_jobs.models import NativeJob
from tests.unit.test_durable_training_search import post, world  # noqa: F401
from tests.unit.test_project_mission_contracts import body, route

pytestmark = [pytest.mark.unit, pytest.mark.auth_boundary, pytest.mark.django_db(transaction=True)]


def new_mission(w, mode="hitl", actions=1, deadline=3600, **rule):
    spec = body(w, "mission_spec")
    spec["document"]["actions"][0].update(mode=mode, response_deadline_seconds=deadline, **rule)
    spec["document"]["limits"]["max_actions"] = actions
    result = post(w.clients["developer"], route(w), spec)
    assert result.status_code == 201, result.content
    return result.json()


def grant_url(w, mission):
    return route(w) + mission["version_id"] + "/grants/"


def proposal(mission, grant_type="exact", uses=1):
    return {
        "operation": "propose", "request_id": str(uuid.uuid4()), "grant_type": grant_type, "max_uses": uses,
        "mission_receipt_sha256": mission["receipt_sha256"], "expires_at": (timezone.now() + timedelta(hours=2)).isoformat(),
    }


def decision(current, operation):
    return {"operation": operation, "grant_id": current["grant_id"], "expected_receipt_sha256": current["receipt_sha256"],
            "request_id": str(uuid.uuid4())}


def change(w, m, actor, data, expected=201):
    response = post(w.clients[actor], grant_url(w, m), data)
    assert response.status_code == expected, response.content
    return response.json()


def submit_check(w, state, **changes):
    ref = {"grant_id": state["grant_id"], "grant_sha256": state["grant_sha256"] or "a"*64,
           "actor_id": w.users["developer"].pk, "project_id": w.project.pk,
           "dataset_id": w.file_id, "job_id": state["exact_job_id"] or str(uuid.uuid4())}
    return grants.execution_grant(**{**ref, **changes})


def test_named_exact_approval_replay_and_irreversible_revocation(world):  # noqa: F811
    w = world
    m = new_mission(w)
    assert m["data_binding"]["training_options"] == w.options
    request = proposal(m)
    p = change(w, m, "developer", request)
    assert p["status"] == "pending" and not p["can_execute"] and not NativeJob.objects.exists()
    assert len(m["data_binding"]["runtime_sha256"]) == 64
    assert not {"proposer_epoch", "supervisor_epoch"} & set(p)
    with pytest.raises(grants.Conflict, match="explicitly approve"):
        submit_check(w, p)
    approve = decision(p, "approve")
    change(w, m, "developer", approve, 403)
    a = change(w, m, "reviewer", approve)
    assert a["approved_by_actor_id"] == w.users["reviewer"].pk and not a["can_execute"]
    active = w.clients["developer"].get(grant_url(w, m)).json()["grants"][0]
    assert active["can_execute"] and active["exact_job_id"] == p["exact_job_id"]
    assert submit_check(w, a)["grant_sha256"] == a["receipt_sha256"]
    assert change(w, m, "reviewer", approve, 200)["replayed"]
    with pytest.raises(grants.Conflict, match="another job"):
        submit_check(w, a, job_id=str(uuid.uuid4()))
    change(w, m, "developer", {**request, "max_uses": 2}, 409)
    change(w, m, "admin", decision(p, "revoke"), 409)
    refused = change(w, m, "admin", decision(a, "revoke"))
    assert refused["status"] == "revoked"
    assert change(w, m, "reviewer", approve, 200)["status"] == "revoked"
    with pytest.raises(grants.Conflict, match="revoked"):
        submit_check(w, a)


def test_human_bounded_and_supervised_modes_are_distinct(world):  # noqa: F811
    w = world
    m = new_mission(w, actions=3)
    for invalid in [proposal(m, "exact", 2), proposal(m, "standing"), proposal(m, "bounded", 4),
                    {**proposal(m), "max_uses": True}, {**proposal(m), "partitions": ["protected"]}]:
        change(w, m, "developer", invalid, 400)
    p = change(w, m, "developer", proposal(m, "bounded", 3))
    a = change(w, m, "reviewer", decision(p, "approve"))
    desc = submit_check(w, a)
    assert desc["max_uses"] == 3 and desc["exact_job_id"] is None and desc["runtime_seconds"] == 10
    assert desc["stage"] == "modeling" and desc["action"] == "train" and desc["partitions"] == ["development"]
    assert desc["training_sha256"] == m["document"]["training_sha256"]
    change(w, m, "reviewer", decision(a, "check_in"), 403)
    with pytest.raises(grants.Conflict):
        submit_check(w, a, grant_sha256=p["receipt_sha256"])


def test_silence_and_deadlines_cannot_approve_or_resume(world):  # noqa: F811
    w = world
    m = new_mission(w, deadline=10)
    late = change(w, m, "developer", proposal(m))
    with patch("access_control.mission_grants.timezone.now", return_value=grants._time(late["respond_by"])):
        change(w, m, "reviewer", decision(late, "approve"), 409)
        assert w.clients["reviewer"].get(grant_url(w,m)).json()["grants"][0]["status"] == "response_overdue"
    a = change(w, m, "reviewer", decision(late, "approve"))
    with patch("access_control.mission_grants.timezone.now", return_value=grants._time(a["expires_at"])):
        with pytest.raises(grants.Conflict, match="expired"):
            submit_check(w, a)


def test_hotl_heartbeat_requires_named_supervisor_with_live_window(world):  # noqa: F811
    w = world
    m = new_mission(w, mode="hotl", actions=2, deadline=20)
    change(w, m, "developer", proposal(m), 400)
    p = change(w, m, "developer", proposal(m, "standing", 2))
    a = change(w, m, "reviewer", decision(p, "approve"))
    assert a["can_check_in"] and a["supervision_until"]
    change(w, m, "admin", decision(a, "check_in"), 403)
    t = grants._time(a["supervision_until"])
    with patch("access_control.mission_grants.timezone.now", return_value=t-timedelta(seconds=1)):
        renewed = change(w, m, "reviewer", decision(a, "check_in"))
        assert renewed["supervision_until"] > a["supervision_until"] and renewed["grant_sha256"] == a["grant_sha256"]
        assert submit_check(w, a)["supervision_until"] == renewed["supervision_until"]
        change(w, m, "reviewer", decision(a, "check_in"), 409)
    with patch("access_control.mission_grants.timezone.now", return_value=grants._time(renewed["supervision_until"])):
        with pytest.raises(grants.Conflict, match="supervised window"):
            submit_check(w, renewed)
        change(w, m, "reviewer", decision(renewed, "check_in"), 409)


@pytest.mark.parametrize("invalidate", ["policy", "signer_membership", "signer_session", "proposer_session"])
def test_recheck_policy_and_both_identities_before_execution(world, invalidate):  # noqa: F811
    w = world
    m = new_mission(w)
    p = change(w, m, "developer", proposal(m))
    a = change(w, m, "reviewer", decision(p, "approve"))
    if invalidate == "policy":
        result = post(w.clients["admin"], route(w), body(w, "project_policy"))
        assert result.status_code == 201
    elif invalidate == "signer_membership":
        membership = ProjectMembership.objects.get(project=w.project, actor=w.users["reviewer"])
        membership.save()  # The same role reissued under a fresh revision must not inherit approval.
    else:
        role = "reviewer" if invalidate == "signer_session" else "developer"
        SessionAuthority.objects.filter(user=w.users[role]).update(revision=uuid.uuid4())
    with pytest.raises(grants.Conflict):
        submit_check(w, a)
    assert w.clients["admin"].get(grant_url(w, m)).json()["grants"][0]["status"] == "stale"


def test_project_roles_and_stale_or_unreviewed_approval_fields(world):  # noqa: F811
    w = world
    m = new_mission(w)
    url = grant_url(w, m)
    assert w.clients["outsider"].get(url).status_code == 403
    assert w.clients["anonymous"].get(url).status_code in (401,403)
    for role in ("reviewer", "admin"):
        change(w, m, role, proposal(m), 403)
    change(w, m, "developer", {**proposal(m), "mission_receipt_sha256":"a"*64}, 409)
    p = change(w, m, "developer", proposal(m))
    change(w, m, "reviewer", {**decision(p, "approve"), "max_uses":2}, 400)
    other = Project.objects.create(name="Other review project")
    ProjectMembership.objects.create(project=other, actor=w.users["reviewer"], role="reviewer")
    other_url = f"/api/projects/{other.pk}/mission-contracts/{m['version_id']}/grants/"
    assert w.clients["reviewer"].get(other_url).status_code == 404
    assert not NativeJob.objects.exists()


def test_revoke_requires_durable_decision_in_same_transaction(world, monkeypatch):  # noqa: F811
    w = world
    m = new_mission(w)
    p = change(w, m, "developer", proposal(m))
    a = change(w, m, "reviewer", decision(p, "approve"))
    count = MissionContractVersion.objects.count()
    def fail(*args):
        raise grants.Conflict("Intervention unavailable")
    monkeypatch.setattr("execution_jobs.mission_execution.intervene", fail)
    change(w, m, "admin", decision(a,"revoke"), 409)
    assert MissionContractVersion.objects.count() == count and submit_check(w, a)["grant_id"] == a["grant_id"]


def test_page_keeps_older_active_grants_reachable(world):  # noqa: F811
    w = world
    m = new_mission(w)
    original = change(w, m, "developer", proposal(m))
    for _ in range(20):
        change(w, m, "developer", proposal(m))
    url = grant_url(w, m)
    first = w.clients["reviewer"].get(url).json()
    assert len(first["grants"]) == 20 and original["grant_id"] not in {g["grant_id"] for g in first["grants"]}
    approved = change(w, m, "reviewer", decision(original, "approve"))
    second = w.clients["reviewer"].get(url, {"before": first["next_cursor"]}).json()
    assert second["next_cursor"] is None and second["grants"][0]["receipt_sha256"] == approved["receipt_sha256"]
    assert second["grants"][0]["can_revoke"]
    assert w.clients["reviewer"].get(url, {"before": m["version_id"]}).status_code == 404
    assert w.clients["reviewer"].get(url, {"before": "invalid"}).status_code == 400


def test_binding_uses_effective_role_checks_and_reviewed_runtime(world):  # noqa: F811
    w = world
    m = new_mission(w, oversight_roles=["reviewer"])
    p = change(w, m, "developer", proposal(m))
    change(w, m, "admin", decision(p, "approve"), 403)
    with patch("execution_jobs.service.runtime", return_value={"runtime": "changed"}):
        stale = w.clients["developer"].get(grant_url(w, m)).json()
        assert not stale["can_propose"] and "runtime changed" in stale["reason"]
        change(w, m, "reviewer", decision(p, "approve"), 409)
        change(w, m, "developer", proposal(m), 409)
    approved = change(w, m, "reviewer", decision(p, "approve"))
    with patch("access_control.mission_records._policy_pair", side_effect=grants.Conflict("Policy changed")):
        with pytest.raises(grants.Conflict, match="policy could not be verified"):
            submit_check(w, approved)
        assert change(w, m, "reviewer", decision(approved, "revoke"))["status"] == "revoked"
    unsupported = new_mission(w, required_checks=["prediction_contract", "fold_local_preprocessing", "production_authority"])
    change(w, unsupported, "developer", proposal(unsupported), 409)
    assert not w.clients["developer"].get(grant_url(w, unsupported)).json()["can_propose"]


def test_competing_dispositions_cannot_sign_the_same_revision(world):  # noqa: F811
    w = world
    m = new_mission(w)
    p = change(w, m, "developer", proposal(m))
    participants = [("reviewer", "approve"), ("admin", "revoke")]
    barrier = Barrier(2)

    def publish(participant):
        role, operation = participant
        client = Client()
        client.cookies = w.clients[role].cookies.copy()
        try:
            if connection.vendor == "postgresql":
                barrier.wait(timeout=15)
            return post(client, grant_url(w, m), decision(p, operation)).status_code
        finally:
            close_old_connections()

    if connection.vendor == "postgresql":
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(publish, participants))
    else:
        results = list(map(publish, participants))
    assert sorted(results) == [201, 409]
    assert MissionContractVersion.objects.filter(stream="grant:" + p["grant_id"]).count() == 2


def test_historical_mission_is_inspectable_and_cannot_receive_grants(world):  # noqa: F811
    w = world
    bind = grants.records._data_binding

    def historic_binding(*args):
        scope, evidence = bind(*args)
        return scope, {k: v for k, v in evidence.items() if k not in {"runtime_sha256", "training_options"}}

    with patch("access_control.mission_records._data_binding", historic_binding):
        m = new_mission(w)
    view = w.clients["developer"].get(grant_url(w, m))
    assert view.status_code == 200 and "historical mission" in view.json()["reason"] and not view.json()["can_propose"]
    assert w.clients["reviewer"].get(route(w) + m["version_id"] + "/").status_code == 200
    assert "historical mission" in change(w, m, "developer", proposal(m), 409)["error"]
    assert not MissionContractVersion.objects.filter(event__operation=grants.GRANT).exists()


@pytest.mark.parametrize("operation", ["approve", "check_in"])
def test_old_cutoff_cannot_be_extended_by_slow_publication(world, monkeypatch, operation):  # noqa: F811
    w = world
    standing = operation == "check_in"
    m = new_mission(w, mode="hotl" if standing else "hitl", deadline=30)
    prior = change(w, m, "developer", proposal(m, "standing" if standing else "exact"))
    if standing:
        prior = change(w, m, "reviewer", decision(prior, "approve"))
    cutoff = grants._time(prior["supervision_until" if standing else "respond_by"])
    instant = [cutoff - timedelta(seconds=1)]
    original = grants.records._append

    def finish_at_deadline(*args, **kwargs):
        saved = original(*args, **kwargs)
        instant[0] = cutoff
        return saved

    count = MissionContractVersion.objects.count()
    attempted = decision(prior, operation)
    with monkeypatch.context() as patched:
        patched.setattr(grants.timezone, "now", lambda: instant[0])
        patched.setattr(grants.records, "_append", finish_at_deadline)
        result = change(w, m, "reviewer", attempted, 409)
        assert "deadline passed while recording" in result["error"]
        current = w.clients["admin"].get(grant_url(w, m)).json()["grants"][0]
        assert current["status"] == ("supervision_lapsed" if standing else "response_overdue")
        assert current["can_revoke"] and not any(current[key] for key in ("can_approve", "can_check_in", "can_execute"))
        assert MissionContractVersion.objects.count() == count
        assert not grants.records.ProjectAuthorityEvent.objects.filter(pk=attempted["request_id"]).exists()
        assert change(w, m, "admin", decision(current, "revoke"))["status"] == "revoked"
