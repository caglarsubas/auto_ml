"""The native mission right is explicit, version-bound and live until its cutoff."""
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

import pytest
from django.db import connection, connections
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


@pytest.mark.parametrize("competing_action", ["revoke", "reject"])
def test_competing_dispositions_cannot_sign_the_same_revision(world, competing_action):  # noqa: F811
    w = world
    m = new_mission(w)
    p = change(w, m, "developer", proposal(m))
    participants = [("reviewer", "approve"), ("admin", competing_action)]
    barrier = Barrier(2)

    def publish(participant):
        role, operation = participant
        client = Client()
        client.cookies = w.clients[role].cookies.copy()
        try:
            if connection.vendor == "postgresql":
                barrier.wait(timeout=15)
            request = decision(p, operation)
            if operation == "reject":
                request["decision_rationale"] = "A narrower training population is needed."
            return post(client, grant_url(w, m), request).status_code
        finally:
            if connection.vendor == "postgresql":
                session = connection.connection
                connections.close_all()
                assert session is None or session.closed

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


@pytest.mark.parametrize(("operation", "role", "other", "outcome"), [
    ("reject", "reviewer", "developer", "rejected"), ("abandon", "developer", "reviewer", "abandoned"),
])
def test_declined_proposals_remain_attributable_and_cannot_execute(world, operation, role, other, outcome):  # noqa: F811
    w = world
    mission = new_mission(w)
    context = {"rationale": "Compare the frozen development fit to the accepted objective.",
               "expected_effect": "Create a development candidate for later assessment.",
               "alternatives": ["Defer model fitting until another intake is reviewed."]}
    pending = change(w, mission, "developer", {**proposal(mission), "proposal_context": context})
    assert pending["proposal_context"] == {**context, "source": "developer"}
    assert pending["proposal_evidence"]["training_sha256"] == mission["document"]["training_sha256"]
    assert pending["proposal_evidence"]["runtime_sha256"] == mission["data_binding"]["runtime_sha256"]
    assert pending["proposal_evidence"]["project_policy_sha256"] == mission["project_policy_ref"]["sha256"]
    assert pending["proposal_evidence"]["mode_origin"] == "mission"
    request = decision(pending, operation)
    change(w, mission, role, request, 400)
    request["decision_rationale"] = "We need a different population definition for the next exercise."
    change(w, mission, other, request, 403)
    disposition = change(w, mission, role, request)
    assert disposition["status"] == outcome and disposition["publication_authority"]["actor_id"] == w.users[role].pk
    assert disposition["decision_rationale"] == request["decision_rationale"]
    assert disposition["proposal_context"] == pending["proposal_context"] and disposition["approved_by_actor_id"] is None
    assert not any(disposition[f"can_{act}"] for act in ("approve", "check_in", "revoke", "execute", "abandon", "reject"))
    event = grants.records.ProjectAuthorityEvent.objects.get(pk=request["request_id"])
    assert event.resource["decision"] == {
        "operation": operation, "grant_id": pending["grant_id"], "acting_role": role, "mission_version_id": mission["version_id"],
        "approval_sha256": None, "proposal_sha256": pending["receipt_sha256"], "previous_receipt_sha256": pending["receipt_sha256"],
    }
    assert change(w, mission, role, request, 200)["receipt_sha256"] == disposition["receipt_sha256"]
    change(w, mission, role, {**request, "decision_rationale": "A different disposition."}, 409)
    change(w, mission, "reviewer", decision(disposition, "approve"), 409)
    change(w, mission, "admin", decision(disposition, "revoke"), 409)
    with pytest.raises(grants.Conflict):
        submit_check(w, disposition)
    assert MissionContractVersion.objects.filter(stream="grant:" + pending["grant_id"]).count() == 2
    assert not NativeJob.objects.exists()


def test_proposal_context_is_bounded_and_original_inputs_remain_visible(world):  # noqa: F811
    w = world
    m = new_mission(w)
    req = proposal(m)
    fallback = change(w, m, "developer", req)
    assert fallback["proposal_context"]["source"] == "mission_declaration"
    assert fallback["proposal_context"]["rationale"] == w.options["business_understanding"]["objective"]
    assert fallback["proposal_context"]["alternatives"] == []
    explicit = {"rationale": "Try a fit.", "expected_effect": "Produce a candidate.", "alternatives": []}
    for field, invalid in [("rationale", ""), ("expected_effect", "a"*501), ("alternatives", ["a"]*6),
                           ("alternatives", [125]), ("alternatives", ["bad\x00text"]), ("evidence", ["unverified"])]:
        change(w, m, "developer", {**proposal(m), "proposal_context": {**explicit, field: invalid}}, 400)
    assert not NativeJob.objects.exists()
    with patch("access_control.mission_grants.timezone.now", return_value=grants._time(fallback["expires_at"])):
        directory = w.clients["developer"].get(grant_url(w, m)).json()
        visible = directory["grants"][0]
        assert visible["status"] == "expired" and visible["operation"] == "propose" and visible["can_abandon"]
        assert not visible["can_reject"]
        abandoned = change(w, m, "developer", {**decision(visible, "abandon"), "decision_rationale": "Scope expired."})
        assert abandoned["status"] == "abandoned"


def test_standing_decision_binds_original_proposal_reviewer_and_current_supervisor_event(world):  # noqa: F811
    w = world
    m = new_mission(w, "hotl", 2)
    p = change(w, m, "developer", proposal(m, "standing", 2))
    a = change(w, m, "reviewer", {**decision(p, "approve"), "decision_rationale": "Authorize the declared fit."})
    heartbeat = change(w, m, "reviewer", decision(a, "check_in"))
    evidence = grants.execution_decision(submit_check(w, a))
    assert evidence["proposal_id"] == p["version_id"] and evidence["proposal_sha256"] == p["receipt_sha256"]
    assert evidence["approval_id"] == a["version_id"] and evidence["approval_sha256"] == a["receipt_sha256"]
    assert evidence["supervision_event_sha256"] == heartbeat["receipt_sha256"]
    assert evidence["proposal_actor_id"] == w.users["developer"].pk and evidence["approving_actor_id"] == w.users["reviewer"].pk
    assert evidence["approving_role"] == "reviewer" and evidence["mode"] == "hotl"
    assert evidence["runtime_sha256"] == m["data_binding"]["runtime_sha256"]
    assert heartbeat["decision_rationale"] is None and a["decision_rationale"] == "Authorize the declared fit."
    # Independent grant records retain the original decision. A damaged
    # authority event cannot be repaired by the existence of a later check-in.
    event = grants.records.ProjectAuthorityEvent.objects.get(pk=a["version_id"])
    event.resource["decision"]["operation"] = "reject"
    event.save(update_fields=["resource"])
    with pytest.raises(grants.Conflict, match="disagree"):
        submit_check(w, a)
    state = w.clients["reviewer"].get(grant_url(w, m)).json()["grants"][0]
    assert not state["can_execute"] and not state["can_check_in"] and state["can_revoke"]
    change(w, m, "reviewer", decision(heartbeat, "check_in"), 409)
    assert change(w, m, "reviewer", decision(heartbeat, "revoke"))["status"] == "revoked"


def test_audit_write_failure_leaves_no_proposal_or_partial_decision(world, monkeypatch):  # noqa: F811
    from django.db import DatabaseError

    w = world
    m = new_mission(w)
    req = proposal(m)
    # The version write occurs after the authority event write in the same transaction.
    with monkeypatch.context() as tx:
        def fail_version(*args, **kwargs):
            raise DatabaseError("Fixture version store unavailable")
        tx.setattr(MissionContractVersion.objects, "create", fail_version)
        change(w, m, "developer", req, 503)
    assert not grants.records.ProjectAuthorityEvent.objects.filter(pk=req["request_id"]).exists()
    p = change(w, m, "developer", req)
    request = {**decision(p, "reject"), "decision_rationale": "Withhold this fit for review."}
    with monkeypatch.context() as tx:
        save = grants.records.ProjectAuthorityEvent.save

        def fail_event(self, *args, **kwargs):
            if str(self.pk) == request["request_id"]:
                raise DatabaseError("Fixture authority store unavailable")
            return save(self, *args, **kwargs)
        tx.setattr(grants.records.ProjectAuthorityEvent, "save", fail_event)
        change(w, m, "reviewer", request, 503)
    assert not MissionContractVersion.objects.filter(pk=request["request_id"]).exists()
    assert w.clients["reviewer"].get(grant_url(w, m)).json()["grants"][0]["status"] == "pending"
    assert change(w, m, "reviewer", request)["status"] == "rejected"


def test_older_proposal_stays_inspectable_without_backfilling_its_rationale(world):  # noqa: F811
    w = world
    m = new_mission(w)
    append = grants.records._append

    def publish_legacy(identifier, request_sha, envelope, prior, **kwargs):
        historic = {k: v for k, v in envelope.items()
                    if k not in {"decision_record_version", "proposal_context", "proposal_evidence", "decision_rationale", "sha256"}}
        historic["sha256"] = grants.contract_digest(historic)
        return append(identifier, request_sha, historic, prior, **kwargs)

    with patch.object(grants.records, "_append", publish_legacy):
        older = change(w, m, "developer", proposal(m))
    assert "proposal_context" not in older and older["status"] == "stale" and "historical" in older["reason"]
    state = w.clients["reviewer"].get(grant_url(w, m)).json()["grants"][0]
    assert state["receipt_sha256"] == older["receipt_sha256"] and not state["can_approve"]
    change(w, m, "reviewer", decision(older, "approve"), 409)
    archived = change(w, m, "developer", {**decision(older, "abandon"), "decision_rationale": "Refresh this historical proposal."})
    assert archived["status"] == "abandoned" and "proposal_context" not in archived
    grant = grants.records._read(MissionContractVersion.objects.select_related("event").get(pk=older["version_id"]))
    assert grant["receipt_sha256"] == older["receipt_sha256"] and "decision_rationale" not in grant


def test_historical_refusal_reference_does_not_authorize_execution_or_disclose_other_proposals(world):  # noqa: F811
    w = world
    m = new_mission(w)
    p = change(w, m, "developer", proposal(m))
    who = w.users["developer"].pk

    def lookup(sha, actor=None, dataset=None):
        return grants.refused_execution_grant(p["grant_id"], sha, actor or who, w.project.pk, dataset or w.file_id)

    assert lookup(p["receipt_sha256"]) is None
    a = change(w, m, "reviewer", decision(p, "approve"))
    change(w, m, "admin", {**decision(a, "revoke"), "decision_rationale": "End this authority."})
    with pytest.raises(grants.Conflict, match="revoked"):
        submit_check(w, a)
    for reference in (lookup("a"*64), lookup(a["grant_sha256"], actor=w.users["reviewer"].pk),
                      lookup(a["grant_sha256"], dataset=w.file_id+1)):
        assert reference is None
    historical = lookup(a["grant_sha256"])
    assert "expires_at" not in historical and "max_uses" not in historical
    assert historical["decision_context"]["approval_id"] == a["version_id"]
    assert historical["decision_context"]["grant_event_operation"] == "revoke"


def test_incomplete_stored_authority_rolls_back_the_independent_approval(world, monkeypatch):  # noqa: F811
    w = world
    m = new_mission(w)
    p = change(w, m, "developer", proposal(m))
    request = decision(p, "approve")
    save = grants.records.ProjectAuthorityEvent.save

    def drop_decision(self, *args, **kwargs):
        if str(self.pk) == request["request_id"]:
            self.resource.pop("decision")
        return save(self, *args, **kwargs)

    with monkeypatch.context() as tx:
        tx.setattr(grants.records.ProjectAuthorityEvent, "save", drop_decision)
        change(w, m, "reviewer", request, 409)
    assert not grants.records.ProjectAuthorityEvent.objects.filter(pk=request["request_id"]).exists()
    assert not MissionContractVersion.objects.filter(pk=request["request_id"]).exists()
    directory = w.clients["reviewer"].get(grant_url(w, m)).json()
    assert directory["grants"][0]["status"] == "pending"
    assert change(w, m, "reviewer", request)["status"] == "approved"


def test_grant_readback_keeps_approval_and_respects_mission_interventions(world):  # noqa: F811
    w = world
    mission = new_mission(w)
    pending = change(w, mission, "developer", proposal(mission))
    approved = change(w, mission, "reviewer", decision(pending, "approve"))
    actor = w.clients["developer"]
    grants_url = grant_url(w, mission)
    execution_url = route(w) + mission["version_id"] + "/execution/"
    for operation, available, reason in (("pause", False, "is paused"), ("resume", True, ""), ("cancel", False, "was cancelled")):
        snapshot = actor.get(execution_url)
        assert snapshot.status_code == 200, snapshot.content
        result = post(actor, execution_url, {
            "request_id": str(uuid.uuid4()), "operation": operation,
            "expected_snapshot_sha256": snapshot.json()["snapshot_sha256"],
        })
        assert result.status_code == 201, result.content
        grants_response = actor.get(grants_url)
        assert grants_response.status_code == 200, grants_response.content
        active, = grants_response.json()["grants"]
        assert active["grant_sha256"] == approved["grant_sha256"] and active["status"] == "approved"
        assert active["remaining_uses"] == 1 and active["can_execute"] is available
        assert reason in active["reason"] if reason else not active["reason"]
