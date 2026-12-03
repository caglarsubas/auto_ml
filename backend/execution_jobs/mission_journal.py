"""Decision and transition evidence for the governed native development worker."""
from hashlib import sha256
import uuid

from django.db import DatabaseError, connection

from access_control.authority import actor_snapshot
from access_control.models import ProjectAuthorityEvent
from deployment.reviews import digest
from execution_jobs.models import JobEvent, NativeJob

CONTEXT_KEY = "decision_context_sha256"
JOURNAL_SOURCE = "execution_jobs/mission_journal.py"
LINKS = ("proposal_sha256", "approval_sha256", "proposal_actor_id", "approving_actor_id",
         "mission_version_id", "mode", "runtime_reserved_seconds")
# The durable worker permits three attempts and one cancellation. Leave room for
# future bounded transitions but never load an unbounded, possibly damaged stream.
MAX_EVENTS = 32


class JournalUnavailable(DatabaseError):
    """An incomplete authoritative record cannot support a state transition."""


def authority(grant):
    from access_control.mission_grants import execution_decision

    return {
        **execution_decision(grant),
        "grant_id": grant["grant_id"], "stage": grant["stage"], "action": grant["action"],
        "dataset_sha256": grant["dataset_sha256"], "plan_sha256": grant["training_sha256"],
        "prediction_contract_sha256": grant["prediction_contract_sha256"],
        "runtime_reserved_seconds": grant["runtime_seconds"],
    }


def denied(actor, project_id, dataset_id, job_id, request_sha, context, reason):
    """Record a verified developer's refused admission without reserving a job."""
    resource = {"job_id": str(job_id), "file_id": dataset_id, "decision_context": context}
    identity = digest({"project": str(project_id), "request": request_sha,
                       "authority": digest(context), "reason": reason})
    # An uncertain delivery may be retried. A materially different refusal has
    # its own evidence and an identical refusal never consumes a reservation.
    event, _ = ProjectAuthorityEvent.objects.get_or_create(
        pk=uuid.uuid5(uuid.NAMESPACE_URL, "declarai:mission-job-denied:" + identity),
        defaults={"project_id": project_id, "actor_id": actor.pk, "actor_snapshot": actor_snapshot(actor),
                  "authority_source": "browser_session", "operation": "mission_job_admission",
                  "request_sha256": request_sha, "outcome": "blocked", "reason_code": reason, "resource": resource},
    )
    if (str(event.project_id) != str(project_id) or event.actor_id != actor.pk or event.resource != resource
            or event.operation != "mission_job_admission" or event.outcome != "blocked"
            or event.request_sha256 != request_sha or event.reason_code != reason):
        raise JournalUnavailable("The recorded admission refusal is inconsistent.")


def _history(job, events, pin):
    """Recover the immutable admission context and validate every published link."""
    if not events:
        if pin:
            raise JournalUnavailable("The admission event is missing.")
        return None
    first = events[0].detail
    context = first.get("decision_context") if isinstance(first, dict) else None
    if not pin and context is None:
        return None  # Historical/native manual jobs have no D26 evidence.
    if (not isinstance(context, dict) or pin != digest(context) or not all(k in context for k in LINKS)
            or len(events) != job.revision or len(events) > MAX_EVENTS or events[0].event_type != "submitted"):
        raise JournalUnavailable("The decision admission or transition history is incomplete.")
    previous = last = None
    for revision, event in enumerate(events, 1):
        if event.revision != revision or not isinstance(event.detail, dict):
            raise JournalUnavailable("The decision history is out of sequence.")
        if revision == 2 and event.event_type == "mission_reserved":
            continue  # The original budget reservation retains its own verification contract.
        row = event.detail.get("decision")
        if (not isinstance(row, dict) or row.get("previous_sha256") != previous or row.get("context_sha256") != pin
                or row.get("job_id") != str(job.pk) or row.get("revision") != revision
                or row.get("event_type") != event.event_type or row.get("recorded_at") != event.created_at.isoformat()
                or not isinstance(event.actor_snapshot, dict) or row.get("actor_id") != event.actor_snapshot.get("id")
                or row.get("previous_state") != (last["state"] if last else None)
                or event.detail.get("decision_sha256") != digest(row)):
            raise JournalUnavailable("The decision evidence differs from its recorded transition.")
        if last and ("worker_scope_sha256" in last or "worker_scope_sha256" in row):
            keys = ("worker_scope_sha256", "worker_id", "parent_job_id")
            if (any(row.get(k) != last.get(k) for k in keys)
                    or ("worker_expires_at" in last and row.get("worker_expires_at") != last["worker_expires_at"])
                    or (event.event_type == "started" and not row.get("worker_expires_at"))
                    or (event.event_type == "fitting" and last["event_type"] != "started")
                    or (event.event_type == "result_prepared" and last["event_type"] != "fitting")
                    or (event.event_type == "succeeded" and (last["event_type"] != "result_prepared"
                        or row["result_sha256"] != last.get("prepared_result_sha256")))):
                raise JournalUnavailable("The worker checkpoint or scope differs from its recorded predecessor.")
        previous, last = event.detail["decision_sha256"], row
    return context, previous, last


def _requires_decision(spec):
    runtime = spec.get("runtime")
    sources = runtime.get("sources", {}) if isinstance(runtime, dict) else {}
    return ("mission_authority" in spec and isinstance(sources, dict)
            and JOURNAL_SOURCE in sources)


def check_readback(job, events):
    spec = job.specification if isinstance(job.specification, dict) else {}
    if CONTEXT_KEY in spec or _requires_decision(spec) or "worker" in spec or (events and isinstance(events[0].detail, dict)
                                                          and "decision_context" in events[0].detail):
        from execution_jobs import mission_workers, service
        try:
            worker = mission_workers.verified_scope(job, events[0] if events else None)
        except service.JobConflict as exc:
            raise JournalUnavailable("The admitted worker scope is inconsistent.") from exc
        history = _history(job, events, spec.get(CONTEXT_KEY))
        if history is None:
            raise JournalUnavailable("The current governed job has no admission decision.")
        _, _, last = history
        if worker and last.get("worker_expires_at") not in (None, job.expires_at.isoformat()):
            raise JournalUnavailable("The worker deadline differs from the original claim.")
        if (last["state"] != job.state or last["attempt"] != job.attempts or last["reason_code"] != job.reason_code
                or last["result_sha256"] != (job.result_sha256 or None)
                or (job.state == "succeeded" and (not job.result or digest(job.result) != job.result_sha256))
                or (job.state != "succeeded" and job.result is not None)):
            raise JournalUnavailable("The current job differs from its most recent authoritative transition.")


def enrolled(job):
    # Ordinary metadata-only recovery never loads a deferred specification.
    spec = job.__dict__.get("specification")
    return (getattr(job, "mission_enrolled", False)
            or isinstance(spec, dict) and (CONTEXT_KEY in spec or "mission_authority" in spec))


def transition(job, kind, detail, actor, source, now, admission, live_grant):
    spec = job.__dict__.get("specification")
    spec = spec if isinstance(spec, dict) else {}
    if not connection.in_atomic_block:
        raise JournalUnavailable("The decision and job state must share a transaction.")
    if admission is not None:
        context, previous, last = admission, None, None
        if kind != "submitted" or job.revision or spec.get(CONTEXT_KEY) != digest(context):
            raise JournalUnavailable("A submitted job needs its exact prior decision.")
        detail = {**detail, "decision_context": context}
    else:
        pin = spec.get(CONTEXT_KEY)
        if "specification" in job.get_deferred_fields():
            pin = NativeJob.objects.filter(pk=job.pk).values_list("specification__" + CONTEXT_KEY, flat=True).get()
        events = list(JobEvent.objects.filter(job=job).only("detail", "revision", "event_type", "created_at", "actor_snapshot")[:MAX_EVENTS + 1])
        history = _history(job, events, pin)
        if history is None:
            requires_decision = _requires_decision(spec) or CONTEXT_KEY in spec
            if "specification" in job.get_deferred_fields():
                # An intact independent reservation establishes governed enrollment.
                # Recover only the journal's runtime marker, never the sealed inputs.
                requires_decision = NativeJob.objects.filter(pk=job.pk).filter(
                    specification__runtime__sources__has_key=JOURNAL_SOURCE,
                ).exists()
            if requires_decision:
                raise JournalUnavailable("The current governed job has no admission decision.")
            return detail
        context, previous, last = history
        expected = {"started": {"queued"}, "requeued": {"running"}, "cancel_requested": {"running"},
                    "cancelled": {"queued", "running", "cancel_requested"}, "succeeded": {"running"},
                    "fitting": {"running"}, "result_prepared": {"running"},
                    "failed": {"queued", "running"}, "blocked": {"queued", "running", "cancel_requested"}}
        if last["state"] not in expected.get(kind, ()) or job.attempts != last["attempt"] + (kind == "started"):
            raise JournalUnavailable("The proposed transition differs from its recorded predecessor.")
    decision = {
        "schema_version": 1, "job_id": str(job.pk), "event_type": kind, "revision": job.revision + 1,
        "context_sha256": digest(context), "previous_sha256": previous, "recorded_at": now.isoformat(),
        **{key: context[key] for key in LINKS},
        "source": source, "actor_id": actor.pk if actor else None,
        "previous_state": last["state"] if last else None,
        "state": job.state, "reason_code": job.reason_code, "attempt": job.attempts,
        "transition_reason_code": detail.get("reason_code", job.reason_code),
        "elapsed_since_submission_ms": max(0, int((now - job.created_at).total_seconds() * 1000)),
        "result_sha256": None, "model_sha256": None, "findings": [],
    }
    if admission is not None and "worker" in spec:
        worker = spec["worker"]
        decision.update(worker_scope_sha256=digest(worker), worker_id=worker["worker_id"], parent_job_id=worker["parent_job_id"])
    elif last and "worker_scope_sha256" in last:
        decision.update({key: last[key] for key in ("worker_scope_sha256", "worker_id", "parent_job_id")})
        if kind == "started":
            if last.get("worker_expires_at", job.expires_at.isoformat()) != job.expires_at.isoformat():
                raise JournalUnavailable("A recovered worker cannot extend its reserved deadline.")
            decision["worker_expires_at"] = job.expires_at.isoformat()
        elif "worker_expires_at" in last:
            decision["worker_expires_at"] = last["worker_expires_at"]
        preceding = {"fitting": "started", "result_prepared": "fitting", "succeeded": "result_prepared"}
        if kind in preceding and last["event_type"] != preceding[kind]:
            raise JournalUnavailable("The worker checkpoint differs from its recorded predecessor.")
        if kind == "result_prepared":
            decision["prepared_result_sha256"] = detail["prepared_result_sha256"]
        if kind == "succeeded" and last["prepared_result_sha256"] != job.result_sha256:
            raise JournalUnavailable("The published result differs from the prepared result.")
    if "mission_control_id" in detail:
        decision["mission_control_id"] = detail["mission_control_id"]
    effective = live_grant["decision_context"] if live_grant else admission
    if effective:
        if effective["approval_sha256"] != context["approval_sha256"]:
            raise JournalUnavailable("The live approval differs from the submitted authority.")
        decision.update(supervision_event_id=effective["supervision_event_id"],
                        supervision_event_sha256=effective["supervision_event_sha256"],
                        grant_event_operation=effective["grant_event_operation"])
    if kind == "succeeded":
        decision["result_sha256"] = job.result_sha256
        if isinstance(job.result, dict) and isinstance(job.result.get("model_json"), str):
            decision["model_sha256"] = sha256(job.result["model_json"].encode()).hexdigest()
            decision["findings"] = ["native_development_candidate_published"]
            decision["selected_max_depth"] = job.result["selected_max_depth"]
    if "intervention_id" in detail:
        decision.update(intervention_id=detail["intervention_id"], intervention_sha256=detail["intervention_sha256"])
    return {**detail, "decision": decision, "decision_sha256": digest(decision)}
