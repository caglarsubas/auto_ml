# Atomic decisions for mission training

A reviewer can answer three questions about a governed native training run. What did the developer propose? Who authorized that precise action? What did the worker actually do? Each granted job refers to a proposal saved before execution and to the specific approval that allowed it to enter the queue.

## Developer and reviewer workflow

1. In **Inspect mission authority**, select the saved mission and open **Propose training authority**. Enter why the run is needed, what you expect it to produce and any alternatives you actually considered. Leave alternatives empty when there are none to record. Explanations are visible to authorized project members.
2. The reviewer reads the proposal alongside the pinned data, prediction contract, training plan, runtime, policy and limits. Approval authorizes the displayed scope. The reviewer can reject a pending proposal and give a reason. The proposing developer can withdraw it and give a reason. Either disposition preserves the proposal and creates a terminal decision. Supervision deadlines, grant expiry and explicit revocation retain their separate meanings.
3. After an approved run, select its job in the mission workspace and inspect the recorded decision evidence. The proposal and authorizing approval have distinct fingerprints. The job's transition history records its actual outcome. A successful development fit still requires the applicable scientific assessment and independent review before any further use.

## What commits together

| Transition | Durable evidence |
| --- | --- |
| Proposal or human disposition | An attributable project authority event and its immutable grant version. The proposal includes its rationale, expected effect, recorded alternatives, governing policy and scope. |
| Admission | The native job, its reviewed authority, its budget reservation and its submission event. A worker can receive a job only after admission commits. |
| Worker progress or intervention | The corresponding job revision and transition event. Cancellation, blocked work, a failed attempt and successful publication retain distinct reasons and outcomes. |
| Result publication | The terminal state, result reference and transition evidence. If the audit write fails, the database rolls back the result and state change. |

Retries that use the same request and authority recover the existing receipt. A lost worker lease may require another attempt. The prior attempt and original grant budget remain attributable. When the submitting developer presents a verifiable approval for the same project and dataset, a refused admission records the reason against that approval without consuming the budget. Repeating the same refusal returns the same outcome. An unrecognized reference cannot be attributed to an approved proposal.

## Interfaces and historical records

The grant endpoint remains `/api/projects/{project_id}/mission-contracts/{mission_version_id}/grants/`. A proposal can include `proposal_context` with `rationale`, `expected_effect` and `alternatives`. Each explanation is bounded to 500 characters. Up to five alternatives can be recorded. A `reject` or `abandon` request includes `decision_rationale` and the expected current receipt, under the same request-ID rules as approval and revocation.

The project-authorized job detail at `GET /api/jobs/{job_id}/?project_id={project_id}` includes decision evidence in its events. The submission records the proposal, approval and execution version references. Later events identify the transition, its cause, its source, attempt number and elapsed wall time since submission. Worker claim, requeue after lease loss and successful publication record the supervision decision in force at that step. Successful native training also records the result and model fingerprints. Reserved runtime is an allowance. CPU time and monetary cost are unmeasured. An execution receipt carries no customer acceptance or production authority.

For compatible API clients that omit proposal context, the server identifies the declaration as its source. Earlier grants and jobs retain the evidence they actually recorded. Authorized project members can now replay those records and inspect appended corrections in the [mission decision history](MISSION_DECISION_HISTORY.md).

## Qualification

- [Grant decisions](../backend/tests/unit/test_mission_grants.py) exercise independent approval and rejection, proposer withdrawal, competing decisions, interrupted writes and historical grants.
- [Job evidence](../backend/tests/unit/test_mission_job_journal.py) exercises real native fitting, a supervisor check-in after admission, recovery, refused admissions and rollback when either the event or job write fails.
- [Two-account browser workflow](../frontend/e2e/training-launch.spec.ts) follows a developer and reviewer from proposal through disposition and, for approved training, into the completed job's decision evidence.

Related references include the [mission grant workflow](MISSION_GRANT_EXECUTION.md) and the [agentic execution specification](AGENTIC_EXECUTION_SPEC.md).
