# Caldera Sonos Bridge — maintained security fork

Play a local Plex music library on a configured Sonos speaker from Plexamp.
This fork of [Lewis Menzies' Caldera Sonos Bridge](https://github.com/meltface-80/Caldera-Sonos-Bridge)
keeps its GPL-3.0-or-later license and stable player identities. Fork version: **0.1.19**.

This is an experimental, independently maintained fork. It is not a Plex or Sonos
product, and a passing package scan is not a guarantee of security. Existing Sonos
apps can still change grouping independently of this bridge.

## Security changes

- Plex addresses, port and server identity are configured by the administrator.
  Controller-supplied destinations and arbitrary media paths are rejected. Plex
  requests never follow redirects; plex.direct names are mapped to the explicitly
  configured literal LAN address without trusting DNS supplied by a controller.
- Playback requires a Plex credential accepted by that server. On startup the
  bridge verifies the server identity and refuses servers that accept an invalid
  token. A controller that successfully authenticates is paired to its source IP
  and client identifier for twelve hours, allowing subsequent credentialless
  Companion commands used by native clients. Those requests must carry a custom
  controller header or an approved browser Origin, preventing cross-site images
  and forms from turning a known client identifier into a playback command. Private pairing records survive a
  restart; credentials are never stored in those records.
- Discovery and timeline reads remain available within explicitly approved
  controller networks. They do not authorize playback. Browser Origins and player
  Host headers are checked, and CORS is limited to exact approved origins.
- Speakers are bound to administrator-configured UID/address pairs. Unsigned SSDP
  announcements cannot add destinations. Every mutating Sonos SOAP call checks
  fresh topology and rejects grouped rooms by default, including a coordinator
  with followers. Failure to refresh topology fails closed.
- Command IDs are bounded and validated, and timeline XML attributes are escaped.
  SOAP debug logging omits arguments, which can contain Plex credentials.
  The admin page also escapes its saved-settings query banner.
- Admin writes are disabled unless a separate private administrator bearer-token
  file is configured. The default UI is a read-only status page. Settings JSON
  cannot override network/controller trust fields.
- Self-updating and its HTTP endpoints are disabled. Do not mount a Docker socket.
  Use reviewed, pinned image replacements. Response sizes, failed authentication
  attempts, controller pairs and callback subscriptions are bounded.

These defaults intentionally change the original project's open-LAN trust model.
Use one configured room for an initial trial. Browser discovery and phone playback
should be checked on the actual network when adding devices. If the added rooms
already appear and play, no separate PIN linking is needed. Some clients require
account-based discovery instead; that optional fallback registers each player
under its stable room identifier. An unrelated server token does not create a
new device registration.

## Native queue changes

Before loading a Plex queue, native Sonos playback mode is reset to `NORMAL`.
Plex already supplies the playlist order, including its own shuffle. Retaining
native shuffle can reorder added tracks and break the URI/track-number mapping
on the next song; repeat-one can prevent advancement. A failed mode reset leaves
the existing native queue intact. Other rooms' modes are untouched.

For queue playback, the bridge checks the speaker's current media URL against
the URL it enqueued at that position. If another controller replaces the native
queue or source, the old Plex queue identity is discarded. This prevents stale
titles, false Plex progress reports and refilling somebody else's queue. Native
audio continues untouched; the Companion timeline becomes stopped until fresh
Plex media is selected. It does not reconstruct a Plex queue from unrelated
Sonos metadata. Empty URLs during a track transition do not discard ownership.

Spotify Connect can play from a virtual source while the local queue still
contains Plex tracks. Its position response may report track number zero.
That source mismatch now releases Plex ownership, including cached controls:
a late Plex pause/stop/skip cannot operate the unrelated service. A fresh Plex
media selection stops an active external source, selects the local queue, and
confirms that transport selection before seeking or playing. Rejected starts
are reported as failures instead of successful Plex playback.

A fresh selection also explicitly ends an existing `x-sonos-vli:` direct-control
session before loading audio, in queue and direct modes. Stopping Spotify alone
does not end that session: a real Kitchen test accepted the Plex queue, played
briefly, then restored the paused Spotify input about one second later. Calling
Sonos `EndDirectControlSession` released it and allowed sustained Plex playback.
The call uses the same fresh topology/address guards as other mutations. A
failed release aborts before replacing the native queue. Ordinary cached
transport commands never end an unrelated session.

Sonos can acknowledge that release before its cleanup is finished. Fresh
virtual-input handoffs now require three continuous seconds without a virtual
source before editing the queue (eight-second release limit), then observe the
new source for 1.5 seconds after Play. A delayed switch away is reported as a
failed start without trying to reclaim the other service. Ordinary Plex-to-Plex
selections do not incur these waits.

## Approved native groups

`ALLOW_GROUP_PLAYBACK=true` explicitly permits existing native groups only when
**every visible member and the coordinator** has its configured UID/address.
This administrator-only option defaults to false and cannot be set through the
settings UI/JSON. Keep `REQUIRE_STANDALONE=true`; group support validates the
whole group rather than disabling topology checks. Hidden native bonded partners
and surrounds retain their existing treatment. No room is automatically regrouped.

Either member's Plex player controls the coordinator's single queue/session.
Grouped players mirror its track/progress, while volume/mute remain local to the
selected room and retain the configured ceiling. Queue operations and state
reconciliation are serialized; only the coordinator refills and reports progress.
Every SOAP mutation rechecks fresh group membership, coordinator and addresses
against the operation's immutable snapshot. A change aborts subsequent mutations.
A changed group, or a group after a bridge restart, needs a fresh media selection;
cached controls cannot silently resume a different group. Unrelated native audio
is still protected by URI ownership checks and the virtual-session release wait.


Speaker reappearance is handled without entering playback reconciliation from
inside a topology callback. The regular state worker reads the newly added room
on its next pass. This avoids recursively acquiring the group-operation lock,
which previously left the settings page reachable while every room's playback
commands waited indefinitely. Fresh topology checks still guard every mutation.

## Configuration

Create a private environment file using your own addresses and identifiers:

```dotenv
BRIDGE_NAME=Caldera Sonos Bridge
BRIDGE_IP=192.0.2.10
SETTINGS_BIND=127.0.0.1
HTTP_PORT=32700
PLAYER_PORT_BASE=32701
PLEX_SERVER_ADDRESS=192.0.2.10
PLEX_SERVER_PORT=32400
PLEX_SERVER_MACHINE_ID=your-existing-plex-machine-identifier
CONTROLLER_NETWORKS=192.0.2.0/24,127.0.0.1/32
ALLOWED_ORIGINS=https://app.plex.tv,http://192.0.2.10:32400
SONOS_DEVICES=RINCON_EXAMPLE01400=192.0.2.20
SONOS_HOSTS=192.0.2.20
INCLUDE_ZONES=Office
NAME_SUFFIX= (Sonos trial)
REQUIRE_STANDALONE=true
VOLUME_LIMIT=25
CONFIG_DIR=/config
```

The addresses above are documentation examples; replace them. `BRIDGE_NAME` sets
the visible bridge/product label; `NAME_SUFFIX` may be empty for plain room names. The Plex machine
identifier is available from the local server's `/identity` endpoint. Give the
config directory to UID/GID 10001, with mode 0700. Back up identity, settings,
controller-pair and port-assignment files together. Do not put tokens into Git or
images. Changing a controller's IP or client identifier requires a new authenticated
media request. Revoking a Plex token does not automatically revoke an existing
credentialless pairing before its twelve-hour expiry; remove `controllers.json`
and restart when idle to revoke all pairs immediately.

Build and inspect the image, then use its immutable local ID:

```bash
docker build -t caldera-sonos-bridge:reviewed .
docker image inspect caldera-sonos-bridge:reviewed --format '{{.Id}}'
```

Run on Linux with host networking for Plex GDM. Use a persistent `/config` bind
mount; drop all capabilities, enable no-new-privileges and a read-only root, and
apply memory/process limits. Only the player port and GDM should be reachable
from approved LAN clients. The status page defaults to loopback; if a separate
proxy is used, bind it only to that private interface. Terminate TLS at your
existing reverse proxy. Introduce no WAN forward or public admin route.

If a room is missing from account-based discovery, run `python -m calderabridge.link --uid RINCON_EXAMPLE01400
--name "Kitchen (Sonos)"` with the same environment/config mount. Repeat only for
missing allowlisted rooms, entering each code at https://plex.tv/link. Each room
has a separately revocable credential in `players/<stable-room-uuid>.json` (0600,
parent 0700). Existing `plex.json` identities remain supported without relinking
or changing their UUID. The CLI retains already linked credentials. Start/restart
the bridge after linking is complete and playback is idle.

List every playable room's exact UID/IP in `SONOS_DEVICES`, separated by commas,
and its IP in `SONOS_HOSTS`. `INCLUDE_ZONES` accepts comma-separated room names.
Retain port assignments in `ports.json` and allow only those player ports through
the LAN firewall. Bonded pairs and home-theater satellites stay in their native
Sonos room and appear as one player; invisible satellites are not added as
independent endpoints. The standalone guard permits those native bonds while
rejecting groups containing other playable rooms. Set `UNGROUP_ON_PLAY=false`
to preserve native grouping. This does not bypass the fresh topology guard.

Optional administrator API access requires `ADMIN_TOKEN_FILE` pointing to a
process-owned 0600 file containing at least 32 random characters. Supply it in an
`Authorization: Bearer ...` header. Neither browser forms nor a Plex playback
token bypass that requirement. Do not enable this on an exposed route.

The read-only `/healthz` endpoint checks every configured room's transport in
parallel, with a three-second timeout per room. It returns HTTP 503 if a room is
missing or unreachable and HTTP 200 only when all configured rooms respond.
It sends no playback/grouping commands and exposes no Plex credentials. Use it
for an uptime monitor over the same private status interface/proxy.

## Tests and maintenance

```bash
python -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.lock
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
.venv/bin/ruff check calderabridge tests
```

Runtime dependencies are pinned with artifact hashes in `requirements.lock`.
CI builds without publishing; image publication is an explicit manual workflow.
No upstream issue/PR is automatically filed by the application or tests.

Restart recovery preserves the room identity, ports and paired-controller records.
The bridge can resume an existing native Sonos queue if its current URI belongs
to the configured Plex server. Full Plex queue context is not persisted: select
fresh media to rebuild/extend that context after a process restart.

Playback-state reconciliation preserves elapsed progress when pausing and resets
the interpolation clock on resume, so time spent paused is not counted as music.
Rejected/timed-out pause, resume, stop and seek commands return HTTP 503 and keep
the last observed state; paused volume/mute changes wake waiting timeline polls.
These paths have synthetic speaker/controller regression coverage. They do not
establish that every Plexamp client or external-source/restart scenario stays in
sync; full Plex queue context remains process-local.

### Uptime and speaker readiness

Use `GET /livez` for bridge uptime. It checks the running lifecycle, HTTP
session and five background workers without contacting Sonos or Plex. A missing
or powered-off speaker, even the entire household, does not fail this check.
A stopped worker or shutting-down bridge returns HTTP 503.

`GET /healthz` retains strict speaker readiness: it probes every configured
room with read-only requests and returns HTTP 503 when any room is missing or
unreachable. Its `rooms` array identifies the affected room. Keep this diagnostic
separate from the bridge uptime alert; it does not restart or control speakers.

### Account discovery verification

A room is marked published only when Plex's controller resource directory lists
its exact player identity and LAN connection. An HTTP 200 device update alone
is insufficient. The existing 15-minute publication loop refreshes and verifies
entries even when their addresses have not changed. Missing/stale directory
entries clear the room's published indicator and log a warning; they do not
change `/livez` or `/healthz`. Failed cloud updates retain saved authorizations
and device records for retry. Only explicit unlinking revokes a registration.

An already-authorized device can exist in Plex's device list while being absent
from its controller directory. Recreating four affected registrations repaired
a real household on December 5 while retaining room identifiers/ports. The
backend cause was not established; changing the speaker model, PIN form or
connection encoding was not demonstrated necessary. Keep existing credentials
private and verify directory visibility before declaring linking successful.
