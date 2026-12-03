# Operating a governed training mission

A saved mission shares one execution budget across its governed native training jobs. With an eligible grant, a developer can select **Parent training job** to link another development fit to a running or published job in the same mission. Each job records its parent, assigned modeling worker and progress. The same PostgreSQL queue and Celery workers execute root and child jobs.

## Inspect and intervene

Open the saved mission in **Inspect mission authority**, then choose **Inspect mission execution**. An authorized project member can inspect the action count, concurrent jobs, reserved seconds, individual checkpoints and the latest control decision. The mission author with current developer access or a project administrator can intervene. The server checks current project and dataset access on each request.

| Control | Effect on the queue | What the receipt records |
| --- | --- | --- |
| Pause | Holds new admissions and dispatch. Work already running may finish and publish under its current grant. | The queued, running and already published work when dispatch was paused. |
| Resume | Makes eligible work dispatchable again under its original limits, authority and expiry. | The previous control and the execution state the operator reviewed. |
| Cancel | Cancels queued jobs and requests cancellation of active jobs. A running native fit may take time to stop. Cancellation fences subsequent publication. The mission cannot resume. | Which job revisions changed, which jobs had already published, and which started without a published result. |

Refresh the panel after an intervention to see later worker acknowledgments. A published result remains available for its existing review process. **Decision history** lets a reviewer trace an intervention to the recorded actor, the execution snapshot and the affected job transitions.

## Follow a job and its budget

- Each admission reserves an action and runtime against the mission and its grant. A child goes through the same checks as its parent. Fitting and result preparation write checkpoints for the current attempt. Only successful publication makes the result available.
- The logical worker identity ties a job to its authorized mission and modeling scope. A recovered attempt continues with the same job and reservation. Cancellation, failure and completion retain that job's reservation history. The panel shows reserved seconds separately from the number of active jobs.
- Reconnecting reads the persisted state. Older jobs retain their recorded evidence. Fields introduced after a job ran are shown only when the evidence supports them.

## API

Read or control the mission with `/api/projects/{project_id}/mission-contracts/{mission_version_id}/execution/`. A GET returns the current snapshot and the operations available to the signed-in user. To intervene, POST the operation, a fresh UUID in `request_id` and the displayed `expected_snapshot_sha256`. If execution changes before the request is applied, refresh and review its effects again. A retry of the identical submitted request refers to its original receipt.

## Qualification scope

D19-T01 covers governed native development training for binary classification and regression. The [grant workflow](MISSION_GRANT_EXECUTION.md) describes admission authority. The [decision history](MISSION_DECISION_HISTORY.md) describes independent replay and corrections. The [runtime tests](../backend/tests/unit/test_mission_workers.py) exercise child admission, reservation reuse, checkpoint recovery and scope verification. The [control tests](../backend/tests/unit/test_mission_operations.py) cover stale confirmations, concurrent requests, partial effects and audit rollback. The [history tests](../backend/tests/unit/test_mission_control_history.py) trace a cancellation to its job revision and subsequent reviewer correction. The [two-account browser test](../frontend/e2e/training-launch.spec.ts) exercises the developer and reviewer views. D19-T02 will qualify worker and broker failures across the mission and reconciliation of ambiguous external effects.
