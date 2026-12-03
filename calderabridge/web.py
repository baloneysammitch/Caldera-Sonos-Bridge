# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 Lewis Menzies (Music Duck / MusicD)
"""The settings page, and the small JSON API behind it.

The sibling UPnP bridge serves a status page that answers "what can the bridge
see?".  This does the same, and adds the two things that only matter here: the
Plex account the rooms are published to, and settings that can be changed
without rewriting the ``docker run`` line.

Everything editable is written to the config volume, so it survives the
container being replaced on the next image pull.
"""

from __future__ import annotations

import hmac
import html
import logging
import os
from pathlib import Path

from aiohttp import web

from .config import BRIDGE_NAME, BRIDGE_VERSION, EDITABLE, STREAM_FORMATS
from .icon import ICON_SIZES
from .icon import render as render_icon
from .speakers import label as speaker_label
from .speakers import svg as speaker_svg

LOGGER = logging.getLogger(__name__)

BRIDGE_KEY: web.AppKey = web.AppKey("bridge")
ADMIN_AUTHORIZED = web.RequestKey("admin_authorized", bool)


def create_app(bridge) -> web.Application:
    admin_token = ""
    token_file = getattr(bridge.config, "admin_token_file", "")
    if token_file:
        path = Path(token_file)
        if path.stat().st_mode & 0o077 or path.stat().st_uid != os.getuid():
            raise ValueError("Admin credential must be private and owned by this process")
        admin_token = path.read_text().strip()
        if len(admin_token) < 32:
            raise ValueError("Admin credential must contain at least 32 characters")

    @web.middleware
    async def read_only_admin(request, handler):
        supplied = request.headers.get("Authorization", "")
        request[ADMIN_AUTHORIZED] = bool(
            admin_token and hmac.compare_digest(supplied, "Bearer " + admin_token)
        )
        if request.path.startswith("/update"):
            raise web.HTTPNotFound()
        if request.method not in ("GET", "HEAD") and not request[ADMIN_AUTHORIZED]:
            raise web.HTTPForbidden(text="Settings are administrator-managed")
        return await handler(request)

    app = web.Application(middlewares=[read_only_admin])
    app[BRIDGE_KEY] = bridge

    app.router.add_get("/", handle_page)
    app.router.add_get("/status.json", handle_status_json)
    app.router.add_get("/healthz", handle_health)
    app.router.add_get("/livez", handle_liveness)
    app.router.add_post("/settings", handle_save)
    app.router.add_post("/settings/reset", handle_reset)
    app.router.add_post("/plex/link", handle_link)
    app.router.add_get("/plex/link", handle_link_status)
    app.router.add_post("/plex/unlink", handle_unlink)
    app.router.add_get("/room/{uid}/icon.svg", handle_icon_svg)
    app.router.add_get("/room/{uid}/icon/{size}.png", handle_icon_png)
    return app


def _bridge(request: web.Request):
    return request.app[BRIDGE_KEY]


def _player(request: web.Request):
    player = _bridge(request).player_for_zone(request.match_info["uid"])
    if player is None:
        raise web.HTTPNotFound(text="Unknown room")
    return player


# ----------------------------------------------------------------------
# JSON
# ----------------------------------------------------------------------
async def handle_status_json(request: web.Request) -> web.Response:
    return web.json_response(await _bridge(request).status())


async def handle_liveness(request: web.Request) -> web.Response:
    result = _bridge(request).liveness()
    return web.json_response(result, status=200 if result["healthy"] else 503)


async def handle_health(request: web.Request) -> web.Response:
    result = await _bridge(request).health()
    return web.json_response(result, status=200 if result["healthy"] else 503)


async def handle_save(request: web.Request) -> web.Response:
    """Save settings, from either the form or a JSON body."""
    bridge = _bridge(request)
    if request.content_type == "application/json":
        payload = await request.json()
        updates = {k: v for k, v in payload.items() if k in EDITABLE}
    else:
        form = await request.post()
        updates = _from_form(form)

    changed = await bridge.apply_settings(updates)
    if request.content_type == "application/json":
        return web.json_response({"changed": sorted(changed)})
    raise web.HTTPFound("/?saved=" + str(len(changed)))


def _from_form(form) -> dict[str, object]:
    """Read the settings form.

    An unchecked checkbox sends nothing at all, so the booleans are read from
    the hidden marker the form posts alongside each one rather than from the
    presence of the key.
    """
    updates: dict[str, object] = {}
    for key in EDITABLE:
        if f"_present_{key}" not in form:
            continue
        if key in ("ungroup_on_play", "auto_update"):
            updates[key] = form.get(key, "") in ("on", "1", "true")
        else:
            updates[key] = form.get(key, "")
    return updates


async def handle_reset(request: web.Request) -> web.Response:
    form = await request.post()
    key = form.get("key", "")
    changed = await _bridge(request).reset_settings([key] if key else None)
    raise web.HTTPFound("/?reset=" + str(len(changed)))


async def handle_link(request: web.Request) -> web.Response:
    try:
        code = await _bridge(request).begin_link()
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=502)
    return web.json_response({"code": code.code, "url": code.url})


async def handle_link_status(request: web.Request) -> web.Response:
    return web.json_response(_bridge(request).link_status())


async def handle_unlink(request: web.Request) -> web.Response:
    await _bridge(request).unlink()
    raise web.HTTPFound("/")


# ----------------------------------------------------------------------
# Updates
# ----------------------------------------------------------------------
async def handle_update_status(request: web.Request) -> web.Response:
    return web.json_response(await _bridge(request).update_status())


async def handle_update_check(request: web.Request) -> web.Response:
    try:
        return web.json_response(await _bridge(request).check_for_update())
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=502)


async def handle_update_install(request: web.Request) -> web.Response:
    """Start the handover and answer at once.

    The answer has to be on its way before the work begins: installing means
    this container gives up the port this page is served on.
    """
    try:
        await _bridge(request).begin_update()
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=409)
    return web.json_response({"started": True})


# ----------------------------------------------------------------------
# Icons
# ----------------------------------------------------------------------
async def handle_icon_svg(request: web.Request) -> web.Response:
    player = _player(request)
    body = speaker_svg(
        player.icon_kind,
        player.stereo_pair,
        size=128,
        title=player.zone.model or speaker_label(player.icon_kind),
        auto_theme=True,
    )
    return web.Response(
        text=body, headers={"Content-Type": "image/svg+xml", "Cache-Control": "max-age=86400"}
    )


async def handle_icon_png(request: web.Request) -> web.Response:
    player = _player(request)
    try:
        size = int(request.match_info["size"])
    except ValueError as exc:
        raise web.HTTPNotFound(text="Unknown icon") from exc
    if size not in ICON_SIZES:
        raise web.HTTPNotFound(text="Unknown icon size")
    return web.Response(
        body=render_icon(size, player.icon_kind, player.stereo_pair),
        headers={"Content-Type": "image/png", "Cache-Control": "max-age=86400"},
    )


# ----------------------------------------------------------------------
# The page
# ----------------------------------------------------------------------
def _esc(value: object) -> str:
    return html.escape(str(value))


def _duration(ms: object) -> str:
    seconds = int(ms or 0) // 1000
    return f"{seconds // 60}:{seconds % 60:02d}"


def _plex_cell(status: dict, room: dict) -> str:
    """Whether a phone can reach this room.

    Worth its own column: a room registered on the account with no address is
    the one failure that makes a working player *disappear* from Plexamp
    rather than merely not appear.
    """
    if not status["plex"]["linked"]:
        return "<span class=dim>local network only</span>"
    if room.get("publishedUri"):
        return f"<span class=ok>published</span><br><span class=dim>{_esc(room['publishedUri'])}</span>"
    return (
        "<span class=bad>not published</span><br>"
        "<span class=dim>a phone will not see this room</span>"
    )


def _update_card(status: dict) -> str:
    """Where the running version stands, and what can be done about it."""
    update = status.get("update") or {}
    version = _esc(update.get("version") or BRIDGE_VERSION)
    image = _esc(update.get("image") or "")
    lines = [f"<p>Running <strong>v{version}</strong>"]
    if image:
        lines.append(f" from <code>{image}</code>")
    lines.append(".</p>")

    if update.get("state") == "installing":
        return (
            "<section class=card id=updates><h2>Updates</h2>"
            + "".join(lines)
            + "<p class=ok id=updatemsg>Installing. This page will come back on its "
            "own once the new version is running.</p></section>"
        )
    if update.get("state") == "failed":
        lines.append(f"<p class=bad>{_esc(update.get('message'))}</p>")

    if not update.get("canInstall"):
        lines.append(
            f"<p class=note>{_esc(update.get('reason') or '')}</p>"
            "<p class=note>To let the bridge update itself, add "
            "<code>-v /var/run/docker.sock:/var/run/docker.sock</code> to the "
            "<code>docker run</code> line. That is root on the host, so it is "
            "off unless you ask for it.</p>"
        )
    elif not update.get("checkable"):
        lines.append(f"<p class=note>{_esc(update.get('reason') or '')}</p>")
    elif update.get("updateAvailable"):
        lines.append("<p class=ok>A newer image is published.</p>")
    elif update.get("lastChecked"):
        lines.append(f"<p class=dim>Up to date, as of {_esc(update.get('lastChecked'))}.</p>")
    if update.get("error"):
        lines.append(f"<p class=dim>{_esc(update.get('error'))}</p>")

    buttons = ["<button type=button class=link id=checkbtn>Check now</button>"]
    if update.get("canInstall"):
        label = "Install update" if update.get("updateAvailable") else "Reinstall"
        buttons.insert(0, f"<button type=button class=primary id=updatebtn>{label}</button>")
    lines.append(f"<div class=actions>{''.join(buttons)}</div>")
    lines.append('<p class=note id=updatemsg style="display:none"></p>')
    return "<section class=card id=updates><h2>Updates</h2>" + "".join(lines) + "</section>"


def _rooms_table(status: dict) -> str:
    rows = []
    for room in status["rooms"]:
        icon = speaker_svg(
            str(room["iconKind"]),
            bool(room["stereoPair"]),
            size=30,
            title=str(room["model"]) or speaker_label(str(room["iconKind"])),
        )
        model = str(room["model"]) or "-"
        if room["stereoPair"]:
            model += " (stereo pair)"

        playing = room.get("nowPlaying")
        if playing:
            now = (
                f"<strong>{_esc(playing['title'])}</strong><br>"
                f"<span class=dim>{_esc(playing['artist'])}"
                f" &middot; {_duration(playing['positionMs'])}"
                f" / {_duration(playing['durationMs'])}</span>"
            )
        elif room["lastError"]:
            now = f"<span class=bad>{_esc(room['lastError'])}</span>"
        else:
            now = "<span class=dim>-</span>"

        # Every cell carries the heading it sits under.  On a phone the table
        # stops being a table - the headings go away and each cell labels
        # itself - which is the only way six columns fit a 360px screen
        # without either a sideways scroll or one word per line.
        rows.append(
            "<tr>"
            f'<td class=player data-label="Player"><span class=room>'
            f"<span class=glyph>{icon}</span>"
            f"<span><strong>{_esc(room['playerName'])}</strong>"
            f"<br><span class=dim>{_esc(model)}</span></span></span></td>"
            f'<td data-label="Sonos">{_esc(room["sonosIp"])}'
            f"<span class=dim> &middot; port {room['port']}</span></td>"
            f'<td data-label="On Plex">{_plex_cell(status, room)}</td>'
            f'<td data-label="Coordinator">{_esc(room["coordinator"])}</td>'
            f'<td data-label="State"><span class="pill {_esc(room["state"])}">'
            f"{_esc(room['state'])}</span></td>"
            f'<td data-label="Now playing">{now}</td>'
            f'<td data-label="Volume">{room["volume"]}'
            f"{' (muted)' if room['mute'] else ''}</td>"
            "</tr>"
        )

    if not rows:
        rows.append(
            '<tr><td class=empty colspan="7">No Sonos rooms found yet. Check that the '
            "container runs with <code>--network host</code>, or set "
            "<code>SONOS_HOSTS</code> to one player's IP address.</td></tr>"
        )
    return "".join(rows)


def _field(name: str, label: str, control: str, note: str, overridden: bool) -> str:
    badge = (
        ' <span class=badge title="Set here, not from the environment">saved</span>'
        if overridden
        else ""
    )
    reset = (
        f'<form method=post action="/settings/reset" class=inline>'
        f'<input type=hidden name=key value="{_esc(name)}">'
        f"<button class=link type=submit>reset</button></form>"
        if overridden
        else ""
    )
    return (
        f'<div class=field><label for="{_esc(name)}">{_esc(label)}{badge}</label>'
        f"{control}<p class=note>{note} {reset}</p></div>"
    )


def _text_input(name: str, value: object, placeholder: str = "") -> str:
    return (
        f'<input type=text id="{_esc(name)}" name="{_esc(name)}" '
        f'value="{_esc(value)}" placeholder="{_esc(placeholder)}">'
        f'<input type=hidden name="_present_{_esc(name)}" value="1">'
    )


def _select(name: str, value: object, options: tuple[str, ...]) -> str:
    items = "".join(
        f'<option value="{_esc(option)}"{" selected" if str(value) == option else ""}>'
        f"{_esc(option)}</option>"
        for option in options
    )
    return (
        f'<select id="{_esc(name)}" name="{_esc(name)}">{items}</select>'
        f'<input type=hidden name="_present_{_esc(name)}" value="1">'
    )


def _checkbox(name: str, value: object) -> str:
    checked = " checked" if value else ""
    return (
        f'<label class=switch><input type=checkbox id="{_esc(name)}" '
        f'name="{_esc(name)}"{checked}><span></span></label>'
        f'<input type=hidden name="_present_{_esc(name)}" value="1">'
    )


def _settings_form(status: dict) -> str:
    settings = status["settings"]
    over = set(status["overridden"])

    def f(name, label, control, note):
        return _field(name, label, control, note, name in over)

    return "".join(
        [
            "<form method=post action='/settings' class=settings>",
            "<div class=grid>",
            f(
                "name_suffix",
                "Name suffix",
                _text_input("name_suffix", settings["name_suffix"], " (Sonos)"),
                "Appended to each room name in Plexamp. Leave empty for bare room names.",
            ),
            f(
                "mode",
                "Playback mode",
                _select("mode", settings["mode"], ("queue", "direct")),
                "<code>queue</code> gives gapless playback through the Sonos queue. "
                "<code>direct</code> loads each track onto the transport instead.",
            ),
            f(
                "stream_format",
                "Stream format",
                _select("stream_format", settings["stream_format"], STREAM_FORMATS),
                "<code>original</code> is bit-perfect at 16/44.1, 16/48, 24/44.1 "
                "and 24/48 - the file reaches the speaker exactly as Plex stores "
                "it. Anything above 24/48 is resampled to 24/48 by your server "
                "and stays lossless FLAC. The other two transcode everything. "
                "If hi-res tracks stay silent, your server will not produce "
                "FLAC for this player: choose <code>mp3</code>.",
            ),
            f(
                "max_bitrate_kbps",
                "Max bitrate (kbps)",
                _text_input("max_bitrate_kbps", settings["max_bitrate_kbps"], "0"),
                "Only applies when transcoding to MP3. <code>0</code> means no ceiling.",
            ),
            f(
                "volume_limit",
                "Volume ceiling",
                _text_input("volume_limit", settings["volume_limit"], "100"),
                "Plex's slider at 100% sets the speaker to this. Useful in a small room.",
            ),
            f(
                "ungroup_on_play",
                "Ungroup on play",
                _checkbox("ungroup_on_play", settings["ungroup_on_play"]),
                "Detach a room from its Sonos group before playing to it.",
            ),
            f(
                "include_zones",
                "Only these rooms",
                _text_input(
                    "include_zones", ", ".join(settings["include_zones"]), "Kitchen, Study"
                ),
                "Comma-separated. Leave empty to publish every room.",
            ),
            f(
                "exclude_zones",
                "Except these rooms",
                _text_input("exclude_zones", ", ".join(settings["exclude_zones"]), "Bathroom"),
                "Comma-separated.",
            ),
            f(
                "static_hosts",
                "Sonos addresses",
                _text_input("static_hosts", ", ".join(settings["static_hosts"]), "192.168.1.40"),
                "For when multicast discovery is unreliable. One is enough - the rest "
                "are read from the household topology.",
            ),
            f(
                "auto_update",
                "Install updates automatically",
                _checkbox("auto_update", settings["auto_update"]),
                "Check periodically and install a new image without asking. Needs "
                "the Docker socket mounted; see Updates above.",
            ),
            f(
                "log_level",
                "Log level",
                _select("log_level", settings["log_level"], ("DEBUG", "INFO", "WARNING", "ERROR")),
                "<code>DEBUG</code> logs every Plex command and Sonos action.",
            ),
            "</div>",
            "<div class=actions><button type=submit class=primary>Save settings</button>",
            "<form method=post action='/settings/reset' class=inline>"
            "<button type=submit class=link>reset everything to the environment</button></form>",
            "</div></form>",
        ]
    )


def _plex_card(status: dict) -> str:
    plex = status["plex"]
    if plex["linked"]:
        who = f" as <strong>{_esc(plex['username'])}</strong>" if plex["username"] else ""
        servers = plex.get("servers") or []
        server_line = (
            f"<p class=note>Sees {len(servers)} Plex server(s): "
            + ", ".join(_esc(s["name"]) for s in servers)
            + "</p>"
            if servers
            else ""
        )
        return (
            "<section class=card><h2>Plex account</h2>"
            f"<p class=ok>Linked{who}. Rooms are published to your account, so "
            "Plexamp on a phone can see them.</p>"
            f"{server_line}"
            "<form method=post action='/plex/unlink'>"
            "<button type=submit class=danger>Unlink this account</button></form></section>"
        )
    return (
        "<section class=card><h2>Plex account</h2>"
        "<p>Not linked. Desktop Plexamp and Plex Web will still find your rooms "
        "over the local network, but <strong>Plexamp on a phone only sees players "
        "registered to your account</strong>.</p>"
        "<div id=linkbox><button type=button class=primary id=linkbtn>Link a Plex account</button></div>"
        "</section>"
    )


PAGE_SCRIPT = """
const linkbtn = document.getElementById('linkbtn');
if (linkbtn) {
  linkbtn.addEventListener('click', async () => {
    linkbtn.disabled = true;
    linkbtn.textContent = 'Asking plex.tv\\u2026';
    const box = document.getElementById('linkbox');
    try {
      const res = await fetch('/plex/link', {method: 'POST'});
      const body = await res.json();
      if (!res.ok) throw new Error(body.error || 'plex.tv would not issue a code');
      box.innerHTML = '<p>Open <a href="' + body.url + '" target="_blank" rel="noopener">' +
        body.url + '</a> and enter this code:</p><p class=code>' + body.code + '</p>' +
        '<p class=note id=linkstate>Waiting for the code to be entered\\u2026</p>';
      const poll = setInterval(async () => {
        const s = await (await fetch('/plex/link')).json();
        if (s.linked) { clearInterval(poll); location.reload(); }
        else if (s.error) {
          clearInterval(poll);
          document.getElementById('linkstate').textContent = s.error;
        }
      }, 2000);
    } catch (err) {
      box.innerHTML = '<p class=bad>' + err.message + '</p>';
    }
  });
}

const updatebtn = document.getElementById('updatebtn');
const checkbtn = document.getElementById('checkbtn');
const updatemsg = document.getElementById('updatemsg');

function say(text, bad) {
  if (!updatemsg) return;
  updatemsg.style.display = '';
  updatemsg.textContent = text;
  updatemsg.className = bad ? 'bad' : 'note';
}

if (checkbtn) checkbtn.addEventListener('click', async () => {
  checkbtn.disabled = true;
  say('Asking the registry\u2026');
  try {
    const s = await (await fetch('/update/check', {method: 'POST'})).json();
    if (s.error) say(s.error, true);
    else location.reload();
  } catch (e) { say(e.message, true); }
  checkbtn.disabled = false;
});

// The bridge gives up this port partway through installing, so the page has to
// expect to lose it and wait for the new one to answer rather than treat the
// dropped connection as a failure.
if (updatebtn) updatebtn.addEventListener('click', async () => {
  updatebtn.disabled = true;
  try {
    const res = await fetch('/update', {method: 'POST'});
    const body = await res.json();
    if (!res.ok) { say(body.error || 'could not start', true); updatebtn.disabled = false; return; }
  } catch (e) { say(e.message, true); updatebtn.disabled = false; return; }

  say('Installing. This page will come back on its own once the new version is running\u2026');
  let tries = 0;
  const wait = setInterval(async () => {
    tries += 1;
    try {
      const r = await fetch('/status.json', {cache: 'no-store'});
      if (r.ok) { clearInterval(wait); location.reload(); return; }
    } catch (e) { /* expected: the old container is going away */ }
    if (tries > 120) { clearInterval(wait); say('The new version has not come back. Check the container logs.', true); }
  }, 2000);
});

// Keep the rooms table live without reloading the settings form under the user.
setInterval(async () => {
  if (document.activeElement && ['INPUT','SELECT'].includes(document.activeElement.tagName)) return;
  try {
    const status = await (await fetch('/status.json')).json();
    const table = document.getElementById('rooms');
    if (table && status.roomsHtml) table.innerHTML = status.roomsHtml;
  } catch (e) { /* the bridge is restarting; the next tick will do */ }
}, 4000);
"""

STYLE = """
 :root { color-scheme: light dark; --bg:#f6f7f9; --fg:#16181d; --card:#fff; --line:rgba(128,128,128,.22);
         --dim:rgba(90,95,105,.85); --accent:#e5a00d; --ok:#2e7d32; --bad:#c62828; }
 @media (prefers-color-scheme: dark) {
   :root { --bg:#14161a; --fg:#e8eaee; --card:#1d2026; --dim:rgba(200,205,215,.7); --ok:#81c784; --bad:#ef9a9a; } }
 * { box-sizing: border-box; }
 body { font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
        margin: 0; padding: 2rem 1.25rem 3rem; background: var(--bg); color: var(--fg); }
 main { max-width: 64rem; margin: 0 auto; }
 h1 { font-size: 1.4rem; margin: 0 0 .25rem; }
 h2 { font-size: .95rem; text-transform: uppercase; letter-spacing: .05em;
      opacity: .6; margin: 0 0 .9rem; font-weight: 600; }
 p.sub { margin: 0 0 1.75rem; color: var(--dim); }
 .card { background: var(--card); border-radius: 10px; padding: 1.25rem;
         box-shadow: 0 1px 3px rgba(0,0,0,.12); margin-bottom: 1.5rem; }
 table { border-collapse: collapse; width: 100%; }
 th, td { text-align: left; padding: .6rem .7rem; border-bottom: 1px solid var(--line);
          vertical-align: top; }
 th { font-size: .7rem; text-transform: uppercase; letter-spacing: .04em; opacity: .6; }
 tr:last-child td { border-bottom: 0; }
 code { background: rgba(128,128,128,.16); padding: .1rem .35rem; border-radius: 4px;
        font-size: .9em; }
 .room { display: flex; align-items: center; gap: .65rem; }
 .glyph { display: inline-flex; opacity: .85; flex: 0 0 auto; }
 .dim { color: var(--dim); font-size: .85em; }
 .ok { color: var(--ok); } .bad { color: var(--bad); }
 .pill { display: inline-block; padding: .12rem .5rem; border-radius: 999px;
         background: rgba(128,128,128,.18); font-size: .78rem; }
 .pill.playing { background: rgba(46,125,50,.2); color: var(--ok); }
 .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(17rem, 1fr)); gap: 1.4rem; }
 .field label { display: block; font-weight: 600; font-size: .85rem; margin-bottom: .35rem; }
 .field input[type=text], .field select { width: 100%; padding: .45rem .6rem; font: inherit;
        border: 1px solid var(--line); border-radius: 6px; background: var(--bg); color: var(--fg); }
 .note { margin: .35rem 0 0; font-size: .78rem; color: var(--dim); }
 .badge { font-size: .65rem; text-transform: uppercase; letter-spacing: .04em;
          background: var(--accent); color: #241c00; padding: .05rem .35rem;
          border-radius: 3px; vertical-align: middle; font-weight: 700; }
 .switch input { width: 2.4rem; height: 1.3rem; }
 .actions { margin-top: 1.5rem; display: flex; align-items: center; gap: 1rem; flex-wrap: wrap; }
 button { font: inherit; cursor: pointer; }
 button.primary { background: var(--accent); color: #241c00; border: 0; font-weight: 600;
          padding: .5rem 1rem; border-radius: 6px; }
 button.danger { background: transparent; color: var(--bad); border: 1px solid var(--bad);
          padding: .4rem .8rem; border-radius: 6px; }
 button.link { background: none; border: 0; color: var(--dim); text-decoration: underline;
          padding: 0; font-size: .78rem; }
 .inline { display: inline; }
 .code { font: 700 1.9rem/1.2 ui-monospace, SFMono-Regular, Menlo, monospace;
         letter-spacing: .3em; margin: .75rem 0; text-transform: uppercase;
         /* The trailing letter-space would push a full-width code off the
            edge, and a code must never be the thing that breaks the layout. */
         padding-right: .3em; overflow-wrap: anywhere; word-break: break-word; }
 .banner { background: rgba(46,125,50,.15); color: var(--ok); padding: .6rem .9rem;
           border-radius: 8px; margin-bottom: 1.25rem; font-size: .9rem; }
 footer { color: var(--dim); font-size: .82rem; margin-top: 2rem; }
 footer a { color: inherit; }

 /* Nothing may reach past the viewport: a settings page you have to scroll
    sideways to read is no use on the phone you are holding in the kitchen. */
 html, body { max-width: 100%; overflow-x: hidden; }
 h1, p, td, th, label, .note { overflow-wrap: break-word; }
 input, select, button { max-width: 100%; }

 @media (max-width: 640px) {
   body { padding: 1.25rem .75rem 2.5rem; }
   .card { padding: 1rem .85rem; }
   .grid { grid-template-columns: 1fr; gap: 1.1rem; }
   .code { font-size: 1.5rem; letter-spacing: .25em; }

   /* The rooms table becomes a list of rooms.  Each cell labels itself from
      the heading it sat under, so nothing is lost with the columns. */
   table, tbody, tr, td { display: block; width: 100%; }
   thead { display: none; }
   tr { padding: .7rem 0; border-bottom: 1px solid var(--line); }
   tr:last-child { border-bottom: 0; }
   td { border: 0; padding: .18rem 0; display: flex; gap: .7rem;
        align-items: baseline; }
   td::before { content: attr(data-label); flex: 0 0 5.6rem; font-size: .68rem;
                text-transform: uppercase; letter-spacing: .04em; opacity: .55; }
   td.player, td.empty { display: block; padding-bottom: .4rem; }
   td.player::before, td.empty::before { content: none; }
 }
"""


async def handle_page(request: web.Request) -> web.Response:
    bridge = _bridge(request)
    status = await bridge.status()

    banner = ""
    if "saved" in request.query:
        count = request.query.get("saved", "0")
        banner = (
            f"<div class=banner>Saved. {_esc(count)} setting(s) changed.</div>"
            if count != "0"
            else "<div class=banner>Saved - nothing needed changing.</div>"
        )
    elif "reset" in request.query:
        banner = "<div class=banner>Reset to the values from the environment.</div>"

    gdm = (
        "answering searches on the network"
        if status["gdm"]
        else "<span class=bad>not running - check host networking</span>"
    )

    page = f"""<!doctype html>
<html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>{_esc(BRIDGE_NAME)}</title>
<link rel="icon" href="data:,">
<style>{STYLE}</style></head><body><main>
<h1>{_esc(BRIDGE_NAME)} <span style="opacity:.45">v{BRIDGE_VERSION}</span></h1>
<p class=sub>Publishing {len(status["rooms"])} Sonos room(s) to Plex as players from
<code>{_esc(status["bridgeIp"])}</code>, in <code>{_esc(status["settings"]["mode"])}</code> mode.
GDM is {gdm}.</p>
{banner}

{_plex_card(status)}

{_update_card(status)}

<section class=card><h2>Rooms</h2>
<table><thead><tr>
<th>Player</th><th>Sonos</th><th>On Plex</th><th>Group coordinator</th>
<th>State</th><th>Now playing</th><th>Volume</th></tr></thead>
<tbody id=rooms>{_rooms_table(status)}</tbody></table></section>

<section class=card><h2>Settings</h2>
{_settings_form(status)}
</section>

<footer>
Machine-readable status: <a href="/status.json">/status.json</a>.
Settings are stored in <code>{_esc(status["settingsPath"])}</code>; ports are set
from the environment and need a restart.
</footer>
</main><script>{PAGE_SCRIPT}</script></body></html>"""
    if not request.get(ADMIN_AUTHORIZED):
        page = page.replace(
            "<main>",
            "<main><p class=note>Read-only status. Account linking and settings are managed by the administrator.</p>",
        )
        for element in ("button", "input", "select"):
            page = page.replace("<" + element, "<" + element + " disabled")
    return web.Response(text=page, content_type="text/html")


def rooms_html(status: dict) -> str:
    """The rooms table body, for the page's own periodic refresh."""
    return _rooms_table(status)
