"""Explicit authority for the pinned native development-training action in a saved mission."""
import uuid
from datetime import datetime, timedelta, timezone as utc_timezone
from importlib.metadata import PackageNotFoundError

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.models import OuterRef, Q, Subquery
from django.utils import timezone

from access_control import mission_records as records, projects
from access_control.mission_contracts import contract_digest
from access_control.models import MissionContractVersion, Project, SessionAuthority
from deployment.scoring_receipts import require_digest

GRANT = "mission_grant"
PROPOSE = {"operation", "request_id", "mission_receipt_sha256", "grant_type", "max_uses", "expires_at"}
DECIDE = {"operation", "request_id", "grant_id", "expected_receipt_sha256"}
MAX_VALIDITY = timedelta(days=1)
RULE_KEY = ("modeling", "train")
Conflict = records.ContractConflict


def _uuid(value):
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise ValueError("Supply the displayed canonical UUID.")
    return value


def _time(value):
    if not isinstance(value, str):
        raise ValueError("Supply an ISO-8601 timestamp with timezone.")
    result = datetime.fromisoformat(value)
    if timezone.is_naive(result):
        raise ValueError("Include the expiry timezone.")
    try:
        return result.astimezone(utc_timezone.utc)
    except OverflowError:
        raise ValueError("Choose a timestamp within the supported range.") from None


def _mission(project_id, mission_id):
    row = records._rows(records.MISSION, project_id).get(pk=mission_id)
    return records._read(row)


def _rule(mission):
    return next((r for r in mission["effective_rules"] if (r["stage"], r["action"]) == RULE_KEY), None)


def _mission_issue(project_id, mission, rule):
    if (not rule or rule["tool"] != "native_training" or rule["mode"] not in {"hitl", "hotl"}
            or rule["partitions"] != ["development"] or not rule["independent_oversight"] or rule["on_unavailable"] != "block"):
        return "The mission does not cover native training on the development partition."
    if set(rule["required_checks"]) != {"prediction_contract", "fold_local_preprocessing"}:
        return "The native training workflow cannot establish all the checks required by this mission."
    try:
        installation, project = records._policy_pair(project_id)
    except Conflict:
        return "The governing policy could not be verified. Ask a project administrator to review the policy."
    if (records._stale(installation, project) or mission["installation_ref"] != records._ref(installation)
            or mission["project_policy_ref"] != records._ref(project)):
        return "A governing policy version changed. Record a new reviewed mission."
    owner = mission["publication_authority"]
    try:
        scope = projects.dataset_authority(owner["actor_id"], mission["dataset_id"], "write")
    except projects.ProjectDenied:
        return "The mission developer or development dataset is unavailable."
    if (scope["project_id"] != str(project_id) or scope["membership_revision"] != owner["membership_revision"]
            or scope["binding_revision"] != mission["data_binding"]["binding_revision"]):
        return "The mission developer or dataset binding changed."
    binding = mission["data_binding"]
    if not binding.get("runtime_sha256") or not isinstance(binding.get("training_options"), dict):
        return "This historical mission has no frozen training options and runtime. Prepare a preview and record a new mission."
    from execution_jobs import service, training_search

    try:
        current_runtime = contract_digest(service.runtime(training_search.KIND))
    except (OSError, PackageNotFoundError):
        return "The native training runtime is unavailable."
    if binding["runtime_sha256"] != current_runtime:
        return "The native training runtime changed. Prepare a preview and record a new mission."
    return ""


def _lock_identities(actor_ids):
    # Membership and account revocation also lock users before their projects.
    users = get_user_model().objects.filter(pk__in=actor_ids).order_by("pk")
    list(users.select_for_update(no_key=connection.features.has_select_for_no_key_update))


def _revisions(actor_ids):
    return {pk: str(revision) for pk, revision in
            SessionAuthority.objects.filter(user_id__in=actor_ids).values_list("user_id", "revision")}


def _eligibility(receipt, mission_issue, now):
    # All business decisions use server time, including the final publication gate.
    if receipt["operation"] == "revoke":
        return "revoked", "The grant was revoked."
    if now >= _time(receipt["expires_at"]):
        return "expired", "The grant expired."
    if mission_issue:
        return "stale", mission_issue
    member = receipt["approved_by_actor_id"]
    epochs = _revisions([receipt["issued_to_actor_id"], member])
    if epochs.get(receipt["issued_to_actor_id"]) != receipt["proposer_epoch"]:
        return "stale", "The developer's account authority changed."
    if member is None:
        if now >= _time(receipt["respond_by"]):
            return "response_overdue", "The independent approval deadline passed."
        return "pending", "An eligible independent reviewer must explicitly approve."
    try:
        supervisor = projects.membership(member, receipt["project_id"])
    except projects.ProjectDenied:
        return "stale", "The named supervisor is unavailable."
    if (supervisor["membership_revision"] != receipt["supervisor_membership_revision"]
            or supervisor["role"] not in receipt["oversight_roles"]
            or epochs.get(member) != receipt["supervisor_epoch"]):
        return "stale", "The named supervisor's authority changed."
    if receipt["supervision_until"] and now >= _time(receipt["supervision_until"]):
        return "supervision_lapsed", "The supervised window elapsed. A fresh proposal and approval are required."
    return "approved", ""


def _head(project_id, grant_id):
    row = MissionContractVersion.objects.select_related("event").filter(
        stream="grant:" + str(grant_id), event__project_id=project_id
    ).order_by("-sequence").first()
    if row is None:
        raise MissionContractVersion.DoesNotExist()
    receipt = records._read(row)
    if receipt.get("project_id") != str(project_id) or receipt.get("grant_id") != str(grant_id):
        raise Conflict("Grant evidence failed its project binding check.")
    return receipt


def _approved_sha(receipt):
    return receipt["receipt_sha256"] if receipt["operation"] == "approve" else receipt["approval_sha256"]


def _state(receipt, scope, issue):
    from execution_jobs.mission_execution import grant_usage

    status, reason = _eligibility(receipt, issue, timezone.now())
    owner = scope["actor_id"] == receipt["issued_to_actor_id"]
    supervisor = scope["actor_id"] == receipt["approved_by_actor_id"]
    eligible = not owner and scope["role"] in receipt["oversight_roles"]
    usage = grant_usage(scope["project_id"], receipt["grant_id"], receipt["mission_version_id"])
    remaining = min(
        receipt["max_uses"] - usage["used"],
        receipt["max_actions"] - usage["mission_used"],
        (receipt["max_runtime_seconds"] - usage["mission_reserved_seconds"]) // receipt["runtime_seconds"],
    )
    if not usage["verified"]:
        remaining = 0
        if status == "approved":
            reason = "The mission's job reservations do not match its approval history. Ask an operator to reconcile the records."
    elif status == "approved" and remaining <= 0:
        reason = "The grant or mission budget is exhausted."
    elif status == "approved" and usage["mission_active"] >= receipt["max_parallel_jobs"]:
        reason = "The mission is at its concurrent job limit."
    # Expose only the authority fields needed by a project member. Internal
    # session epochs remain in the sealed, private decision evidence.
    hidden = {"proposer_epoch", "supervisor_epoch", "supervisor_membership_revision"}
    return {
        **{k: v for k, v in receipt.items() if k not in hidden},
        "status": status, "reason": reason,
        "proposal_sha256": receipt["receipt_sha256"] if receipt["operation"] == "propose" else receipt["proposal_sha256"],
        "grant_sha256": _approved_sha(receipt),
        "can_approve": eligible and status == "pending",
        "can_check_in": supervisor and receipt["grant_type"] == "standing" and status == "approved",
        "can_revoke": receipt["operation"] != "revoke" and (owner or supervisor or scope["role"] == "admin"),
        "can_execute": status == "approved" and owner and not reason,
        "remaining_uses": max(0, remaining), "used": usage["used"], "jobs": usage["jobs"],
    }


def directory(actor, project_id, mission_id, *, before=None):
    scope = projects.membership(actor.pk, project_id)
    mission = _mission(project_id, mission_id)
    issue = _mission_issue(project_id, mission, _rule(mission))
    # Order by proposal creation so approval, intervention and check-in never
    # move a grant off the next page while someone is supervising the queue.
    proposals = MissionContractVersion.objects.filter(
        sequence=1, event__project_id=project_id, event__operation=GRANT, receipt__mission_version_id=str(mission_id),
    )
    if before is not None:
        cursor = proposals.select_related("event").get(pk=_uuid(before))
        cutoff = cursor.event.recorded_at
        proposals = proposals.filter(Q(event__recorded_at__lt=cutoff) | Q(event__recorded_at=cutoff, pk__lt=cursor.pk))
    ids = list(proposals.order_by("-event__recorded_at", "-pk").values_list("pk", flat=True)[:21])
    ordered = [str(identifier) for identifier in ids[:20]]
    newest = MissionContractVersion.objects.filter(stream=OuterRef("stream")).order_by("-sequence").values("pk")[:1]
    heads = MissionContractVersion.objects.select_related("event").filter(
        event__project_id=project_id, event__operation=GRANT, stream__in=["grant:" + grant_id for grant_id in ordered],
        pk=Subquery(newest),
    )
    latest = {r["grant_id"]: r for r in (records._read(row) for row in heads)}
    if latest.keys() != set(ordered) or any(r["mission_version_id"] != str(mission_id) for r in latest.values()):
        raise Conflict("Grant evidence failed its mission binding check.")
    states = [_state(latest[grant_id], scope, issue) for grant_id in ordered]
    projects.recheck(scope)
    return {"mission_version_id": str(mission_id), "grants": states, "reason": issue,
            "next_cursor": ordered[-1] if len(ids) > 20 else None,
            "can_propose": actor.pk == mission["publication_authority"]["actor_id"] and not issue}


def _new(data, actor, project_id, mission, rule, issue, now):
    if actor.pk != mission["publication_authority"]["actor_id"]:
        raise projects.ProjectDenied("mission_developer_required")
    if issue or require_digest(data["mission_receipt_sha256"]) != mission["receipt_sha256"]:
        raise Conflict(issue or "The mission receipt differs from the reviewed version.")
    types = {"hitl": ("exact", "bounded"), "hotl": ("standing",)}
    grant_type = data["grant_type"]
    if grant_type not in types[rule["mode"]]:
        raise ValueError("Choose the grant type allowed by the mission's effective oversight mode.")
    limits = mission["limits"]
    uses = data["max_uses"]
    if (type(uses) is not int or not 1 <= uses <= limits["max_actions"] or uses > limits["max_runtime_seconds"]
            or (grant_type == "exact" and uses != 1)):
        raise ValueError("The action count exceeds the reviewed grant or mission bounds.")
    expires = _time(data["expires_at"])
    if not now < expires <= now + MAX_VALIDITY:
        raise ValueError("Choose an expiry in the next 24 hours.")
    from execution_jobs import service, training_search

    grant_id = data["request_id"]
    doc = mission["document"]
    return {
        "kind": GRANT, "operation": "propose", "grant_id": grant_id, "project_id": str(project_id),
        "mission_version_id": mission["version_id"], "mission_receipt_sha256": mission["receipt_sha256"],
        "grant_type": grant_type, "mode": rule["mode"], "stage": rule["stage"], "action": rule["action"],
        "partitions": ["development"], "oversight_roles": rule["oversight_roles"], "issued_to_actor_id": actor.pk,
        "proposer_epoch": actor._declarai_session_revision, "max_uses": uses, **limits,
        "runtime_seconds": min(service.limits(training_search.KIND)["seconds"], limits["max_runtime_seconds"] // uses),
        "expires_at": expires.isoformat(),
        "respond_by": min(expires, now + timedelta(seconds=rule["response_deadline_seconds"])).isoformat(),
        "exact_job_id": str(uuid.uuid5(uuid.NAMESPACE_URL, "declarai:mission-execution:" + grant_id))
                        if grant_type == "exact" else None,
        **{k: doc[k] for k in ("dataset_id", "dataset_sha256", "training_sha256", "prediction_contract_sha256")},
        "resolution_sha256": mission["resolution_sha256"], "supervision_until": None, "approved_by_actor_id": None,
        "supervisor_epoch": None, "supervisor_membership_revision": None, "proposal_sha256": None, "approval_sha256": None,
    }


def _transition(data, actor, scope, prior, mission, rule, issue, now):
    if prior["mission_version_id"] != mission["version_id"]:
        raise MissionContractVersion.DoesNotExist()
    if require_digest(data["expected_receipt_sha256"]) != prior["receipt_sha256"]:
        raise Conflict("The grant changed. Inspect its latest receipt before deciding.")
    op = data["operation"]
    status, reason = _eligibility(prior, issue, now)
    owner = actor.pk == prior["issued_to_actor_id"]
    supervisor = actor.pk == prior["approved_by_actor_id"]
    # Carry only scope and decisions, not the prior event's audit envelope.
    audit = {"sha256", "sequence", "version_id", "recorded_at", "publication_authority", "receipt_sha256"}
    receipt = {k: v for k, v in prior.items() if k not in audit}
    receipt.update(operation=op, previous_receipt_sha256=prior["receipt_sha256"],
                   proposal_sha256=prior["proposal_sha256"] or prior["receipt_sha256"], approval_sha256=_approved_sha(prior))
    if op == "revoke":
        if not (owner or supervisor or scope["role"] == "admin"):
            raise projects.ProjectDenied("mission_intervention_role_required")
        if prior["operation"] == "revoke":
            raise Conflict("This grant is already revoked.")
        return receipt
    if op == "approve":
        if owner or scope["role"] not in prior["oversight_roles"]:
            raise projects.ProjectDenied("mission_independent_approver_required")
        if status != "pending":
            raise Conflict(reason or "Only a pending proposal can be approved.")
        receipt.update(approved_by_actor_id=actor.pk, supervisor_epoch=actor._declarai_session_revision,
                       supervisor_membership_revision=scope["membership_revision"])
    elif op == "check_in":
        if not supervisor or prior["grant_type"] != "standing":
            raise projects.ProjectDenied("mission_named_supervisor_required")
        if status != "approved":
            raise Conflict(reason or "A live approved standing grant is required.")
    if prior["grant_type"] == "standing":
        receipt["supervision_until"] = min(
            _time(prior["expires_at"]), now + timedelta(seconds=rule["response_deadline_seconds"])
        ).isoformat()
    return receipt


def command(actor, project_id, mission_id, data):
    from execution_jobs import service
    from execution_jobs.mission_execution import intervene

    if not isinstance(data, dict) or data.get("operation") not in ("propose", "approve", "check_in", "revoke"):
        raise ValueError("Choose propose, approve, check_in or revoke.")
    propose = data["operation"] == "propose"
    if data.keys() != (PROPOSE if propose else DECIDE):
        raise ValueError("Supply the exact fields for the requested grant operation.")
    request_id = _uuid(data["request_id"])
    grant_id = request_id if propose else _uuid(data["grant_id"])
    role = "write" if propose else "read"
    scope = projects.membership(actor.pk, project_id, role)
    request_sha = contract_digest({"request": data, "project_id": str(project_id),
                                   "mission_version_id": str(mission_id), "actor_id": actor.pk})
    with service.locked(write=True):
        records._lock_installation()
        mission = _mission(project_id, mission_id)
        _lock_identities([actor.pk, mission["publication_authority"]["actor_id"]])
        records._lock_actor_scope(actor, project_id, role, scope)
        rule = _rule(mission)
        issue = _mission_issue(project_id, mission, rule)
        existing = MissionContractVersion.objects.select_related("event").filter(pk=request_id).first()
        if existing:
            if existing.stream != "grant:" + grant_id or existing.event.request_sha256 != request_sha:
                raise Conflict("Request UUID already identifies a different publication.")
            records._read(existing)
            return _state(_head(project_id, grant_id), scope, issue), True
        if records.ProjectAuthorityEvent.objects.filter(pk=request_id).exists():
            raise Conflict("Request UUID already identifies another operation.")
        now = timezone.now()
        prior = None if propose else _head(project_id, grant_id)
        if propose:
            receipt = _new(data, actor, project_id, mission, rule, issue, now)
        else:
            receipt = _transition(data, actor, scope, prior, mission, rule, issue, now)
        receipt["sha256"] = contract_digest(receipt)
        saved = records._append(uuid.UUID(request_id), request_sha, receipt, prior, project_id=project_id, actor=actor, scope=scope)
        if data["operation"] == "revoke":
            intervene(project_id, grant_id, actor)
        state = _state(saved, scope, issue)
        # Lock acquisition, evidence writes and the readback may span the old
        # window. Recheck its original cutoff as the last step before commit.
        cutoff = {"approve": "respond_by", "check_in": "supervision_until"}.get(data["operation"])
        if cutoff and timezone.now() >= _time(prior[cutoff]):
            raise Conflict("The authorization deadline passed while recording the decision. Submit a fresh proposal.")
        return state, False


def execution_grant(*, grant_id, grant_sha256, actor_id, project_id, dataset_id, job_id, lock=False):
    """Recheck a named approval at queue admission, worker checkpoints and publication."""
    if lock:
        if not connection.in_atomic_block:
            raise RuntimeError("Execution authorization requires a transaction.")
        records._lock_installation()
    try:
        prior = _head(project_id, _uuid(str(grant_id)))
    except MissionContractVersion.DoesNotExist:
        raise Conflict("Mission grant unavailable.") from None
    if lock:
        _lock_identities([actor_id, prior["approved_by_actor_id"]])
        Project.objects.select_for_update().get(pk=project_id)
    mission = _mission(project_id, prior["mission_version_id"])
    issue = _mission_issue(project_id, mission, _rule(mission))
    status, reason = _eligibility(prior, issue, timezone.now())
    if actor_id != prior["issued_to_actor_id"] or dataset_id != prior["dataset_id"]:
        raise projects.ProjectDenied("mission_bound_actor_and_dataset_required")
    sha = _approved_sha(prior)
    if status != "approved" or not sha or require_digest(grant_sha256) != sha:
        raise Conflict(reason or "The supplied approval does not match the live grant receipt.")
    if prior["exact_job_id"] and prior["exact_job_id"] != str(job_id):
        raise Conflict("This exact approval is bound to another job request.")
    fields = ("grant_id", "grant_type", "project_id", "supervision_until", "mission_version_id", "mission_receipt_sha256", "issued_to_actor_id",
              "dataset_id", "dataset_sha256", "training_sha256", "prediction_contract_sha256",
              "stage", "action", "partitions", "mode", "max_uses", "exact_job_id", "expires_at",
              "max_actions", "max_parallel_jobs", "max_runtime_seconds", "runtime_seconds")
    return {**{key: prior[key] for key in fields}, "grant_sha256": sha}
