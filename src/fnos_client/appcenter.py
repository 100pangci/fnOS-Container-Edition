# SPDX-License-Identifier: MPL-2.0
"""Application Center REST client (stdlib only).

The Application Center is a Go service behind nginx at ``/app-center``.  It
accepts the normal login token as ``fnos-token``; no separate token exchange is
involved.  The payload shapes below were verified against fnOS 1.2.1000:

* volumes are read from ``com.trim.sysinfo.getAllVolsInfo`` and an index (for
  example ``1`` for ``/vol1``) is what the install request calls a volume ID;
* install parameters live in ``systemParameters``; placing ``volumeID`` at the
  top level is silently ignored and fails later with ``10208``;
* the data volume field is spelled ``dataVolumeId`` (lowercase ``d``);
* ``install_type=root`` apps use ``installVolumeID=0`` (system partition) and
  are installed under ``/usr/local/apps``;
* a successful install task reports status ``5``; ``3`` is a failure.

Nothing here bypasses authentication, licensing or package verification; the
caller must already hold a valid login token.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional


class AppCenterError(Exception):
    """Raised for HTTP failures or non-zero Application Center result codes."""

    def __init__(self, message: str, *, code: Optional[int] = None,
                 status: Optional[int] = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class AppCenterClient:
    """Minimal Application Center REST client bound to one login token."""

    def __init__(self, token: str, base_url: str = "http://127.0.0.1:5666",
                 timeout: float = 60.0) -> None:
        if not token:
            raise ValueError("token must not be empty")
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    # -- plumbing ---------------------------------------------------------
    def _request(self, method: str, path: str,
                 body: Optional[dict] = None) -> Any:
        url = self.base_url + path
        data = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode()
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Cookie", "fnos-token=" + self.token)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            status = exc.code
            try:
                parsed = json.loads(raw)
            except ValueError:
                raise AppCenterError(f"HTTP {status}: {raw[:200]}", status=status) from exc
            raise AppCenterError(
                parsed.get("msg") or f"HTTP {status}",
                code=parsed.get("code"), status=status,
            ) from exc
        except urllib.error.URLError as exc:
            raise AppCenterError(f"request failed: {exc.reason}") from exc

        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise AppCenterError(f"non-JSON response (HTTP {status})", status=status) from exc
        code = parsed.get("code")
        if code not in (0, None):
            raise AppCenterError(parsed.get("msg") or f"result code {code}",
                                 code=code, status=status)
        return parsed.get("data")

    # -- read -------------------------------------------------------------
    def list_apps(self, page: int = 1, limit: int = 200) -> dict:
        query = urllib.parse.urlencode({"page": page, "limit": limit})
        return self._request("GET", "/app-center/v1/app/list?" + query)

    def installed(self) -> dict:
        return self._request("GET", "/app-center/v1/app/installed")

    def installed_base_info(self) -> list:
        return self._request("GET", "/app-center/v1/app/installed/base-info")

    def install_info(self, app_name: str, version: str,
                     package_type: str = "cloud") -> dict:
        query = urllib.parse.urlencode({
            "appName": app_name, "version": version,
            "packageType": package_type,
        })
        return self._request("GET", "/app-center/v1/install/info?" + query)

    def install_status(self, task_id: str) -> dict:
        return self._request("POST", "/app-center/v1/install/status",
                             {"taskId": task_id})

    # -- volume selection -------------------------------------------------
    def remember_volume(self, volume_id: int) -> None:
        self._request("POST", "/app-center/v1/common/remember-volume",
                      {"volumeID": volume_id})

    def last_used_volume(self) -> dict:
        return self._request("GET", "/app-center/v1/common/remember-volume")

    # -- downloads --------------------------------------------------------
    def download(self, app_name: str, version: str, source_id: str, *,
                 volume_id: int = 1, package_source_type: str = "cloud") -> str:
        """Create a download task and return its ``downloadTaskId``."""
        data = self._request("POST", "/app-center/v1/download/task", {
            "packageSourceType": package_source_type,
            "appName": app_name,
            "sourceID": source_id,
            "version": version,
            "volumeID": volume_id,
        })
        return data["downloadTaskId"]

    def download_status(self, download_task_id: str) -> dict:
        query = urllib.parse.urlencode({"downloadTaskId": download_task_id})
        return self._request("GET", "/app-center/v1/download/status?" + query)

    def cancel_download(self, download_task_id: str) -> Any:
        return self._request("POST", "/app-center/v1/download/cancel",
                             {"downloadTaskId": download_task_id})

    # -- actions ----------------------------------------------------------
    def install(self, app_name: str, version: str, *,
                install_volume_id: int = 0, data_volume_id: int = 0,
                package_type: str = "cloud", immediate_start: bool = True,
                agreed_to_protocol: bool = True,
                api_scope: Optional[dict] = None,
                custom_parameters: Optional[list] = None) -> dict:
        """Start an install task; returns ``{"taskId": ...}``.

        ``install_volume_id=0`` is the system partition and is the correct
        choice for ``install_type=root`` packages.  Other packages take the
        index reported by the fan-out volume list; ``data_volume_id`` selects
        where mutable data is kept.
        """
        body = {
            "appName": app_name,
            "version": version,
            "packageType": package_type,
            "systemParameters": {
                "agreedToProtocol": agreed_to_protocol,
                "installVolumeID": install_volume_id,
                "dataVolumeId": data_volume_id,
                "immediateStart": immediate_start,
                "apiScope": api_scope if api_scope is not None else {},
            },
            "customParameters": custom_parameters if custom_parameters is not None else [],
        }
        return self._request("POST", "/app-center/v1/install/task", body)

    def start_app(self, app_name: str, *, ignore_dependencies: bool = True) -> Any:
        return self._request("POST", "/app-center/v1/start/start",
                             {"appName": app_name,
                              "ignoreDependencies": ignore_dependencies})

    def stop_app(self, app_name: str, *, ignore_dependencies: bool = True) -> Any:
        return self._request("POST", "/app-center/v1/stop/start",
                             {"appName": app_name,
                              "ignoreDependencies": ignore_dependencies})

    def uninstall(self, app_name: str, *, custom_parameters: Optional[list] = None) -> Any:
        return self._request("POST", "/app-center/v1/uninstall/start",
                             {"appName": app_name,
                              "customParameters": custom_parameters or []})


__all__ = ["AppCenterClient", "AppCenterError"]