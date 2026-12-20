# Adding the Sonos Admin tile to the HomeServer landing page

## Automatic: the built-in "Manage Sonos Favorites" tile (Admin ≥ 1.1.5)

The HomeServer / FacilityServer start page (`https://<HS>/`, firmware
4.13) already contains a hidden tile *Manage Sonos Favorites* under
*Configurations*. Its script `/main-site/hs.js` decides at every page
load whether to show it:

```js
checkUrl('/sonos/','config_sonos',onCheckSonosModule);   // HEAD request
function onCheckSonosModule(url,cId,r) {
  if (r.status==501) {
    var s=r.getResponseHeader("Server");
    if (s && s.indexOf("Sonos")>=0)
      onResourceReady("http://"+location.hostname+":18080/playlist.html",cId,200);
    ...
```

So the tile appears when `HEAD /sonos/` (through the HS forwarding,
see below) answers **501** with **"Sonos"** in the `Server` header,
and it then always links to `http://<HS>:18080/playlist.html`. The
Admin does both:

- it answers that HEAD with `501` and `Server: SonosAdmin/…` — before
  the password check, the answer carries no data;
- it listens on port **18080** and redirects any request there to
  `https://<HS>/sonos/` (the HS forwarding, with login) when that is
  usable — base path set, remote-access password set, and the Admin
  listening on the port the HS forwards to. Otherwise it redirects to
  the LAN page `http://<HS>:<admin port>/` (no password). If the Admin
  itself runs on 18080 it serves `/playlist.html` as a redirect to `/`.

Requirements: E1 base path = `sonos` (the start page only probes
`/sonos/`) and port 18080 free on the HS. The debug page shows the
state under *HS start page tile* ("port 18080", "port 18080 busy" —
then another module holds the port, "served by the admin port" when
the Admin itself runs on 18080, or "error: …").
The tile's title and text come from the HS and can't be changed. The
tile's own link is plain `http://` on port 18080, so the first hop
only works on the LAN, not from the internet.

There is nothing to edit on the HomeServer; the other options below
are only needed for a visualisation or other pages.

## Via the HomeServer's own HTTPS forwarding (`https://<HS>/sonos/`)

Since version 1.1.0 the Admin block declares the two HSL3 input types
the HomeServer uses for web forwarding:

| Input | Type | Default | Meaning |
| --- | --- | --- | --- |
| E1 `WebBasePath` | `base_path` | `sonos` | Path on the HS: `https://<HS>/sonos/`. |
| E2 `HttpPort` | `destination_port` | 8080 | Port the HS forwards to (the Admin's own port). Never 0 — the HS then answers 503. |

The pair must be on E1 (base path) and E2 (port). Version 1.1.0–1.1.2
had the port on E1 and the path on E8; the HomeServer then set up no
forwarding and `https://<HS>/sonos/` answered 404, while port 8080
worked. Since 1.1.3 the inputs are in this order (all other inputs
moved one place down: E3 interval, E4 trigger, E5 timeout, E6–E8
cloud).

The HomeServer then forwards `https://<HS>/sonos/…` to the Admin, with
the HomeServer's own address and certificate — so the Admin opens on
the same HTTPS address as the HS itself, and can be linked from a tile
or the visualisation without mixed-content or port problems.

**Security.** These forwarded URLs are *not* behind the HomeServer
login, and a HS is often reachable from the internet. The Admin
therefore keeps them locked until you set a password in its web
UI, section *Remote access via the HomeServer* (open it once on the LAN:
`http://<homeserver-ip>:8080/`). After that, `https://<HS>/sonos/`
shows a login page; a session lasts 30 days, or until the password is
changed or the HS restarts. After 10 wrong passwords in 15 minutes
from one client (the address the HS forwarding reports) that client is
refused for the rest of that window; after 30 from all clients
together every login via the HS is. The LAN page shows such a pause
under *Remote access*, and setting a new password there ends it at
once. LAN access on port 8080 stays password-free, and Sonos speakers
keep fetching sound clips from port 8080 directly.

**Host names on the LAN.** Without a password, the LAN page only
answers to host names that are plainly local: IP addresses, single
names (`homeserver`) and names ending in `.local`, `.lan`, `.home`,
`.home.arpa`, `.fritz.box`, `.internal`, `.localdomain`, `.intranet`.
Any other name you use for the HS (for example
`homeserver.company.nl` from internal DNS) gets "Unknown host name"
(HTTP 421) until you list it under *Remote access* → *Extra host
names* (an entry starting with a dot allows a whole domain, e.g.
`.school.nl`; a bare top-level domain such as `.nl` is refused). This
stops a malicious web site from reaching the Admin through a browser
on your network (DNS rebinding). Requests through the HS forwarding are
not affected; they need the password anyway.

How the Admin recognises a forwarded request: the HS proxy connects
from the HomeServer itself (loopback or its own address); proxy headers
(`X-Forwarded-*`, `Forwarded`) or the `/sonos` path prefix count as
well. It works whether or not the HS strips the prefix.

**First test on a real HomeServer** (this path is built from the SDK
generator and community modules; Gira's own doc only has one sentence
on it, with the two descriptions swapped):

1. Import the new `22001_sonos_admin.hslz`, update the block, transfer
   the project. Check E1 = `sonos` and E2 = 8080 after updating the block (the input order changed in 1.1.3).
2. Open `https://<homeserver-ip>/sonos/` — expect the "locked" page.
   Use `https://` — the forwarding belongs to the HomeServer's HTTPS
   web server, and **the trailing slash is required**: the HS only
   forwards `/sonos/…`; `https://<HS>/sonos` (no slash) is answered
   by the HS itself with 404 and never reaches the Admin, so the
   Admin cannot redirect it. Use `/sonos/` in links and tiles. A 404
   on `/sonos/` means the HS set up no forwarding (block not updated
   in the project, or E1 empty); 503 means it forwards to a
   port nobody listens on (check the debug page: *Listener port*).
3. Debug page of the block: *Remote requests* counts up and
   *Remote last request* shows exactly what the HS sent (path with or
   without `/sonos`, client address, proxy headers).
4. On the LAN UI set a password, then log in via `https://…/sonos/`
   and check that adding/removing a preset works.

For a tile, use `https://<homeserver-ip>/sonos/` as the `href`.


## Path 1 — Iframe-embed the standalone tile page

The Admin block exposes `/tile.html` which serves a fully Gira-styled
single-tile page. Embed it as an iframe inside any HomeServer
visualisation page that supports an HTML widget:

```html
<iframe src="http://<homeserver-ip>:8080/tile.html"
        style="border: 0; width: 100%; height: 320px;"
        title="Sonos Admin">
</iframe>
```

The tile mimics the Gira look (white container, dark-grey "call-up"
text, hover state). Click it and the Admin UI opens in a new tab.
The tile links to the address the page was requested from, always
with a trailing slash: `http://<homeserver-ip>:8080/` on the LAN, or
`https://<HS>/sonos/` when `/tile.html` is opened through the HS
forwarding.

## Path 2 — (removed)

Earlier versions of this guide described editing
`/main-site/index.html` on the HomeServer. There is no supported way
to change that file; use the automatic tile above instead. The
`/tile.fragment` endpoint is kept for your own pages; like
`/tile.html` its link keeps the trailing slash (`https://<HS>/sonos/`
when fetched through the HS forwarding).

## Path 3 — Put the URL in a visualisation widget

If you can't modify the landing page HTML at all but can still place
visualisation widgets, put the fixed URL in a text or link widget:
`https://<homeserver-ip>/sonos/` (with the trailing slash), or
`http://<homeserver-ip>:8080/` for LAN-only use. The Admin block's
`ListenPort` output carries the port it actually listens on.

Don't build this with a logic block that queries the admin API: a
request from the HomeServer itself arrives from the HS's own address,
so the Admin treats it as coming through the HS forwarding and answers
`403 REMOTE_LOCKED` (or `401` once a password is set).

## Quick reference of the endpoints

Paths are relative to the Admin (`http://<homeserver-ip>:8080/…` on
the LAN, `https://<HS>/sonos/…` through the HS forwarding).

| Endpoint | Returns |
| --- | --- |
| `GET /`, `GET /index.html` | Full Sonos Admin web UI (Gira-styled). |
| `HEAD /sonos/` (or `HEAD /`) | `501` with `Server: SonosAdmin/1.0` — the HS start page's tile probe, answered before the password check, no data. |
| `GET /playlist.html` on port 18080 | `302` to `https://<HS>/sonos/` (base path set, password set, Admin on the E2 port) or else to the LAN page; `421` for an unknown host name. When the Admin itself runs on 18080, `/playlist.html` redirects to `/`. |
| `GET /login` | Login page for access through the HS forwarding. |
| `GET /api/info` | JSON with `listenPort`, `playerCount`, `stationCount`, `groupCount`, `cloudAuthorized`, `persistCorrupt`, `lastError`, `lastDiscoveryAt`. |
| `GET /api/remote-access` | Remote-access state: `basePath`, `destinationPort`, `listenPort`, `url` (`https://<homeserver-ip>/sonos/`), `passwordSet`, `status`, request diagnostics, allowed host names. |
| `GET /tile.fragment` | Bare `<a class="box">` HTML for your own pages; the link keeps its trailing slash (`https://<HS>/sonos/` through the HS forwarding). |
| `GET /tile.html` | Standalone Gira-styled page containing that one tile. |
| `GET /icon.svg` | Speaker icon used by the tile. |
| `GET /api/players` | JSON `{players: […], presetSlots, lastDiscoveryAt}`; each player has `id`, `name`, `zoneName`, `ip`, `mac`, `uuid`, `model`, `source`, `presets`. |
| `GET /api/players/<id>/favorites`, `…/playlists`, `…/presets` | Sonos Favorites, saved playlists, and the per-player preset slots of one player. |
| `GET /api/stations` | JSON `{stations: […]}` — the global presets; `index` is the `StartRadio` number (11+). |
| `GET /api/groups` | Group presets (master + members). |
| `GET /api/sounds` | Sounds library. |
| `GET /api/player-defaults` | Project-wide Player Defaults (poll interval, timeouts, callback base, max text length). |
| `GET /api/cloud` | OAuth state (client secret is never echoed). |
| `GET /oauth/start`, `GET /oauth/callback` | Sonos Cloud OAuth flow. |
| `GET` / `HEAD /sounds/<id>/<file>` | Audio of a sound clip for the speakers; `Accept-Ranges: bytes`, `206` for range requests. |

Changing requests (`POST` / `PUT` / `PATCH`) must send
`Content-Type: application/json` with a JSON object body; anything
else is refused with `415` / `400`. This stops a random web page in a
LAN browser from changing the configuration behind your back. The
Admin UI itself always sends the right header.

## Which one?

- **Automatic tile** — nothing to do; on the HS start page.
- **HS forwarding** (`https://<HS>/sonos/`) — same address and
  certificate as the HS, also from outside with a password.
- **Path 1** — inside a visualisation page with an HTML widget.
- **Path 3** — most restricted setups.
