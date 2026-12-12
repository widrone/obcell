# Configuration reference

## Where settings live

| File | What goes in it |
|---|---|
| `inventory/hosts.yml` | the Obcells, and how Ansible reaches each one (`ansible_connection: local` on the box itself, or `ansible_host` + `ansible_user` over SSH) |
| `inventory/<host>.yml` | a box added by `install.sh`. Ansible reads every file in `inventory/`, so this works the same as an entry in `hosts.yml` |
| `inventory/host_vars/<host>/main.yml` | everything that is specific to one box |
| `group_vars/all/main.yml` | defaults for every Obcell, plus values derived from host_vars |
| `group_vars/all/sdr.yml` | one profile per supported radio |
| `group_vars/all/web.yml` | names and URLs the web front door answers on (derived) |
| `group_vars/all/secrets.yml` | where each secret comes from (lookups into `secrets/<host>/`) |

Everything web-facing is derived from host_vars, so none of it is edited by hand: Caddy
sites, Authelia domains, CORS/CSRF/allowed-origin lists, Homepage links and allowed hosts,
probes, the gNB YAML, the systemd units, the CPU fences and the dashboards.

## Host settings (`host_vars/<host>/main.yml`)

| Variable | Meaning | Default |
|---|---|---|
| `obcell_user`, `obcell_name` | owner of `~/openlive` etc.; the box name (`<name>.local` via mDNS) | `ansible_user`, the inventory name |
| `obcell_lan_iface` | LAN interface (mDNS, ntopng, dashboards); IP and CIDR come from facts | the default-route interface |
| `obcell_timezone`, `obcell_set_hostname` | time zone; whether to set the OS hostname to `obcell_name` | — / `false` |
| `sdr_type` | `limesdr_mini`, `limesdr_usb`, `usrp_b2xx`, `usrp_x3xx`, `zmq` (no RF) | `zmq` |
| `sdr_serial` | pin the gNB to one device | "" |
| `cell` | `band`, `dl_arfcn`, `bandwidth_mhz`, `scs_khz`, `pci`, `srate`, `tx_gain`/`rx_gain` (null = SDR default) | n40, 2350 MHz, 20 MHz |
| `gnb_start_at_boot` | enable the gNB unit at boot (it transmits!) | `false`; keep it that way |
| `open5gs_mcc/mnc/tac`, `ue_pool_v4` | PLMN, tracking area, phone address pool | 999/70, TAC 1, 10.45.0.0/16 |
| `obcell_cpus` | CPUs the gNB/container split is made from | detected each run from PID 1's affinity (honours cgroup limits, offline CPUs, isolcpus) |
| `cpu_pinning`, `gnb_cpus`, `container_cpus` | the gNB gets its own CPUs; containers are fenced off them | on with ≥4 usable CPUs: lower half / upper half |
| `ocudu_build_jobs` | parallel compile jobs | one per CPU, at most one per 2 GiB RAM |
| `tailscale_enabled`, `obcell_tailnet_name`, `tailscale_authkey` | tailnet access + Let's Encrypt certs via tailscaled | off |
| `srsue_enabled` | build srsUE + the ZMQ test configs (virtual phone) | off |
| `rtlsdr_enabled` | RTL-SDR for OpenWebRX (driver blacklist, receiver profiles) | on |
| `usb2_roothub_no_autosuspend` | xHCI quirk (the reference NUC) | off |
| `openlive_enabled`, `intercom_enabled`, `monitoring_enabled` | skip whole stacks | on |
| `openlive_idle_timeout_sec` | Open Live ends a production after this long with nobody in Studio (upstream default 300 s); crew shows run without Studio, so the Obcell allows 12 h | `43200` |
| `owntracks_enabled` | OwnTracks Recorder (where the crew's phones are), with a phone setup page | on |
| `owntracks_funnel` | also put the post URL, and only that, on the public internet through Tailscale Funnel | off |
| `owntracks_app_server` | the address in the setup QR code | the Funnel address, else the tailnet name, else the LAN IP |
| `docker_daemon_config`, `docker_extra_packages` | `/etc/docker/daemon.json` content (e.g. `storage-driver: fuse-overlayfs` inside LXD) | none written |
| `obcell_readme_*`, `obcell_cpu_note`, `obcell_hardware_desc` | wording for the runbook on the box | generic text |

**Radios.** Each profile in `group_vars/all/sdr.yml` sets the driver packages, the device
string, the gains, whether OCUDU needs the SoapySDR clock patch, and the USB id used for
"SDR plugged in" alerts. Adding a new radio means adding one entry there.

**GPU.** Open Live's compositor (Strom) gets `/dev/dri` and the video/render groups only if
the box has a GPU.

## Secrets (`secrets/<host>/`, git-ignored)

- Generated on the first run: passwords, API keys, the Authelia password hash (argon2id) and
  the Strom admin hash (bcrypt). Later runs reuse the same files, so nothing rotates.
- **SIMs:** `secrets/<host>/subscribers.yml` holds an `open5gs_subscribers:` list (imsi, k,
  opc, optional imei). They are inserted only if missing; after that the WebUI owns them.
- **OwnTracks post token:** `owntracks_pub_token`, the secret end of the URL the apps post to.
- **RTMPS feeds:** `secrets/<host>/rtmps_feeds.conf` holds the stream keys; without it,
  placeholders are written.
- **Moving an Obcell:** copy the folder to the new control machine yourself (never through git).
- **Encryption at rest (optional):** `ansible-vault encrypt secrets/<host>/*`.

## Data (not configuration)

`obcell backup` on the box writes `~/obcell-backups/obcell-config-<time>.tar.gz`. `restore.yml` puts
back the Open5GS subscribers (mongorestore), the Open Live productions (CouchDB) and Caddy's
root CA, and the OwnTracks location history (it replaces what the new box recorded). The Intercom production *Crew* (lines Talkback + Radio) and the OpenWebRX receiver
profiles are seeded on a fresh install.

## Pinned versions

- **Container images:** by digest in the compose templates.
- **Sources:** OCUDU `077b0808ab`, Open Live and Studio `v0.8.0` (+ local patches; one backports upstream's v0.9.0 fix
  that decrypts an SRT output's passphrase before handing it to Strom),
  intercom-manager `5faf97e`, intercom-frontend `1009edc` (+ a local patch: a first visit to a line link no
  longer joins the line twice), srsRAN_4G `release_23_11`, the
  Open5GS WebUI `v2.8.0` with three later upstream fixes (`open5gs_webui_patches`: account
  roles checked on the server, `.env` readable by its owner only).
- **Packages:**
  - Open5GS 2.8.0 from `ppa:open5gs/latest`.
  - Node 26 (NodeSource, `nodejs_major`), which builds and runs the Open5GS WebUI, with
    `jwa` pinned to 1.4.2 (`open5gs_webui_npm_overrides`, see [upgrades.md](upgrades.md)).
  - MongoDB 8.0 (`mongodb_version`) on every release (the 24.04 build on 26.04, see
    [ubuntu-releases.md](ubuntu-releases.md)).
  - LimeSuite 23.11: from `ppa:myriadrf/drivers` on 22.04, from the Ubuntu archive on 24.04+.

To upgrade something, change the pin and run the playbook. Patches are re-applied, and
changed sources trigger a rebuild. The exception is MongoDB: a box keeps its series until
`upgrade.yml` moves the data ([upgrades.md](upgrades.md)).

## Tags

| Tag | Runs |
|---|---|
| `base docker tailscale open5gs sdr ocudu srsue Obcell openlive intercom owntracks monitoring control crew tunnel` | that role |
| `core`, `ran`, `web` | groups of roles |
| `frontdoor` | only the Caddy sites, Homepage links, runbook table and WebUI listen address |
| `homepage` | only the Homepage link-rewrite script and its look (`custom.css`) |

Read-only fact tasks that templates need are tagged `always`, so any tag-limited run works.

## Templates with two delimiter styles

- Most templates use normal Jinja `{{ }}`.
- Files that contain `{{ }}` themselves use `[= =]`, `[% %]` and `[# #]`: the `obcell` CLI,
  `control.py`, `radio_bridge.py` and the Prometheus alert rules (Docker `--format`,
  Prometheus `{{ $value }}`, Python f-strings).

## OwnTracks (where the crew is)

The [OwnTracks](https://owntracks.org) app on each phone reports its position to the
[Recorder](https://github.com/owntracks/recorder) in `~/owntracks`. The map, the table and
the API are at `https://<name>:2443/` behind the operator login (Homepage tile *Crew map*).

**HTTP, not MQTT.** The app's HTTP mode posts each position over HTTPS. That goes through
Caddy like every other service, and through Tailscale Funnel when it has to be public, with
no MQTT broker to run. The trade-off: the app can't receive commands from the server, and it
only hears about the other phones when it posts itself.

**Adding a phone: one scan, no account.**
- **The setup page** is `https://<name>:2443/join/`, or `http://<LAN IP>/join/` on the LAN and
  the cell (plain HTTP, so there's no certificate warning). It needs no login, so put it on a screen
  (`obcell owntracks` prints its QR code too). Crew members added on the Crew page get their own setup code instead.
- **What the QR code holds:** an `owntracks:///config?inline=` link with only HTTP mode and the
  post URL, so one code fits every phone. People then set their own username, device ID and
  tracker ID in the app; until they do, the phone shows up as `owntracks/phone`.
- **Fallbacks:** on the phone itself, the page's *Set up OwnTracks* button does the same as the
  scan. For Android cameras that only open web links, a second code opens the page on the phone.
- **In a terminal:** `obcell owntracks` prints the same code.

**No logins, but a secret URL.** The post URL ends in a random token
(`secrets/<host>/owntracks_pub_token`). Caddy passes `/pub/<token>` to the Recorder and sends
everything else on that port to the operator login. The app sends its username and device ID
itself, so anyone with the URL can post under any name. To change the token, delete the file,
run the playbook, and scan the new code on every phone.

**Where the setup is visible:** the page holds the URL, and anyone on the LAN, the tailnet or
the cell can open it. It's never on Funnel.

**Which URL the code holds** (`owntracks_app_server`):

| Setting | URL in the app | Works for phones |
|---|---|---|
| `owntracks_funnel: true` | `https://<tailnet name>:10000/pub/<token>` | anywhere with internet, Let's Encrypt certificate |
| a tailnet, no Funnel | `https://<tailnet name>:2443/pub/<token>` | with the Tailscale app |
| neither | `https://<LAN IP>:2443/pub/<token>` | on the LAN or the cell, trusting Caddy's CA |

The Funnel URL also works from the LAN and the cell, through the box's internet uplink, so a
phone that moves around keeps one URL. Without an uplink, the app queues positions and sends
them later.

**Turning Funnel on:**
1. In the Tailscale admin console, under *Access controls*, allow Funnel for the Obcell's node:
   `"nodeAttrs": [{"target": ["<the node or its tag>"], "attr": ["funnel"]}]`. HTTPS
   certificates must be on for the tailnet; they already are when the tailnet names work.
2. Set `owntracks_funnel: true` in the host vars and run `site.yml --tags owntracks,frontdoor,cli`.
   If the policy doesn't allow Funnel yet, the role stops and points to step 1.
3. Phones set up before this hold the old URL: scan the new code.
4. Test from a phone that is off Wi-Fi and the tailnet: `https://<tailnet name>:10000/` gives
   404, and only the post URL gets through.

Funnel uses port 10000 because it only offers 443, 8443 and 10000, and Caddy already serves 443
and 8443 on the tailnet name.

## Crew onboarding

`crew_enabled: true` (default) adds a **Crew** tile to the portal: `https://<name>/crew/`, behind the operator
login.

**Quick production** (top of the dashboard) starts a show without the Studio panels. One form takes a
name, the Intercom lines (default *Talkback, Production, Radio*) and the people, one per line as
`Name, role[, tracker ID]`. Roles are `guest`, `camera` (SRT), `camera phone` (browser), or any other word,
which adds production staff with that position (`director`, `producer`, `audio`, …). It creates the Open Live
production and an Intercom production with those lines, links them, adds everyone and goes live. Each
production on the dashboard has **Go live / Stop**, **Studio** and **End**; End removes everyone and deletes
the production, plus the Intercom production if the dashboard made it.

People can also be added one at a time to any production, including ones made in Studio:

- **Guest:** an Open Live guest slot and invite. Their page has the join button and an OwnTracks QR code.
- **Camera operator, SRT:** their own SRT listener port (`crew_srt_ports`, default 9010–9049/UDP) and
  passphrase. The port is open only while the production is live.
- **Camera operator, browser:** like a guest, for a phone or laptop camera.
- **Production staff:** no Open Live source. Their page has the Intercom lines and a Studio link.

Camera operators and staff also get buttons for the lines of the linked Intercom production (chosen per production
on the dashboard; default: the one with the same name). Everyone gets an OwnTracks setup with their name and
a two-letter tracker ID.

Each person's page is `https://<name>/crew/p/<token>`. No login is needed; the token is the key. Removing
the person revokes the invite and deletes the Open Live source, which kills the page. Guest invites last at
most 7 days; **Renew invite** on the person's page makes a new one. Open Live revokes a production's invites when it
stops (Stop, End, or an Open Live restart); **Go live** and opening a personal page give those people new ones.
Their personal page link stays the same, but an encoder's Bearer token changes. The data lives in
`/var/lib/obcell-crew/crew.db` (mode 600; it holds SRT passphrases and invite tokens).

**Check-in.** Each person's row shows what they have done: opened their page, their feed arriving (browser and phone
cameras, guests; SRT and encoder feeds show in Studio), on an Intercom line (web app or talkback), and on the OwnTracks
map (a position in the last 30 minutes). The production shows *n/m checked in*. `obcell crew` prints the same board.
**Copy all links** puts one line per person on the clipboard; **QR sheet** shows every personal link as a QR code.

**Signal out.** Every production goes live with a program feed: an Open Live SRT listener output on its own port from
`crew_srt_ports`, with its own passphrase, that LAN and tailnet receivers can pull (several at once). **Senders** push
copies of it to YouTube (stream key), an RTMP(S) server or an SRT receiver. They are ffmpeg processes (remux only) in
the `senders` container (127.0.0.1:`senders_port`), which crew tells what should run: switched-on senders of live
productions. They start and stop while the production is live, and each retries by itself. They are deliberately
not Strom outputs: when an RTMP platform drops the connection, Strom stops the whole pipeline. Stream keys are stored
in `crew.db` and never shown again.

The dashboard creates and deletes Intercom productions with the manager's API key (`smb_apikey`), which is
in its config file (`/etc/obcell-crew/config.json`, mode 640).

Pages, invites and SRT ports work on the LAN and the tailnet. Phones need the Obcell root CA
(`~/openlive/openlive-root-ca.crt`) to open the pages without a warning.

| Setting | Default | |
|---|---|---|
| `crew_enabled` | `true` | needs `openlive_enabled` |
| `crew_port` | `9105` | 127.0.0.1 only |
| `crew_srt_ports` | `[9010, 9049]` | one per SRT camera operator, and one per production for its program feed |
| `senders_port` | `9108` | the senders container's API, 127.0.0.1 only |
| `crew_max_mixer_inputs` | `16` | `video_in_0` … `video_in_15` |

## Cloudflare Tunnel (crew from any network)

`tunnel_enabled: true` lets guests, camera operators and staff use their crew pages from any network:
no Tailscale, no root CA to install, and nothing on the Obcell listening on the internet. cloudflared
connects out to Cloudflare and forwards `https://<tunnel name>/` to a Caddy site on
`127.0.0.1:tunnel_local_port`. That site serves only token-gated paths:

| Path | What | Key |
|---|---|---|
| `/crew/p/<token>` (and `/talk`) | personal pages, talkback | the person's token |
| `/guest/<invite>`, `/api/v1/guests/<invite>/…` | Open Live's guest page, join, WHIP, return feed | the invite token |
| `/pub/<secret>` | OwnTracks posts | `owntracks_pub_token` |

Everything else, the dashboards included, is 404. The operator dashboard stays on the LAN and tailnet.

Media does not go through the tunnel (it carries HTTP only):

- **Guests and phone cameras** connect to Open Live's media engine with WebRTC, using STUN to get through
  NAT. Phones on mobile networks often need a TURN relay; Strom's TURN setting is a follow-up (task 019).
- **Talkback:** the Intercom SFU can't be reached from outside, not even through TURN. Pages opened through
  the tunnel talk through the **talk bridge** instead (container `talk-bridge` in `~/intercom`), which does
  WebRTC with the browser and joins the line locally. Remote talkers show up as *Name - remote*.
- **SRT** can't go through a tunnel. Camera operators elsewhere use the **encoder** role (OBS, Larix over WHIP).

Two modes:

- **Quick** (`tunnel_mode: quick`, default): a random `*.trycloudflare.com` name, no Cloudflare account. The
  name changes every time the tunnel restarts, and links sent before then stop working. For trying it out.
  Open Live then trusts `*.trycloudflare.com` (local patch `open-live-trusted-hosts-wildcard.patch`).
- **Named** (`tunnel_mode: named`): your own name. In Cloudflare Zero Trust, create a tunnel, add a public
  hostname (e.g. `crew.example.com`) with service `http://127.0.0.1:8095`, and put the tunnel token in
  `secrets/<host>/cloudflare_tunnel_token`. Set `tunnel_hostname` to that name.

Optional TURN for talkback: a Cloudflare Realtime TURN key in `secrets/<host>/cloudflare_turn_key_id` and
`cloudflare_turn_api_token`. The crew service then hands out credentials that last `tunnel_turn_ttl`.

| Setting | Default | |
|---|---|---|
| `tunnel_enabled` | `false` | needs `openlive_enabled` |
| `tunnel_mode` | `quick` | `quick` or `named` |
| `tunnel_hostname` | `""` | named tunnels |
| `tunnel_local_port` | `8095` | Caddy's public site, 127.0.0.1 only |
| `tunnel_metrics_port` | `20241` | cloudflared metrics, 127.0.0.1 only |
| `tunnel_turn_ttl` | `86400` | seconds |
| `talk_bridge_enabled` | crew + intercom | `talk_bridge_port` `9106`, 127.0.0.1 only |

## MCP server (AI agents)

`mcp_enabled: true` (the default) runs `obcell-mcp`, a [Model Context Protocol](https://modelcontextprotocol.io)
server, so an AI agent can operate the Obcell the way the operator does on the dashboards. It is one Python file
using only the standard library (`roles/mcp/files/obcell_mcp.py`). It runs as the operator, and calls the `obcell`
command, the crew service's JSON API, cell control, the radio bridge and Prometheus, all on this host.

| Setting | Default | |
|---|---|---|
| `mcp_enabled` | `true` | |
| `mcp_read_only` | `false` | `true` offers only the read tools |
| `mcp_port` | `9107` | 127.0.0.1 only; Caddy serves it as `/mcp` |
| `secrets/<host>/mcp_token` | generated | the bearer token for HTTP clients; delete it and run `--tags mcp,cli` for a new one |

**Connecting.** On the box, `obcell mcp` prints the URL, the token and the `claude mcp add` commands.

- **HTTP:** `https://<LAN or tailnet name>/mcp` (also `:5443`), header `Authorization: Bearer <token>`. This is
  MCP's Streamable HTTP transport, without sessions or server-sent events: one JSON-RPC message per POST, one JSON
  reply. The tailnet name has a public certificate. On the LAN name the client must trust the Obcell CA.
  Authelia doesn't guard `/mcp` (agents can't log in); the token does. Browsers from other sites are refused (Origin check).
- **SSH (stdio):** `ssh <operator>@<obcell> obcell mcp serve` as the client's command. There's no token: the SSH
  login is the key.
- **Never through the Cloudflare Tunnel:** its public site doesn't serve `/mcp` (`verify.yml` checks this).

**Tools.**

| Read | Change | Destructive (the client should ask first) |
|---|---|---|
| `obcell_status`, `list_alerts`, `query_metrics` (PromQL), `list_containers`, `get_logs`, `cell_status`, `list_productions` (everyone's links), `radio_feed` without `on` | `quick_production`, `set_production_live`, `add_person`, `renew_invite`, `radio_feed`, `restart_service`, `take_backup` | `end_production`, `remove_person`, `cell_off_air` |

Not offered, by design:
- **Putting the cell on air,** or enabling it at boot: that's licensed spectrum, so a human does it.
- **SIM subscribers.**
- **`reset`, `restore` and `upgrade`.**
- **Arbitrary commands.**

Tool arguments are checked: stacks come from a fixed list, and service and log names are plain names, so they can't become options.

**Sudo.** The status, container, log, restart and backup tools run the `obcell` command, which uses sudo. The
service has no terminal, so the role checks `sudo -n true` as the operator. If sudo needs a password there, those
five tools are not offered; the rest still work.

**Logging.** Every call is logged with its arguments (`obcell logs mcp`). Crew changes show as user `mcp-agent` in
`obcell logs crew`.

**The crew JSON API** that the server uses is also available to scripts, behind the operator login like the dashboard:
`GET /crew/api/state` (`api/summary` has just the counts the Homepage *Crew* tile shows), and
`POST /crew/api/{quick,add,live,end,delete,renew,link,sender_add,sender_on,sender_delete}` with a JSON body.
