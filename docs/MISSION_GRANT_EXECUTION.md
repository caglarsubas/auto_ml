# Mission grants for native training

A developer can ask an independent project reviewer to authorize a specific native training run, a bounded series of runs, or a series under active supervision. Each run uses the same saved development dataset, prediction declaration and native training plan. The plan includes the existing comparison of two candidate tree depths for numeric binary classification or regression. Protected assessment, custom Python, separate tuning operations, scoring and production decisions have their own authority boundaries.

## Use a grant in the project workspace

1. Open **Training jobs** for a development dataset, prepare a training preview, then choose **Prepare mission contract**. Select the oversight mode, the maximum number of training actions and the total runtime. The project policy determines which modes are available. Save the contract.
2. Open **Inspect mission authority**, select that saved version and open **Propose training authority**. An exact approval covers one preassigned job ID. A bounded approval allows distinct job IDs up to the reviewed count. A supervised standing grant also requires the named supervisor to check in before the displayed supervision deadline. Choose a lifetime of up to 24 hours and request independent approval.
3. A separate, eligible project account selects the same mission, checks its fingerprints, allowed uses, grant expiry and runtime, and explicitly approves the proposal. Silence leaves the proposal pending until its response deadline passes. The developer cannot self-approve.
4. The developer refreshes grant status and chooses **Queue training under this grant**. The grant shows its job IDs, actual states, reasons and remaining uses. Use **Older grants** to reach prior proposals. An exact retry returns the original job receipt. A new execution under a bounded or standing grant consumes another use.
5. The named supervisor can record a check-in while a standing grant is live. The developer, named supervisor or project administrator can revoke the grant. Queued jobs are cancelled. A running job is asked to stop at its next checkpoint and cannot publish a successful result afterward. Work published before a revocation remains inspectable. A lapsed supervision window requires a fresh proposal and approval.

## API and receipts

Grant operations use the authenticated project endpoint `/api/projects/{project_id}/mission-contracts/{mission_version_id}/grants/`. A GET returns the current grant states and the actions available to the caller. POST accepts these bodies. Use a fresh request UUID for each distinct operation and retain it when retrying an uncertain response.

| Operation | Required fields alongside `operation` and `request_id` |
| --- | --- |
| `propose` | The exact `mission_receipt_sha256`, `grant_type` (`exact`, `bounded`, or `standing`), integer `max_uses`, and timezone-aware `expires_at`. |
| `approve`, `check_in`, `revoke`, `reject`, `abandon` | The `grant_id` and `expected_receipt_sha256` from the latest displayed event. |

Rejection and withdrawal require a decision rationale. The [atomic decision workflow](MISSION_DECISION_RECORDS.md) describes proposal context, human dispositions and job outcomes. Each decision adds an attributable receipt. The approval fingerprint remains stable across supervisor check-ins, while each event has a new current receipt fingerprint. An altered retry or stale decision conflicts. Re-read the directory before making another decision.

The developer submits the reviewed native plan to `POST /api/jobs/datasets/{dataset_id}/?project_id={project_id}` with its original training options, input and training digests, and a `mission_authority` object containing `grant_id` and the approved `grant_sha256`. For an exact grant, use the server's `exact_job_id` as the job request ID. The MCP catalog exposes no grant issuance, approval or native grant execution tool.

## Execution and evidence

Each admitted job atomically reserves a use and its runtime allowance. Multiple grants under one mission share the mission's action, concurrent-job and total runtime ceilings. Failed and cancelled jobs retain their reservations. A retry or worker recovery uses the same reservation and original runtime deadline. If a restored job, reservation and original approval disagree, further admission stops until the history is reconciled. Revocation remains available.

The worker checks the live grant, developer and supervisor authority, policy versions, dataset binding and pinned plan at admission, claim, work checkpoints and final publication. Revocation or loss of authority fences publication even if a numerical fit takes time to reach a checkpoint. Dropping the grant field cannot convert an enrolled plan to manual execution. Separate manual training remains available where its plan and project policy allow it. The durable legacy training and search adapters also honor authored modeling restrictions. They cannot consume a native training grant.

New saved missions retain the submitted native training options for reviewer inspection and replay. P191 missions are inspectable but lack stored training options and a runtime fingerprint. Prepare a current preview, record a new mission and obtain fresh approval. The same procedure applies if a later runtime changes. An earlier approval never transfers to the new version. D18-T02 reuses the existing mission-version and job-event tables.

The [grant lifecycle tests](../backend/tests/unit/test_mission_grants.py) cover roles, policy changes, competing decisions and decisions that cross their deadlines during persistence. The [native execution tests](../backend/tests/unit/test_mission_job_execution.py) cover shared budgets, competing submissions, worker recovery, revocation and publication. The [browser exercises](../frontend/e2e/training-launch.spec.ts) use separate developer and reviewer sessions and a real native worker for exact, bounded and supervised standing grants. The roadmap tracker links the qualified PR and its independent main CI run.
