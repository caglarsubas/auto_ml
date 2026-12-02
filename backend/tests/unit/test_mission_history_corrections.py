"""Corrections retain the original mission decision, independent authority and exact evidence."""
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

import pytest
from django.db import DatabaseError, connection, connections
from django.test import Client

from access_control import mission_corrections as corrections
from access_control.mission_history_views import MissionHistoryView
from access_control.models import MissionContractVersion, ProjectAuthorityEvent, ProjectDataset, ProjectMembership
from execution_jobs.models import NativeJob
from tests.unit.test_durable_training_search import post, world  # noqa: F401
from tests.unit.test_mission_grants import change, decision, new_mission, proposal
from tests.unit.test_project_mission_contracts import route

pytestmark = [pytest.mark.unit, pytest.mark.auth_boundary, pytest.mark.django_db(transaction=True)]


def url(w, m):
    return route(w) + m["version_id"] + "/history/"


def history(w, m, role="reviewer"):
    response = w.clients[role].get(url(w, m))
    assert response.status_code == 200, response.content
    assert "no-store" in response["Cache-Control"]
    return response.json()


def body(target, evidence=None):
    return {"request_id": str(uuid.uuid4()), "target_event_id": target["event_id"],
            "target_sha256": target["event_sha256"],
            "aspect": "evidence_reference" if evidence else "interpretation",
            "replacement": "reference_corrected" if evidence else "exploratory_only",
            "evidence_event_id": evidence["event_id"] if evidence else None,
            "evidence_sha256": evidence["event_sha256"] if evidence else None}


def submit(w, m, request, status, role="reviewer"):
    response = post(w.clients[role], url(w, m), request)
    assert response.status_code == status, response.content
    assert "no-store" in response["Cache-Control"]
    return response.json()


def test_reference_and_interpretation_corrections_retain_original_receipts(world):  # noqa: F811
    w = world
    m = new_mission(w)
    p = change(w, m, "developer", {**proposal(m), "proposal_context": {
        "rationale": "private-reviewer-address@example.org", "expected_effect": "sensitive-data-identifier",
        "alternatives": ["private-trial-content"]}})
    a = change(w, m, "reviewer", decision(p, "approve"))
    before = history(w, m)
    assert before["can_correct"] and not history(w, m, "developer")["can_correct"]
    target = next(e for e in before["events"] if e["event_id"] == "authority:" + a["version_id"])
    source = next(e for e in before["events"] if e["event_id"] == "authority:" + p["version_id"])
    request = body(target, source)
    previous = list(MissionContractVersion.objects.values())
    first = submit(w, m, request, 201)
    assert first["replayed"] is False
    row = first["event"]
    assert row["kind"] == "correction" and row["actor_id"] == w.users["reviewer"].pk
    assert row["details"]["evidence_sha256"] == source["event_sha256"]
    assert row["details"]["target_sha256"] == target["event_sha256"]
    assert submit(w, m, request, 200) == {**first, "replayed": True}
    submit(w, m, {**request, "target_sha256": "0"*64}, 409)
    newer = submit(w, m, body(row), 201, role="admin")["event"]
    after = history(w, m, "developer")["events"]
    assert after == [*before["events"], row, newer]
    assert newer["details"]["target_event_id"] == row["event_id"]
    assert not any(s in str(after) for s in ("private-reviewer-address", "sensitive-data-identifier", "private-trial-content"))
    assert previous == list(MissionContractVersion.objects.values())
    assert not NativeJob.objects.exists()


def test_corrections_require_current_project_roles_session_and_csrf(world):  # noqa: F811
    w = world
    m = new_mission(w)
    data = body(history(w, m)["events"][0])
    for suffix in ("?cursor=a&cursor=b", "?limit=0", "?limit=51", "?unknown=private"):
        response = w.clients["reviewer"].get(url(w, m) + suffix)
        assert response.status_code == 400 and b"private" not in response.content
    finalize = MissionHistoryView.finalize_response

    def rebind_after_read(*args, **kwargs):
        response = finalize(*args, **kwargs)
        ProjectDataset.objects.filter(dataset_id=w.file_id).update(revision=uuid.uuid4())
        return response

    with patch.object(MissionHistoryView, "finalize_response", rebind_after_read):
        denied = w.clients["reviewer"].get(url(w, m))
    assert denied.status_code == 403 and b"event_sha256" not in denied.content
    for role in ("developer", "outsider", "anonymous"):
        submit(w, m, data, 403, role=role)
    csrf = Client(enforce_csrf_checks=True)
    csrf.force_login(w.users["reviewer"])
    assert post(csrf, url(w, m), data).status_code == 403
    # The mission author cannot attest their own correction by switching roles.
    membership = ProjectMembership.objects.get(project=w.project, actor=w.users["developer"])
    membership.role = "reviewer"
    membership.save()
    submit(w, m, data, 403, role="developer")
    assert not history(w, m, "developer")["can_correct"]
    ProjectMembership.objects.filter(project=w.project, actor=w.users["reviewer"]).update(active=False)
    assert w.clients["reviewer"].get(url(w, m)).status_code == 403
    submit(w, m, data, 403)
    assert not ProjectAuthorityEvent.objects.filter(operation=corrections.OPERATION).exists()


def test_correction_targets_and_references_bind_to_the_displayed_mission(world):  # noqa: F811
    w = world
    m, other = new_mission(w), new_mission(w)
    target, foreign = history(w, m)["events"][0], history(w, other)["events"][0]
    request = body(target)
    for changed in ({"replacement": "a private note"}, {"replacement": {}}, {"unreviewed": "secret"},
                    {"evidence_sha256": "0"*64}, {"target_event_id": "authority:private-record"},
                    {"aspect": "evidence_reference", "replacement": "reference_corrected"}):
        submit(w, m, {**request, **changed}, 400)
    submit(w, m, {**request, "target_sha256": "a"*64}, 409)
    for invalid in (body(foreign), body(target, foreign)):
        response = post(w.clients["reviewer"], url(w, m), invalid)
        assert response.status_code in (404, 409), response.content
        assert foreign["event_sha256"].encode() not in response.content
    submit(w, m, body(target, target), 400)
    assert not ProjectAuthorityEvent.objects.filter(operation=corrections.OPERATION).exists()


def test_failed_correction_write_and_tampered_record_leave_the_original_intact(world):  # noqa: F811
    w, m = world, new_mission(world)
    initial = history(w, m)["events"]
    request = body(initial[0])
    original = ProjectAuthorityEvent.save

    def fail_after_insert(self, *args, **kwargs):
        original(self, *args, **kwargs)
        if self.operation == corrections.OPERATION:
            raise DatabaseError("fixture correction write failure")

    with patch.object(ProjectAuthorityEvent, "save", fail_after_insert):
        submit(w, m, request, 503)
    assert history(w, m)["events"] == initial
    saved = submit(w, m, request, 201)
    ProjectAuthorityEvent.objects.filter(pk=request["request_id"]).update(reason_code="provenance_unverified")
    response = w.clients["reviewer"].get(url(w, m))
    assert response.status_code == 409, response.content
    assert saved["event"]["event_sha256"].encode() not in response.content
    submit(w, m, request, 409)
    assert MissionContractVersion.objects.get(pk=m["version_id"]).receipt_sha256 == m["receipt_sha256"]


def test_simultaneous_identical_and_edited_corrections_are_idempotent(world):  # noqa: F811
    w = world
    m = new_mission(w)
    data = body(history(w, m)["events"][0])

    def race(requests):
        barrier = Barrier(2)

        def send(which):
            client = Client()
            client.cookies = w.clients["reviewer"].cookies.copy()
            try:
                if connection.vendor == "postgresql":
                    barrier.wait(timeout=15)
                return post(client, url(w, m), which).status_code
            finally:
                connections.close_all()

        if connection.vendor == "postgresql":
            with ThreadPoolExecutor(2) as pool:
                return sorted(pool.map(send, requests))
        return sorted(map(send, requests))

    assert race([data, data]) == [200, 201]
    fresh = {**data, "request_id": str(uuid.uuid4())}
    assert race([fresh, {**fresh, "replacement": "provenance_unverified"}]) == [201, 409]
    assert ProjectAuthorityEvent.objects.filter(operation=corrections.OPERATION).count() == 2
