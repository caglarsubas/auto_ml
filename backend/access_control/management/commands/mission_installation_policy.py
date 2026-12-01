"""Inspect or publish the installation's D18 policy through the operator boundary."""
import json
import uuid
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from access_control import mission_records as records


class Command(BaseCommand):
    help = "Inspect the D18 installation policy or publish an explicitly reviewed version."

    def add_arguments(self, parser):
        parser.add_argument("operation", choices=["show", "publish"])
        parser.add_argument("--request-id")
        parser.add_argument("--operator-label")
        parser.add_argument("--request-file", help="JSON object containing expected_installation and document.")

    def handle(self, *args, **options):
        try:
            if options["operation"] == "show":
                result = records.installation_head()
            else:
                with Path(options["request_file"]).open(encoding="utf-8") as handle:
                    data = json.load(handle)
                if not isinstance(data, dict) or set(data) != {"expected_installation", "document"}:
                    raise ValueError("Supply expected_installation and document.")
                receipt, replayed = records.publish_installation(
                    uuid.UUID(str(options["request_id"])), options["operator_label"],
                    data["expected_installation"], data["document"]
                )
                result = {**receipt, "replayed": replayed}
        except (OSError, TypeError, ValueError, DatabaseError) as exc:
            raise CommandError(f"Could not process the installation policy: {exc}") from exc
        self.stdout.write(json.dumps(result, allow_nan=False))
