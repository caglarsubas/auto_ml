"""Versioned declarative oversight in an existing project. Publication never dispatches work."""
import uuid

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist
from django.db import connection, connections, transaction

from access_control import mission_contracts as contracts, projects
from access_control.authority import actor_snapshot
from access_control.models import MissionContractVersion, Project, ProjectAuthorityEvent, ProjectPolicy, SessionAuthority
from access_control.storage import positive_file_id
from deployment.scoring_receipts import require_digest


class ContractConflict(ValueError):
    """A reviewed input, version or receipt is no longer available."""


INSTALLATION = "installation_policy"
PROJECT = "project_policy"
MISSION = "mission_spec"
_COMMON_FIELDS = {"kind", "request_id", "expected_installation", "expected_project_policy", "document"}


def _stream(kind, project_id=None):
    return kind if kind == INSTALLATION else f"{kind}:{project_id}"


def _rows(kind, project_id=None):
    return MissionContractVersion.objects.select_related("event").filter(stream=_stream(kind, project_id))


def _ref(receipt):
    return {"version_id": receipt["version_id"], "sha256": receipt["sha256"]}


def _expected(value):
    if type(value) is not dict or value.keys() != {"version_id", "sha256"}:
        raise ValueError("Supply the displayed version_id and sha256 for each policy.")
    identifier = value["version_id"]
    if identifier is not None and (not isinstance(identifier, str) or identifier != str(uuid.UUID(identifier))):
        raise ValueError("Supply the displayed policy version UUID.")
    require_digest(value["sha256"])
    return value


def _receipt_stream(receipt, project_id):
    if receipt["kind"] == "mission_grant":
        return "grant:" + str(receipt["grant_id"])
    if receipt["kind"] == "mission_control":
        return "control:" + str(receipt["mission_version_id"])
    return _stream(receipt["kind"], project_id)


def _grant_decision_event(receipt, sha):
    """A compact independent index of the decision that produced this grant version."""
    op = receipt["operation"]
    return {"operation": op, "grant_id": receipt["grant_id"], "mission_version_id": receipt["mission_version_id"],
            "acting_role": receipt["publication_authority"]["role"],
            "proposal_sha256": sha if op == "propose" else receipt["proposal_sha256"],
            "previous_receipt_sha256": receipt.get("previous_receipt_sha256"),
            "approval_sha256": sha if op == "approve" else receipt.get("approval_sha256")}


def _read(row):
    receipt = row.receipt
    event = row.event
    if (not isinstance(receipt, dict) or contracts.contract_digest(receipt) != row.receipt_sha256
            or str(event.pk) != receipt.get("version_id") or row.sequence != receipt.get("sequence")
            or event.outcome != "completed" or event.operation != receipt.get("kind")
            or row.stream != _receipt_stream(receipt, event.project_id)
            or not isinstance(event.resource, dict) or event.resource.get("receipt_sha256") != row.receipt_sha256):
        raise ContractConflict("Contract evidence failed its integrity check.")
    if receipt["kind"] == "mission_grant" and receipt.get("decision_record_version") == 1:
        authority = receipt["publication_authority"]
        if (event.resource.get("decision") != _grant_decision_event(receipt, row.receipt_sha256)
                or event.authority_source != authority["source"] or not isinstance(event.actor_snapshot, dict)
                or event.actor_snapshot.get("id") != authority["actor_id"]
                or event.actor_id is not None and event.actor_id != authority["actor_id"]):
            raise ContractConflict("The grant decision and its authority event disagree.")
    return {**receipt, "receipt_sha256": row.receipt_sha256}


def _head(kind, project_id=None):
    row = _rows(kind, project_id).order_by("-sequence").first()
    return _read(row) if row else None


def _envelope(kind, resolution, document_key, **fields):
    doc = resolution[document_key]
    return {
        "kind": kind, "document": doc, "sha256": contracts.contract_digest(doc),
        "version_id": None, "recorded_at": None, "sequence": 0,
        "resolution_sha256": resolution["sha256"],
        **{k: resolution[k] for k in ("effective_rules", "policy_versions", "limit_origins", "limits", "execution_authorized")},
        **fields,
    }


def installation_head():
    recorded = _head(INSTALLATION)
    if recorded:
        return recorded
    return _envelope(INSTALLATION, contracts.resolve_installation(contracts.installation_policy()), "policy")


def _policy_pair(project_id):
    installation = installation_head()
    # A stored pack must still match this software version's mandatory ceiling.
    try:
        contracts.resolve_installation(installation["document"])
    except contracts.MissionContractError as exc:
        raise ContractConflict("Installation policy needs review by the installation operator.") from exc
    project = _head(PROJECT, project_id)
    if project is None:
        document = contracts.default_project_policy(project_id, installation["document"])
        result = contracts.resolve_project(installation["document"], document, project_id=project_id)
        project = _envelope(PROJECT, result, "policy", installation_ref=_ref(installation))
    return installation, project


def _stale(installation, project):
    return project["installation_ref"] != _ref(installation)


def _summary(receipt):
    return {key: receipt[key] for key in ("version_id", "kind", "sha256", "receipt_sha256", "recorded_at", "dataset_id", "sequence")}


def inspect_project(actor, project_id):
    scope = projects.membership(actor.pk, project_id)
    installation, project = _policy_pair(project_id)
    conflict = None
    if _stale(installation, project):
        conflict = "Installation policy changed. A project administrator must publish a new project policy."
        project = {**project, "effective_rules": [], "limits": {}, "limit_origins": {}}
    missions = [_summary(_read(row)) for row in _rows(MISSION, project_id).order_by("-sequence")[:20]]
    projects.recheck(scope)
    return {"project_id": str(project_id), "installation_policy": installation,
            "project_policy": project, "policy_conflict": conflict, "mission_specs": missions}


def inspect_version(actor, project_id, version_id):
    scope = projects.membership(actor.pk, project_id)
    allowed = [_stream(INSTALLATION), _stream(PROJECT, project_id), _stream(MISSION, project_id)]
    row = MissionContractVersion.objects.select_related("event").get(pk=version_id, stream__in=allowed)
    receipt = _read(row)
    projects.recheck(scope)
    return receipt


def _lock_installation(*, operator=False):
    # The installation operator creates this singleton when activating governance.
    # Its row serializes publication of every policy/mission that cites its head.
    if connection.vendor == "sqlite":
        # SQLite lacks row locks. Reserve a write transaction before its first read,
        # as the existing native queue does, to avoid racing snapshots on retry.
        ProjectPolicy.objects.filter(pk=1).update(id=1)
    if operator and settings.DECLARAI_RUNTIME_PROFILE == "private":
        # Private installations are governed even before the first project exists.
        ProjectPolicy.objects.get_or_create(pk=1)
    if not ProjectPolicy.objects.select_for_update().filter(pk=1).exists():
        raise ContractConflict("Initialize project governance before publishing oversight policies.")


def _lock_actor_scope(actor, project_id, operation, scope):
    users = get_user_model().objects
    acting = users.select_for_update(no_key=connections[users.db].features.has_select_for_no_key_update).filter(
        pk=actor.pk, is_active=True
    ).first()
    revision = SessionAuthority.objects.filter(user_id=actor.pk).values_list("revision", flat=True).first()
    if (not acting or acting.password != actor.password or revision is None
            or str(revision) != getattr(actor, "_declarai_session_revision", None)):
        raise projects.ProjectDenied("project_session_authority_changed")
    Project.objects.select_for_update().get(pk=project_id)
    if projects.membership(actor.pk, project_id, operation) != scope:
        raise projects.ProjectDenied("project_authority_changed")
    for admitted in getattr(actor, "_declarai_project_scopes", []):
        projects.recheck(admitted)


def _replay(identifier, request_sha, kind, project_id):
    row = MissionContractVersion.objects.select_related("event").filter(pk=identifier).first()
    if row is not None:
        if row.stream != _stream(kind, project_id) or row.event.request_sha256 != request_sha:
            raise ContractConflict("Request UUID already identifies a different publication.")
        return _read(row)
    if ProjectAuthorityEvent.objects.filter(pk=identifier).exists():
        raise ContractConflict("Request UUID already identifies a different operation.")
    return None


def _append(identifier, request_sha, envelope, prior, *, project_id=None, actor=None, scope=None, operator_label=""):
    kind = envelope["kind"]
    event = ProjectAuthorityEvent(
        id=identifier, project_id=project_id, actor=actor, actor_snapshot=actor_snapshot(actor),
        operation=kind, authority_source="browser_session" if actor else "installation_operator",
        operator_label=operator_label, request_sha256=request_sha, outcome="completed",
    )
    publication = ({"source": event.authority_source, "actor_id": actor.pk, "role": scope["role"],
                    "membership_revision": scope["membership_revision"]} if actor else
                   {"source": event.authority_source, "operator_label": operator_label})
    receipt = {**envelope, "publication_authority": publication, "sequence": prior["sequence"] + 1 if prior else 1,
               "version_id": str(identifier), "recorded_at": event.recorded_at.isoformat()}
    sha = contracts.contract_digest(receipt)
    event.resource = {"receipt_sha256": sha, "document_sha256": receipt["sha256"],
                      "sequence": receipt["sequence"]}
    if kind == "mission_grant" and receipt.get("decision_record_version") == 1:
        event.resource["decision"] = _grant_decision_event(receipt, sha)
    if kind == "mission_control":
        event.resource.update(mission_version_id=receipt["mission_version_id"], operation=receipt["operation"],
                              previous_control_sha256=receipt["previous_control_sha256"], state=receipt["state"])
    if "dataset_id" in receipt:
        # Existing retention controls preserve source inputs once there is linked evidence.
        event.resource["file_id"] = receipt["dataset_id"]
    event.save(force_insert=True)
    MissionContractVersion.objects.create(event=event, stream=_receipt_stream(receipt, project_id),
                                          sequence=receipt["sequence"], receipt=receipt, receipt_sha256=sha)
    return {**receipt, "receipt_sha256": sha}


def publish_installation(identifier, operator_label, expected, document):
    if not isinstance(operator_label, str) or not operator_label.strip() or len(operator_label) > 100 or not operator_label.isprintable():
        raise ValueError("Supply the local installation operator label.")
    _expected(expected)
    request_sha = contracts.contract_digest({"operator_label": operator_label, "expected": expected, "document": document})
    with transaction.atomic():
        _lock_installation(operator=True)
        previous = _replay(identifier, request_sha, INSTALLATION, None)
        if previous:
            return previous, True
        prior = installation_head()
        if _ref(prior) != expected:
            raise ContractConflict("Installation policy changed. Review the current version.")
        result = contracts.resolve_installation(document)
        envelope = _envelope(INSTALLATION, result, "policy", previous_ref=_ref(prior))
        return _append(identifier, request_sha, envelope, prior, operator_label=operator_label), False


def _data_binding(actor, project_id, data):
    from execution_jobs import training_search

    dataset_id = data["dataset_id"]
    if type(dataset_id) is not int:
        raise ValueError("Supply the integer ID of a development dataset in this project.")
    document = data["document"]
    expected_training = require_digest(data["expected_training_sha256"])
    if dataset_id != document.get("dataset_id") or expected_training != document.get("training_sha256"):
        raise ContractConflict("Mission references differ from the reviewed development dataset or training plan.")
    scope = projects.dataset_authority(actor.pk, positive_file_id(dataset_id), "write")
    if scope["project_id"] != str(project_id):
        raise projects.ProjectDenied()
    try:
        preview = training_search.preview(actor, dataset_id, data["training_options"])
    except (FileNotFoundError, ObjectDoesNotExist):
        raise ContractConflict("The reviewed development input is unavailable. Review the source before retrying.") from None
    prediction = preview["prediction_contract"]
    if (preview["training_sha256"] != expected_training or preview["input_sha256"] != document.get("dataset_sha256")
            or prediction["sha256"] != document.get("prediction_contract_sha256")):
        raise ContractConflict("The development data, declaration or training plan changed. Review the training-input preview.")
    return scope, {
        "source": "native_training_input_preview", "dataset_id": dataset_id,
        "input_sha256": preview["input_sha256"], "prediction_contract_sha256": prediction["sha256"],
        "training_sha256": preview["training_sha256"], "prediction_contract": prediction,
        "binding_revision": scope["binding_revision"], "training_options": data["training_options"],
        "runtime_sha256": contracts.contract_digest(preview["runtime"]),
    }


def publish_project(actor, project_id, data):
    if not isinstance(data, dict) or data.get("kind") not in (PROJECT, MISSION):
        raise ValueError("Choose project_policy or mission_spec.")
    kind = data["kind"]
    fields = _COMMON_FIELDS | ({"dataset_id", "training_options", "expected_training_sha256"} if kind == MISSION else set())
    if set(data) != fields or not isinstance(data["document"], dict):
        raise ValueError("Supply the exact publication fields and a contract document.")
    identifier = uuid.UUID(str(data["request_id"]))
    expected_installation = _expected(data["expected_installation"])
    expected_project = _expected(data["expected_project_policy"])
    request_sha = contracts.contract_digest({"project_id": str(project_id), "actor_id": actor.pk, "request": data})
    operation = "admin" if kind == PROJECT else "write"
    scope = projects.membership(actor.pk, project_id, operation)

    # Preview performs custody checks and can open the exact development input.
    # Avoid that read for a replay. Acquire policy/project locks only after preview
    # so publication does not invert the shared native queue and project locks.
    data_scope = binding = None
    if kind == MISSION and not MissionContractVersion.objects.filter(pk=identifier).exists():
        installation, project = _policy_pair(project_id)
        if (_stale(installation, project) or expected_installation != _ref(installation)
                or expected_project != _ref(project)):
            raise ContractConflict("Policy versions changed. Review the current versions.")
        contracts.resolve_mission(installation["document"], project["document"], data["document"], project_id=project_id)
        data_scope, binding = _data_binding(actor, project_id, data)
    with transaction.atomic():
        _lock_installation()
        _lock_actor_scope(actor, project_id, operation, scope)
        previous = _replay(identifier, request_sha, kind, project_id)
        if previous:
            if kind == MISSION:
                current = projects.dataset_authority(actor.pk, previous["dataset_id"], "write")
                if current["project_id"] != str(project_id):
                    raise projects.ProjectDenied()
            return previous, True
        installation, project = _policy_pair(project_id)
        if expected_installation != _ref(installation) or expected_project != _ref(project):
            raise ContractConflict("Policy versions changed. Review the current versions.")
        if kind == PROJECT:
            resolution = contracts.resolve_project(installation["document"], data["document"], project_id=project_id)
            envelope = _envelope(PROJECT, resolution, "policy", installation_ref=_ref(installation), previous_ref=_ref(project))
            prior = project
        else:
            if _stale(installation, project):
                raise ContractConflict("The project policy requires review against this installation version.")
            resolution = contracts.resolve_mission(installation["document"], project["document"],
                                                   data["document"], project_id=project_id)
            projects.recheck(data_scope)
            envelope = _envelope(MISSION, resolution, "mission", installation_ref=_ref(installation),
                                 project_policy_ref=_ref(project), dataset_id=data["dataset_id"], data_binding=binding)
            prior = _head(MISSION, project_id)
        return _append(identifier, request_sha, envelope, prior, actor=actor, scope=scope, project_id=project_id), False
