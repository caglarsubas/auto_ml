"""Resolve versioned mission oversight declarations without granting execution authority."""
import hashlib
import re
from uuid import UUID

from .data_policy import canonical


class MissionContractError(ValueError):
    """The declaration is invalid, stale, or outside its parent policy."""


# Actions within the same CRISP-DM stage can require different oversight.
# Each action maps to a single tool class, permitted data partitions and trusted checks.
_ACTIONS = {
    ("business_understanding", "accept_requirements"): (
        "business_declaration", "hitl", ("metadata",), ("prediction_contract",)),
    ("business_understanding", "broaden_authority"): (
        "policy_revision", "hitl", ("metadata",), ("policy_authority",)),
    ("data_understanding", "grant_data_access"): (
        "data_access_review", "hitl", ("metadata",), ("project_access",)),
    ("data_understanding", "profile"): (
        "data_profile", "hotl", ("development", "metadata"), ("project_access", "prediction_contract")),
    ("data_preparation", "prepare"): (
        "approved_preparation", "hotl", ("development",), ("approved_recipe", "fold_local_preprocessing")),
    ("data_preparation", "approve_expert_code"): (
        "expert_code_review", "hitl", ("metadata",), ("expert_isolation", "independent_review")),
    ("modeling", "train"): (
        "native_training", "hotl", ("development",), ("fold_local_preprocessing", "prediction_contract")),
    ("modeling", "tune"): (
        "native_search", "hotl", ("development",), ("development_folds", "prediction_contract")),
    ("evaluation", "assess"): (
        "protected_assessment", "hitl", ("protected",), ("frozen_candidate", "protected_input")),
    ("evaluation", "assemble_evidence"): (
        "evidence_assembly", "hotl", ("metadata",), ("evidence_integrity",)),
    ("evaluation", "approve_exception"): (
        "exception_review", "hitl", ("metadata",), ("independent_review",)),
    ("deployment", "batch_handoff"): (
        "batch_handoff", "hitl", ("metadata", "scoring_input"), ("reviewed_package", "scoring_parity")),
    ("deployment", "promote"): (
        "promotion_review", "hitl", ("metadata",), ("independent_review", "production_authority")),
    ("monitoring", "monitor"): (
        "outcome_monitoring", "hitl", ("monitoring",), ("mature_outcomes",)),
    ("monitoring", "review_challenger"): (
        "challenger_review", "hitl", ("metadata",), ("independent_review", "reviewed_package")),
}
_LIMITS = {"max_actions": 100, "max_runtime_seconds": 3600, "max_parallel_jobs": 2}
_MODES = ("blocked", "hitl", "hotl")
_PARTITIONS = {p for _, _, partitions, _ in _ACTIONS.values() for p in partitions}
_CHECKS = {c for _, _, _, checks in _ACTIONS.values() for c in checks}
_ROLES = {"admin", "reviewer"}
_RULE_FIELDS = {
    "mode", "partitions", "oversight_roles", "required_checks",
    "response_deadline_seconds", "independent_oversight",
}


def contract_digest(value):
    """Use the same canonical JSON encoding as the installation's data policy."""
    return hashlib.sha256(canonical(value)).hexdigest()


def _preset_rules():
    rules = []
    for (stage, action), (tool, mode, partitions, checks) in sorted(_ACTIONS.items()):
        roles = ["admin"] if action in {"broaden_authority", "grant_data_access"} else sorted(_ROLES)
        rules.append({
            "stage": stage, "action": action, "tool": tool, "mode": mode,
            "partitions": sorted(partitions), "oversight_roles": roles, "required_checks": sorted(checks),
            "response_deadline_seconds": 3600, "independent_oversight": True,
            "on_unavailable": "block", "escalate_to": "admin",
        })
    return rules


def _mandatory_digest():
    return contract_digest({"schema_version": 1, "rules": _preset_rules(), "limits": _LIMITS})


def installation_policy():
    return {
        "schema_version": 1, "level": "installation",
        "mandatory_policy_sha256": _mandatory_digest(), "rules": [], "limits": {},
    }


def _object(value, required, *, optional=(), name):
    if not isinstance(value, dict) or not required <= value.keys() or value.keys() - required - set(optional):
        raise MissionContractError(f"{name} has missing or unsupported fields.")
    return value


def _version(value, name):
    if type(value) is not int or value != 1:
        raise MissionContractError(f"{name} requires schema_version 1.")


def _sha(value, name):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise MissionContractError(f"{name} must be a lowercase SHA-256 digest.")
    return value


def _project(value):
    try:
        parsed = str(UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        raise MissionContractError("Supply the exact project UUID.") from None
    if str(value) != parsed:
        raise MissionContractError("Use the canonical project UUID.")
    return parsed


def default_project_policy(project_id, installation=None):
    pack = validate_policy_pack(
        installation_policy() if installation is None else installation, level="installation"
    )
    return {
        "schema_version": 1, "level": "project", "project_id": _project(project_id),
        "installation_sha256": contract_digest(pack), "rules": [], "limits": {},
    }


def _positive(value, name):
    if type(value) is not int or not 1 <= value <= 2**31 - 1:
        raise MissionContractError(f"{name} must be a positive 32-bit integer.")
    return value


def _limits(value, *, complete=False):
    fields = set(_LIMITS)
    _object(value, fields if complete else set(), optional=fields, name="limits")
    return {key: _positive(value[key], key) for key in sorted(value)}


def _choices(value, options, name):
    if (not isinstance(value, list) or not 1 <= len(value) <= len(options)
            or any(not isinstance(item, str) or item not in options for item in value)
            or len(set(value)) != len(value)):
        raise MissionContractError(f"{name} must contain distinct supported values.")
    return sorted(value)


def _rules(value, *, mission=False):
    if not isinstance(value, list) or len(value) > len(_ACTIONS) or mission and not value:
        raise MissionContractError("Supply a bounded list of stage/action rules and include at least one mission action.")
    rules = {}
    for record in value:
        _object(record, {"stage", "action"}, optional=_RULE_FIELDS, name="Oversight rule")
        stage, action = record["stage"], record["action"]
        if not isinstance(stage, str) or not isinstance(action, str) or (stage, action) not in _ACTIONS:
            raise MissionContractError("Choose an action from the supported stage/action catalog.")
        if (stage, action) in rules:
            raise MissionContractError(f"Duplicate rule for {stage}/{action}.")
        normalized = {"stage": stage, "action": action}
        if "mode" in record:
            if record["mode"] not in _MODES:
                raise MissionContractError("Choose blocked, hitl or hotl oversight.")
            normalized["mode"] = record["mode"]
        for field, options in (("partitions", _PARTITIONS), ("oversight_roles", _ROLES), ("required_checks", _CHECKS)):
            if field in record:
                normalized[field] = _choices(record[field], options, field)
        if "response_deadline_seconds" in record:
            normalized["response_deadline_seconds"] = _positive(record["response_deadline_seconds"], "response_deadline_seconds")
        if "independent_oversight" in record:
            if type(record["independent_oversight"]) is not bool:
                raise MissionContractError("independent_oversight must be a boolean.")
            normalized["independent_oversight"] = record["independent_oversight"]
        rules[(stage, action)] = normalized
    # A mission pins actions in declared order. Pack overrides are an unordered map.
    return list(rules.values()) if mission else [rules[key] for key in sorted(rules)]


def validate_policy_pack(pack, *, level, project_id=None):
    """Normalize one PolicyPack. Parent-relative restrictions are checked by the resolver."""
    required = {"schema_version", "level", "rules", "limits"}
    if level == "installation":
        required.add("mandatory_policy_sha256")
    elif level == "project":
        required.update({"project_id", "installation_sha256"})
    else:
        raise MissionContractError("Unknown policy level.")
    _object(pack, required, name="PolicyPack")
    _version(pack["schema_version"], "PolicyPack")
    if pack["level"] != level:
        raise MissionContractError(f"Supply the {level} policy at this layer.")
    if level == "installation" and pack["mandatory_policy_sha256"] != _mandatory_digest():
        raise MissionContractError("The installation pack must pin the current mandatory policy version.")
    if level == "project":
        if pack["project_id"] != _project(project_id):
            raise MissionContractError("Project policy belongs to a different project.")
        _sha(pack["installation_sha256"], "installation_sha256")
    return {**pack, "limits": _limits(pack["limits"]), "rules": _rules(pack["rules"])}


def _narrower(field, value, parent):
    if field == "mode":
        return _MODES.index(value) <= _MODES.index(parent)
    if field in {"partitions", "oversight_roles"}:
        return set(value) <= set(parent)
    if field == "required_checks":
        return set(value) >= set(parent)
    if field == "response_deadline_seconds":
        return value <= parent
    if field == "independent_oversight":
        return value or not parent
    raise MissionContractError("Unsupported rule override.")


def _restrict(rules, limits, parent, level):
    overrides = {(r["stage"], r["action"]): r for r in rules}
    inherited = {(r["stage"], r["action"]): r for r in parent["effective_rules"]}
    included = overrides if level == "mission" else inherited
    resolved = []
    for key in included:
        rule = inherited[key]
        effective = {**rule, "origins": dict(rule["origins"])}
        for field, value in overrides.get(key, {}).items():
            if field in {"stage", "action"}:
                continue
            if not _narrower(field, value, rule[field]):
                raise MissionContractError(
                    f"{level} cannot expand {key[0]}/{key[1]} {field} beyond {rule['origins'][field]} policy."
                )
            if value != rule[field]:
                effective[field] = value
                effective["origins"][field] = level
        if level == "mission" and effective["mode"] == "blocked":
            raise MissionContractError(f"Remove blocked mission action {key[0]}/{key[1]} or revise its governing policy.")
        resolved.append(effective)
    effective_limits = dict(parent["limits"])
    origins = dict(parent["limit_origins"])
    for key, value in limits.items():
        if value > effective_limits[key]:
            raise MissionContractError(f"{level} cannot raise {key} above the {origins[key]} limit.")
        if value < effective_limits[key]:
            effective_limits[key] = value
            origins[key] = level
    return {"effective_rules": resolved, "limits": effective_limits, "limit_origins": origins}


def _resolved(parent, layer, policy, rules, document_key):
    restrictions = _restrict(rules, policy["limits"], parent, layer)
    result = {
        "schema_version": 1, "kind": "OversightPolicy", "execution_authorized": False,
        document_key: policy, **restrictions,
        "policy_versions": {**parent["policy_versions"], layer: contract_digest(policy)},
    }
    return {**result, "sha256": contract_digest(result)}


def resolve_installation(installation):
    pack = validate_policy_pack(installation, level="installation")
    preset = {
        "effective_rules": [
            {**r, "origins": {key: "mandatory" for key in r if key not in {"stage", "action"}}} for r in _preset_rules()
        ],
        "limits": _LIMITS, "limit_origins": dict.fromkeys(_LIMITS, "mandatory"),
        "policy_versions": {},
    }
    return _resolved(preset, "installation", pack, pack["rules"], "policy")


def resolve_project(installation, project, *, project_id):
    parent = resolve_installation(installation)
    pack = validate_policy_pack(project, level="project", project_id=project_id)
    if pack["installation_sha256"] != parent["policy_versions"]["installation"]:
        raise MissionContractError("Project policy pins a different installation version. Review and rebind the policy.")
    return _resolved(parent, "project", pack, pack["rules"], "policy")


def resolve_mission(installation, project, mission, *, project_id):
    """Describe exactly the selected actions. A resolved spec cannot dispatch or approve a job."""
    parent = resolve_project(installation, project, project_id=project_id)
    fields = {
        "schema_version", "project_id", "dataset_id", "dataset_sha256", "prediction_contract_sha256", "training_sha256",
        "installation_sha256", "project_policy_sha256", "limits", "actions",
    }
    _object(mission, fields, name="MissionSpec")
    _version(mission["schema_version"], "MissionSpec")
    if mission["project_id"] != _project(project_id):
        raise MissionContractError("Mission belongs to a different project.")
    if type(mission["dataset_id"]) is not int or not 0 < mission["dataset_id"] <= 2**63 - 1:
        raise MissionContractError("dataset_id must be a positive 64-bit integer.")
    for k in ("dataset_sha256", "prediction_contract_sha256", "training_sha256", "installation_sha256", "project_policy_sha256"):
        _sha(mission[k], k)
    if (mission["installation_sha256"] != parent["policy_versions"]["installation"]
            or mission["project_policy_sha256"] != parent["policy_versions"]["project"]):
        raise MissionContractError("Mission pins a different policy version. Inspect current authority before continuing.")
    normalized = {**mission, "limits": _limits(mission["limits"], complete=True), "actions": _rules(mission["actions"], mission=True)}
    return _resolved(parent, "mission", normalized, normalized["actions"], "mission")
