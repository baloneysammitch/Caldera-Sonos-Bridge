"""Approved-group transport, shared queue ownership and fail-closed regrouping."""
import asyncio
import time
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

import pytest
from aiohttp.test_utils import TestClient, TestServer

from calderabridge.companion import TimelineSubscribers, create_app
from calderabridge.groups import GroupPlayback
from calderabridge.player import RoomPlayer
from calderabridge.plexapi import PlexClient
from calderabridge.security import NetworkPolicy, SecurityError
from calderabridge.sonos import ZoneInfo

from .conftest import FakeSonos
from .test_player import play_params

A, B, C = 'RINCON_AAA01400', 'RINCON_BBB01400', 'RINCON_CCC01400'


class Topology:
    def __init__(self):
        self.zones = {A: ZoneInfo(A, 'Kitchen', '192.168.1.10', A, 'group-1'),
                      B: ZoneInfo(B, 'TV Room', '192.168.1.20', A, 'group-1')}
        self.last_refresh = 0
        self.last_refresh_ok = False
        self.healthy = True
        self.stale = False

    async def refresh(self):
        self.last_refresh = time.monotonic() - (10 if self.stale else 0)
        self.last_refresh_ok = self.healthy
        return False

    def zone(self, uid):
        return self.zones.get(uid)

    def all_zones(self):
        return list(self.zones.values())

    def coordinator_for(self, uid):
        z = self.zone(uid)
        return self.zone(z.coordinator_uid or z.uid) if z else None


class Router:
    def __init__(self, devices):
        self.devices = devices
        self.mutation_guard = None
        self.after = None

    async def call(self, url, service, action, args):
        if self.mutation_guard and not action.startswith(('Get', 'Browse')):
            await self.mutation_guard(url)
        result = await self.devices[urlsplit(url).hostname].call(url, service, action, args)
        if self.after:
            await self.after(action)
        return result


@pytest.fixture
async def group(config, fake_plex):
    import aiohttp
    config.allow_group_playback = True
    config.sonos_devices = {A: '192.168.1.10', B: '192.168.1.20', C: '192.168.1.30'}
    config.volume_limit = 25
    topology = Topology()
    devices = {'192.168.1.10': FakeSonos(A), '192.168.1.20': FakeSonos(B)}
    players = {}
    manager = GroupPlayback(config, players)
    async with aiohttp.ClientSession() as session:
        plex = PlexClient(session, policy=NetworkPolicy(config))
        for i, uid in enumerate([A, B]):
            players[uid] = RoomPlayer(config, topology.zone(uid), topology, Router(devices), plex,
                                      32701+i, groups=manager)
        yield config, topology, devices, players, manager


async def test_group_policy_is_opt_in_and_not_editable(config, monkeypatch):
    assert not config.allow_group_playback
    config.apply({'allow_group_playback': True})
    assert not config.allow_group_playback
    monkeypatch.setenv('ALLOW_GROUP_PLAYBACK', 'true')
    assert type(config).from_env().allow_group_playback


@pytest.mark.parametrize('selected', [A, B])
async def test_either_member_loads_and_controls_one_coordinator_queue(group, fake_plex, selected):
    _, _, devices, players, _ = group
    await players[selected].play_media(play_params(fake_plex))
    assert devices['192.168.1.10'].transport_state == 'PLAYING'
    assert devices['192.168.1.10'].actions().count('RemoveAllTracksFromQueue') == 1
    assert not devices['192.168.1.20'].calls
    for p in players.values():
        status = p.status()
        assert status['state'] == 'playing' and status['queueLength'] == 3
        assert status['nowPlaying']['title'] == 'Track 1'
        music = next(n for n in ET.fromstring(p.timeline_xml()) if n.get('type') == 'music')
        assert music.get('state') == 'playing' and music.get('ratingKey') == '101'
    await players[B].pause()
    assert devices['192.168.1.10'].transport_state == 'PAUSED_PLAYBACK'
    await players[A].play()
    await players[B].skip_next()
    await players[A].refresh()
    await players[B].refresh()
    assert players[B].status()['nowPlaying']['title'] == 'Track 2'
    assert not any(a in {'RemoveAllTracksFromQueue', 'AddURIToQueue', 'Play', 'Next', 'Pause'}
                   for a in devices['192.168.1.20'].actions())
    assert 'BecomeCoordinatorOfStandaloneGroup' not in devices['192.168.1.10'].actions()


async def test_member_volume_and_mute_remain_local(group, fake_plex):
    _, _, devices, players, _ = group
    await players[B].play_media(play_params(fake_plex))
    await players[B].set_volume(80)
    await players[B].set_mute(True)
    assert devices['192.168.1.20'].volume == 20 and devices['192.168.1.20'].mute
    assert devices['192.168.1.10'].volume == 20 and not devices['192.168.1.10'].mute
    await players[B].refresh()
    assert players[B].status()['volume'] == 80 and players[B].status()['mute']
    assert players[A].status()['nowPlaying'] == players[B].status()['nowPlaying']


@pytest.mark.parametrize('fault', ['unknown', 'member-address', 'coordinator-address', 'missing-coordinator',
                                    'stale', 'unavailable', 'inconsistent-group', 'duplicate-address'])
async def test_invalid_group_rejected_before_any_mutation_or_queue_replacement(group, fake_plex, fault):
    config, topology, devices, players, _ = group
    if fault == 'unknown':
        topology.zones['OTHER'] = ZoneInfo('OTHER', 'Unapproved', '192.168.1.99', A, 'group-1')
    elif fault == 'member-address':
        topology.zones[B].ip = '192.168.1.99'
    elif fault == 'coordinator-address':
        topology.zones[A].ip = '192.168.1.99'
    elif fault == 'missing-coordinator':
        del topology.zones[A]
    elif fault == 'stale':
        topology.stale = True
    elif fault == 'unavailable':
        topology.healthy = False
    elif fault == 'inconsistent-group':
        topology.zones[B].group_id = 'other'
    elif fault == 'duplicate-address':
        config.sonos_devices[B] = '192.168.1.10'
        topology.zones[B].ip = '192.168.1.10'
        # Policy snapshots retain the original immutable configured bindings.
    with pytest.raises(SecurityError):
        await players[B].play_media(play_params(fake_plex))
    assert not any(d.calls for d in devices.values())
    assert not fake_plex.requests
    assert players[B].last_error


@pytest.mark.parametrize('selected', [A, B])
async def test_regroup_mid_load_aborts_before_following_mutations(group, fake_plex, selected):
    _, topology, devices, players, _ = group
    router = players[A]._soap
    async def regroup(action):
        if action == 'SetPlayMode':
            topology.zones['OTHER'] = ZoneInfo('OTHER', 'Unapproved', '192.168.1.99', A, 'group-1')
    router.after = regroup
    with pytest.raises(SecurityError):
        await players[selected].play_media(play_params(fake_plex))
    assert 'SetPlayMode' in devices['192.168.1.10'].actions()
    assert 'RemoveAllTracksFromQueue' not in devices['192.168.1.10'].actions()
    assert 'Play' not in devices['192.168.1.10'].actions()
    assert players[A].current is None


async def test_regroup_invalidates_cached_controls_even_after_becoming_standalone(group, fake_plex):
    _, topology, devices, players, _ = group
    await players[B].play_media(play_params(fake_plex))
    before = len(devices['192.168.1.10'].calls)
    topology.zones[B].coordinator_uid = B
    topology.zones[B].group_id = 'group-2'
    with pytest.raises(SecurityError):
        await players[A].stop()
    assert len(devices['192.168.1.10'].calls) == before
    assert players[A].current is None
    with pytest.raises(SecurityError):
        await players[B].play()
    await players[A].play_media(play_params(fake_plex))
    await players[A].pause()
    assert devices['192.168.1.10'].transport_state == 'PAUSED_PLAYBACK'


async def test_group_cached_controls_require_fresh_selection_after_restart(group):
    _, _, devices, players, _ = group
    with pytest.raises(SecurityError):
        await players[B].stop()
    assert not any(d.calls for d in devices.values())


async def test_simultaneous_member_requests_do_not_interleave_queue_loads(group, fake_plex):
    _, _, devices, players, _ = group
    active = 0
    overlapping = False
    router = players[A]._soap
    async def observe(action):
        nonlocal active, overlapping
        if action == 'RemoveAllTracksFromQueue':
            active += 1
            overlapping |= active > 1
            await asyncio.sleep(.01)
        if action == 'Play':
            active -= 1
    router.after = observe
    await asyncio.gather(*(players[uid].play_media(play_params(fake_plex)) for uid in [A, B]))
    assert not overlapping and active == 0
    assert devices['192.168.1.10'].actions().count('RemoveAllTracksFromQueue') == 2
    assert len(devices['192.168.1.10'].queue) == 3
    assert not devices['192.168.1.20'].calls


async def test_regroup_to_new_coordinator_uses_new_binding_on_fresh_selection(group, fake_plex):
    _, topology, devices, players, _ = group
    await players[A].play_media(play_params(fake_plex))
    topology.zones[A].coordinator_uid = B
    topology.zones[B].coordinator_uid = B
    await players[A].play_media(play_params(fake_plex))
    assert devices['192.168.1.20'].transport_state == 'PLAYING'
    assert players[A].current is None and players[B].current is not None
    assert players[A].status()['nowPlaying']['title'] == 'Track 1'
    await players[A].pause()
    assert devices['192.168.1.20'].transport_state == 'PAUSED_PLAYBACK'


async def test_follower_http_endpoint_authenticates_and_reports_coordinator_state(group, fake_plex):
    import aiohttp
    _, _, devices, players, _ = group
    async with aiohttp.ClientSession() as session:
        async with TestClient(TestServer(create_app(players[B], TimelineSubscribers(session)))) as client:
            assert (await client.get('/player/playback/pause')).status == 403
            headers = {'X-Plex-Client-Identifier': 'group-controller', 'X-Plex-Token': 'tok-123'}
            wrong_target = {**headers, 'X-Plex-Target-Client-Identifier': players[A].machine_identifier}
            assert (await client.get('/player/playback/playMedia', params=play_params(fake_plex), headers=wrong_target)).status == 403
            assert not any(d.calls for d in devices.values())
            response = await client.get('/player/playback/playMedia', params=play_params(fake_plex), headers=headers)
            assert response.status == 200
            response = await client.get('/player/timeline/poll', params={'wait':'0'}, headers=headers)
            music = next(n for n in ET.fromstring(await response.text()) if n.get('type') == 'music')
            assert music.get('state') == 'playing' and music.get('ratingKey') == '101'
            response = await client.get('/player/playback/pause', headers=headers)
            assert response.status == 200
            assert devices['192.168.1.10'].transport_state == 'PAUSED_PLAYBACK'


async def test_bonded_invisible_partners_are_preserved(group, fake_plex):
    _, topology, devices, players, _ = group
    topology.zones['BONDED'] = ZoneInfo('BONDED', 'Kitchen', '192.168.1.77', A, 'group-1', invisible=True)
    await players[B].play_media(play_params(fake_plex))
    assert devices['192.168.1.10'].transport_state == 'PLAYING'
    assert topology.zone('BONDED').coordinator_uid == A


@pytest.mark.parametrize('destination,path', [('192.168.1.20','/MediaRenderer/AVTransport/Control'),
                                             ('192.168.1.10','/MediaRenderer/RenderingControl/Control'),
                                             ('192.168.1.30','/MediaRenderer/AVTransport/Control'),
                                             ('192.168.1.20','/DeviceProperties/Control')])
async def test_guard_rejects_wrong_room_coordinator_or_mutation_path(group, destination, path):
    from calderabridge.groups import Operation
    _, topology, devices, players, manager = group
    scope = await manager.policy.checked_group(topology, B)
    token = manager.active.set(Operation(scope, asyncio.current_task()))
    try:
        with pytest.raises(SecurityError):
            await manager.guard(players[B], 'http://'+destination+':1400'+path)
    finally:
        manager.active.reset(token)
    assert not any(d.calls for d in devices.values())


async def test_mid_queue_coordinator_change_does_not_send_later_mutations(group, fake_plex):
    _, topology, devices, players, _ = group
    async def change(action):
        if action == 'AddURIToQueue':
            topology.zones[A].coordinator_uid = B
            topology.zones[B].coordinator_uid = B
    players[A]._soap.after = change
    with pytest.raises(SecurityError):
        await players[B].play_media(play_params(fake_plex))
    actions = devices['192.168.1.10'].actions()
    assert actions.count('AddURIToQueue') == 1 and 'Play' not in actions
    assert not devices['192.168.1.20'].calls


async def test_follower_poll_never_refills_or_reports_a_second_session(group, fake_plex):
    _, _, devices, players, _ = group
    fake_plex.tracks = 25
    await players[B].play_media(play_params(fake_plex))
    devices['192.168.1.10'].track_index = 8
    await players[A].refresh()
    queue_size = len(devices['192.168.1.10'].queue)
    reports = len(fake_plex.timelines)
    await players[B].refresh()
    assert len(devices['192.168.1.10'].queue) == queue_size > 12
    assert len(fake_plex.timelines) == reports


async def test_child_task_cannot_inherit_operation_and_bypass_serialization(group, fake_plex):
    _, _, devices, players, _ = group
    tasks = []
    async def spawn(action):
        if action == 'RemoveAllTracksFromQueue':
            tasks.append(asyncio.create_task(players[B].set_mute(True)))
            await asyncio.sleep(.01)
            assert not devices['192.168.1.20'].mute
    players[A]._soap.after = spawn
    await players[A].play_media(play_params(fake_plex))
    await asyncio.gather(*tasks)
    assert devices['192.168.1.20'].mute


async def test_unapproved_regroup_hides_stale_metadata_without_touching_audio(group, fake_plex):
    _, topology, devices, players, _ = group
    await players[A].play_media(play_params(fake_plex))
    topology.zones['OTHER'] = ZoneInfo('OTHER', 'Unapproved', '192.168.1.99', A, 'group-1')
    for p in players.values():
        music = next(n for n in ET.fromstring(p.timeline_xml()) if n.get('type') == 'music')
        assert music.get('state') == 'stopped' and not music.get('ratingKey')
        assert not music.get('playQueueID')
        assert p.status()['nowPlaying'] is None
    assert devices['192.168.1.10'].transport_state == 'PLAYING'


async def test_group_virtual_session_release_and_late_unrelated_controls(group, fake_plex, monkeypatch):
    from calderabridge import player as module
    for name in ['VIRTUAL_RELEASE_QUIET_SECONDS','VIRTUAL_START_CONFIRM_SECONDS','VIRTUAL_POLL_SECONDS']:
        monkeypatch.setattr(module,name,.001)
    _, _, devices, players, _ = group
    native = devices['192.168.1.10']
    native.av_transport_uri = 'x-sonos-vli:spotify:session'
    await players[B].play_media(play_params(fake_plex))
    actions = native.actions()
    assert actions.index('EndDirectControlSession') < actions.index('RemoveAllTracksFromQueue')
    native.queue = [('x-sonos-vli:spotify:other','')]
    native.track_index = 1
    native.av_transport_uri = 'x-sonos-vli:spotify:other'
    native.transport_state = 'PLAYING'
    before = len(native.calls)
    with pytest.raises(SecurityError):
        await players[B].stop()
    assert 'Stop' not in [action for action,_ in native.calls[before:]]
    assert native.transport_state == 'PLAYING'
