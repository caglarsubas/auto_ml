# Mission decision history and corrections

Use the decision history to see who proposed a training run, which decision authorized it, what the worker actually did and whether a reviewer later corrected its interpretation. The supported workflow covers governed native development training for binary classification and regression.

## Review a mission

1. Open **Inspect mission authority** in the project workspace, select the saved mission and choose **Open decision history**. Events appear oldest first. Each record shows its operation, outcome and stage. Review the recorded actor or worker, verifier and fingerprints to trace the decision to its evidence.
2. Read grant decisions alongside the job's actual admissions, reservations, attempts, interventions and terminal outcome. The same timeline shows [mission controls](MISSION_EXECUTION.md), the execution state the operator reviewed and the jobs affected by cancellation. A refused submission can have a record even when it created no job. A completed training job still needs independent scientific review before any policy or production decision.
3. Use the page controls to recover earlier records or check for subsequent events. **Replay this mission from the beginning** opens the same mission after a reload or in another authorized session. The replay URL contains the project and mission IDs. Access is checked again when it is opened.

History exposes technical codes, resource measurements, decision links and version fingerprints. It withholds free-text notes, applicant rows, fitted model contents and predictions. Choose **Inspect original proposal** on a grant record to open its training rule and locate the developer's rationale and alternatives. For an older grant, use the directory's **Older grants** control to reach the recorded ID. Historical evidence can be partial. The history identifies those records and reports an integrity conflict if the recorded sources disagree.

## Append a correction

An independent project reviewer or administrator can select a specific event and record a corrected interpretation, such as **Exploratory only**, or identify another event that supplies the corrected evidence reference. The author, the target fingerprint and any supporting event remain visible. A later correction can refer to an earlier correction. The original record and the authority, job state and trained model retain their original values.

## API and reconnect behavior

- Read the history with `GET /api/projects/{project_id}/mission-contracts/{mission_id}/history/`. Pages contain up to 50 events. Use the opaque `next_cursor` to continue. Once `has_more` is false, the cursor can retrieve events appended after that page.
- A cursor is bound to the project member, mission and dataset binding. A valid page sequence has a fixed upper bound while the reader works through it. A timestamp collision or backdated insertion ahead of the reader's position can invalidate that sequence. Restart from the beginning when the server requests a replay.
- Submit a correction to the same endpoint with `POST`. An interpretation or evidence-reference correction identifies the exact target event and its fingerprint. A supporting reference must identify another event in the same mission and match its fingerprint. Reusing the request ID with the identical authenticated payload returns the recorded correction after rechecking access. Changing the payload requires a new request ID.
- An event fingerprint (version 1) binds the project, mission and mission receipt to the event ID, recorded time, actor, optional job ID and verified source fingerprint. The source can be a mission or grant receipt, a worker decision, a refused request or an appended correction. Display wording can change while an existing correction continues to identify the same underlying record.
- History reads and writes return private, non-cacheable responses. Operators can inspect the underlying [atomic decision records](MISSION_DECISION_RECORDS.md) and [mission grant workflow](MISSION_GRANT_EXECUTION.md) for the source transactions.

## Qualification

The [history API tests](../backend/tests/unit/test_mission_history.py) cover real training evidence, pagination during new writes, scope-bound cursors and damaged records. The [correction API tests](../backend/tests/unit/test_mission_history_corrections.py) cover independent roles, immutable targets, reference validation, concurrent retries and audit-write rollback. The [two-account browser journey](../frontend/e2e/training-launch.spec.ts) follows a reviewer recording a correction and recovering it from a new tab, then verifies what the developer can see.
