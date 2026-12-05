# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 Lewis Menzies (Music Duck / MusicD)
"""Linking to a Plex account, and keeping the token once linked."""

from __future__ import annotations

import json

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from calderabridge.config import Config
from calderabridge.plexauth import PlexAccount, PlexAuthError, PlexIdentity


class FakePlexTv:
    """plex.tv, reduced to the four calls the bridge makes."""

    def __init__(self) -> None:
        self.entered = False
        self.devices: dict[str, str] = {}
        self.pin_exists = True
        self.registered: list[str] = []
        self.pin_query = ""
        self.deleted: list[str] = []
        self.publish_ok = True
        self.directory_visible = True
        self.directory_uri = None
        self.directory_client_id = None
        self.directory_provides = "player"
        self.directory_status = 200
        self.connection_uri = ""
        self.port = 0
        self._server: TestServer | None = None

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post("/api/v2/pins", self._pin)
        app.router.add_get("/api/v2/pins/{pin}", self._pin_status)
        app.router.add_get("/api/v2/user", self._user)
        app.router.add_get("/api/v2/resources", self._resources)
        app.router.add_get("/devices.xml", self._register)
        app.router.add_put("/devices/{id}", self._publish)
        app.router.add_delete("/devices/{id}.xml", self._delete)
        self._server = TestServer(app)
        await self._server.start_server()
        self.port = self._server.port

    async def stop(self) -> None:
        if self._server:
            await self._server.close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def _pin(self, request):
        self.pin_query = request.query_string
        # plex.tv issues a long random string when asked for a "strong" PIN,
        # and a four-character one otherwise.
        if request.query.get("strong") == "true":
            return web.json_response(
                {"id": 555, "code": "g4q0h6c134i8zmuqe8iv9kzx8"}, status=201
            )
        return web.json_response({"id": 555, "code": "WXYZ"}, status=201)

    async def _pin_status(self, request):
        if not self.pin_exists:
            return web.json_response({}, status=404)
        return web.json_response({"authToken": "tok-999" if self.entered else None})

    async def _user(self, request):
        if request.headers.get("X-Plex-Token") != "tok-999":
            return web.json_response({}, status=401)
        return web.json_response({"username": "listener"})

    async def _resources(self, request):
        client_id = request.headers.get("X-Plex-Client-Identifier", "")
        if self.directory_status != 200:
            return web.json_response({}, status=self.directory_status)
        room = {"clientIdentifier": self.directory_client_id or client_id,
                "id": "dev-1", "provides": self.directory_provides,
                "connections": [{"uri": self.directory_uri or self.connection_uri}]}
        return web.json_response(
            [
                *([room] if self.directory_visible else []),
                {"clientIdentifier": "other", "id": "dev-2", "provides": "server",
                 "name": "Study PMS", "product": "Plex Media Server", "owned": True},
            ]
        )

    async def _register(self, request):
        client_id = request.headers.get("X-Plex-Client-Identifier", "")
        self.registered.append(client_id)
        # A real registration answers with the device record, id and all.
        return web.Response(
            text=(
                '<?xml version="1.0" encoding="UTF-8"?>'
                f'<Device id="dev-1" clientIdentifier="{client_id}" '
                'name="a room" provides="player"/>'
            ),
            content_type="application/xml",
        )

    async def _delete(self, request):
        self.deleted.append(request.match_info["id"])
        return web.Response(text="<MediaContainer/>")

    async def _publish(self, request):
        if not self.publish_ok:
            return web.Response(status=422, text="nope")
        self.connection_uri = request.query.get("Connection[][uri]", "")
        self.devices[request.match_info["id"]] = request.query_string
        return web.Response(text="<MediaContainer/>")


@pytest.fixture
async def plex_tv(monkeypatch):
    server = FakePlexTv()
    await server.start()
    monkeypatch.setattr("calderabridge.plexauth.PLEX_TV", server.url)
    monkeypatch.setattr("calderabridge.plexauth.LINK_POLL_INTERVAL", 0.01)
    yield server
    await server.stop()


@pytest.fixture
async def account(tmp_path, plex_tv):
    identity = PlexIdentity(Config(config_dir=str(tmp_path)))
    async with aiohttp.ClientSession() as session:
        yield PlexAccount(identity, session)


# ----------------------------------------------------------------------
# Identity
# ----------------------------------------------------------------------
def test_the_client_identifier_survives_a_restart(tmp_path):
    config = Config(config_dir=str(tmp_path))
    first = PlexIdentity(config).client_id
    assert PlexIdentity(config).client_id == first


def test_room_credentials_are_separate_and_do_not_replace_legacy_player(tmp_path):
    config = Config(config_dir=str(tmp_path), sonos_devices={"office": "192.168.1.34",
                                                          "kitchen": "192.168.1.157"})
    legacy = PlexIdentity(config)
    legacy.token = "office-token"
    legacy.save()
    kitchen = PlexIdentity(config, room_uid="kitchen")
    assert not kitchen.linked
    kitchen.token = "kitchen-token"
    kitchen.save()
    assert PlexIdentity(config).token == "office-token"
    assert PlexIdentity(config, room_uid="kitchen").token == "kitchen-token"
    assert kitchen.path.stat().st_mode & 0o777 == 0o600
    assert kitchen.path.parent.stat().st_mode & 0o777 == 0o700
    kitchen.forget()
    assert PlexIdentity(config).token == "office-token"


def test_room_identity_rejects_unconfigured_uid_and_mismatched_state(tmp_path):
    config = Config(config_dir=str(tmp_path), sonos_devices={"kitchen": "192.168.1.157"})
    with pytest.raises(PlexAuthError):
        PlexIdentity(config, room_uid="unconfigured")
    room = PlexIdentity(config, room_uid="kitchen")
    room.path.write_text(json.dumps({"client_id": "wrong-player", "token": "secret"}))
    with pytest.raises(PlexAuthError):
        PlexIdentity(config, room_uid="kitchen")


async def test_bridge_selects_separate_room_token_and_preserves_legacy(tmp_path):
    from calderabridge.bridge import Bridge

    config = Config(config_dir=str(tmp_path), sonos_devices={"office": "192.168.1.34",
                                                          "kitchen": "192.168.1.157"})
    bridge = Bridge(config)
    bridge.identity.client_id = config.machine_identifier("office")
    bridge.identity.token = "office-token"
    async with aiohttp.ClientSession() as session:
        bridge._session = session
        bridge.account = PlexAccount(bridge.identity, session)
        assert bridge._account_for_room("office") is bridge.account
        # Linking can finish while the bridge is already running.
        assert bridge._account_for_room("kitchen") is bridge.account
        room = PlexIdentity(config, room_uid="kitchen")
        room.token = "kitchen-token"
        room.save()
        account = bridge._account_for_room("kitchen")
        assert account.identity.token == "kitchen-token"
        assert account.identity.client_id == config.machine_identifier("kitchen")
        assert bridge._account_for_room("office").identity.token == "office-token"
        assert bridge._account_for_room("unconfigured") is None


def test_device_lookup_never_uses_an_unidentified_account_record():
    from calderabridge.plexauth import device_id_from_xml

    body = '<MediaContainer><Device id="unrelated"/><Device id="mine" clientIdentifier="room"/></MediaContainer>'
    assert device_id_from_xml(body, "room") == "mine"
    assert device_id_from_xml('<Device id="unrelated"/>', "room") is None


def test_a_token_is_written_to_the_config_volume(tmp_path):
    identity = PlexIdentity(Config(config_dir=str(tmp_path)))
    identity.token = "tok-1"
    identity.username = "listener"
    identity.save()

    saved = json.loads((tmp_path / "plex.json").read_text())
    assert saved["token"] == "tok-1"
    assert PlexIdentity(Config(config_dir=str(tmp_path))).linked


def test_an_explicit_token_outranks_a_stored_one(tmp_path):
    stored = PlexIdentity(Config(config_dir=str(tmp_path)))
    stored.token = "from-file"
    stored.save()

    config = Config(config_dir=str(tmp_path), plex_token="from-env")
    assert PlexIdentity(config).token == "from-env"


def test_forgetting_clears_the_token(tmp_path):
    identity = PlexIdentity(Config(config_dir=str(tmp_path)))
    identity.token = "tok-1"
    identity.save()

    identity.forget()
    assert not identity.linked
    assert not PlexIdentity(Config(config_dir=str(tmp_path))).linked


def test_an_unreadable_identity_file_does_not_stop_startup(tmp_path):
    (tmp_path / "plex.json").write_text("not json")
    assert PlexIdentity(Config(config_dir=str(tmp_path))).client_id


def test_headers_say_this_is_a_player(tmp_path):
    identity = PlexIdentity(Config(config_dir=str(tmp_path)))
    headers = identity.headers("room-id", "Kitchen (Sonos)")

    assert headers["X-Plex-Client-Identifier"] == "room-id"
    assert headers["X-Plex-Device-Name"] == "Kitchen (Sonos)"
    assert "player" in headers["X-Plex-Provides"]


# ----------------------------------------------------------------------
# Linking
# ----------------------------------------------------------------------
async def test_the_pin_flow(account, plex_tv):
    code = await account.request_pin()
    assert code.code == "WXYZ"
    assert code.url == "https://plex.tv/link"

    assert await account.poll_pin(code) is None  # nobody has typed it yet

    plex_tv.entered = True
    token = await account.wait_for_pin(code)
    assert token == "tok-999"

    assert await account.adopt(token) == "listener"
    assert account.identity.linked


async def test_an_expired_pin_is_reported(account, plex_tv):
    code = await account.request_pin()
    plex_tv.pin_exists = False
    with pytest.raises(PlexAuthError):
        await account.poll_pin(code)


async def test_waiting_gives_up_eventually(account, plex_tv):
    import time

    code = await account.request_pin()
    code.expires_at = time.monotonic() + 0.05
    with pytest.raises(PlexAuthError):
        await account.wait_for_pin(code)


async def test_verify_rejects_a_bad_token(account, plex_tv):
    account.identity.token = "wrong"
    assert not await account.verify()

    account.identity.token = "tok-999"
    assert await account.verify()


async def test_an_unreachable_plex_tv_does_not_unlink(account, monkeypatch):
    monkeypatch.setattr("calderabridge.plexauth.PLEX_TV", "http://127.0.0.1:9")
    account.identity.token = "tok-999"
    # Unreachable is not the same as rejected.
    assert await account.verify()


# ----------------------------------------------------------------------
# Publishing rooms
# ----------------------------------------------------------------------
async def test_publishing_a_pin_registered_room_updates_its_address(account, plex_tv):
    account.identity.token = "tok-999"

    assert await account.publish("room-1", "Kitchen (Sonos)", "http://192.168.1.2:32600")
    assert "room-1" in plex_tv.registered
    assert "Connection" in plex_tv.devices["dev-1"]
    assert "32600" in plex_tv.devices["dev-1"]


async def test_publishing_the_same_address_twice_is_one_call(account, plex_tv):
    account.identity.token = "tok-999"
    await account.publish("room-1", "Kitchen", "http://192.168.1.2:32600")
    await account.publish("room-1", "Kitchen", "http://192.168.1.2:32600")
    assert plex_tv.registered.count("room-1") == 1


async def test_forgetting_makes_it_publish_again(account, plex_tv):
    account.identity.token = "tok-999"
    await account.publish("room-1", "Kitchen", "http://192.168.1.2:32600")
    account.forget_published()
    await account.publish("room-1", "Kitchen", "http://192.168.1.2:32600")
    assert plex_tv.registered.count("room-1") == 2


async def test_publishing_without_a_link_is_a_no_op(account):
    assert not await account.publish("room-1", "Kitchen", "http://192.168.1.2:32600")


async def test_servers_are_listed_for_the_page(account, plex_tv):
    account.identity.token = "tok-999"
    servers = await account.servers()
    assert [s["name"] for s in servers] == ["Study PMS"]


async def test_the_link_code_is_the_short_kind_plex_tv_link_accepts(account, plex_tv):
    code = await account.request_pin()

    # The box at plex.tv/link takes four characters and nothing else; asking
    # for a "strong" PIN gets a long string that cannot be typed into it.
    assert "strong" not in plex_tv.pin_query
    assert len(code.code) == 4
    assert code.code.isalnum()


# ----------------------------------------------------------------------
# A registration is only worth having with an address on it
# ----------------------------------------------------------------------
def test_the_device_id_is_read_from_the_registration():
    from calderabridge.plexauth import device_id_from_xml

    body = (
        '<?xml version="1.0"?><Device id="4821" clientIdentifier="room-1" '
        'name="Kitchen"/>'
    )
    assert device_id_from_xml(body, "room-1") == "4821"
    assert device_id_from_xml("not xml", "room-1") is None
    assert device_id_from_xml({"id": 1}, "room-1") is None


async def test_publishing_uses_the_id_from_the_registration(account, plex_tv):
    account.identity.token = "tok-999"
    assert await account.publish("room-1", "Kitchen", "http://192.168.1.2:32601")
    assert "32601" in plex_tv.devices["dev-1"]


async def test_a_failed_connection_update_preserves_saved_authorization(
    account, plex_tv
):
    account.identity.token = "tok-999"
    plex_tv.publish_ok = False

    assert not await account.publish("room-1", "Kitchen", "http://192.168.1.2:32601")
    # A failed update must not revoke the user's linked device credential.
    assert plex_tv.deleted == []
    assert account.identity.token == "tok-999"
    assert "room-1" not in account._published


async def test_unlinking_takes_the_rooms_off_the_account(account, plex_tv):
    account.identity.token = "tok-999"
    await account.publish("room-1", "Kitchen", "http://192.168.1.2:32601")
    await account.publish("room-2", "Study", "http://192.168.1.2:32602")

    assert await account.remove_all() == 2
    assert plex_tv.deleted == ["dev-1", "dev-1"]


@pytest.mark.parametrize("fault", ["missing", "wrong-client", "wrong-uri", "not-player", "unavailable"])
async def test_http_success_without_controller_discovery_is_not_published(account, plex_tv, fault):
    account.identity.token = "tok-999"
    if fault == "missing":
        plex_tv.directory_visible = False
    elif fault == "wrong-client":
        plex_tv.directory_client_id = "unrelated-player"
    elif fault == "wrong-uri":
        plex_tv.directory_uri = "http://192.168.1.99:32601"
    elif fault == "not-player":
        plex_tv.directory_provides = "server"
    else:
        plex_tv.directory_status = 503
    assert not await account.publish("room-1", "Kitchen", "http://192.168.1.2:32601")
    assert "room-1" not in account._published
    assert plex_tv.deleted == []
    assert account.identity.token == "tok-999"


async def test_forced_publication_detects_directory_loss_and_recovers(account, plex_tv):
    account.identity.token = "tok-999"
    uri = "http://192.168.1.2:32601"
    assert await account.publish("room-1", "Kitchen", uri)
    plex_tv.directory_visible = False
    assert not await account.publish("room-1", "Kitchen", uri, force=True)
    assert "room-1" not in account._published
    assert plex_tv.deleted == []
    plex_tv.directory_visible = True
    assert await account.publish("room-1", "Kitchen", uri, force=True)
    assert plex_tv.registered.count("room-1") == 3


async def test_transient_publication_error_does_not_delete_a_linked_device(account, plex_tv, monkeypatch):
    account.identity.token = "tok-999"
    request = account._request

    async def temporary_failure(method, url, **kwargs):
        if method == "PUT":
            raise PlexAuthError("Temporary connection failure")
        return await request(method, url, **kwargs)

    monkeypatch.setattr(account, "_request", temporary_failure)
    assert not await account.publish("room-1", "Kitchen", "http://192.168.1.2:32601")
    assert plex_tv.deleted == []
    assert account.identity.token == "tok-999"
