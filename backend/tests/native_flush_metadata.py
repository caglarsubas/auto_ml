"""Batch Django's two default post-flush receivers on the disposable PostgreSQL workers."""
from contextlib import contextmanager
import os
from threading import get_ident
from unittest.mock import patch

import django
import pytest
from django.apps import apps
from django.contrib.auth.management import create_permissions
from django.contrib.contenttypes.management import create_contenttypes
from django.core.management import sql
from django.core.management.commands import flush
from django.db import connections, router, transaction
from django.db.models.signals import post_init, post_migrate, pre_init
from django.test import testcases


OPTIONS = {"verbosity": 0, "interactive": False, "database": "default",
           "reset_sequences": False, "allow_cascade": False, "inhibit_post_migrate": False}
SCRATCH_ROLE = "declarai_fixture_tests"


def metadata_shape():
    """Use stock dispatch whenever an app, model, permission or signal can change its effects."""
    from django.contrib.auth.models import Permission
    from django.contrib.contenttypes.models import ContentType

    if django.VERSION[:2] != (5, 2) or router.routers:
        return None
    if any(signal.has_listeners(model) for model in (ContentType, Permission) for signal in (pre_init, post_init)):
        return None
    shape = []
    for app in apps.get_app_configs():
        if app.models_module is None:
            continue
        sync, asynchronous = post_migrate._live_receivers(app)
        if asynchronous or sync != [create_permissions, create_contenttypes]:
            return None
        shape.append((app, app.label))
        for model in app.get_models():
            meta = model._meta
            shape.append((model, meta.model_name, meta.verbose_name_raw, tuple(meta.default_permissions),
                          tuple((code, str(name)) for code, name in meta.permissions)))
    return tuple(shape)


def ordered_metadata(cursor):
    cursor.execute("SELECT app_label, model FROM django_content_type ORDER BY id")
    types = tuple(cursor.fetchall())
    cursor.execute("SELECT c.app_label, c.model, p.codename, p.name FROM auth_permission p "
                   "JOIN django_content_type c ON p.content_type_id = c.id ORDER BY p.id")
    return types, tuple(cursor.fetchall())


class WorkerFlushMetadata:
    """The baseline contains ordered permission names only. Every flush allocates fresh IDs."""
    def __init__(self, worker):
        if worker not in {"gw0", "gw1"}:
            raise ValueError("Expected a disposable qualification worker.")
        self.database = "test_" + SCRATCH_ROLE + "_" + worker
        self.reference = None
        self.batches = 0

    def emit(self, verbosity, interactive, db):
        from django.contrib.contenttypes.models import ContentType

        original = sql.emit_post_migrate_signal
        connection = connections[db]
        if (db != "default" or verbosity or interactive or connection.vendor != "postgresql"
                or connection.settings_dict["NAME"] != self.database or not connection.get_autocommit()
                or connection.settings_dict["USER"] != SCRATCH_ROLE or connection.connection.info.dbname != self.database):
            return original(verbosity, interactive, db)
        shape = metadata_shape()
        if shape is None or self.reference is not None and self.reference[0] != shape:
            return original(verbosity, interactive, db)

        with connection.cursor() as cursor:
            # The live role and database must agree with the worker's declaration.
            # Custom database behavior goes through the ordinary per-app receivers.
            cursor.execute("""
                SELECT current_database(), current_user, current_schema(),
                    EXISTS (SELECT FROM django_content_type) OR EXISTS (SELECT FROM auth_permission),
                    EXISTS (SELECT FROM pg_class WHERE oid IN ('auth_permission'::regclass, 'django_content_type'::regclass)
                            AND (relhasrules OR relrowsecurity)),
                    EXISTS (SELECT FROM pg_trigger WHERE tgrelid IN ('auth_permission'::regclass, 'django_content_type'::regclass)
                            AND NOT tgisinternal),
                    EXISTS (SELECT FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid())
            """)
            database, role, schema, nonempty, custom_rules, custom_triggers, other_session = cursor.fetchone()
        if (database != self.database or role != SCRATCH_ROLE or schema != "public"
                or nonempty or custom_rules or custom_triggers or other_session):
            return original(verbosity, interactive, db)
        if self.reference is None:
            original(verbosity, interactive, db)
            with connection.cursor() as cursor:
                types, permissions = ordered_metadata(cursor)
            if types and permissions:
                self.reference = shape, types, permissions
            return

        _, types, permissions = self.reference
        # Preserve Django's insertion order in each sequence. Bind permissions to
        # newly generated content-type IDs by natural key, never by a cached ID.
        with transaction.atomic(using=db), connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO django_content_type(app_label, model)
                SELECT app, model FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY
                    AS t(app, model, pos) ORDER BY pos
            """, tuple(map(list, zip(*types))))
            if cursor.rowcount != len(types):
                raise RuntimeError("Incomplete post-flush content types.")
            cursor.execute("""
                INSERT INTO auth_permission(content_type_id, codename, name)
                SELECT c.id, p.code, p.name FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[])
                    WITH ORDINALITY AS p(app, model, code, name, pos)
                JOIN django_content_type c ON c.app_label=p.app AND c.model=p.model ORDER BY p.pos
            """, tuple(map(list, zip(*permissions))))
            if cursor.rowcount != len(permissions):
                raise RuntimeError("Incomplete post-flush permissions.")
        ContentType.objects.clear_cache()
        self.batches += 1

    @contextmanager
    def teardown(self):
        stock_teardown = testcases.TransactionTestCase._fixture_teardown
        thread = get_ident()

        def teardown_case(case):
            stock_command = testcases.call_command
            stock_emit = flush.emit_post_migrate_signal

            def emit(*args, **kwargs):
                if get_ident() == thread and not kwargs:
                    return self.emit(*args)
                return stock_emit(*args, **kwargs)

            def dispatch(name, *args, **options):
                if (get_ident() == thread and name == "flush" and not args and options == OPTIONS
                        and stock_emit is sql.emit_post_migrate_signal):
                    with patch.object(flush, "emit_post_migrate_signal", emit):
                        return stock_command(name, **options)
                return stock_command(name, *args, **options)

            with patch.object(testcases, "call_command", dispatch):
                return stock_teardown(case)

        # Only Django's individual fixture teardown is eligible. Explicit
        # management commands, migrations and unrelated threads use Django.
        with patch.object(testcases.TransactionTestCase, "_fixture_teardown", teardown_case):
            yield

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_teardown(self, item):
        with self.teardown():
            return (yield)

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self, session):
        identity = getattr(session.config, "_postgresql_identity", None)
        if identity is not None:
            identity["batched_metadata_flushes"] = self.batches


def pytest_configure(config):
    worker = getattr(config, "workerinput", {}).get("workerid")
    if worker and os.environ.get("DECLARAI_TEST_INSTALLATION") == "1":
        config.pluginmanager.register(WorkerFlushMetadata(worker), "scratch-post-flush-metadata")
