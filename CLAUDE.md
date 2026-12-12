# CLAUDE.md

Ansible that builds a private 5G/4G cell plus a remote-production and monitoring Obcell on an
Ubuntu box with an SDR. Humans start at `README.md`; the reference docs are in `docs/`. This
file holds the rules and working notes for agents.

## Hard rules

1. **Radio.** The reference Obcell transmits in licensed spectrum (band n40).
   - Never start, restart or enable a gNB on any machine with a real SDR.
   - Never run `obcell onair` or `obcell boot-onair on`, and never set `gnb_start_at_boot: true`.
   - The only gNBs you may start are inside LXD test containers with the ZeroMQ radio,
     through `tests/lxd/radio-smoke.sh`, which checks that for you.
2. **Real Obcells are read-only for you, except the dev box.** That means the reference Obcell and every
   other host in your inventory (`inventory/`).
   - Only `--check --diff` and `verify.yml` are allowed, unless the human explicitly asks
     you to apply something in this conversation.
   - **The dev box `obcell`** (HP ProDesk 405 G8, Ubuntu 26.04) is where this repo is developed. There you
     may deploy your branch (`site.yml`, also with `--tags`), run `verify.yml` and the LXD tests. Its data
     (SIM subscribers, productions, crew) is still the human's: ask before deleting what you didn't create.
     It has a real SDR, so rule 1 applies to it in full.
   - Never run `site.yml`, `restore.yml`, `reset.yml` or `upgrade.yml` against a real Obcell on your own.
     `reset.yml --check` and `upgrade.yml --check` (previews) are fine. On a real Obcell only a human passes
     `obcell_reset_confirm`; in LXD test containers you may.
   - Never pass `-e obcell_confirm_host=…` to get past the "Right machine?" guard.
   - When you report drift, explain every changed task.
3. **Secrets.**
   - They live only in `secrets/<host>/` (git-ignored, mode 600). Never print, commit,
     paste or upload their values.
   - Tasks that handle secrets use `no_log: true` or `diff: false`.
   - The only key material allowed in git is the public 3GPP test SIM in
     `tests/lxd/group_vars/obcell.yml`.
4. **Long builds and the test matrix run on the dev box** (`obcell`, `tests/matrix.sh`) or any other machine
   with LXD, never on the reference Obcell. On the dev box run one release at a time (14 GB RAM).
5. **Git.**
   - Work on a branch and keep commits small, with messages that say why.
   - Don't push, force-push or rewrite history unless asked.
   - Don't commit `tests/.work/`, `secrets/`, `.ansible/` or `activate`.
6. **Ask first** before anything outward-facing or hard to undo: deleting containers
   someone else made, changing GitHub settings, touching an Obcell's data, or installing system
   packages on a machine that isn't a test container.
7. **The Cloudflare Tunnel is a door to the internet.**
   - Turning it on (`tunnel_enabled`) or switching it to a named tunnel on any Obcell is the human's call.
   - Caddy's public site (`http://:8095` in `roles/openlive/templates/caddy/Caddyfile.j2`) serves only
     token-gated paths; everything else must stay 404. Adding a path to it needs the human's OK, and
     `verify.yml`'s public-site checks must cover it.
   - Pages served there must not link to LAN or tailnet names (`person_sections(..., public=True)`).
8. **The MCP server (`roles/mcp`) is how agents operate an Obcell, so rule 1 applies to it.**
   - It must never get a tool that starts the gNB, enables it at boot, or runs arbitrary commands. Tests
     check that no tool name mentions on air.
   - A new tool that changes or deletes something needs `destructiveHint` set correctly and arguments checked
     against fixed lists or plain names.
   - Using its tools on a real Obcell follows rule 2, the same as using the CLI.

## Picking up work

- Open work lives in `docs/tasks/NNN-*.md`; the format is in `docs/tasks/README.md`.
- Pick a task with `status: todo` whose `depends_on` tasks are `done`.
- If it says `needs_human: yes`, stop at the point it names and ask.
- While you work, set `status: in-progress`, and append dated notes under **Findings**:
  what you ran, the results summary table, and what you changed.
- Mark a task `done` only when every **Done when** item is true. If you're stuck, use
  `blocked`, with the reason.
- If you find new work, add a new task file rather than widening the current task.

## Commands

```bash
./bootstrap.sh && . ./activate               # controller venv (ansible-core picked by Python version)
ansible-lint                                  # must pass (production profile)
ansible-playbook --syntax-check site.yml verify.yml restore.yml reset.yml upgrade.yml
python3 -m unittest discover -s tests/unit    # filter plugins, crew service, MCP server (stdlib only)
shellcheck -S warning -x bootstrap.sh install.sh tests/matrix.sh tests/lxd/*.sh

tests/lxd/setup-host.sh                       # once per test machine (the dev box, or any LXD host)
tests/matrix.sh [--parallel] [--fresh] [RELEASE...]   # full install tests; read tests/.work/results/latest/summary.md
tests/lxd/run.sh 24.04 shell                  # poke around inside a test container
tests/lxd/radio-smoke.sh 24.04                # NG Setup + UE end to end (ZeroMQ only)

ansible-playbook site.yml --limit <host> --check --diff   # on the Obcell itself: drift report, read-only

# dev box only
ansible-playbook site.yml --limit obcell --tags crew,web  # deploy one part; tags are in site.yml
ansible-playbook site.yml --limit obcell -e openlive_rebuild=true   # force an image rebuild after a patch
```

## How the repo works

- **Host-specific values go only in `inventory/host_vars/<host>/main.yml`** (git-ignored; the
  tracked example is `inventory/host_vars/example/main.yml`). Everything else
  (web names, CORS lists, Caddy sites, CPU split, dashboards) is derived in `group_vars/all/`.
  Never hard-code a host name, IP or port in a role; use the variables in `web.yml` and
  `main.yml`.
- **Templates reproduce the live Obcell byte for byte.** After a change, `--check --diff` on
  the reference Obcell must show only intended changes. Since 2026-11-21 it matches the repo
  (`changed=0`; [task 007](docs/tasks/007-reference-apply-drift.md)).
- **Idempotence.** A second run must report `changed=0`. Avoid `get_url` (it reports
  changed in check mode; use `curl` with `creates:`), and give `command`/`shell` tasks
  `changed_when` or `creates`.
- **Templates that contain `{{ }}` themselves** (the Obcell CLI, control.py, radio_bridge.py,
  the Prometheus rules) use the `[= =]`, `[% %]` and `[# #]` delimiters, set in the task.
- **Shared task files** are in `roles/common/tasks/`. Include them with a relative path
  (`ansible.builtin.include_tasks: ../../common/tasks/git_patched.yml`); ansible-lint can't
  resolve `{{ playbook_dir }}` paths.
- **Tags.**
  - Tasks inside `include_tasks` do not inherit the include's tags. Use `import_tasks`
    when a guard must run under every tag.
  - Tag read-only fact tasks that templates need `always`.
- **Copying a directory with executables** needs `mode: preserve`.
- **Ubuntu releases:** see `docs/ubuntu-releases.md`, including how to add one.
  Release-specific choices are variables (`mongodb_repo_release`, `mongodb_version`, the SDR
  profile's `myriadrf_ppa`), never `when:` branches spread across roles.
- **A new radio** means a new entry in `group_vars/all/sdr.yml`.
- **Upstream sources with local patches** (Open Live, Intercom) go through
  `roles/common/tasks/git_patched.yml`: pinned commit, patches from `roles/<role>/files/patches/`.
  Inside a loop, read `git_patched_any_changed` (reset it before the loop), never
  `git_patched_changed`, which only holds the last repo's answer.
- **The crew service** (`roles/crew/files/crew.py`) is one stdlib-only Python file that must also run
  on 22.04's Python 3.10: no same-quote nested f-strings, no new dependencies. It talks to the Open Live
  and Intercom APIs on 127.0.0.1; HTML is escaped with `E_()`, inline confirm dialogs with `js_confirm()`.
- **The MCP server** (`roles/mcp/files/obcell_mcp.py`) is stdlib-only like the crew service. Its tools call the
  `obcell` CLI, crew's JSON API (`/api/state`, `/api/<action>`), cell control and Prometheus, never Docker or
  systemd directly. A dashboard feature that agents should have goes into crew's `run_action` first, and then
  gets a tool.
- **The bridges** (`roles/intercom/files/radio-bridge`, `talk-bridge`) use aiortc. Their crypto
  dependencies are pinned in `requirements.txt`: keep both in step.
- **Homepage** (`roles/monitoring/templates/homepage/`): group order comes from `layout` in
  `settings.yaml.j2`; group names must match it exactly. Homepage reads its settings only at start
  (the role restarts it). Its look is `custom.css.j2`: the crew pages' palette mapped onto Homepage's theme scale.
- **Slides:** the source is `roles/monitoring/files/presentation/NN-*.html`, and the rendered PNGs
  are committed next to them. After editing, render (`obcell slides` on a box does it with the
  Playwright image) and commit the PNGs; check that nothing overflows the 1920×1080 frame.

## Traps already found (don't rediscover them)

- **CPU counts:** `ansible_processor_vcpus` counts host CPUs inside containers. The CPU
  split uses `obcell_cpus` (PID 1's `Cpus_allowed_list`).
- **Docker NAT:** never run `netfilter-persistent reload` on an Obcell. It flushes Docker's NAT
  rules. The base role writes `rules.v4` and adds the live rule itself.
- **PPAs:** `apt_repository` creates duplicate PPA list files when the URL differs by a
  trailing slash. `roles/common/tasks/ppa.yml` greps for the PPA first.
- **Cookies:** Authelia cookies are per host name, and browsers share cookies across ports.
  Homepage's `custom.js` rewrites links to the host name the page was opened on.
- **Open5GS WebUI:** it listens on 127.0.0.1:9999 only. Browsers use Caddy + Authelia on :9443.
- **Docker in LXD:** see "What the test containers need" in `docs/testing.md`.
- **`pkill -f pattern` inside `bash -c "…"`** also matches that shell's own command line.
  Use `pkill -f "[a]pps/gnb/gnb"`.
- **`cmd | grep -q` under `set -o pipefail`** fails at random (exit 141) when `cmd` writes
  more after grep has exited, e.g. `lxc info`. Ask for the value directly
  (`lxc list "^name$" --format csv -c s`) or use `grep … >/dev/null`.
- **Homepage group names with `&`** don't match the `layout` keys, so the order is silently ignored.
  The group is "Radio and cell".
- **Open Live revokes a production's guest invites when it's deactivated** (also after its own
  restart). The crew service renews them on go-live and page view (`ensure_invites`).
- **The Intercom manager refuses to delete a production that has participants** (409), and the radio
  bridge sits on every line called Radio. End removes WHIP/WHEP participants first and retries
  (`ic_delete`).
- **aiortc with newer pyOpenSSL/cryptography** (26.5 / 51) completes ICE but never DTLS. Keep the pins.
- **The Intercom SFU is ICE-lite on a private address:** remote browsers can't reach it, not even via
  TURN. Remote talkback goes through the talk bridge; don't put the Intercom web app on the tunnel.
- **SRT can't go through the tunnel** (UDP). Remote cameras use the WHIP encoder role.
- **Quick tunnels get a new name on every restart**, so links sent earlier stop working. The crew
  service reads the current name from cloudflared's `/quicktunnel` metrics endpoint.
- **Strom's guest DTLS fails with the aiortc test client**, on the LAN as well. That's test-client
  interop, not the tunnel: test encoders with real OBS or Larix.
- **Playwright's Chromium has no H.264.** Strom ends a WHIP session after 10 s without usable video
  ("nothing arriving from the publisher"), so camera and guest tests need Google Chrome
  (`channel="chrome"`); `docs/testplan-crew.md` has the tooling.
- **Open Live ends productions nobody has open in Studio** after `IDLE_TIMEOUT_SEC` (upstream 300 s).
  Crew shows run without Studio; the Obcell sets `openlive_idle_timeout_sec` (12 h).
- **Strom's RTMP output stops the whole pipeline when the platform drops the connection** (program, multiview, every
  other output; Open Live still says *active*). Send to YouTube and RTMP servers with crew's senders (ffmpeg in the
  `senders` container, pulling the program feed), never with an Open Live RTMP output.
- **Open Live outputs join the flow only when the production is activated.** One assigned while it's live does nothing
  until the next Go live; crew assigns the program feed in `set_live` before activating. In v0.8.0 an SRT output's
  passphrase reached Strom still encrypted and the whole activation failed; `open-live-srt-output-decrypt.patch` fixes it.
- **Open Live guest session states:** `joined` means the feed is arriving; `previewing` and `on-air` mean the switcher
  has it on preview or program. Only `left` means gone.
- **HTTP/1.1 services behind Caddy must read the request body before answering,** even a 401. Caddy reuses
  its upstream connections, and an unread body is parsed as the next request ("Bad request syntax"). The
  stdlib services that use HTTP/1.0 close each connection, so they're safe.
- **`Referrer-Policy: no-referrer` makes browsers send `Origin: null` on POSTs,** so every Origin check
  refuses them (curl tests still pass). Pages with forms or `fetch` POSTs use `same-origin`.
- **Systemd units new in a run** don't exist in check mode: guard "service running" tasks with
  `when: not (ansible_check_mode and <unit task> is changed)`.
- **`ansible_connection: local`** changes the machine it runs on. The "Right machine?"
  guard (`tasks/right_host.yml`) stops a run on the wrong box. Don't weaken it.

## The Obcell box at runtime

The generated runbook on an Obcell is `~/obcell/README.md` (from
`roles/obcell_cli/templates/README.md.j2`; update it with any new service, port or procedure). It covers
addresses, ports, files, services and troubleshooting. The `obcell` CLI there is generated from
`roles/obcell_cli/templates/obcell.j2`.
