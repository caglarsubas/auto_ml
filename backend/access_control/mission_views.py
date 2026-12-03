"""Read or publish scoped D18 declarations and immutable contract receipts."""
from django.db import DatabaseError
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from access_control import mission_grants, mission_records as records, projects
from access_control.models import MissionContractVersion
from execution_jobs.service import JobConflict


class _ContractView(APIView):
    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response

    def handle_exception(self, exc):
        if isinstance(exc, records.ContractConflict):
            return Response({"error": str(exc), "error_code": "mission_contract_conflict"}, status=409)
        if isinstance(exc, JobConflict):
            return Response({"error": "The development input could not be admitted.", "error_code": exc.code}, status=409)
        if isinstance(exc, projects.ProjectDenied):
            exc = PermissionDenied({"error": str(exc), "error_code": exc.code})
        elif isinstance(exc, MissionContractVersion.DoesNotExist):
            exc = NotFound("Contract version unavailable in this project.")
        elif isinstance(exc, ValueError):
            return Response({"error": str(exc), "error_code": "mission_contract_invalid"}, status=400)
        elif isinstance(exc, DatabaseError):
            from access_control.project_http import AuthorityUnavailable
            exc = AuthorityUnavailable()
        return super().handle_exception(exc)


class MissionContractListView(_ContractView):
    def get(self, request, project_id):
        return Response(records.inspect_project(request.user, project_id))

    def post(self, request, project_id):
        receipt, replayed = records.publish_project(request.user, project_id, request.data)
        return Response({**receipt, "replayed": replayed}, status=200 if replayed else 201)


class MissionContractDetailView(_ContractView):
    def get(self, request, project_id, version_id):
        return Response(records.inspect_version(request.user, project_id, version_id))


class MissionGrantListView(_ContractView):
    def get(self, request, project_id, version_id):
        cursors = request.query_params.getlist("before")
        if len(cursors) > 1:
            raise ValueError("Supply one grant navigation cursor.")
        return Response(mission_grants.directory(request.user, project_id, version_id, before=cursors[0] if cursors else None))

    def post(self, request, project_id, version_id):
        state, replayed = mission_grants.command(request.user, project_id, version_id, request.data)
        return Response({**state, "replayed": replayed}, status=200 if replayed else 201)


class MissionExecutionView(_ContractView):
    def _parameters(self, request):
        if set(request.query_params) - {"project_id"} or len(request.query_params.getlist("project_id")) > 1:
            raise ValueError("Use the displayed mission execution URL.")

    def get(self, request, project_id, version_id):
        from access_control.mission_operations import execution

        self._parameters(request)
        return Response(execution(request.user, project_id, version_id))

    def post(self, request, project_id, version_id):
        from access_control.mission_operations import execution

        self._parameters(request)
        response = execution(request.user, project_id, version_id, request.data)
        return Response(response, status=200 if response["replayed"] else 201)
