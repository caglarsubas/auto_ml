"""D18-T01 authority resolution is inspectable and cannot confer a grant."""
from copy import deepcopy

import pytest

from access_control.mission_contracts import (
    MissionContractError,
    contract_digest,
    default_project_policy,
    installation_policy,
    resolve_installation,
    resolve_mission,
    resolve_project,
    validate_policy_pack,
)

PROJECT = "89b12117-3da4-410d-a6ea-5508bb2ec088"
OTHER_PROJECT = "3c620205-e90b-4734-9163-bda3834ee032"


def rule(stage, action, **overrides):
    return {"stage": stage, "action": action, **overrides}


def result_for(resolved, stage, action):
    return next(r for r in resolved["effective_rules"] if (r["stage"], r["action"]) == (stage, action))


def mission_for(installation, project):
    parent = resolve_project(installation, project, project_id=PROJECT)
    return {
        "schema_version": 1, "project_id": PROJECT,
        "dataset_id": 47, "dataset_sha256": "a" * 64, "prediction_contract_sha256": "b" * 64, "training_sha256": "c" * 64,
        "installation_sha256": parent["policy_versions"]["installation"],
        "project_policy_sha256": parent["policy_versions"]["project"],
        "actions": [rule("modeling", "train"), rule("evaluation", "assess")],
        "limits": dict(parent["limits"]),
    }


def test_three_layer_resolution_reports_provenance_for_every_rule_field_and_limit():
    install = installation_policy()
    install.update(
        limits={"max_actions": 20},
        rules=[rule("modeling", "train", oversight_roles=["reviewer"], response_deadline_seconds=900)],
    )
    project = default_project_policy(PROJECT, install)
    project.update(
        limits={"max_actions": 12},
        rules=[rule("modeling", "train", mode="hitl", required_checks=["evidence_integrity", "prediction_contract", "fold_local_preprocessing"])],
    )
    mission = mission_for(install, project)
    mission["limits"]["max_parallel_jobs"] = 1
    mission["actions"][0].update(oversight_roles=["reviewer"], response_deadline_seconds=180)
    before = deepcopy((install, project, mission))
    resolution = resolve_mission(install, project, mission, project_id=PROJECT)

    train = result_for(resolution, "modeling", "train")
    assert train["mode"] == "hitl" and train["tool"] == "native_training"
    assert train["partitions"] == ["development"] and train["oversight_roles"] == ["reviewer"]
    assert train["origins"] == {
        "tool": "mandatory", "mode": "project", "partitions": "mandatory", "oversight_roles": "installation",
        "required_checks": "project", "response_deadline_seconds": "mission", "independent_oversight": "mandatory",
        "on_unavailable": "mandatory", "escalate_to": "mandatory",
    }
    assert all(rule["on_unavailable"] == "block" for rule in resolution["effective_rules"])
    assert result_for(resolution, "evaluation", "assess")["mode"] == "hitl"
    assert [(r["stage"], r["action"]) for r in resolution["effective_rules"]] == [
        ("modeling", "train"), ("evaluation", "assess")
    ]
    assert resolution["limit_origins"] == {
        "max_actions": "project", "max_parallel_jobs": "mission", "max_runtime_seconds": "mandatory",
    }
    assert resolution["limits"] == {"max_actions": 12, "max_parallel_jobs": 1, "max_runtime_seconds": 3600}
    assert not resolution["execution_authorized"]
    assert resolution["kind"] == "OversightPolicy" and resolution["schema_version"] == 1
    assert resolution["policy_versions"]["mission"] == contract_digest(resolution["mission"])
    assert resolution["sha256"] == contract_digest({k: v for k, v in resolution.items() if k != "sha256"})
    assert before == (install, project, mission)


def test_same_stage_can_have_different_modes_and_production_remains_human_reviewed():
    result = resolve_installation(installation_policy())
    assert result_for(result, "evaluation", "assess")["mode"] == "hitl"
    assert result_for(result, "evaluation", "assemble_evidence")["mode"] == "hotl"
    assert result_for(result, "deployment", "promote")["mode"] == "hitl"
    assert result_for(result, "business_understanding", "broaden_authority")["oversight_roles"] == ["admin"]
    assert result_for(result, "data_preparation", "approve_expert_code")["required_checks"] == ["expert_isolation", "independent_review"]


@pytest.mark.parametrize(("stage", "action", "change"), [
    ("deployment", "promote", {"mode": "hotl"}),
    ("modeling", "train", {"partitions": ["development", "protected"]}),
    ("modeling", "train", {"required_checks": ["prediction_contract"]}),
    ("evaluation", "assess", {"independent_oversight": False}),
    ("business_understanding", "broaden_authority", {"oversight_roles": ["admin", "reviewer"]}),
    ("modeling", "tune", {"response_deadline_seconds": 3601}),
])
@pytest.mark.parametrize("layer", ["installation", "project", "mission"])
def test_every_layer_rejects_scientific_security_or_authority_expansion(stage, action, change, layer):
    install = installation_policy()
    project = default_project_policy(PROJECT, install)
    overrides = [rule(stage, action, **change)]
    with pytest.raises(MissionContractError, match="cannot expand"):
        if layer == "installation":
            resolve_installation({**install, "rules": overrides})
        elif layer == "project":
            resolve_project(install, {**project, "rules": overrides}, project_id=PROJECT)
        else:
            mission = mission_for(install, project)
            resolve_mission(install, project, {**mission, "actions": overrides}, project_id=PROJECT)


def test_new_version_required_to_reopen_a_blocked_or_tightened_scope():
    install = installation_policy()
    install["limits"]["max_actions"] = 10
    project = default_project_policy(PROJECT, install)
    project["rules"] = [rule("modeling", "train", mode="blocked")]
    assert result_for(resolve_project(install, project, project_id=PROJECT), "modeling", "train")["mode"] == "blocked"
    mission = mission_for(install, project)
    with pytest.raises(MissionContractError, match="blocked mission action"):
        resolve_mission(install, project, mission, project_id=PROJECT)
    mission["actions"] = [rule("modeling", "train", mode="hitl")]
    with pytest.raises(MissionContractError, match="cannot expand"):
        resolve_mission(install, project, mission, project_id=PROJECT)
    with pytest.raises(MissionContractError, match="cannot raise max_actions"):
        resolve_project(install, {**project, "limits": {"max_actions": 11}}, project_id=PROJECT)
    mission["actions"] = [rule("modeling", "tune")]
    mission["limits"]["max_actions"] = 11
    with pytest.raises(MissionContractError, match="cannot raise max_actions"):
        resolve_mission(install, project, mission, project_id=PROJECT)


def test_stale_parent_versions_and_cross_project_use_block_resolution():
    install = installation_policy()
    project = default_project_policy(PROJECT)
    mission = mission_for(install, project)
    with pytest.raises(MissionContractError, match="mandatory policy version"):
        resolve_installation({**install, "mandatory_policy_sha256": "f" * 64})
    with pytest.raises(MissionContractError, match="different installation version"):
        resolve_project({**install, "limits": {"max_actions": 9}}, project, project_id=PROJECT)
    with pytest.raises(MissionContractError, match="different policy version"):
        resolve_mission(install, {**project, "limits": {"max_actions": 9}}, mission, project_id=PROJECT)
    with pytest.raises(MissionContractError, match="different project"):
        resolve_mission(install, project, mission, project_id=OTHER_PROJECT)
    with pytest.raises(MissionContractError, match="different project"):
        resolve_mission(install, project, {**mission, "project_id": OTHER_PROJECT}, project_id=PROJECT)


@pytest.mark.parametrize("change", [
    {"schema_version": True}, {"schema_version": 2}, {"level": "mission"},
    {"limits": {"max_actions": False}}, {"limits": {"max_actions": 0}},
    {"limits": {"max_actions": 1.5}}, {"limits": {"max_actions": 2**31}}, {"limits": {"new_limit": 1}},
    {"rules": [{"stage": "modeling", "action": "train", "on_unavailable": "approve"}]},
    {"rules": [rule("modeling", "assess")]}, {"rules": [rule("evaluation", "unknown")]},
    {"rules": [rule("modeling", "train"), rule("modeling", "train")]},
    {"rules": [rule("evaluation", "assess", mode="auto")]},
    {"rules": [rule("evaluation", "assess", oversight_roles=[])]},
    {"rules": [rule("evaluation", "assess", partitions=["protected", "protected"])]},
    {"rules": [rule("evaluation", "assess", required_checks=[{}])]},
    {"rules": [rule("modeling", "train", independent_oversight=1)]}, {"rules": None}, {"rules": {}},
    {"extra_field": True},
])
def test_malformed_or_unrecognized_policy_is_rejected(change):
    with pytest.raises(MissionContractError):
        resolve_installation({**installation_policy(), **change})


@pytest.mark.parametrize("change", [
    {"dataset_id": True}, {"dataset_id": 0}, {"dataset_id": 2**63}, {"training_sha256": "latest"},
    {"actions": []}, {"dataset_sha256": "latest"}, {"prediction_contract_sha256": "F" * 64},
    {"installation_sha256": "f" * 64}, {"project_policy_sha256": "f" * 64},
    {"actions": [rule("modeling", "train", tool="different_tool")]},
    {"limits": {"max_actions": 1}}, {"schema_version": 1.0}, {"mode": "hotl"},
])
def test_unpinned_or_ambiguous_mission_fails_closed(change):
    install = installation_policy()
    project = default_project_policy(PROJECT)
    with pytest.raises(MissionContractError):
        resolve_mission(install, project, {**mission_for(install, project), **change}, project_id=PROJECT)


def test_canonical_order_is_stable_and_each_material_input_changes_content_version():
    install = installation_policy()
    first = rule("modeling", "train", oversight_roles=["reviewer", "admin"])
    second = rule("modeling", "tune", mode="hitl")
    project = {**default_project_policy(PROJECT), "rules": [first, second]}
    reordered = {**project, "rules": [second, {**first, "oversight_roles": ["admin", "reviewer"]}]}
    assert validate_policy_pack(project, level="project", project_id=PROJECT) == validate_policy_pack(
        reordered, level="project", project_id=PROJECT
    )
    mission = mission_for(install, project)
    expected = resolve_mission(install, project, mission, project_id=PROJECT)
    assert resolve_mission(install, reordered, mission, project_id=PROJECT) == expected
    reversed_actions = list(reversed(mission["actions"]))
    reordered_mission = resolve_mission(install, project, {**mission, "actions": reversed_actions}, project_id=PROJECT)
    assert [row["action"] for row in reordered_mission["effective_rules"]] == [row["action"] for row in reversed_actions]
    for change in ({"dataset_id": 48}, {"training_sha256": "e" * 64}, {"actions": reversed_actions}, {"dataset_sha256": "c"*64}, {"prediction_contract_sha256": "d"*64},
                   {"actions": [rule("modeling", "train")]}, {"limits": {**mission["limits"], "max_actions": 2}}):
        current = resolve_mission(install, project, {**mission, **change}, project_id=PROJECT)
        assert current["policy_versions"]["mission"] != expected["policy_versions"]["mission"]
        assert current["sha256"] != expected["sha256"]
