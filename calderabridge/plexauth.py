# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 Lewis Menzies (Music Duck / MusicD)
"""Linking the bridge to a Plex account, and keeping the rooms visible there.

Caldera headless is linked once with ``caldera-music --login``; this does the
same thing for the same reason.  A Plex player is found in one of two ways, and
they are not equivalent:

  GDM      A Plex-flavoured multicast search on the local network.  Desktop
           Plexamp and Plex Web can use it. Nothing leaves the LAN, and
           nothing needs an account.

  plex.tv  The player is registered to your Plex account, which then hands out
           the local address to reach it on.  Plexamp on iOS and Android uses
           account discovery on some client/platform paths. Other tested
           clients discover additional rooms without separate PIN linking.

When needed, linking puts each room's *identity* in your account, once.  Playback and control
still go straight to the bridge over the LAN afterwards, and audio never touches
plex.tv at all.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import aiohttp
from defusedxml import ElementTree as DET

from .config import BRIDGE_NAME, BRIDGE_VERSION, Config
from .security import limited_text

LOGGER = logging.getLogger(__name__)

PLEX_TV = "https://plex.tv"
IDENTITY_FILENAME = "plex.json"

PRODUCT = BRIDGE_NAME
PLATFORM = "Linux"
DEVICE_CLASS = "stb"

#: What the bridge claims each room can do.  "playback" and "timeline" are the
#: two that earn a place in a controller's cast list; "playqueues" is what makes
#: it offer a whole album rather than one track.
CAPABILITIES = "timeline,playback,playqueues,provider-playback"
PROVIDES = "client,player,pubsub-player"

#: plex.tv rejects a PIN that was claimed too long ago.  Plex shows the code for
#: fifteen minutes, so stop waiting a little before it would expire anyway.
LINK_TIMEOUT = 13 * 60
LINK_POLL_INTERVAL = 3.0


def device_id_from_xml(body: object, client_id: str) -> str | None:
    """The numeric id plex.tv gives a device when it registers it.

    ``PUT /devices/<id>`` needs this, and the registration response is where it
    is stated.
    """
    if not isinstance(body, str) or not body.strip().startswith("<"):
        return None
    try:
        root = DET.fromstring(body)
    except Exception:
        return None
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1] != "Device":
            continue
        if client_id and node.get("clientIdentifier") != client_id:
            continue
        found = node.get("id")
        if found:
            return str(found)
    return None


class PlexAuthError(Exception):
    """A plex.tv exchange failed in a way the caller should report."""


@dataclass
class LinkCode:
    """A claimed PIN, waiting for someone to type it into plex.tv/link."""

    id: str
    code: str
    expires_at: float

    @property
    def url(self) -> str:
        return "https://plex.tv/link"


class PlexIdentity:
    """Who the bridge says it is to plex.tv, kept across restarts.

    The client identifier has to survive a restart: it is what an account
    remembers a device by.  A fresh one each start would register a new device
    each start, and the account's device list would fill with duplicates that
    all claim to be the same room.
    """

    def __init__(self, config: Config, *, room_uid: str = "") -> None:
        self.config = config
        self.path = Path(config.config_dir) / IDENTITY_FILENAME
        self.client_id = str(uuid.uuid4())
        self._room_client = ""
        if room_uid:
            if room_uid not in config.sonos_devices:
                raise PlexAuthError("Room is not in the configured Sonos allowlist")
            self._room_client = config.machine_identifier(room_uid)
            self.client_id = self._room_client
            self.path = Path(config.config_dir) / "players" / f"{self.client_id}.json"
        self.token = "" if room_uid else config.plex_token
        self.username = ""
        self._token_from_env = bool(self.token)
        self._load()

    # -- storage --------------------------------------------------------
    def _load(self) -> None:
        if not self.path.exists():
            self.save()
            return
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            LOGGER.warning("Ignoring unreadable %s: %s", self.path, exc)
            return
        if self._room_client and saved.get("client_id") != self._room_client:
            raise PlexAuthError("Saved room identity does not match the configured player")
        self.client_id = saved.get("client_id") or self.client_id
        self.username = saved.get("username", "") or ""
        # An explicit PLEX_TOKEN is a deliberate act and outranks a stored one.
        if not self._token_from_env:
            self.token = saved.get("token", "") or ""

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "client_id": self.client_id,
            "token": self.token,
            "username": self.username,
        }
        self.path.parent.chmod(0o700)
        descriptor, temporary = tempfile.mkstemp(prefix=".plex-", dir=self.path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
            Path(temporary).replace(self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def forget(self) -> None:
        self.token = ""
        self.username = ""
        self.save()

    @property
    def linked(self) -> bool:
        return bool(self.token)

    # -- headers --------------------------------------------------------
    def headers(self, client_id: str = "", name: str = "") -> dict[str, str]:
        """The X-Plex-* header set identifying the bridge, or one room in it."""
        return {
            "X-Plex-Client-Identifier": client_id or self.client_id,
            "X-Plex-Product": PRODUCT,
            "X-Plex-Version": BRIDGE_VERSION,
            "X-Plex-Device": PRODUCT,
            "X-Plex-Device-Name": name or BRIDGE_NAME,
            "X-Plex-Platform": PLATFORM,
            "X-Plex-Platform-Version": BRIDGE_VERSION,
            "X-Plex-Model": "sonos",
            "X-Plex-Provides": PROVIDES,
            "Accept": "application/json",
        }


class PlexAccount:
    """The bridge's dealings with plex.tv: linking, and publishing addresses."""

    def __init__(
        self,
        identity: PlexIdentity,
        session: aiohttp.ClientSession,
        timeout: float = 20.0,
    ) -> None:
        self.identity = identity
        self._session = session
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._published: dict[str, str] = {}
        #: The numeric id plex.tv gave each room, needed to take it off again.
        self._device_ids: dict[str, str] = {}

    # -- plumbing -------------------------------------------------------
    async def _request(
        self,
        method: str,
        url: str,
        *,
        client_id: str = "",
        name: str = "",
        token: str | None = None,
    ) -> tuple[int, object]:
        headers = self.identity.headers(client_id, name)
        effective = self.identity.token if token is None else token
        if effective:
            headers["X-Plex-Token"] = effective
        try:
            async with self._session.request(
                method, url, headers=headers, timeout=self._timeout, allow_redirects=False
            ) as response:
                raw = await limited_text(response)
                body: object = raw
                if raw.strip().startswith(("{", "[")):
                    try:
                        body = json.loads(raw)
                    except ValueError:
                        pass
                return response.status, body
        except (TimeoutError, aiohttp.ClientError, OSError) as exc:
            raise PlexAuthError(f"plex.tv is not reachable: {exc}") from exc

    # -- linking --------------------------------------------------------
    async def request_pin(self, client_id: str = "", name: str = "") -> LinkCode:
        """Claim a PIN for the user to enter at plex.tv/link.

        Deliberately *not* a "strong" PIN.  Asking for one gets a long random
        string meant for an app that pastes it programmatically; the box at
        plex.tv/link takes the short four-character kind, and nothing else.
        """
        status, body = await self._request(
            "POST", f"{PLEX_TV}/api/v2/pins", token="", client_id=client_id, name=name
        )
        if status not in (200, 201) or not isinstance(body, dict):
            raise PlexAuthError(f"plex.tv would not issue a code (HTTP {status})")
        return LinkCode(
            id=str(body["id"]),
            code=str(body["code"]),
            expires_at=time.monotonic() + LINK_TIMEOUT,
        )

    async def poll_pin(self, pin: LinkCode) -> str | None:
        """Has the code been entered yet?  Returns the token once it has."""
        status, body = await self._request("GET", f"{PLEX_TV}/api/v2/pins/{pin.id}", token="")
        if status == 404:
            raise PlexAuthError("that code expired before it was entered")
        if not isinstance(body, dict):
            return None
        return body.get("authToken") or None

    async def wait_for_pin(self, pin: LinkCode) -> str:
        """Block until the code is entered, or it expires."""
        while time.monotonic() < pin.expires_at:
            await asyncio.sleep(LINK_POLL_INTERVAL)
            token = await self.poll_pin(pin)
            if token:
                return token
        raise PlexAuthError("nobody entered the code in time")

    async def adopt(self, token: str) -> str:
        """Store *token* and return the account name it belongs to."""
        self.identity.token = token
        self.identity.username = await self.whoami(token)
        self.identity.save()
        return self.identity.username

    async def whoami(self, token: str | None = None) -> str:
        status, body = await self._request("GET", f"{PLEX_TV}/api/v2/user", token=token)
        if status != 200 or not isinstance(body, dict):
            return ""
        return str(body.get("username") or body.get("title") or body.get("email") or "")

    async def verify(self) -> bool:
        """Is the stored token still good?"""
        if not self.identity.linked:
            return False
        try:
            status, _ = await self._request("GET", f"{PLEX_TV}/api/v2/user")
        except PlexAuthError:
            # Unreachable is not the same as rejected; assume the token is fine
            # so a flaky network does not unlink a working bridge.
            return True
        return status == 200

    # -- publishing rooms ----------------------------------------------
    async def publish(self, client_id: str, name: str, uri: str, *, force: bool = False) -> bool:
        """Publish a room only after the controller directory confirms its address.

        Periodic callers force a fresh check: an accepted device update does not
        guarantee that Plexamp can discover the player. Failed updates retain
        the existing authorization; revoking it requires explicit unlinking.
        """
        if not self.identity.linked:
            return False
        if not force and self._published.get(client_id) == uri:
            return True
        self._published.pop(client_id, None)

        try:
            status, body = await self._request(
                "GET", f"{PLEX_TV}/devices.xml", client_id=client_id, name=name
            )
            if status != 200:
                raise PlexAuthError(f"Device lookup failed (HTTP {status})")
            device_id = device_id_from_xml(body, client_id)
            if device_id is None:
                device_id = await self._device_id(client_id, name)
            if device_id is None:
                LOGGER.warning(
                    "plex.tv has no device record for %s; account linking needs review", name
                )
                return False
            self._device_ids[client_id] = device_id

            status, _ = await self._request(
                "PUT",
                f"{PLEX_TV}/devices/{device_id}?Connection[][uri]={quote(uri, safe='')}",
                client_id=client_id,
                name=name,
            )
            if status not in (200, 201, 204):
                LOGGER.warning(
                    "plex.tv refused the address for %s (HTTP %s); authorization retained",
                    name, status,
                )
                return False

            status, resources = await self._request(
                "GET", f"{PLEX_TV}/api/v2/resources?includeHttps=1&includeRelay=0",
                client_id=client_id, name=name,
            )
            visible = status == 200 and isinstance(resources, list) and any(
                isinstance(device, dict)
                and device.get("clientIdentifier") == client_id
                and isinstance(device.get("provides"), str)
                and "player" in device["provides"].split(",")
                and isinstance(device.get("connections"), list)
                and any(
                    isinstance(connection, dict) and connection.get("uri") == uri
                    for connection in device["connections"]
                )
                for device in resources
            )
            if not visible:
                LOGGER.warning(
                    "plex.tv accepted %s's address but its player/connection is missing "
                    "from the controller directory; authorization retained for retry", name,
                )
                return False
        except PlexAuthError as exc:
            LOGGER.warning("Could not publish %s to plex.tv: %s; authorization retained", name, exc)
            return False

        self._published[client_id] = uri
        LOGGER.info("Verified %s in plex.tv's controller directory at %s", name, uri)
        return True

    async def _device_id(self, client_id: str, name: str) -> str | None:
        status, body = await self._request(
            "GET", f"{PLEX_TV}/api/v2/resources", client_id=client_id, name=name
        )
        if status != 200 or not isinstance(body, list):
            return None
        for device in body:
            if isinstance(device, dict) and device.get("clientIdentifier") == client_id:
                value = device.get("id")
                return None if value is None else str(value)
        return None

    async def remove_device(self, device_id: str) -> bool:
        """Take one device off the account."""
        try:
            status, _ = await self._request("DELETE", f"{PLEX_TV}/devices/{device_id}.xml")
        except PlexAuthError as exc:
            LOGGER.debug("Could not remove device %s: %s", device_id, exc)
            return False
        return status in (200, 204, 404)

    async def remove_all(self) -> int:
        """Take every room this bridge registered off the account.

        Unlinking has to do this.  Forgetting the token locally would otherwise
        leave the rooms listed on the account for good, pointing at a bridge
        that no longer answers for them - and a stale record is exactly what
        stops a working player being seen.
        """
        removed = 0
        for client_id, device_id in list(self._device_ids.items()):
            if await self.remove_device(device_id):
                removed += 1
            self._device_ids.pop(client_id, None)
            self._published.pop(client_id, None)
        return removed

    def forget_published(self, client_id: str = "") -> None:
        """Drop the memo of what was published, so the next call re-publishes."""
        if client_id:
            self._published.pop(client_id, None)
        else:
            self._published.clear()

    async def servers(self) -> list[dict[str, object]]:
        """The Plex Media Servers this account can reach.

        Only used to show something useful on the settings page - playback is
        always told which server to use by the controller.
        """
        if not self.identity.linked:
            return []
        try:
            status, body = await self._request(
                "GET", f"{PLEX_TV}/api/v2/resources?includeHttps=1&includeRelay=0"
            )
        except PlexAuthError:
            return []
        if status != 200 or not isinstance(body, list):
            return []
        found = []
        for item in body:
            if not isinstance(item, dict):
                continue
            if "server" not in str(item.get("provides", "")).split(","):
                continue
            found.append(
                {
                    "name": str(item.get("name", "")),
                    "product": str(item.get("product", "")),
                    "owned": bool(item.get("owned")),
                }
            )
        return found
