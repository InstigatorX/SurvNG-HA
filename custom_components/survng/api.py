"""Asynchronous client for the SurvNG HTTP API."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

from aiohttp import (
    ClientConnectorCertificateError,
    ClientConnectorSSLError,
    ClientError,
    ClientResponse,
    ClientSession,
    ClientTimeout,
)

from .event_stream import decode_events
from .models import CameraStatus, Incident, ServerStatus, StreamSource, SurvNGPayloadError
from .urls import normalize_base_url

MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_IMAGE_BYTES = 24 * 1024 * 1024


class SurvNGError(Exception):
    """Base API client error."""


class SurvNGAuthError(SurvNGError):
    """Authentication or authorization failed."""


class SurvNGConnectionError(SurvNGError):
    """The server could not be reached."""


class SurvNGStreamEnded(SurvNGConnectionError):
    """The native SSE response ended without a transport exception."""


class SurvNGHTTPError(SurvNGError):
    """HTTP failure with a safe status code for diagnostics."""

    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"SurvNG returned HTTP {status}")


class SurvNGTLSError(SurvNGConnectionError):
    """TLS certificate validation failed while connecting to the server."""


class SurvNGUnavailableError(SurvNGError):
    """The requested camera resource is temporarily unavailable."""


class SurvNGApiClient:
    """Small, state-free API boundary using Home Assistant's shared session."""

    def __init__(self, session: ClientSession, base_url: str, token: str = "") -> None:
        self._session = session
        self.base_url = normalize_base_url(base_url)
        self._token = token.strip()
        self._timeout = ClientTimeout(total=15, connect=5)

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    def url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    @staticmethod
    async def _read_bounded(response: ClientResponse, limit: int) -> bytes:
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.content.iter_chunked(64 * 1024):
            size += len(chunk)
            if size > limit:
                raise SurvNGPayloadError("SurvNG response is too large")
            chunks.append(chunk)
        return b"".join(chunks)

    async def _response(self, method: str, path: str, **kwargs: Any) -> ClientResponse:
        request_timeout = kwargs.pop("timeout", self._timeout)
        try:
            response = await self._session.request(
                method, self.url(path), headers=self.headers,
                timeout=request_timeout, **kwargs,
            )
        except (ClientConnectorCertificateError, ClientConnectorSSLError) as error:
            raise SurvNGTLSError(
                "Unable to verify SurvNG's TLS certificate; check the certificate or disable TLS verification for a trusted private CA"
            ) from error
        except (ClientError, TimeoutError) as error:
            raise SurvNGConnectionError("Unable to connect to SurvNG") from error
        if response.status in {401, 403}:
            response.release()
            raise SurvNGAuthError("SurvNG rejected the API token or its scopes")
        if response.status == 503:
            response.release()
            raise SurvNGUnavailableError("SurvNG resource is temporarily unavailable")
        if response.status >= 400:
            status = response.status
            response.release()
            raise SurvNGHTTPError(status)
        return response

    async def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self._response(method, path, **kwargs)
        try:
            body = await self._read_bounded(response, MAX_JSON_BYTES)
            return json.loads(body)
        except (ClientError, TimeoutError) as error:
            raise SurvNGConnectionError("SurvNG response interrupted") from error
        except (ValueError, UnicodeDecodeError) as error:
            raise SurvNGPayloadError("SurvNG returned malformed JSON") from error
        finally:
            response.release()

    async def server_status(self) -> ServerStatus:
        return ServerStatus.from_payload(await self._json(
            "GET", "/api/system/status",
            timeout=ClientTimeout(total=5, connect=3),
        ))

    async def health(self) -> None:
        payload = await self._json("GET", "/api/health")
        if not isinstance(payload, dict) or payload.get("status") != "ok":
            raise SurvNGPayloadError("SurvNG health response is incompatible")

    async def cameras(self) -> list[CameraStatus]:
        payload = await self._json("GET", "/api/cameras")
        if not isinstance(payload, list):
            raise SurvNGPayloadError("camera inventory must be a list")
        return [CameraStatus.from_payload(item) for item in payload]

    async def camera_zones(self) -> dict[str, tuple[str, ...]]:
        return {camera: tuple(zones) for camera, zones in (await self.camera_zone_notifications()).items()}

    async def camera_zone_notifications(self) -> dict[str, dict[str, bool | None]]:
        zones, _enabled = await self.notification_settings()
        return zones

    async def notification_settings(self) -> tuple[dict[str, dict[str, bool | None]], bool | None]:
        payload = await self._json("GET", "/api/integrations/home-assistant")
        if not isinstance(payload, dict) or not isinstance(payload.get("cameras"), list):
            raise SurvNGPayloadError("integration metadata has no camera inventory")
        zones = {
            str(camera["id"]): {
                str(zone["name"]): zone.get("notifications_enabled")
                if isinstance(zone.get("notifications_enabled"), bool) else None
                for zone in camera.get("zones", [])
                if isinstance(zone, dict) and zone.get("enabled", True) and zone.get("name")
            }
            for camera in payload["cameras"]
            if isinstance(camera, dict) and camera.get("id")
        }

        settings = payload.get("incident_notifications")
        enabled = settings.get("enabled") if isinstance(settings, dict) else None
        return zones, enabled if isinstance(enabled, bool) else None

    async def recent_incidents(self, limit: int = 20) -> tuple[Incident, ...]:
        payload = await self._json(
            "GET", "/api/incidents/feed",
            params={"event_type": "object", "limit": max(1, min(limit, 100)), "offset": 0},
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise SurvNGPayloadError("incident feed has no items")
        return tuple(Incident.from_feed_item(item) for item in payload["items"])

    async def incident_events(self, cursor: str = ""):
        response = await self._response(
            "GET", "/api/events/stream",
            # state=1: camera and server state ride the same stream. Servers
            # without it ignore the parameter, and polling stays in charge.
            params={"incidents_only": "1", "state": "1", "doorbells": "1", "last_event_id": cursor},
            timeout=ClientTimeout(total=None, connect=5, sock_read=45),
        )
        try:
            if response.content_type != "text/event-stream":
                raise SurvNGPayloadError("SurvNG did not return an event stream")
            async for event in decode_events(response.content):
                yield event
        except (ClientError, TimeoutError) as error:
            raise SurvNGConnectionError("SurvNG event stream disconnected") from error
        finally:
            response.close()

    async def incident_snapshot(self, event_id: int) -> bytes:
        # snapshot.jpg serves the original evidence, which may be WebP despite
        # its URL suffix. The thumbnail endpoint always encodes JPEG for phones.
        response = await self._response(
            "GET", f"/api/events/{int(event_id)}/thumbnail.jpg",
            params={"width": 1280, "quality": 85},
        )
        try:
            body = await self._read_bounded(response, 10 * 1024 * 1024)
            if not body.startswith((b"\xff\xd8", b"\x89PNG\r\n\x1a\n")):
                raise SurvNGPayloadError("SurvNG incident snapshot is not JPEG or PNG")
            return body
        finally:
            response.release()

    async def snapshot(self, camera_id: str, source: str = "live") -> bytes:
        response = await self._response(
            "GET", f"/api/cameras/{quote(camera_id, safe='')}/snapshot.jpg",
            params={"source": source},
        )
        try:
            body = await self._read_bounded(response, MAX_IMAGE_BYTES)
            if not body:
                raise SurvNGPayloadError("SurvNG returned an empty snapshot")
            return body
        finally:
            response.release()

    async def stream_source(self, camera_id: str, source: str = "live") -> StreamSource:
        payload = await self._json(
            "GET", f"/api/cameras/{quote(camera_id, safe='')}/stream-source",
            params={"source": source},
        )
        descriptor = StreamSource.from_payload(payload)
        stream = urlsplit(descriptor.url)
        api = urlsplit(self.base_url)
        if (
            stream.hostname
            and stream.port
            and api.hostname
            and stream.hostname != api.hostname
            and not await self._rtsp_endpoint_reachable(stream.hostname, stream.port)
            and await self._rtsp_endpoint_reachable(api.hostname, stream.port)
        ):
            host = f"[{api.hostname}]" if ":" in api.hostname else api.hostname
            authority = f"{host}:{stream.port}" if stream.port else host
            descriptor = StreamSource(
                url=urlunsplit((stream.scheme, authority, stream.path, "", "")),
                transport=descriptor.transport,
                source=descriptor.source,
            )
        return descriptor

    @staticmethod
    async def _rtsp_endpoint_reachable(host: str, port: int) -> bool:
        writer = None
        try:
            _reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port),
                timeout=0.75,
            )
            return True
        except (OSError, TimeoutError):
            return False
        finally:
            if writer is not None:
                writer.close()
                await writer.wait_closed()

    async def set_zone_notifications(self, camera_id: str, zone: str, enabled: bool) -> None:
        await self._json("PUT", f"/api/cameras/{quote(camera_id, safe='')}/zone-notifications",
                         json={"zone": zone, "enabled": enabled})

    async def set_camera_power(self, camera_id: str, enabled: bool) -> None:
        action = "start" if enabled else "stop"
        await self._json("POST", f"/api/cameras/{quote(camera_id, safe='')}/camera/{action}")

    async def set_recording(self, camera_id: str, enabled: bool) -> None:
        await self._json("PUT", f"/api/cameras/{quote(camera_id, safe='')}/recording", json={"enabled": enabled})

    async def set_detection(self, camera_id: str, enabled: bool) -> None:
        await self._json("PUT", f"/api/cameras/{quote(camera_id, safe='')}/detection", json={"enabled": enabled})

    async def set_incident_notifications(self, camera_id: str, enabled: bool) -> None:
        await self._json("PUT", f"/api/cameras/{quote(camera_id, safe='')}/incident-notifications", json={"enabled": enabled})

    async def set_global_incident_notifications(self, enabled: bool) -> None:
        await self._json("PUT", "/api/incident-notifications", json={"enabled": enabled})
