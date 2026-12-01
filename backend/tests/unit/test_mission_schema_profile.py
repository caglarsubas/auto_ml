"""The new schema profile must preserve every predecessor constraint."""
from collections import Counter
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
from native_assessment_schema_profile import ADDED_ROLES, LEGACY_ROLES
from private_upgrade_schema_profile import (
    INDEX, MIGRATION, MISSION_FK_ROLES, MISSION_MIGRATION, PREVIOUS_MIGRATIONS, REVIEW_FK_ROLES, REVIEW_MIGRATION,
    qualify_mission_contract_schema,
)


def profile():
    roles_by_table = Counter(LEGACY_ROLES) + Counter(ADDED_ROLES)
    inventory = [[i, table, "fixture"] for i, table in enumerate(roles_by_table.elements(), start=1000)]
    def foreign_key(roles, not_null):
        rows = []
        for table, function in sorted(roles):
            oid = len(inventory) + 1000
            rows.append([oid, table, function])
            inventory.append([oid, table, "fixture"])
        return {"constraints": [[True, True, True, "s", "a", "a", not_null]], "roles": rows}
    proof = {
        "migrations": sorted(map(list, [*PREVIOUS_MIGRATIONS, MIGRATION, REVIEW_MIGRATION, MISSION_MIGRATION])),
        "indexes": [list(INDEX)], "review_fk": foreign_key(REVIEW_FK_ROLES, False),
        "mission_fk": foreign_key(MISSION_FK_ROLES, True), "mission_keys": [
            ["p", ["event_id"], True, False, True, True, True, True],
            ["u", ["stream", "sequence"], True, False, True, True, True, True],
        ],
    }
    return {"migrations": 35, "internal_triggers": 172, "all_internal": inventory}, proof


def test_current_profile_retains_all_previous_migration_and_trigger_proofs():
    snapshot, proof = profile()
    current = qualify_mission_contract_schema(snapshot, proof)
    assert current["previous_profile"]["schema"] == "independent_review_schema_profile_v1"
    assert current["previous_profile"]["previous_profile"]["schema"] == "project_history_schema_profile_v1"
    assert current["previous_profile"]["previous_profile"]["previous_profile"]["schema"] == "native_assessment_schema_profile_v1"


@pytest.mark.parametrize("change", [
    lambda s, p: p["mission_keys"].pop(),
    lambda s, p: p["mission_keys"][1][1].reverse(),
    lambda s, p: p["mission_fk"]["constraints"][0].__setitem__(-1, False),
    lambda s, p: p["mission_fk"]["roles"].pop(),
    lambda s, p: p["review_fk"]["roles"].pop(),
    lambda s, p: p["migrations"].remove(list(MIGRATION)),
    lambda s, p: s["all_internal"].pop(0),
])
def test_changed_constraint_inventory_or_previous_graph_fails(change):
    snapshot, proof = profile()
    change(snapshot, proof)
    with pytest.raises(ValueError):
        qualify_mission_contract_schema(snapshot, proof)
