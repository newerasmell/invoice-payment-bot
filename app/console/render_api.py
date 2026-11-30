"""Minimal client for the Render public API (https://api-docs.render.com, v1).

Only what the console needs: list workspaces, create a web service with a disk, add a custom
domain, read a service, suspend / resume. The API key is ours (Admin → Console), never a
customer's, and is never logged.
"""

from typing import Any

import httpx

BASE_URL = "https://api.render.com/v1"


class RenderError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"Render API {status}: {message}")
        self.status, self.message = status, message


class RenderClient:
    def __init__(
        self,
        api_key: str,
        base_url: str = BASE_URL,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            timeout=30,
            transport=transport,
        )

    async def __aenter__(self) -> "RenderClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._client.aclose()

    async def _call(self, method: str, path: str, json: Any = None) -> Any:  # noqa: ANN401
        try:
            r = await self._client.request(method, path, json=json)
        except httpx.HTTPError as e:
            raise RenderError(0, f"could not reach Render ({type(e).__name__})") from e
        if r.status_code >= 400:
            try:
                msg = r.json().get("message") or r.text
            except ValueError:
                msg = r.text
            raise RenderError(r.status_code, str(msg)[:300])
        if r.status_code == 204 or not r.content:
            return None
        try:
            return r.json()
        except ValueError:
            return None

    async def owners(self) -> list[dict[str, Any]]:
        rows = await self._call("GET", "/owners?limit=100") or []
        return [row["owner"] for row in rows if isinstance(row, dict) and "owner" in row]

    async def create_web_service(
        self,
        *,
        owner_id: str,
        name: str,
        repo: str,
        branch: str,
        region: str,
        plan: str,
        env: dict[str, str],
        generated: list[str],
        build_command: str,
        start_command: str,
        disk_gb: int = 1,
    ) -> dict[str, Any]:
        body = {
            "type": "web_service",
            "name": name,
            "ownerId": owner_id,
            "repo": repo,
            "branch": branch,
            "autoDeployTrigger": "commit",
            "envVars": [{"key": k, "value": v} for k, v in env.items()]
            + [{"key": k, "generateValue": True} for k in generated],
            "serviceDetails": {
                "runtime": "python",
                "plan": plan,
                "region": region,
                "numInstances": 1,
                "healthCheckPath": "/health",
                "envSpecificDetails": {
                    "buildCommand": build_command,
                    "startCommand": start_command,
                },
                "disk": {"name": "data", "mountPath": "/var/data", "sizeGB": disk_gb},
            },
        }
        data = await self._call("POST", "/services", body)
        return data.get("service", data) if isinstance(data, dict) else {}

    async def add_custom_domain(self, service_id: str, name: str) -> list[dict[str, Any]]:
        data = await self._call("POST", f"/services/{service_id}/custom-domains", {"name": name})
        return data if isinstance(data, list) else [data] if data else []

    async def service(self, service_id: str) -> dict[str, Any]:
        return await self._call("GET", f"/services/{service_id}") or {}

    async def suspend(self, service_id: str) -> None:
        await self._call("POST", f"/services/{service_id}/suspend")

    async def resume(self, service_id: str) -> None:
        await self._call("POST", f"/services/{service_id}/resume")
