# Mission policy contracts

D18-T01 lets a developer record a mission before starting a model fit. A project member can inspect which stage and action the mission covers, who must oversee it, which inputs it binds and which policy set each limit. Saving a contract records the declaration. D18-T02 adds independent approvals, supervised standing grants and worker enforcement for native development training. See [Mission grants for native training](MISSION_GRANT_EXECUTION.md).

## Record and review a training mission

1. In the project workspace, choose a project where you are a developer. Open **Training jobs** for a development dataset. Complete the declaration, features and validation settings and select **Prepare training preview**.
2. In **Training mission contract**, select **Prepare mission contract**. Review the one training action, its human approval requirement and its runtime ceiling. Enter a positive number of seconds within the displayed limit, then choose **Save training mission contract**. The server checks the preview again before it publishes the mission version. No worker or model fit is needed.
3. In the same project, a developer, reviewer or administrator can choose **Inspect mission authority**. Select the saved version under **Policy or saved mission**. Select a stage and action to see the effective oversight rule and its source. Expand **Policy version fingerprints** to compare the pinned policy, data and prediction versions. The API also supports multi-action missions.
4. If a save response was interrupted, use **Retry saving this contract** to recover its original receipt. If a policy or the input changed, review the current versions and prepare a fresh declaration.

## Authority and versioning

| Layer | Who sets it | Effect |
| --- | --- | --- |
| Mandatory preset | Installed software version | Defines the stage/action catalog, tools, checks, partitions, permitted oversight roles and maximum resource budgets. |
| Installation PolicyPack | Installation operator | Can restrict the mandatory preset. Each issued version binds the reviewed predecessor and the preset digest. |
| Project PolicyPack | Current project administrator | Can narrow the installation rules. A change of installation receipt requires an explicit rebind of a previously published project policy. |
| MissionSpec | Current project developer | Selects exact stage/action pairs, specifies all three aggregate limits, and binds the project and installation policy versions, development data and accepted prediction contract. |
| Resolved OversightPolicy | Server | Reports effective values and the last layer that changed each field, including resource limits. Each resolution has a digest and explicitly reports `execution_authorized: false`. |

A policy can restrict a supervised action to human approval or block it, remove allowed roles or partitions, require additional supported checks, or lower a budget or response deadline. An attempt to exceed the parent is rejected. Publishing a new, explicitly reviewed policy may revise a previous local restriction within the current parent ceiling. Earlier mission receipts retain their original rules. Missing oversight blocks the action. These contracts describe development and review authority. Production promotion remains a separately governed decision.

## API and operator workflow

The authenticated, CSRF-protected API uses the current project membership. A project member can read `GET /api/projects/{project_id}/mission-contracts/` to retrieve installation and project policy heads and the twenty most recent mission versions. `GET /api/projects/{project_id}/mission-contracts/{version_id}/` retrieves an exact saved version, including older receipts. Saved versions expose separate fingerprints for the contract document, resolved oversight policy and full publication receipt. A saved mission also identifies its reviewed dataset, prediction declaration and native training plan digest. The current project view reports a conflict when a published project policy needs review against a new installation head.

For a new project policy, submit `POST /api/projects/{project_id}/mission-contracts/` with `kind: "project_policy"`, a fresh request UUID, `expected_installation`, `expected_project_policy` and `document`. Copy each expected reference as the pair `{version_id, sha256}` from the directory, including a null version ID for a built-in default. Start with the current project policy document, set its `installation_sha256` to the current installation digest, and change the desired rules or limits. For example, a project may require human approval for training and retain supervised tuning.

For a mission, use the same route, request UUID convention and expected references. The following JavaScript constructs the request from the developer's reviewed inputs. `directory` is the project lookup above, `trainingOptions` is the exact payload used at `POST /api/jobs/datasets/{datasetId}/training-input/?project_id={projectId}`, and `preview` is that response. Choose limits within the displayed project policy.

```javascript
const ref = ({ version_id, sha256 }) => ({ version_id, sha256 });
const mission = {
  kind: "mission_spec",
  request_id: crypto.randomUUID(),
  expected_installation: ref(directory.installation_policy),
  expected_project_policy: ref(directory.project_policy),
  dataset_id: datasetId,
  training_options: trainingOptions,
  expected_training_sha256: preview.training_sha256,
  document: {
    schema_version: 1,
    project_id: projectId,
    installation_sha256: directory.installation_policy.sha256,
    project_policy_sha256: directory.project_policy.sha256,
    dataset_id: datasetId,
    dataset_sha256: preview.input_sha256,
    training_sha256: preview.training_sha256,
    prediction_contract_sha256: preview.prediction_contract.sha256,
    actions: [{ stage: "modeling", action: "train", mode: "hitl" }],
    limits: { max_actions: 1, max_parallel_jobs: 1, max_runtime_seconds: 20 },
  },
};
```

The first publication returns HTTP 201. An identical authorized retry returns HTTP 200 and `replayed: true`. Reusing a request UUID with different content or submitting stale expected heads returns a conflict. A developer can record a mission from the governed native development-input preview for supported binary classification or regression. The preview checks input custody and returns the canonical prediction declaration. Mission publication does not enqueue work.

Installation operators can inspect `python manage.py mission_installation_policy show`. To publish from the trusted installation environment, use `python manage.py mission_installation_policy publish --request-id UUID --operator-label LABEL --request-file FILE`. The JSON file contains the displayed `expected_installation` reference and a complete installation policy `document`. The server records the operator label and preserves the previous version. Installation policy publication is separate from the project HTTP endpoints.

## Deployment and verification

The additive Django migration is `access_control.0005_missioncontractversion`. Fresh initialization and forward migration from the preceding schema were exercised on disposable PostgreSQL 16.13 databases. It creates the mission version table and links each immutable version to its existing authority event. The forward-migration check preserved the existing project and authority event and created no historical mission records. The PostgreSQL catalog showed 35 applied migrations and 172 internal referential-integrity triggers, up from 34 and 168. The private automatic upgrade/rollback tool currently qualifies index-only transitions. An existing private installation needs a separately qualified migration procedure to adopt this table.

The regression suite covers inheritance and narrowing, action-specific origins, mandatory review, digest/version pinning, role and project isolation, changed inputs, exact retries and historical inspection. The governed browser test exercises two separate accounts. A developer records the mission from a real training preview and a reviewer reads back the exact action, control origin, budget and data fingerprints.
