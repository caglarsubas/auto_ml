"""Attributable corrections to sealed mission decisions, appended without changing authority."""
import uuid

from access_control import mission_records as records, projects
from access_control.mission_contracts import contract_digest
from access_control.models import ProjectAuthorityEvent
from deployment.scoring_receipts import require_digest
from execution_jobs import service

OPERATION = "mission_history_correction"
DETAIL_FIELDS = ("target_event_id", "target_sha256", "aspect", "replacement", "evidence_event_id", "evidence_sha256")
REQUEST_FIELDS = {"request_id", *DETAIL_FIELDS}
INTERPRETATIONS = {"requires_independent_review", "exploratory_only", "provenance_unverified"}


def _identifier(value, *, event=False):
    if isinstance(value, str) and len(value) <= 46:
        prefix, _, identifier = value.partition(":") if event else ("", "", value)
        if (not event or prefix in {"authority", "job"}) and len(identifier) == 36:
            try:
                if str(uuid.UUID(identifier)) == identifier:
                    return value
            except ValueError:
                pass
    raise ValueError("Use the exact displayed event ID." if event else "Supply a canonical request UUID.")


def _validate(data):
    if not isinstance(data, dict) or set(data) != REQUEST_FIELDS:
        raise ValueError("Supply only the displayed target, correction and evidence fields.")
    _identifier(data["request_id"])
    _identifier(data["target_event_id"], event=True)
    require_digest(data["target_sha256"])
    related = data["evidence_event_id"] is not None
    if related:
        _identifier(data["evidence_event_id"], event=True)
        require_digest(data["evidence_sha256"])
        if data["target_event_id"] == data["evidence_event_id"]:
            raise ValueError("Choose a different mission event as supporting evidence.")
    elif data["evidence_sha256"] is not None:
        raise ValueError("An evidence fingerprint needs its event ID.")
    if data["aspect"] == "evidence_reference":
        if data["replacement"] != "reference_corrected" or not related:
            raise ValueError("Select the mission event that supplies the corrected reference.")
    elif (data["aspect"] != "interpretation" or not isinstance(data["replacement"], str)
          or data["replacement"] not in INTERPRETATIONS):
        raise ValueError("Choose a supported corrected interpretation.")


def can_correct(scope, mission):
    proposer = mission["publication_authority"].get("actor_id")
    return type(proposer) is int and scope["role"] in {"reviewer", "admin"} and scope["actor_id"] != proposer


def read_correction(event, mission):
    """Verify both the authority envelope and the restricted annotation before projection."""
    resource = event.resource
    payload = resource.get("correction") if isinstance(resource, dict) else None
    if not isinstance(payload, dict):
        raise records.ContractConflict("The correction evidence is incomplete.")
    expected_fields = REQUEST_FIELDS | {"schema_version", "project_id", "mission_version_id", "mission_receipt_sha256",
                                        "file_id", "actor_id", "actor_role", "membership_revision", "recorded_at"}
    valid = (
        set(payload) == expected_fields and payload["schema_version"] == 1
        and event.operation == OPERATION and event.authority_source == "browser_session" and event.outcome == "recorded"
        and payload["request_id"] == str(event.pk) and payload["project_id"] == str(event.project_id)
        and payload["project_id"] == mission["document"]["project_id"]
        and payload["mission_version_id"] == resource.get("mission_version_id") == mission["version_id"]
        and payload["mission_receipt_sha256"] == mission["receipt_sha256"]
        and payload["file_id"] == resource.get("file_id") == mission["dataset_id"]
        and payload["recorded_at"] == event.recorded_at.isoformat() and payload["replacement"] == event.reason_code
        and isinstance(event.actor_snapshot, dict) and type(payload["actor_id"]) is int
        and payload["actor_id"] == event.actor_snapshot.get("id")
        and (event.actor_id is None or payload["actor_id"] == event.actor_id)
        and payload["actor_role"] in ("reviewer", "admin") and payload["actor_id"] != mission["publication_authority"].get("actor_id")
        and contract_digest(payload) == resource.get("correction_sha256")
    )
    if valid:
        data = {key: payload[key] for key in REQUEST_FIELDS}
        try:
            _validate(data)
            _identifier(payload["membership_revision"])
        except ValueError:
            valid = False
        valid = valid and event.request_sha256 == _request_sha(data, payload["actor_id"], event.project_id, mission)
    if not valid:
        raise records.ContractConflict("The correction and its recorded authority disagree.")
    return payload


def _request_sha(data, actor_id, project_id, mission):
    return contract_digest({"request": data, "actor_id": actor_id, "project_id": str(project_id),
                            "mission_version_id": mission["version_id"]})


def append(actor, project_id, mission_id, data):
    from access_control.mission_history import resolve_event

    _validate(data)
    scope = projects.membership(actor.pk, project_id)
    with service.locked(write=True):
        records._lock_actor_scope(actor, project_id, "read", scope)
        mission = records._read(records._rows(records.MISSION, project_id).get(pk=mission_id))
        dataset = projects.dataset_authority(actor.pk, mission["dataset_id"])
        if dataset["project_id"] != scope["project_id"] or not can_correct(scope, mission):
            raise projects.ProjectDenied("mission_independent_reviewer_required")
        request_sha = _request_sha(data, actor.pk, project_id, mission)
        event = ProjectAuthorityEvent.objects.filter(pk=data["request_id"]).first()
        if event and (event.operation != OPERATION or event.request_sha256 != request_sha):
            raise records.ContractConflict("The request ID already identifies a different operation.")
        refs = [(data["target_event_id"], data["target_sha256"])]
        if data["evidence_event_id"] is not None:
            refs.append((data["evidence_event_id"], data["evidence_sha256"]))
        for identifier, expected in refs:
            projected = resolve_event(project_id, mission, identifier)
            if projected["event_sha256"] != expected:
                raise records.ContractConflict("The referenced event differs from the reviewed fingerprint.")
        replayed = event is not None
        if not replayed:
            event = ProjectAuthorityEvent(id=data["request_id"], actor=actor, actor_snapshot={"id": actor.pk},
                                          project_id=project_id, operation=OPERATION, authority_source="browser_session",
                                          request_sha256=request_sha, reason_code=data["replacement"], outcome="recorded")
            payload = {**data, "schema_version": 1, "project_id": str(project_id), "mission_version_id": mission["version_id"],
                       "mission_receipt_sha256": mission["receipt_sha256"], "file_id": mission["dataset_id"],
                       "actor_id": actor.pk, "actor_role": scope["role"], "membership_revision": scope["membership_revision"],
                       "recorded_at": event.recorded_at.isoformat()}
            event.resource = {"mission_version_id": mission["version_id"], "file_id": mission["dataset_id"],
                              "correction": payload, "correction_sha256": contract_digest(payload)}
            event.save(force_insert=True)
        result = resolve_event(project_id, mission, "authority:" + str(event.pk))
        projects.recheck(dataset)
        records._lock_actor_scope(actor, project_id, "read", scope)
        return result, replayed
