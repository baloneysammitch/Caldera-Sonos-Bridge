"""One queue owner per approved native group; no automatic regrouping."""
from __future__ import annotations

import asyncio
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from urllib.parse import urlsplit

from .security import GroupScope, NetworkPolicy, SecurityError
from .soap import UPnPError


@dataclass(frozen=True)
class Operation:
    scope: GroupScope
    task: asyncio.Task


def group_operation(method):
    @wraps(method)
    async def wrapped(self, *args, **kwargs):
        if self.groups is None:
            return await method(self, *args, **kwargs)
        return await self.groups.invoke(self, method, args, kwargs)
    return wrapped


class GroupPlayback:
    TRANSPORT = {"play_media", "refresh_queue", "play", "pause", "play_pause", "stop",
                 "skip_next", "skip_previous", "skip_to", "seek_to", "step"}

    def __init__(self, config, players):
        self.policy = NetworkPolicy(config)
        self.players = players
        # A bridge-wide operation lock also serializes coordinator changes and
        # cross-group context invalidation. Native audio continues independently.
        self.lock = asyncio.Lock()
        self.active = ContextVar(f"group-operation-{id(self)}", default=None)

    def operation(self):
        op = self.active.get()
        return op if op and op.task is asyncio.current_task() else None

    def view(self, player):
        try:
            scope = self.policy.group_snapshot(player._topology, player.zone.uid)
        except SecurityError:
            return None
        owner = self.players.get(scope.coordinator_uid)
        if owner is None or owner._source_group not in {None, scope}:
            return None
        return owner

    def invalidate(self, topology):
        if not topology or not topology.last_refresh_ok:
            return
        for player in self.players.values():
            if player._source_group is None:
                continue
            try:
                current = self.policy.group_snapshot(topology, player.zone.uid)
            except SecurityError:
                current = None
            if current != player._source_group:
                for uid, _ in player._source_group.members:
                    if peer := self.players.get(uid):
                        peer._group_selection_required = True
                player._release_plex()
                player.state = "stopped"
                player._wake()

    async def invoke(self, player, method, args, kwargs):
        op = self.operation()
        if op is not None:
            if not op.scope.address(player.zone.uid):
                raise SecurityError("Operation escaped the selected group")
            return await method(player, *args, **kwargs)
        async with self.lock:
            try:
                scope = await self.policy.checked_group(player._topology, player.zone.uid)
                self.invalidate(player._topology)
                owner = self.players.get(scope.coordinator_uid)
                if owner is None:
                    raise SecurityError("Group coordinator is not managed by this bridge")
                if (method.__name__ in self.TRANSPORT and method.__name__ != "play_media"
                        and (player._group_selection_required or owner._group_selection_required
                             or (len(scope.members) > 1 and owner._source_group != scope))):
                    raise SecurityError("Group changed or has no Plex session; select fresh Plex media")
                token = self.active.set(Operation(scope, asyncio.current_task()))
                try:
                    if method.__name__ in self.TRANSPORT and owner is not player:
                        result = await getattr(owner, method.__name__)(*args, **kwargs)
                    elif method.__name__ == "refresh" and owner is not player:
                        # Followers mirror the coordinator's timeline but read
                        # only their own volume/mute. They never refill/report.
                        with contextlib.suppress(UPnPError, TimeoutError):
                            raw = await player.player().get_volume()
                            player.volume = min(100, round(raw * 100 / max(1, player.config.volume_limit)))
                            player.muted = await player.player().get_mute()
                        result = None
                    else:
                        result = await method(player, *args, **kwargs)
                    if (method.__name__ == "play_media" and owner.current is not None
                            and not owner.last_error and owner._source_group == scope):
                        for uid, _ in scope.members:
                            if peer := self.players.get(uid):
                                peer._group_selection_required = False
                    if method.__name__ != "refresh":
                        player.last_error = owner.last_error if method.__name__ in self.TRANSPORT else ""
                    return result
                finally:
                    self.active.reset(token)
                    for uid, _ in scope.members:
                        if peer := self.players.get(uid):
                            peer._wake()
            except SecurityError as error:
                self.invalidate(player._topology)
                player.last_error = str(error)
                player._wake()
                raise

    async def guard(self, player, url):
        op = self.operation()
        if op is None:
            raise SecurityError("No active approved group operation")
        scope = await self.policy.checked_group(player._topology, player.zone.uid)
        if scope != op.scope:
            raise SecurityError("Group changed during playback; select fresh Plex media")
        parsed = urlsplit(url)
        if parsed.path == "/MediaRenderer/AVTransport/Control":
            expected = scope.coordinator_ip
        elif parsed.path == "/MediaRenderer/RenderingControl/Control":
            expected = scope.address(player.zone.uid)
        else:
            raise SecurityError("Group operation does not permit this Sonos mutation")
        if parsed.hostname != expected:
            raise SecurityError("Mutation would affect a different room or coordinator")
