"""Project-bound decision replay and attributed corrections."""
from rest_framework.response import Response

from access_control import mission_corrections
from access_control.mission_views import _ContractView


class MissionHistoryView(_ContractView):
    def get(self, request, project_id, version_id):
        from access_control.mission_history import page

        params = request.query_params
        if set(params) - {"project_id", "cursor", "limit"} or any(len(params.getlist(k)) != 1 for k in params):
            raise ValueError("Use a single cursor and page size for decision history.")
        raw = params.get("limit", "20")
        if not raw.isascii() or not raw.isdecimal() or not 1 <= len(raw) <= 2 or raw.startswith("0"):
            raise ValueError("Choose a positive decision history page size.")
        return Response(page(request.user, project_id, version_id, cursor=params.get("cursor"), limit=int(raw)))

    def post(self, request, project_id, version_id):
        if set(request.query_params) - {"project_id"}:
            raise ValueError("Submit the displayed correction without navigation parameters.")
        event, replayed = mission_corrections.append(request.user, project_id, version_id, request.data)
        return Response({"event": event, "replayed": replayed}, status=200 if replayed else 201)
