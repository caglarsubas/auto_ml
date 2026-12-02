"""Full Django flush equivalence, including real identity and permission behavior."""
from unittest.mock import patch

import pytest
from django.apps import apps
from django.contrib.auth.models import Group, Permission, User
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import DatabaseError, connection
from django.db.migrations.recorder import MigrationRecorder
from django.db.models.signals import post_init, post_migrate
from django.test import TransactionTestCase

from tests.native_flush_metadata import OPTIONS, SCRATCH_ROLE, WorkerFlushMetadata, ordered_metadata

pytestmark = [pytest.mark.unit, pytest.mark.django_db(transaction=True)]


def observed():
    with connection.cursor() as cursor:
        metadata = ordered_metadata(cursor)
        cursor.execute("SELECT min(id), max(id) FROM django_content_type")
        types = cursor.fetchone()
        cursor.execute("SELECT min(id), max(id) FROM auth_permission")
        return metadata, types, cursor.fetchone()


@pytest.fixture
def scratch_worker(worker_id):
    worker = WorkerFlushMetadata(worker_id if worker_id in {"gw0", "gw1"} else "gw0")
    eligible = (connection.vendor == "postgresql" and connection.settings_dict["USER"] == SCRATCH_ROLE
                and connection.settings_dict["NAME"] == worker.database)
    if eligible:
        # A previous concurrency test may still own a connection. Keep that
        # legitimate stock fallback stable even if the other connection closes.
        with connection.cursor() as cursor:
            cursor.execute("SELECT EXISTS (SELECT FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid())")
            observed_elsewhere = cursor.fetchone()[0]
        if observed_elsewhere:
            observer = connection.copy()
            try:
                observer.ensure_connection()
                yield worker, False
            finally:
                observer.close()
            return
    yield worker, eligible


def test_full_flush_equivalence_and_stock_fallbacks(scratch_worker):
    worker, eligible = scratch_worker
    case = TransactionTestCase()
    history = MigrationRecorder(connection).applied_migrations()
    call_command("flush", **OPTIONS)  # Capture stock receiver ordering, including freshly allocated identities.
    baseline = observed()
    with worker.teardown():
        case._fixture_teardown()  # Learn from the normal Django receivers on an empty destination.
        old = observed()
        group = ContentType.objects.get_for_model(Group)
        permission = Permission.objects.get(content_type=group, codename="change_group")
        user = User.objects.create(username="flush-metadata-probe")
        user.user_permissions.add(permission)
        assert user.has_perm("auth.change_group") and not user.has_perm("auth.delete_group")

        case._fixture_teardown()
        new = observed()
        assert new[0] == old[0] == baseline[0] and not User.objects.exists()
        assert ContentType.objects.get_for_model(Group).pk > group.pk
        for before, after in zip(old[1:], new[1:]):
            assert after[0] == before[1] + 1 and before[1] - before[0] == after[1] - after[0]
        assert worker.batches == int(eligible)

        # Custom receivers must observe ordinary Django model construction and emission.
        calls = []
        def permissions_created(sender, **kwargs):
            calls.append(sender)
        post_migrate.connect(permissions_created, sender=apps.get_app_config("auth"))
        try:
            case._fixture_teardown()
        finally:
            post_migrate.disconnect(permissions_created, sender=apps.get_app_config("auth"))
        assert calls == [apps.get_app_config("auth")]
        calls.clear()
        post_init.connect(permissions_created, sender=Permission)
        try:
            case._fixture_teardown()
        finally:
            post_init.disconnect(permissions_created, sender=Permission)
        assert len(calls) == len(baseline[0][1])

        with patch.object(Group._meta, "permissions", [("flush_probe", "Custom flush permission")]):
            case._fixture_teardown()
            assert Permission.objects.filter(codename="flush_probe").exists()
        assert worker.batches == int(eligible)
        call_command("flush", **OPTIONS)  # An explicit command still invokes Django directly.
        assert observed()[0] == baseline[0]
        assert worker.batches == int(eligible)
        if eligible:
            observer = connection.copy()
            try:
                with observer.cursor() as cursor:
                    cursor.execute("SELECT current_database()")
                    assert cursor.fetchone()[0] == worker.database
                    case._fixture_teardown()  # Preserve stock visibility to a separate database session.
            finally:
                observer.close()
            assert worker.batches == 1
            worker.emit(0, False, "default")  # Nonempty destinations use ordinary receivers.
            assert observed()[0] == baseline[0] and worker.batches == 1

            def fail_permission_insert(execute, query, params, many, context):
                if query.lstrip().startswith("INSERT INTO auth_permission("):
                    raise DatabaseError("injected permission failure")
                return execute(query, params, many, context)

            with connection.execute_wrapper(fail_permission_insert), pytest.raises(DatabaseError, match="injected permission"):
                case._fixture_teardown()
            assert not ContentType.objects.exists() and not Permission.objects.exists() and worker.batches == 1
            case._fixture_teardown()
            assert observed()[0] == baseline[0] and worker.batches == 2
        assert set(MigrationRecorder(connection).applied_migrations()) == set(history)
