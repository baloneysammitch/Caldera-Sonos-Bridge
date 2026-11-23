"""Spotify Connect uses a virtual transport and Track=0, independently of Q:0."""
import asyncio

import pytest

from calderabridge.security import SecurityError
from calderabridge.soap import UPnPError

from .test_player import play_params
from .test_queue_ownership import music

SPOTIFY = 'x-sonos-vli:RINCON_AAA01400:2,spotify:example'


@pytest.fixture(autouse=True)
def fast_session_timing(monkeypatch):
    import calderabridge.player as module
    for name, value in [('VIRTUAL_RELEASE_QUIET_SECONDS', .025), ('VIRTUAL_RELEASE_TIMEOUT_SECONDS', .12),
                        ('VIRTUAL_START_CONFIRM_SECONDS', .04), ('VIRTUAL_POLL_SECONDS', .005)]:
        monkeypatch.setattr(module, name, value, raising=False)


def cloud_source(fake, monkeypatch):
    original = fake._GetPositionInfo
    fake.av_transport_uri = SPOTIFY
    fake.transport_state = 'PLAYING'

    def position(args):
        data = original(args)
        if fake.av_transport_uri == SPOTIFY:
            data.update(Track='0', TrackURI=SPOTIFY)
        return data
    monkeypatch.setattr(fake, '_GetPositionInfo', position)
    monkeypatch.setattr(fake, '_GetMediaInfo', lambda args: {'CurrentURI': fake.av_transport_uri}, raising=False)


async def test_track_zero_external_source_releases_false_plex_timeline(player, fake_sonos, fake_plex, monkeypatch):
    await player.play_media(play_params(fake_plex))
    cloud_source(fake_sonos, monkeypatch)
    fake_sonos.calls.clear()
    await player.refresh()
    assert player.current is None
    assert not player._loaded and not player.queue.tracks
    assert music(player).get('state') == 'stopped'
    assert not any(not a.startswith('Get') for a in fake_sonos.actions())


@pytest.mark.parametrize('command', ['play', 'pause', 'stop', 'skip_next', 'skip_previous', 'seek_to'])
async def test_stale_plex_controls_never_operate_spotify(player, fake_sonos, fake_plex, monkeypatch, command):
    await player.play_media(play_params(fake_plex))
    cloud_source(fake_sonos, monkeypatch)
    fake_sonos.calls.clear()
    with pytest.raises(SecurityError):
        await getattr(player, command)(*[1000] if command == 'seek_to' else [])
    assert not any(not a.startswith('Get') for a in fake_sonos.actions())


async def test_late_client_stop_after_ownership_loss_leaves_spotify_playing(player, fake_sonos, fake_plex, monkeypatch):
    await player.play_media(play_params(fake_plex))
    cloud_source(fake_sonos, monkeypatch)
    await player.refresh()
    fake_sonos.calls.clear()
    with pytest.raises(SecurityError):
        await player.stop()
    assert fake_sonos.transport_state == 'PLAYING'
    assert not any(not a.startswith('Get') for a in fake_sonos.actions())


async def test_explicit_play_releases_cloud_source_before_switching_to_local_queue(player, fake_sonos, fake_plex, monkeypatch):
    cloud_source(fake_sonos, monkeypatch)
    original = fake_sonos._SetAVTransportURI

    def sticky(args):
        if fake_sonos.av_transport_uri == SPOTIFY and fake_sonos.transport_state == 'PLAYING':
            return {}
        return original(args)
    monkeypatch.setattr(fake_sonos, '_SetAVTransportURI', sticky)
    await player.play_media(play_params(fake_plex))
    assert fake_sonos.av_transport_uri == player.coordinator().queue_uri()
    assert fake_sonos.actions().index('EndDirectControlSession') < fake_sonos.actions().index('SetAVTransportURI')
    assert fake_sonos.transport_state == 'PLAYING' and player.current.title == 'Track 1'


async def test_unconfirmed_source_switch_is_not_reported_as_plex_playback(player, fake_sonos, fake_plex, monkeypatch):
    cloud_source(fake_sonos, monkeypatch)
    monkeypatch.setattr(fake_sonos, '_SetAVTransportURI', lambda args: {})
    await player.play_media(play_params(fake_plex))
    assert player.state == 'stopped' and player.current is None
    assert player.last_error and 'Play' not in fake_sonos.actions()


async def test_rejected_start_is_not_reported_as_playing(player, fake_sonos, fake_plex):
    fake_sonos.errors['Play'] = UPnPError(701, 'Transition not available')
    await player.play_media(play_params(fake_plex))
    assert player.state == 'stopped' and player.last_error


@pytest.mark.parametrize('mode', ['queue', 'direct'])
@pytest.mark.parametrize('state', ['PLAYING', 'PAUSED_PLAYBACK'])
async def test_virtual_session_cannot_reclaim_an_explicit_plex_selection(
    player, fake_sonos, fake_plex, monkeypatch, mode, state
):
    player.config.mode = mode
    cloud_source(fake_sonos, monkeypatch)
    fake_sonos.transport_state = state
    lease_active = True
    original_play = fake_sonos._Play
    original_release = fake_sonos._EndDirectControlSession

    def release(args):
        nonlocal lease_active
        lease_active = False
        original_release(args)

    def reclaim():
        fake_sonos.av_transport_uri = SPOTIFY
        fake_sonos.transport_state = 'PAUSED_PLAYBACK'

    def play(args):
        original_play(args)
        # Real Kitchen accepts Play, then its retained virtual session restores
        # Spotify after the immediate source check has already passed.
        if lease_active:
            asyncio.get_running_loop().call_later(.01, reclaim)

    monkeypatch.setattr(fake_sonos, '_EndDirectControlSession', release)
    monkeypatch.setattr(fake_sonos, '_Play', play)
    await player.play_media(play_params(fake_plex))
    await asyncio.sleep(.03)
    await player.refresh()
    assert player.current is not None and player.current.title == 'Track 1'
    assert fake_sonos.transport_state == 'PLAYING'
    assert fake_sonos.av_transport_uri != SPOTIFY


@pytest.mark.parametrize('mode', ['queue', 'direct'])
async def test_failed_virtual_session_release_preserves_the_native_queue(
    player, fake_sonos, fake_plex, monkeypatch, mode
):
    player.config.mode = mode
    cloud_source(fake_sonos, monkeypatch)
    fake_sonos.queue = [(SPOTIFY, '')]
    original_queue = list(fake_sonos.queue)
    fake_sonos.errors['EndDirectControlSession'] = UPnPError(501, 'Session release failed')
    await player.play_media(play_params(fake_plex))
    assert player.state == 'stopped' and player.last_error
    assert fake_sonos.queue == original_queue
    assert 'RemoveAllTracksFromQueue' not in fake_sonos.actions()
    assert 'SetAVTransportURI' not in fake_sonos.actions()
    assert 'Play' not in fake_sonos.actions()


@pytest.mark.parametrize('mode', ['queue', 'direct'])
async def test_release_acknowledgement_does_not_allow_queue_edits_before_settling(
    player, fake_sonos, fake_plex, monkeypatch, mode
):
    player.config.mode = mode
    cloud_source(fake_sonos, monkeypatch)
    settled = False
    premature = []
    original_call = fake_sonos.call
    original_release = fake_sonos._EndDirectControlSession

    def finish_release():
        nonlocal settled
        settled = True

    def release(args):
        original_release(args)  # URI switches immediately; session cleanup is asynchronous.
        asyncio.get_running_loop().call_later(.015, finish_release)

    async def observed_call(url, service, action, args):
        if action in {'RemoveAllTracksFromQueue', 'SetAVTransportURI', 'Play'} and not settled:
            premature.append(action)
        return await original_call(url, service, action, args)

    monkeypatch.setattr(fake_sonos, '_EndDirectControlSession', release)
    monkeypatch.setattr(fake_sonos, 'call', observed_call)
    await player.play_media(play_params(fake_plex))
    assert not premature, 'Speaker was edited before its released session settled'
    assert settled and player.state == 'playing'


@pytest.mark.parametrize('mode', ['queue', 'direct'])
async def test_release_that_never_leaves_virtual_input_preserves_the_queue(
    player, fake_sonos, fake_plex, monkeypatch, mode
):
    player.config.mode = mode
    cloud_source(fake_sonos, monkeypatch)
    fake_sonos.queue = [(SPOTIFY, '')]
    monkeypatch.setattr(fake_sonos, '_EndDirectControlSession', lambda args: {})
    await player.play_media(play_params(fake_plex))
    assert player.state == 'stopped' and player.last_error
    assert fake_sonos.queue == [(SPOTIFY, '')]
    assert 'RemoveAllTracksFromQueue' not in fake_sonos.actions()
    assert 'SetAVTransportURI' not in fake_sonos.actions()
    assert 'Play' not in fake_sonos.actions()


@pytest.mark.parametrize('mode', ['queue', 'direct'])
async def test_delayed_source_rebound_during_start_is_reported_as_failure(
    player, fake_sonos, fake_plex, monkeypatch, mode
):
    player.config.mode = mode
    cloud_source(fake_sonos, monkeypatch)
    original_play = fake_sonos._Play

    def reclaim():
        fake_sonos.av_transport_uri = SPOTIFY
        fake_sonos.transport_state = 'PAUSED_PLAYBACK'

    def play(args):
        original_play(args)
        asyncio.get_running_loop().call_later(.01, reclaim)

    monkeypatch.setattr(fake_sonos, '_Play', play)
    await player.play_media(play_params(fake_plex))
    assert player.state == 'stopped' and player.last_error
    assert player.current is None and not player.queue.tracks
    assert fake_sonos.av_transport_uri == SPOTIFY
    assert [a for a in fake_sonos.actions() if not a.startswith('Get')][-1] == 'Play'
