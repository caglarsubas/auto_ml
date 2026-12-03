"""Owned Linux signal proof; publication/storage are synthetic seams only."""
import contextlib
import io
import json
import os
import signal
import sys
import uuid
from unittest.mock import patch

import django
django.setup()
from django.conf import settings
from django.db import connection
settings.DECLARAI_JOBS_ENABLED = True
settings.CELERY_BROKER_URL = 'redis://127.0.0.1:9/15'
from execution_jobs import mission_execution, service
from execution_jobs.management.commands.dispatch_jobs import Command
from execution_jobs.tasks import run_native_job

original = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
selected = getattr(signal, sys.argv[1] if len(sys.argv) > 1 else 'SIGTERM')
identifiers = [uuid.UUID(int=i) for i in range(1,4)]
mode = sys.argv[2] if len(sys.argv) > 2 else "manual"
assert mode in {"manual", "mission_publish", "mission_review"}
governed = mode != "manual"
binding = {key: key for key in mission_execution.BINDING_FIELDS}
sent, scheduled, held = [], [], []

@contextlib.contextmanager
def locked(*, write=False):
    held.append(write)
    try:
        yield
    finally:
        held.pop()

def control_state(project_id, authority):
    assert governed and held == [True] and project_id == 1 and authority == binding
    if mode == "mission_review":
        os.kill(os.getpid(), selected)
    return "active"


def publish(*, args, retry):
    assert retry is False and held == ([True] if governed else [])
    sent.extend(args)
    if len(sent) == 1:
        os.kill(os.getpid(), selected)

def schedule(**kwargs):
    scheduled.append(kwargs)

with (patch.object(service, 'reconcile', return_value=identifiers),
      patch.object(service, 'locked', side_effect=locked),
      patch.object(mission_execution, 'jobs_with_enrollment') as enrollment,
      patch.object(mission_execution, 'control_state', side_effect=control_state) as authority,
      patch.object(connection, 'ensure_connection', side_effect=AssertionError('Unexpected database access')),
      patch.object(service.NativeJob.objects, 'filter') as manager,
      patch.object(run_native_job, 'apply_async', side_effect=publish),
      patch('execution_jobs.management.commands.dispatch_jobs.close_old_connections')):
    enrollment.return_value.filter.return_value.filter.return_value.exists.return_value = governed
    manager.return_value.values.return_value.first.return_value = {
        "project_id": 1, "specification__mission_authority": binding,
    }
    manager.return_value.update.side_effect = schedule
    out = io.StringIO()
    Command(stdout=out).handle(once=False)
assert enrollment.call_count == 1 and authority.call_count == int(governed) and not held
assert all(item == {'next_dispatch'} for item in (set(row) for row in scheduled))
print(json.dumps({'pid':os.getpid(),'signal':selected.name,'published':len(sent),
                  'finalized':len(scheduled),'ids':sent,'handlers_restored':all(signal.getsignal(s) is h for s,h in original.items()),'actual_broker_or_database_used':False}))
