# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 Lewis Menzies (Music Duck / MusicD)
"""One Sonos room, presented to Plex as a player.

This is where the two halves meet.  A controller - Plexamp, Plex for iOS, the
web app - sends the commands it would send any Plex player; each one is turned
into the Sonos equivalent and sent to the room's group coordinator.  What comes
back is a timeline: the state Plex needs to draw its now-playing screen.

The interesting part is the queue.  A controller hands over a *play queue* on
the server and expects the player to work through it, so the bridge copies a
window of that queue into the Sonos queue and lets the speaker move between
tracks on its own - which is what makes playback gapless, and what makes a skip
instant instead of a round trip.  The window is topped up as playback advances,
so starting an album does not mean waiting for two hundred tracks to load.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from xml.sax.saxutils import quoteattr

from . import didl
from .config import Config
from .groups import group_operation
from .plexapi import PlayQueue, PlexClient, PlexServer, PlexTrack
from .soap import UPnPError
from .sonos import SonosPlayer, ZoneInfo
from .timeutil import to_seconds

LOGGER = logging.getLogger(__name__)

#: How many tracks of the Plex queue are kept loaded in the Sonos queue.  Enough
#: that the speaker never runs dry between top-ups, few enough that pressing
#: play on a long album is not a visible wait.
QUEUE_WINDOW = 12
QUEUE_REFILL_AT = 6

# Sonos acknowledges ending a virtual session before its cleanup has settled.
# These waits apply only when an explicit selection leaves a virtual input.
VIRTUAL_RELEASE_QUIET_SECONDS = 3.0
VIRTUAL_RELEASE_TIMEOUT_SECONDS = 8.0
VIRTUAL_START_CONFIRM_SECONDS = 1.5
VIRTUAL_POLL_SECONDS = 0.1

#: What the bridge tells Plex it can be asked to do.
CONTROLLABLE = (
    "playPause,stop,skipPrevious,skipNext,stepBack,stepForward,seekTo,volume,shuffle,repeat"
)

STATE_PLAYING = "playing"
STATE_PAUSED = "paused"
STATE_STOPPED = "stopped"

_SONOS_STATE = {
    "PLAYING": STATE_PLAYING,
    "TRANSITIONING": STATE_PLAYING,
    "PAUSED_PLAYBACK": STATE_PAUSED,
    "STOPPED": STATE_STOPPED,
    "NO_MEDIA_PRESENT": STATE_STOPPED,
}


def _resolution(track: PlexTrack) -> str:
    """How a track's format reads in a log line."""
    depth = f"{track.bit_depth}-bit" if track.bit_depth else "unstated depth"
    rate = f"{track.sample_rate / 1000:g} kHz" if track.sample_rate else "unstated rate"
    return f"{track.container or 'unknown'} {depth}/{rate}"


def _hms(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 3600}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"


class RoomPlayer:
    """A Plex player backed by one Sonos room."""

    def __init__(
        self,
        config: Config,
        zone: ZoneInfo,
        topology,
        soap_client,
        plex: PlexClient,
        port: int,
        groups=None,
    ) -> None:
        self.config = config
        self.groups = groups
        self._source_group = None
        self._group_selection_required = False
        self.zone = zone
        self.port = port
        self._topology = topology
        self._soap = soap_client
        self._plex = plex
        from .security import NetworkPolicy

        if plex.policy is None:
            plex.policy = NetworkPolicy(config)
        self.policy = plex.policy
        if hasattr(soap_client, "mutation_guard"):
            soap_client.mutation_guard = self._guard_speaker

        self.machine_identifier = config.machine_identifier(zone.uid)
        self.server = PlexServer()
        self.queue = PlayQueue()

        #: Plex tracks in Sonos queue order.  Sonos numbers its queue from one,
        #: so position N is ``_loaded[N - 1]`` - the mapping that lets a track
        #: change the speaker made on its own be reported to Plex correctly.
        self._loaded: list[PlexTrack] = []
        # Keep the actual enqueued URLs, not just track numbers: another Sonos
        # controller can replace the native queue while reusing its indices.
        self._loaded_uris: list[str] = []
        self._queue_offset = 0  # index into queue.tracks of _loaded[0]

        self.state = STATE_STOPPED
        self.position_ms = 0
        #: When ``position_ms`` was last established from the speaker or a seek.
        #: Progress is read off the clock from there, so the reported position
        #: advances second by second instead of standing still between polls.
        self._position_at = time.monotonic()
        self.volume = 0
        self.muted = False
        self.current: PlexTrack | None = None
        self.command_id = "0"
        self.last_error = ""
        #: Where this room is advertised on the Plex account, once it is.
        self.published_uri = ""

        self._session_id = f"caldera-{self.machine_identifier[:8]}"
        self._lock = asyncio.Lock()
        self._reported_state = ""
        self._reported_key = ""
        self._last_report = 0.0
        self._changed = asyncio.Event()

    # ------------------------------------------------------------------
    # Where playback has actually reached
    # ------------------------------------------------------------------
    def _mark_position(self, position_ms: int) -> None:
        """Record a position and the moment it was true."""
        self.position_ms = max(0, int(position_ms))
        self._position_at = time.monotonic()

    @property
    def position_now_ms(self) -> int:
        """The position as it stands *now*, not when the speaker was last asked.

        Sonos is polled every few seconds, which is often enough to stay
        honest and far too seldom to drive a progress bar: reporting the last
        reading unchanged makes the bar stand still and then jump.  While the
        music is playing, the clock says what has happened in between.
        """
        if self.state != STATE_PLAYING:
            return self.position_ms
        elapsed = (time.monotonic() - self._position_at) * 1000.0
        position = self.position_ms + max(0.0, elapsed)
        duration = self.current.duration_ms if self.current else 0
        # Never run past the end: the speaker would have moved on, and the
        # next poll is what will say so.
        if duration:
            position = min(position, duration)
        return int(position)

    # ------------------------------------------------------------------
    # Identity
    # ------------------------------------------------------------------
    @property
    def name(self) -> str:
        return self.config.player_name(self.zone.name)

    @property
    def icon_kind(self) -> str:
        return self.zone.icon_kind

    @property
    def stereo_pair(self) -> bool:
        return self.zone.stereo_pair

    def update_zone(self, zone: ZoneInfo) -> None:
        """Adopt refreshed topology - a new address, a rename, a regrouping."""
        self.zone = zone

    async def _guard_speaker(self, url):
        if self.groups is not None:
            return await self.groups.guard(self, url)
        if self.config.allow_group_playback:
            from .security import SecurityError
            raise SecurityError("Group playback manager is unavailable")
        await self.policy.check_group(self._topology, self.zone.uid)
        if self.policy.devices.get(self.zone.uid) != self.zone.ip:
            from .security import SecurityError

            raise SecurityError("Speaker identity/address binding changed")
        from urllib.parse import urlsplit

        if urlsplit(url).hostname != self.zone.ip:
            from .security import SecurityError

            raise SecurityError("Mutation would affect a different room")

    # -- Sonos handles --------------------------------------------------
    def player(self) -> SonosPlayer:
        """The room itself.  Volume and mute belong here."""
        return SonosPlayer(self.zone.ip, self._soap, self.zone.uid, self.zone.name)

    def coordinator(self) -> SonosPlayer:
        """The player that owns transport for this room.

        Playing to a grouped room plays to the group, and it is the coordinator
        that holds the queue - so every transport command has to go there, not
        to the room you picked.
        """
        if self.groups is not None and (op := self.groups.operation()):
            return SonosPlayer(op.scope.coordinator_ip, self._soap, op.scope.coordinator_uid)
        zone = self._topology.coordinator_for(self.zone.uid) if self._topology else None
        zone = zone or self.zone
        return SonosPlayer(zone.ip, self._soap, zone.uid, zone.name)

    # ------------------------------------------------------------------
    # Commands from Plex
    # ------------------------------------------------------------------
    @group_operation
    async def play_media(
        self, params: dict[str, str], headers: dict[str, str] | None = None
    ) -> None:
        """``/player/playback/playMedia`` - start something new."""
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        # Controllers are not consistent about where the server's access token
        # rides: Plexamp puts it in the query, others only in the header.
        token = (
            params.get("token", "")
            or params.get("X-Plex-Token", "")
            or headers.get("x-plex-token", "")
        )
        server = PlexServer(
            machine_identifier=params.get("machineIdentifier", ""),
            address=params.get("address", ""),
            port=int(params.get("port") or 32400),
            protocol=params.get("protocol") or "http",
            token=token,
        )
        if not server.usable:
            missing = "an address" if not server.address else "an access token"
            self.last_error = f"The controller did not send {missing} for the server"
            LOGGER.warning("%s: %s", self.zone.name, self.last_error)
            self._wake()
            return

        server = self.policy.canonical_server(server)
        container_key = params.get("containerKey", "")
        if container_key:
            self.policy.validate_media_key(container_key, queue=True)
        if params.get("key"):
            self.policy.validate_media_key(params["key"])
        item_key = params.get("key", "")
        offset_ms = int(params.get("offset") or 0)

        async with self._lock:
            # Settle how this server is reached before anything is fetched from
            # it: the answer decides the URLs the speaker will be given too.
            server = await self._plex.route(server)
            self.server = server
            self.queue = await self._plex.play_queue(
                server, container_key or item_key, self.machine_identifier
            )
            if not self.queue.tracks and item_key:
                # The queue could not be read - expired, or the server answered
                # oddly.  Playing the one track the controller actually named is
                # a great deal better than playing nothing.
                LOGGER.info(
                    "%s: no play queue from Plex, falling back to %s",
                    self.zone.name,
                    item_key,
                )
                self.queue = await self._plex.metadata(server, item_key, self.machine_identifier)
            if not self.queue.tracks:
                detail = self._plex.last_error or "it returned nothing playable"
                self.last_error = f"Could not read that from Plex: {detail}"
                LOGGER.warning("%s: %s", self.zone.name, self.last_error)
                self.state = STATE_STOPPED
                self._wake()
                return

            start = self.queue.selected_index
            item_id = params.get("playQueueItemID", "")
            if item_id:
                found = self.queue.index_of(item_id)
                if found >= 0:
                    start = found

            self.last_error = ""
            LOGGER.info(
                "%s: playing %d track(s) from Plex, starting at %r",
                self.zone.name,
                len(self.queue.tracks),
                self.queue.tracks[start].title,
            )
            await self._load_from(start, offset_ms)

    @group_operation
    async def refresh_queue(self, params: dict[str, str]) -> None:
        """``/player/playback/refreshPlayQueue`` - the queue changed under us."""
        if not self.server.usable or not self.queue.id:
            return
        async with self._lock:
            updated = await self._plex.play_queue(
                self.server, f"/playQueues/{self.queue.id}", self.machine_identifier
            )
            if not updated.tracks:
                return
            self.queue = updated

            # What is already on the speaker stays on the speaker - reordering a
            # queue in Plexamp should not interrupt the track that is playing.
            # Only the anchor moves: where the loaded window now sits in the new
            # queue, so later top-ups continue from the right place.  Losing the
            # anchor is harmless; the next play request re-establishes it.
            if self._loaded:
                anchor = updated.index_of(self._loaded[0].play_queue_item_id)
                if anchor >= 0:
                    self._queue_offset = anchor
        self._wake()

    @group_operation
    async def play(self) -> None:
        if await self._transport(lambda p: p.play()):
            self._mark_position(self.position_now_ms)
            self.state = STATE_PLAYING
            self._wake()

    @group_operation
    async def pause(self) -> None:
        await self._transport(lambda p: p.pause())
        self._mark_position(self.position_now_ms)
        self.state = STATE_PAUSED
        self._wake()

    @group_operation
    async def play_pause(self) -> None:
        if self.state == STATE_PLAYING:
            await self.pause()
        else:
            await self.play()

    @group_operation
    async def stop(self) -> None:
        await self._transport(lambda p: p.stop())
        self.state = STATE_STOPPED
        self._mark_position(0)
        self._wake()

    @group_operation
    async def skip_next(self) -> None:
        async with self._lock:
            await self._top_up()
        await self._transport(lambda p: p.next_track())
        self._wake()

    @group_operation
    async def skip_previous(self) -> None:
        """Back a track - or back to the start of this one, as players do."""
        if self.position_now_ms > 5000:
            await self.seek_to(0)
            return
        await self._transport(lambda p: p.previous_track())
        self._wake()

    @group_operation
    async def skip_to(self, params: dict[str, str]) -> None:
        """``/player/playback/skipTo`` - jump to a named item in the queue."""
        item_id = params.get("playQueueItemID", "")
        key = params.get("key", "")
        async with self._lock:
            index = self.queue.index_of(item_id) if item_id else -1
            if index < 0 and key:
                index = next((i for i, t in enumerate(self.queue.tracks) if t.key == key), -1)
            if index < 0:
                return
            # Already in the Sonos queue?  Then it is a seek, not a reload.
            loaded_at = index - self._queue_offset
            if 0 <= loaded_at < len(self._loaded):
                await self._transport(lambda p: p.seek("TRACK_NR", str(loaded_at + 1)))
                await self._transport(lambda p: p.play())
                self.state = STATE_PLAYING
            else:
                await self._load_from(index, 0)
        self._wake()

    @group_operation
    async def seek_to(self, offset_ms: int) -> None:
        target = _hms(max(0, offset_ms) / 1000.0)
        await self._transport(lambda p: p.seek("REL_TIME", target))
        self._mark_position(offset_ms)
        self._wake()

    @group_operation
    async def step(self, seconds: float) -> None:
        await self.seek_to(int(self.position_now_ms + seconds * 1000))

    @group_operation
    async def set_volume(self, volume: int) -> None:
        """Scale Plex's 0-100 onto the room's own ceiling.

        ``VOLUME_LIMIT`` exists because a phone's volume slider is easy to knock,
        and a Sonos at 100 in a small room is unpleasant.
        """
        wanted = max(0, min(100, int(volume)))
        scaled = round(wanted * self.config.volume_limit / 100)
        with contextlib.suppress(UPnPError, TimeoutError):
            await self.player().set_volume(scaled)
            self.volume = wanted
        self._wake()

    @group_operation
    async def set_mute(self, muted: bool) -> None:
        with contextlib.suppress(UPnPError, TimeoutError):
            await self.player().set_mute(muted)
            self.muted = muted
        self._wake()

    @group_operation
    async def set_parameters(self, params: dict[str, str]) -> None:
        if "volume" in params:
            with contextlib.suppress(ValueError):
                await self.set_volume(int(params["volume"]))

    # ------------------------------------------------------------------
    # Loading tracks into Sonos
    # ------------------------------------------------------------------
    async def _load_from(self, index: int, offset_ms: int) -> None:
        """Put a window of the Plex queue onto the speaker and start it."""
        coordinator = self.coordinator()
        if self.config.ungroup_on_play and not self.zone.is_coordinator:
            with contextlib.suppress(UPnPError, TimeoutError):
                await self.player().become_standalone()
                coordinator = self.player()

        window = self.queue.tracks[index : index + QUEUE_WINDOW]
        if not window:
            return
        if self.groups is not None:
            self._source_group = self.groups.operation().scope

        try:
            if self.config.mode == "direct":
                virtual_handoff = await self._load_direct(coordinator, window)
            else:
                virtual_handoff = await self._load_queue(coordinator, window)
            if offset_ms > 0:
                await coordinator.seek("REL_TIME", _hms(offset_ms / 1000.0))
            # A successful SOAP acknowledgement does not establish which source
            # will actually play. Never resume a retained cloud session blindly.
            await coordinator.play()
            if virtual_handoff:
                await self._confirm_virtual_start(coordinator)
            else:
                await self._assert_plex_source(coordinator)
        except (UPnPError, TimeoutError) as exc:
            self._release_plex()
            self.last_error = f"Sonos would not accept the track: {exc}"
            LOGGER.warning("%s: %s", self.zone.name, self.last_error)
            self.state = STATE_STOPPED
            self._wake()
            return

        self._queue_offset = index
        self._loaded = list(window)
        self.current = window[0]
        self._mark_position(offset_ms)
        self.state = STATE_PLAYING
        self._wake()

    async def _settle_virtual_session(self, coordinator: SonosPlayer) -> None:
        """Leave the queue untouched until the released input stays gone."""
        await coordinator.end_direct_control_session()
        deadline = time.monotonic() + VIRTUAL_RELEASE_TIMEOUT_SECONDS
        quiet_since = None
        while time.monotonic() < deadline:
            media = await coordinator.get_media_info()
            position = await coordinator.get_position_info()
            virtual = any(uri.startswith("x-sonos-vli:") for uri in
                          (media.get("CurrentURI", ""), position.get("TrackURI", "")))
            now = time.monotonic()
            if virtual:
                quiet_since = None
            elif quiet_since is None:
                quiet_since = now
            elif now - quiet_since >= VIRTUAL_RELEASE_QUIET_SECONDS:
                return
            await asyncio.sleep(VIRTUAL_POLL_SECONDS)
        raise UPnPError(701, "The previous Sonos session did not finish releasing")

    async def _confirm_virtual_start(self, coordinator: SonosPlayer) -> None:
        """Catch a delayed source rebound before acknowledging a fresh start."""
        from .security import SecurityError

        deadline = time.monotonic() + VIRTUAL_START_CONFIRM_SECONDS
        while True:
            try:
                await self._assert_plex_source(coordinator)
            except SecurityError:
                raise UPnPError(701, "Sonos switched away while starting Plex") from None
            transport = await coordinator.get_transport_info()
            if time.monotonic() >= deadline:
                if transport.get("CurrentTransportState") not in {"PLAYING", "TRANSITIONING"}:
                    raise UPnPError(701, "Sonos did not keep the Plex start active")
                return
            await asyncio.sleep(VIRTUAL_POLL_SECONDS)

    async def _load_queue(self, coordinator: SonosPlayer, window: list[PlexTrack]) -> bool:
        """Queue mode: the speaker holds the tracks and moves between them."""
        media = await coordinator.get_media_info()
        source = media.get("CurrentURI", "")
        virtual_handoff = source.startswith("x-sonos-vli:")
        if virtual_handoff:
            await self._settle_virtual_session(coordinator)
        # Plex supplies the order (including shuffled queues). An inherited
        # native shuffle/repeat mode can reorder additions and invalidate the
        # track-number/URI mapping at the first transition. Reset before edits.
        await coordinator.set_play_mode("NORMAL")
        if source and source != coordinator.queue_uri():
            transport = await coordinator.get_transport_info()
            if transport.get("CurrentTransportState") in {"PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK"}:
                # Only a fresh, explicit Plex media selection authorizes leaving
                # another service. Ordinary cached controls never do this.
                await coordinator.stop()
        await coordinator.clear_queue()
        uris = []
        for track in window:
            uri, metadata = await self._track_uri(track)
            await coordinator.add_uri_to_queue(uri, metadata)
            uris.append(uri)
        await coordinator.set_av_transport_uri(coordinator.queue_uri())
        for delay in (0, 0.1, 0.2, 0.4, 0.8):
            if delay:
                await asyncio.sleep(delay)
            selected = await coordinator.get_media_info()
            if selected.get("CurrentURI") == coordinator.queue_uri():
                break
        else:
            raise UPnPError(701, "Sonos did not switch to the Plex queue")
        await coordinator.seek("TRACK_NR", "1")
        self._loaded_uris = uris
        return virtual_handoff

    async def _load_direct(self, coordinator: SonosPlayer, window: list[PlexTrack]) -> bool:
        """Direct mode: one track on the transport, the next one staged."""
        media = await coordinator.get_media_info()
        virtual_handoff = media.get("CurrentURI", "").startswith("x-sonos-vli:")
        if virtual_handoff:
            await self._settle_virtual_session(coordinator)
        uri, metadata = await self._track_uri(window[0])
        await coordinator.set_av_transport_uri(uri, metadata)
        self._loaded_uris = []
        if len(window) > 1:
            next_uri, next_metadata = await self._track_uri(window[1])
            with contextlib.suppress(UPnPError, TimeoutError):
                await coordinator.set_next_av_transport_uri(next_uri, next_metadata)
        return virtual_handoff

    async def _track_uri(self, track: PlexTrack) -> tuple[str, str]:
        """The URL Sonos should fetch, and the metadata that makes it accept it."""
        # A play queue does not always carry the file details for its tracks.
        # Without them every track looks like one that has to be transcoded,
        # whatever it actually is, so fetch them before deciding anything.
        await self._plex.fill_part(self.server, track, self.machine_identifier)

        choice = self._plex.stream_choice(
            self.server,
            track,
            self.config.stream_format,
            self.config.max_bitrate_kbps,
            self._session_id,
            self.machine_identifier,
        )
        if not choice.transcoded:
            # Said out loud because "is my library reaching the speakers
            # untouched?" is the question this bridge exists to answer.
            LOGGER.info(
                "%s: %r sent as stored, %s - bit-perfect",
                self.zone.name,
                track.title,
                _resolution(track),
            )
        elif self.config.stream_format == "original":
            LOGGER.info(
                "%s: %r is %s, so it is sent as %s",
                self.zone.name,
                track.title,
                self._why_not_native(track),
                choice.label,
            )
        return choice.url, self._metadata(choice.url, track, choice.mime)

    @staticmethod
    def _why_not_native(track: PlexTrack) -> str:
        """Why a track is being transcoded, in the terms that decided it."""
        if not track.part_key:
            return "a track Plex gave no file for"
        if track.too_high_resolution:
            rate = track.sample_rate or "?"
            depth = track.bit_depth or "?"
            return f"{depth}-bit/{rate} Hz, above what Sonos takes"
        return f"a {track.container or 'unknown'} file, which Sonos does not play"

    def _metadata(self, uri: str, track: PlexTrack, mime: str = "") -> str:
        meta = didl.TrackMetadata(
            title=track.title,
            artist=track.artist,
            creator=track.artist,
            album=track.album,
            album_art_uri=self._plex.art_url(self.server, track),
            original_track_number=track.track_number,
            duration=_hms(track.duration_seconds),
        )
        if mime:
            # Stated rather than guessed: a transcode URL carries query
            # parameters after its extension, and Sonos rejects a track whose
            # declared type does not match what arrives.
            meta.protocol_info = f"http-get:*:{mime}:*"
        return didl.build(uri, meta)

    async def _top_up(self, force: bool = False) -> None:
        """Extend the loaded window as playback eats into it."""
        if self.config.mode != "queue" or not self.queue.tracks:
            return
        position = self._sonos_index()
        remaining = len(self._loaded) - position
        if not force and remaining > QUEUE_REFILL_AT:
            return

        next_index = self._queue_offset + len(self._loaded)
        more = self.queue.tracks[next_index : next_index + QUEUE_WINDOW - remaining]
        if not more:
            return
        coordinator = self.coordinator()
        await self._assert_plex_source(coordinator)
        for track in more:
            uri, metadata = await self._track_uri(track)
            await coordinator.add_uri_to_queue(uri, metadata)
            self._loaded_uris.append(uri)
        self._loaded.extend(more)
        LOGGER.debug("%s: topped the queue up to %d tracks", self.zone.name, len(self._loaded))

    def _sonos_index(self) -> int:
        """Which loaded track is playing, one-based.  Zero when nothing is."""
        if not self.current or self.current not in self._loaded:
            return 1 if self._loaded else 0
        return self._loaded.index(self.current) + 1

    def _release_plex(self) -> None:
        """Forget Plex identity without issuing a command to the native source."""
        self._source_group = None
        self._loaded.clear()
        self._loaded_uris.clear()
        self._queue_offset = 0
        self.queue = PlayQueue()
        self.current = None
        self.server = PlexServer()

    async def _assert_plex_source(self, coordinator: SonosPlayer) -> None:
        from .security import SecurityError

        position = await coordinator.get_position_info()
        uri = position.get("TrackURI", "")
        if not uri:
            # Empty position is normal during a local queue transition. A
            # nonlocal transport URI still provides positive contrary evidence.
            media = await coordinator.get_media_info()
            uri = media.get("CurrentURI", "")
            if not uri or uri == coordinator.queue_uri():
                return
        if self._loaded_uris:
            if uri in self._loaded_uris:
                return
            self._release_plex()
            self._wake()
            raise SecurityError("Speaker source changed; select Plex media again")
        self.policy.validate_plex_url(uri)

    async def _transport(self, action) -> bool:
        try:
            coordinator = self.coordinator()
            await self._assert_plex_source(coordinator)
            await action(coordinator)
            self.last_error = ""
            return True
        except (UPnPError, TimeoutError) as exc:
            self.last_error = str(exc)
            LOGGER.debug("%s: transport command failed: %s", self.zone.name, exc)
            raise

    # ------------------------------------------------------------------
    # Reading state back
    # ------------------------------------------------------------------
    @group_operation
    async def refresh(self) -> None:
        # Do not mistake our own queue replacement for an external takeover.
        async with self._lock:
            await self._refresh_locked()

    async def _refresh_locked(self) -> None:
        """Reconcile with what the speaker is actually doing.

        Sonos is the authority here: it advances tracks by itself, and it can be
        stopped or regrouped from the Sonos app while Plex still thinks it owns
        the room.  Anything read here that disagrees with what the bridge
        believed wins.
        """
        coordinator = self.coordinator()
        room = self.player()
        before = (self.state, self.current, self.position_ms // 5000, self.volume, self.muted)

        try:
            transport = await coordinator.get_transport_info()
            position = await coordinator.get_position_info()
        except (UPnPError, TimeoutError):
            return

        state = _SONOS_STATE.get(transport.get("CurrentTransportState", ""), self.state)
        self.state = state
        self._mark_position(int(to_seconds(position.get("RelTime", "")) * 1000))

        track_number = 0
        with contextlib.suppress(ValueError, TypeError):
            track_number = int(position.get("Track", "0"))
        uri = position.get("TrackURI", "")
        if self._loaded_uris and uri and (
            (track_number <= 0 and uri not in self._loaded_uris)
            or track_number > len(self._loaded_uris)
            or (track_number > 0 and uri != self._loaded_uris[track_number - 1])
        ):
            # Native audio remains authoritative and untouched. Drop the old
            # Plex ownership so we cannot report or refill an unrelated queue.
            self._release_plex()
        if 1 <= track_number <= len(self._loaded):
            track = self._loaded[track_number - 1]
            if track is not self.current:
                LOGGER.debug("%s: now on %r", self.zone.name, track.title)
                self.current = track
        elif state == STATE_STOPPED and not self._loaded:
            self.current = None

        with contextlib.suppress(UPnPError, TimeoutError):
            raw = await room.get_volume()
            # Scaled back through the ceiling, and clamped: someone can push the
            # speaker past it from the Sonos app, and Plex only understands 0-100.
            self.volume = min(100, round(raw * 100 / max(1, self.config.volume_limit)))
            self.muted = await room.get_mute()

        if state == STATE_PLAYING:
            with contextlib.suppress(UPnPError, TimeoutError):
                await self._top_up()

        await self._report()
        if before != (self.state, self.current, self.position_ms // 5000, self.volume, self.muted):
            self._wake()

    async def _report(self) -> None:
        """Push progress to the Plex server, but only when it is worth pushing."""
        if not self.server.usable or self.current is None:
            return
        key = self.current.rating_key
        now = time.monotonic()
        changed = self.state != self._reported_state or key != self._reported_key
        if not changed and now - self._last_report < 10.0:
            return
        self._reported_state, self._reported_key, self._last_report = self.state, key, now
        with contextlib.suppress(Exception):
            await self._plex.report_timeline(
                self.server,
                self.current,
                self.state,
                self.position_now_ms,
                self.machine_identifier,
                self.name,
                self.queue,
            )

    # ------------------------------------------------------------------
    # Timelines
    # ------------------------------------------------------------------
    def _wake(self) -> None:
        """Mark the state as changed, releasing any long-poll waiting on it."""
        self._changed.set()

    async def wait_for_change(self, timeout: float) -> None:
        self._changed.clear()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._changed.wait(), timeout)

    def timeline_xml(self, command_id: str = "") -> str:
        """The state of this player, in the shape Plex controllers read."""
        command = command_id or self.command_id
        music = self._music_timeline()
        idle = "".join(
            f'<Timeline type="{kind}" state="stopped" controllable={quoteattr(CONTROLLABLE)}/>'
            for kind in ("video", "photo")
        )
        owner = self.groups.view(self) if self.groups is not None else self
        location = "fullScreenMusic" if owner and owner.state != STATE_STOPPED else "navigation"
        return (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            f'<MediaContainer commandID={quoteattr(str(command))} location="{location}"'
            f" machineIdentifier={quoteattr(self.machine_identifier)}>"
            f"{music}{idle}</MediaContainer>"
        )

    def _music_timeline(self) -> str:
        owner = (self.groups.view(self) if self.groups is not None else self)
        playback = owner or self
        attrs: dict[str, object] = {
            "type": "music",
            "state": playback.state if owner is not None and playback.current is not None else STATE_STOPPED,
            "controllable": CONTROLLABLE,
            "volume": self.volume,
            "mute": "1" if self.muted else "0",
            "shuffle": "1" if playback.queue.shuffled else "0",
            "repeat": "0",
        }
        track = playback.current if owner is not None else None
        if track is not None and playback.state != STATE_STOPPED:
            attrs.update(
                {
                    "time": playback.position_now_ms,
                    "duration": track.duration_ms,
                    "key": track.key,
                    "ratingKey": track.rating_key,
                    "playQueueItemID": track.play_queue_item_id,
                    "seekRange": f"0-{track.duration_ms}",
                }
            )
        if owner is not None and playback.queue.id:
            attrs.update(
                {
                    "containerKey": f"/playQueues/{playback.queue.id}",
                    "playQueueID": playback.queue.id,
                    "playQueueVersion": playback.queue.version,
                    "playQueueItemCount": len(playback.queue.tracks),
                }
            )
        if owner is not None and playback.server.usable:
            attrs.update(
                {
                    "machineIdentifier": playback.server.machine_identifier,
                    "address": playback.server.address,
                    "port": playback.server.port,
                    "protocol": playback.server.protocol,
                    "providerIdentifier": "com.plexapp.plugins.library",
                }
            )
        rendered = " ".join(f"{k}={quoteattr(str(v))}" for k, v in attrs.items())
        return f"<Timeline {rendered}/>"

    # ------------------------------------------------------------------
    def status(self) -> dict[str, object]:
        """What the settings page shows for this room."""
        owner = (self.groups.view(self) if self.groups is not None else self)
        playback = owner or self
        track = playback.current if owner is not None else None
        return {
            "room": self.zone.name,
            "playerName": self.name,
            "machineIdentifier": self.machine_identifier,
            "port": self.port,
            "sonosIp": self.zone.ip,
            "model": self.zone.model,
            "iconKind": self.icon_kind,
            "stereoPair": self.stereo_pair,
            "coordinator": (
                self.zone.name
                if self.zone.is_coordinator
                else getattr(self._topology.coordinator_for(self.zone.uid), "name", "")
            ),
            "state": playback.state if owner is not None else STATE_STOPPED,
            "volume": self.volume,
            "mute": self.muted,
            "nowPlaying": (
                {
                    "title": track.title,
                    "artist": track.artist,
                    "album": track.album,
                    "positionMs": playback.position_now_ms,
                    "durationMs": track.duration_ms,
                }
                if track and playback.state != STATE_STOPPED
                else None
            ),
            "publishedUri": self.published_uri,
            "queueLength": len(playback.queue.tracks) if owner is not None else 0,
            "queueLoaded": len(playback._loaded) if owner is not None else 0,
            "lastError": self.last_error or playback.last_error,
        }
