"""Chronological, bounded replay of the authoritative mission and native job streams."""
from datetime import datetime
from heapq import merge
import uuid

from django.core import signing
from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Exists, OuterRef, Q, Subquery
from django.utils import timezone

from access_control import mission_records as records, projects
from access_control.mission_history_evidence import CONFLICT, Projection, require
from access_control.models import MissionContractVersion, ProjectAuthorityEvent
from deployment.reviews import digest
from execution_jobs import service
from execution_jobs.models import JobEvent, NativeJob

MAX_PAGE = 50
SALT = "declarai.mission-history.cursor.v1"


def _sources(project_id, mission):
    mid = mission["version_id"]
    authorities = ProjectAuthorityEvent.objects.filter(project_id=project_id).filter(
        Q(pk=mid) | Q(operation="mission_grant", missioncontractversion__receipt__mission_version_id=mid)
        | Q(operation="mission_grant", resource__decision__mission_version_id=mid)
        | Q(operation="mission_job_admission", resource__decision_context__mission_version_id=mid)
        | Q(operation="mission_history_correction", resource__mission_version_id=mid)
        | Q(operation="mission_control", resource__mission_version_id=mid)
        | Q(missioncontractversion__stream="control:" + mid)
    )
    enrolled_jobs = NativeJob.objects.filter(project_id=project_id, specification__mission_authority__mission_version_id=mid)
    # A damaged job may retain its enrollment after every associated job event is lost.
    # A timeline built solely by enumerating surviving events would hide that job.
    required = JobEvent.objects.filter(job_id=OuterRef("pk"), event_type="mission_reserved", revision=2,
                                       detail__mission_version_id=mid)
    require(not enrolled_jobs.filter(~Exists(required)).exists())
    enrollments = JobEvent.objects.filter(job__project_id=project_id).filter(
        Q(event_type="mission_reserved", detail__mission_version_id=mid)
        | Q(event_type="submitted", detail__decision_context__mission_version_id=mid))
    jobs = JobEvent.objects.filter(job__project_id=project_id).filter(
        Q(job_id__in=Subquery(enrolled_jobs.order_by().values("pk"))) |
        Q(job_id__in=Subquery(enrollments.order_by().values("job_id"))))
    return ((authorities, "recorded_at"), (jobs, "created_at"))


def _after(stamp, rank, position):
    time, previous_rank, last_id = position
    later = Q(**{f"{stamp}__gt": time})
    if rank > previous_rank:
        return later | Q(**{stamp: time})
    if rank == previous_rank:
        return later | Q(**{stamp: time, "pk__gt": last_id})
    return later


def _encode_position(key):
    return [key[0].isoformat(), key[1], str(key[2])]


def _decode_position(value):
    when, rank, identifier = value
    t = datetime.fromisoformat(when)
    if timezone.is_naive(t) or type(rank) is not int or rank not in (0, 1):
        raise ValueError
    return t, rank, uuid.UUID(identifier)


def _count_through(sources, position):
    return sum(rows.exclude(_after(stamp, rank, position)).count()
               for rank, (rows, stamp) in enumerate(sources))


def _read_cursor(cursor, binding):
    if not isinstance(cursor, str) or not 1 <= len(cursor) <= 1024:
        raise ValueError("Use the cursor from this mission history.")
    try:
        data = signing.Signer(salt=SALT).unsign_object(cursor)
        if data["scope"] != binding:
            raise ValueError
        return _decode_position(data["after"]), data["seen"], _decode_position(data["until"]), data["total"]
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        raise ValueError("Use the cursor from this mission history.") from None


def _high_water(sources):
    latest = []
    for rank, (rows, stamp) in enumerate(sources):
        key = rows.order_by("-" + stamp, "-pk").values_list(stamp, "pk").first()
        if key:
            latest.append((key[0], rank, key[1]))
    require(latest)
    return max(latest)


def _page_keys(sources, after, until, limit):
    streams = []
    for rank, (rows, stamp) in enumerate(sources):
        rows = rows.exclude(_after(stamp, rank, until))
        if after:
            rows = rows.filter(_after(stamp, rank, after))
        keys = rows.order_by(stamp, "pk").values_list(stamp, "pk")[:limit]
        streams.append([(when, rank, key) for when, key in keys])
    return list(merge(*streams))[:limit]


def _project(projection, sources, keys):
    # All sources and all lookups stay within one authorization and queue lock.
    grouped = [[key for _, source, key in keys if source == rank] for rank in (0, 1)]
    authorities = {event.pk: event for event in sources[0][0].filter(pk__in=grouped[0]).select_related("missioncontractversion")}
    jobs = dict(sources[1][0].filter(pk__in=grouped[1]).values_list("pk", "job_id"))
    try:
        return [projection.authority_row(authorities[key]) if rank == 0 else projection.job_row(jobs[key], key)
                for _, rank, key in keys]
    except records.ContractConflict:
        raise
    except (KeyError, IndexError, TypeError, AttributeError, ObjectDoesNotExist, ValueError):
        raise records.ContractConflict(CONFLICT) from None


def _resolve(projection, sources, event_id):
    try:
        source, identifier = event_id.split(":")
        rank = ("authority", "job").index(source)
        key = uuid.UUID(identifier)
        if str(key) != identifier:
            raise ValueError
    except (AttributeError, ValueError):
        raise ValueError("Choose an event from this mission history.") from None
    if not sources[rank][0].filter(pk=key).exists():
        raise MissionContractVersion.DoesNotExist()
    return _project(projection, sources, [(None, rank, key)])[0]


def _verify_correction_links(projection, sources, events):
    # A correction can annotate another correction. Check the exact referenced
    # rows one hop at a time; each correction is independently checked on replay.
    known = {event["event_id"]: event for event in events}
    for event in events:
        if event["kind"] != "correction":
            continue
        details = event["details"]
        for id_key, sha_key in (("target_event_id", "target_sha256"), ("evidence_event_id", "evidence_sha256")):
            key = details[id_key]
            if key is None:
                continue
            if key not in known:
                try:
                    known[key] = _resolve(projection, sources, key)
                except MissionContractVersion.DoesNotExist:
                    raise records.ContractConflict("The correction's referenced evidence is unavailable.") from None
            require(known[key]["event_sha256"] == details[sha_key])


def resolve_event(project_id, mission_receipt, event_id):
    """Resolve an exact target under the correction caller's locked project and dataset scope."""
    sources = _sources(project_id, mission_receipt)
    projection = Projection(project_id, mission_receipt)
    event = _resolve(projection, sources, event_id)
    _verify_correction_links(projection, sources, [event])
    return event


def page(actor, project_id, mission_id, *, cursor=None, limit=20):
    from access_control.mission_corrections import can_correct

    if type(limit) is not int or not 1 <= limit <= MAX_PAGE:
        raise ValueError("Choose between 1 and 50 history events per page.")
    scope = projects.membership(actor.pk, project_id)
    with service.locked():
        records._lock_actor_scope(actor, project_id, "read", scope)
        row = records._rows(records.MISSION, project_id).get(pk=mission_id)
        mission = records._read(row)
        dataset = projects.dataset_authority(actor.pk, mission["dataset_id"])
        if dataset["project_id"] != str(project_id):
            raise projects.ProjectDenied()
        binding = digest({"membership": scope["membership_revision"], "project": str(project_id),
                          "actor": actor.pk, "dataset_binding": dataset["binding_revision"], "mission": str(mission_id),
                          "receipt": mission["receipt_sha256"]})
        sources = _sources(project_id, mission)
        after = until = None
        seen = total = 0
        if cursor is not None:
            after, seen, until, total = _read_cursor(cursor, binding)
            # Normal appends fall after the snapshot. On a backdated insert (including a
            # timestamp tie), refuse a gap or duplicate rather than advancing this cursor.
            if _count_through(sources, after) != seen or (after != until and _count_through(sources, until) != total):
                raise records.ContractConflict("The recorded history changed before this cursor. Replay from the first page.")
        if after == until:
            until = _high_water(sources)
            total = _count_through(sources, until)
        keys = _page_keys(sources, after, until, limit)
        try:
            projection = Projection(project_id, mission)
            events = _project(projection, sources, keys)
            _verify_correction_links(projection, sources, events)
        except (KeyError, TypeError, AttributeError):
            raise records.ContractConflict(CONFLICT) from None
        if keys:
            seen += len(keys)
            cursor = signing.Signer(salt=SALT).sign_object({
                "scope": binding, "after": _encode_position(keys[-1]), "seen": seen,
                "until": _encode_position(until), "total": total})
        require(seen == total or keys)
        records._lock_actor_scope(actor, project_id, "read", scope)
        projects.recheck(dataset)
        return {"mission_version_id": str(mission_id), "events": events, "next_cursor": cursor,
                "has_more": seen < total, "can_correct": can_correct(scope, mission)}
