"""Allowlisted, source-verifiable mission history. Never serialize source envelopes."""
import re
import uuid

from django.db.models import F, Q

from access_control import mission_grants, mission_records as records
from access_control.models import MissionContractVersion
from deployment.reviews import digest
from execution_jobs import mission_execution, mission_journal, mission_workers
from execution_jobs.models import NativeJob

GRANTS = {"propose": "pending", "approve": "approved", "reject": "rejected", "abandon": "abandoned",
          "revoke": "revoked", "check_in": "approved"}
JOBS = {"submitted": "queued", "mission_reserved": "reserved", "started": "running", "requeued": "queued",
        "fitting": "running", "result_prepared": "running",
        "cancel_requested": "cancel_requested", "cancelled": "cancelled", "failed": "failed",
        "blocked": "blocked", "succeeded": "succeeded"}
ROLES = {"developer", "reviewer", "admin"}
SOURCES = {"browser_session", "developer", "project_member", "native_worker", "queue_recovery"}
REASONS = frozenset("""
    actor_cancelled actor_cancelled_after_lease worker_lease_expired job_attempts_exhausted job_expired
    job_authority_changed job_authority_binding_changed job_input_changed job_prediction_contract_invalid
    job_queue_full job_request_invalid job_request_reused job_runtime_changed job_time_budget_exceeded
    job_csv_header_required job_csv_input_required job_input_unavailable job_input_budget_exceeded
    job_output_budget_exceeded job_prospective_outcomes_protected job_training_csv_profile_invalid
    job_training_spec_budget_exceeded job_training_task_unsupported job_training_numeric_features_required
    job_training_input_or_plan_changed job_training_or_budget_invalid job_training_requires_fresh_development_input
    job_specification_invalid job_evidence_budget_exceeded job_stopped mission_action_budget_exhausted
    mission_evidence_invalid mission_governance_unavailable mission_grant_expired mission_grant_required
    mission_grant_revoked mission_grant_unavailable mission_parallel_limit_reached mission_plan_changed
    mission_policy_stale mission_reservation_changed mission_runtime_budget_exhausted mission_scope_mismatch
    mission_supervision_unavailable mission_paused mission_cancelled mission_worker_scope_changed
    mission_parent_unavailable mission_control_invalid
""".split())
SHA = re.compile(r"[0-9a-f]{64}")
CONFLICT = "The stored decision history could not be verified."


def require(condition):
    if not condition:
        raise records.ContractConflict(CONFLICT)


def fingerprint(value):
    require(isinstance(value, str) and SHA.fullmatch(value))
    return value


def fingerprints(source, keys):
    return {k: fingerprint(source[k]) for k in keys if source.get(k) is not None}


def account(value):
    require(value is None or type(value) is int and value > 0)
    return value


def reason(code):
    return code if code in REASONS else "reason_withheld"


class Projection:
    """Cache exact source verification only for the lifetime of this locked page."""
    def __init__(self, project_id, mission):
        self.project_id = str(project_id)
        self.mission = mission
        self.mid = mission["version_id"]
        self.file_id = mission["dataset_id"]
        self.refs = fingerprints(mission["document"], ("dataset_sha256", "prediction_contract_sha256"))
        self.refs.update(mission_receipt_sha256=mission["receipt_sha256"], plan_sha256=fingerprint(mission["document"]["training_sha256"]),
                         installation_policy_sha256=fingerprint(mission["installation_ref"]["sha256"]),
                         project_policy_sha256=fingerprint(mission["project_policy_ref"]["sha256"]),
                         resolution_sha256=fingerprint(mission["resolution_sha256"]))
        self.refs.update(fingerprints(mission["data_binding"], ("runtime_sha256",)))
        self._grants = {}
        self._contexts = {}
        self._jobs = {}
        self._controls = None

    def row(self, event_id, timestamp, kind, operation, outcome, executor, actor_id, *,
            verifier_id=None, stage="modeling", refs=None, details=None, partial=False, source_sha256, job_id=None):
        row = {"event_id": event_id, "recorded_at": timestamp.isoformat(), "kind": kind, "operation": operation,
               "outcome": outcome, "stage": stage, "executor": executor, "actor_id": account(actor_id),
               "verifier_id": account(verifier_id), "evidence": {**self.refs, **(refs or {})},
               "details": details or {}, "source_sha256": fingerprint(source_sha256),
               "provenance": "historical_partial" if partial else "recorded",
               "mission_version_id": self.mid, "project_id": self.project_id}
        # A correction binds the underlying record. Keep the v1 contract independent
        # of every display label, redaction rule and optional projection field.
        binding = {"schema": "mission_history_event_v1", "project_id": self.project_id,
                   "mission_version_id": self.mid, "mission_receipt_sha256": self.mission["receipt_sha256"],
                   "event_id": event_id, "recorded_at": timestamp.isoformat(), "actor_id": account(actor_id),
                   "job_id": job_id, "source_sha256": fingerprint(source_sha256)}
        return {**row, "event_digest_version": 1, "event_sha256": digest(binding)}

    def grant(self, grant_id, receipt_sha):
        key = (grant_id, receipt_sha)
        if key in self._grants:
            return self._grants[key]
        row = MissionContractVersion.objects.select_related("event").filter(
            stream="grant:" + str(grant_id), receipt_sha256=fingerprint(receipt_sha),
            event__project_id=self.project_id).first()
        require(row is not None)
        r = records._read(row)
        require(r["grant_id"] == grant_id and r["mission_version_id"] == self.mid
                and r["mission_receipt_sha256"] == self.mission["receipt_sha256"]
                and r["dataset_id"] == self.file_id and r["project_id"] == self.project_id)
        self._grants[key] = r
        return r

    def context(self, grant_id, supervision_sha):
        key = (grant_id, supervision_sha)
        if key in self._contexts:
            return self._contexts[key]
        prior = self.grant(grant_id, supervision_sha)
        checked = mission_grants._verified_decision(prior, self.mission)
        context = mission_journal.authority({**prior, "decision_context": checked})
        self._contexts[key] = context
        return context

    def control(self, identifier):
        from access_control.mission_operations import control_history

        if self._controls is None:
            receipts = control_history(self.project_id, self.mid)
            self._controls = {r["version_id"]: r for r in receipts}
        require(identifier in self._controls)
        return self._controls[identifier]

    def authority_row(self, event):
        identifier = f"authority:{event.pk}"
        require(str(event.project_id) == self.project_id)
        if event.operation == "mission_control":
            r = self.control(str(event.pk))
            authority = r["publication_authority"]
            effects = r["effects_after"]
            return self.row(identifier, event.recorded_at, "control", r["operation"], r["state"],
                            authority["source"], authority["actor_id"], stage="mission",
                            refs=fingerprints(r, ("expected_snapshot_sha256", "previous_control_sha256")),
                            details={"actor_role": authority["role"], "revision": r["sequence"],
                                     "previous_state": r["previous_state"], "changed_jobs": len(r["job_changes"]),
                                     "published": effects["published"], "started_unpublished": effects["started_unpublished"]},
                            source_sha256=r["receipt_sha256"])
        if event.operation == "mission_history_correction":
            from access_control.mission_corrections import read_correction

            payload = read_correction(event, self.mission)
            fields = ("target_event_id", "target_sha256", "aspect", "replacement", "evidence_event_id", "evidence_sha256")
            return self.row(identifier, event.recorded_at, "correction", "append_correction", "recorded",
                            "browser_session", payload["actor_id"], stage="mission",
                            details={**{k: payload[k] for k in fields}, "actor_role": payload["actor_role"]},
                            source_sha256=event.resource["correction_sha256"])
        if event.operation == "mission_job_admission":
            resource = event.resource
            context = resource["decision_context"]
            expected = self.context(context["grant_id"], context["supervision_event_sha256"])
            actor = account(event.actor_snapshot["id"])
            require(context == expected and actor == context["proposal_actor_id"] and event.actor_id in (None, actor)
                    and resource["file_id"] == self.file_id and event.outcome == "blocked"
                    and event.authority_source == "browser_session")
            job_id = str(uuid.UUID(resource["job_id"]))
            seal = digest({"project": self.project_id, "request": fingerprint(event.request_sha256),
                           "authority": digest(context), "reason": event.reason_code})
            require(event.pk == uuid.uuid5(uuid.NAMESPACE_URL, "declarai:mission-job-denied:" + seal))
            refs = fingerprints(context, ("proposal_sha256", "approval_sha256", "supervision_event_sha256"))
            return self.row(identifier, event.recorded_at, "refusal", "refuse_admission", "blocked",
                            event.authority_source, actor, verifier_id=context["approving_actor_id"],
                            refs=refs, details={"reason_code": reason(event.reason_code), "job_id": job_id,
                                                "grant_id": context["grant_id"]}, source_sha256=seal, job_id=job_id)

        r = records._read(event.missioncontractversion)
        auth = r["publication_authority"]
        require(auth["role"] in ROLES and auth["source"] == event.authority_source == "browser_session"
                and event.actor_snapshot["id"] == auth["actor_id"] and event.actor_id in (None, auth["actor_id"])
                and r["recorded_at"] == event.recorded_at.isoformat())
        if event.operation == records.MISSION:
            require(r["version_id"] == self.mid)
            return self.row(identifier, event.recorded_at, "mission", "publish", "recorded", auth["source"],
                            auth["actor_id"], stage="mission", details={"actor_role": auth["role"]},
                            partial="runtime_sha256" not in self.refs, source_sha256=r["receipt_sha256"])

        op = r["operation"]
        require(event.operation == mission_grants.GRANT and op in GRANTS and r["mission_version_id"] == self.mid
                and r["project_id"] == self.project_id and r["mission_receipt_sha256"] == self.refs["mission_receipt_sha256"]
                and r["dataset_id"] == self.file_id and r["stage"] == "modeling" and r["action"] == "train"
                and r["mode"] in {"hitl", "hotl"} and r["grant_type"] in {"exact", "bounded", "standing"})
        require(str(uuid.UUID(r["grant_id"])) == r["grant_id"] and type(r["runtime_seconds"]) is int and r["runtime_seconds"] > 0)
        previous = r.get("previous_receipt_sha256")
        if op == "propose":
            require(not previous and r["sequence"] == 1 and r["grant_id"] == r["version_id"])
            proposal = r
        else:
            prior = self.grant(r["grant_id"], previous)
            require(prior["sequence"] + 1 == r["sequence"])
            proposal = self.grant(r["grant_id"], r["proposal_sha256"])
            require(proposal["operation"] == "propose" and proposal["version_id"] == r["grant_id"])
        partial = proposal.get("decision_record_version") != 1
        if not partial:
            require(r.get("decision_record_version") == 1 and bool(proposal.get("proposal_context"))
                    and proposal.get("proposal_evidence") == mission_grants._proposal_evidence(
                        self.mission, mission_grants._rule(self.mission)))

        if not partial and r.get("approved_by_actor_id"):
            self.context(r["grant_id"], r["receipt_sha256"])
        refs = fingerprints(r, ("proposal_sha256", "approval_sha256", "previous_receipt_sha256"))
        if op in {"approve", "propose"}:
            refs[{"approve": "approval_sha256", "propose": "proposal_sha256"}[op]] = r["receipt_sha256"]
        details = {"actor_role": auth["role"], "grant_id": r["grant_id"], "mode": r["mode"],
                   "grant_type": r["grant_type"], "revision": r["sequence"], "runtime_reserved_seconds": r["runtime_seconds"],
                   "rationale_recorded": bool(r.get("decision_rationale"))}
        context = r.get("proposal_context") or {}
        if op == "propose" and context:
            require(context.get("source") in {"developer", "mission_declaration"} and isinstance(context.get("alternatives"), list))
            details.update(alternatives_count=len(context["alternatives"]), rationale_recorded=bool(context.get("rationale")),
                           expected_effect_recorded=bool(context.get("expected_effect")), context_source=context["source"])
        origin = (proposal.get("proposal_evidence") or {}).get("mode_origin")
        if origin in {"mandatory", "installation", "project", "mission"}:
            details["mode_origin"] = origin
        return self.row(identifier, event.recorded_at, "grant", op, GRANTS[op], auth["source"], auth["actor_id"],
                        verifier_id=auth["actor_id"] if op in {"approve", "reject"} else r.get("approved_by_actor_id"),
                        details=details, refs=refs, partial=partial, source_sha256=r["receipt_sha256"])

    def job(self, job_id):
        if job_id in self._jobs:
            return self._jobs[job_id]
        # Extract only the decision and worker bindings from the specification.
        # This path never selects training plans, fitted models or row-level results.
        job = NativeJob.objects.only("id", "project_id", "dataset_id", "revision", "reason_code", "attempts",
                                     "state", "result_sha256").annotate(
            binding=F("specification__mission_authority"), pin=F("specification__decision_context_sha256"),
            modern=Q(specification__runtime__sources__has_key=mission_journal.JOURNAL_SOURCE),
            worker=F("specification__worker"), plan_sha=F("specification__training_sha256"),
            worker_marker=Q(specification__runtime__sources__has_key=mission_workers.SOURCE),
        ).get(pk=job_id, project_id=self.project_id, dataset_id=self.file_id)
        events = list(job.events.all()[:mission_journal.MAX_EVENTS + 1])
        require(2 <= len(events) == job.revision <= mission_journal.MAX_EVENTS)
        require(all(e.revision == i for i, e in enumerate(events, 1)))
        b = job.binding
        require(isinstance(b, dict) and set(b) == set(mission_execution.BINDING_FIELDS) and b["mission_version_id"] == self.mid
                and b["mission_receipt_sha256"] == self.refs["mission_receipt_sha256"] and type(b["runtime_seconds"]) is int
                and events[0].event_type == "submitted" and events[1].event_type == "mission_reserved" and events[1].detail == b)
        approval = self.grant(b["grant_id"], b["grant_sha256"])
        require(approval["operation"] == "approve" and all(approval[k] == v for k, v in b.items() if k != "grant_sha256"))
        history = mission_journal._history(job, events, job.pin)
        if history:
            context, _, last = history
            require(self.context(b["grant_id"], context["supervision_event_sha256"]) == context
                    and context["approval_sha256"] == b["grant_sha256"] and last["state"] == job.state
                    and last["attempt"] == job.attempts and last["reason_code"] == job.reason_code
                    and last["result_sha256"] == (job.result_sha256 or None))
        else:
            require(not job.modern)
            context = None
        worker = mission_workers.verified_scope_fields(job, events[0], job.worker, b, job.plan_sha, job.worker_marker)
        if worker:
            require(context and job.plan_sha == self.refs["plan_sha256"])
        verified = b, approval, context, worker, {e.pk: e for e in events}
        self._jobs[job_id] = verified
        return verified

    def job_row(self, job_id, event_id):
        binding, approval, context, worker, events = self.job(job_id)
        e = events[event_id]
        op = e.event_type
        require(op in JOBS)
        row = e.detail.get("decision") or {}
        refs = {"approval_sha256": binding["grant_sha256"], **fingerprints(approval, ("proposal_sha256",)),
                **fingerprints(row, ("supervision_event_sha256", "result_sha256", "model_sha256", "intervention_sha256"))}
        actor = account(e.actor_snapshot.get("id"))
        details = {"job_id": str(job_id), "grant_id": binding["grant_id"], "revision": e.revision,
                   "runtime_reserved_seconds": binding["runtime_seconds"]}
        if worker and row:
            require(row.get("worker_id") == worker["worker_id"] and row.get("parent_job_id") == worker["parent_job_id"]
                    and row.get("worker_scope_sha256") == digest(worker))
            details.update(worker_id=worker["worker_id"], parent_job_id=worker["parent_job_id"])
            refs["worker_scope_sha256"] = row["worker_scope_sha256"]
            if op == "result_prepared":
                refs["prepared_result_sha256"] = fingerprint(row["prepared_result_sha256"])
        if "supervision_event_sha256" in refs:
            verified = self.context(binding["grant_id"], refs["supervision_event_sha256"])
            require(verified["approval_sha256"] == binding["grant_sha256"]
                    and verified["supervision_event_id"] == row["supervision_event_id"])
        if "intervention_sha256" in refs:
            intervention = self.grant(binding["grant_id"], refs["intervention_sha256"])
            require(intervention["operation"] == "revoke" and row["intervention_id"] == intervention["version_id"]
                    and intervention["publication_authority"]["actor_id"] == actor)
        if row.get("mission_control_id") or (row.get("source") == "project_member"
                                            and row.get("transition_reason_code") == "mission_cancelled"):
            control = self.control(row.get("mission_control_id"))
            require(control["operation"] == "cancel" and actor == control["publication_authority"]["actor_id"]
                    and any(c["job_id"] == str(job_id) and c["revision"] == e.revision and c["state"] == row["state"]
                            for c in control["job_changes"]))
            refs["mission_control_sha256"] = control["receipt_sha256"]
        source = row.get("source")
        if row:
            require(source in SOURCES and row["state"] == JOBS[op])
            for key in ("attempt", "elapsed_since_submission_ms", "selected_max_depth"):
                if key in row:
                    require(type(row[key]) is int and row[key] >= 0)
                    details[key] = row[key]
            if row.get("transition_reason_code"):
                details["reason_code"] = reason(row["transition_reason_code"])
            details["findings"] = [k for k in row["findings"] if k == "native_development_candidate_published"]
        elif op == "mission_reserved":
            source = "developer"
            require(actor == approval["issued_to_actor_id"])
        # Reservations and pre-journal events have no signed transition. Their
        # digest includes the original revision, detail and verified grant binding.
        seal = e.detail["decision_sha256"] if row else digest({
            "id": str(e.pk), "operation": op, "revision": e.revision, "detail": e.detail,
            "approval_sha256": binding["grant_sha256"],
        })
        return self.row(f"job:{e.pk}", e.created_at, "job", op, JOBS[op], source or "unrecorded",
                        actor, verifier_id=approval.get("approved_by_actor_id"), refs=refs, details=details,
                        partial=context is None, source_sha256=seal, job_id=str(job_id))
