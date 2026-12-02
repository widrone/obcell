---
id: 019
title: Cloudflare Tunnel prototype — crew reach the Obcell from anywhere, without Tailscale or open ports
status: in-progress
where: obcell (dev box)
needs_human: yes      # Cloudflare account/domain and TURN key; a real test from a phone on mobile data
depends_on: [018]
---

## Goal

Guests, camera operators and production staff use every crew feature from any network: no Tailscale,
no root CA, nothing on the Obcell listening on the internet. The box only makes outbound connections
(cloudflared to Cloudflare, WebRTC through STUN/TURN).

## Context

Requested by the owner, 2026-12-02, after an overview of the design (approved as proposed). Findings
that shaped it, from reading the sources on the dev box:

- **A tunnel carries HTTP(S)/WebSocket only.** Pages and API calls go through it; WebRTC media and SRT
  (UDP) cannot.
- **Open Live guests and browser cameras:** the guest page lives under `/guest/<invite>` and calls only
  `/api/v1/guests/<invite>/…`, gated by the invite token. Media goes to Strom, which does full ICE and
  takes TURN servers (`STROM_SERVER_ICE_SERVERS`), and the join hands the same list to the browser.
  `join` builds its URLs from the request host, so the tunnel name must be in Open Live's `TRUSTED_HOSTS`.
- **Intercom audio:** the SFU (Symphony Media Bridge) is ICE-lite on one UDP port with a private
  address. It never connects out, so a TURN relay cannot reach it, and Open Live's own guest talkback
  (WHIP/WHEP to the same SFU) has the same problem. Fallbacks (a) and (b) of the overview are ruled out.
  Instead: a **talk bridge** on the box (aiortc, like the radio bridge) does full ICE with the remote
  browser (STUN/TURN) and joins the Intercom line locally over WHIP/WHEP. Remote crew talk from their
  personal page; the Intercom web app is not put on the tunnel at all, so its guessable line ids are
  not exposed.
- **SRT encoders:** not possible through a tunnel. New camera type **WHIP encoder** (OBS 30+, Larix):
  Open Live's guest WHIP endpoint with the invite token as Bearer token.
- **Access control:** the public site only serves token-gated paths: `/crew/p/<token>…`,
  Open Live's guest page and guest API (invite token), OwnTracks `/pub/<secret>`. Everything else is 404.
  The operator dashboard stays on LAN/tailnet.

## Steps

1. Role `tunnel`: cloudflared service (quick tunnel or named tunnel with a token), Caddy public site.
2. Open Live: tunnel name trusted (quick tunnels: `*.trycloudflare.com` needs a small source patch).
3. Crew: public links (pages, invites, OwnTracks), go live on the public name, WHIP-encoder camera type.
4. Talk bridge + talk panel on personal pages.
5. Cloudflare TURN (optional key): dynamic credentials for crew pages and the talk bridge; Strom's list.
6. verify.yml checks; end-to-end on obcell through a quick tunnel.
7. Owner: named tunnel on their domain, TURN key, a real test from a phone on mobile data.

## Done when

- A guest, a WHIP-encoder camera and a staff member with talkback work from a phone on mobile data.
- `verify.yml` passes and a second `site.yml` run reports `changed=0`.
- `tests/matrix.sh` passes on all three releases (with the tunnel off by default).

## Findings

- 2026-12-02 (obcell, branch `crew-onboarding`, quick tunnel): cloudflared 2026.11.2 from pkg.cloudflare.com.
  Unit tests 15/15, ansible-lint 0/0, shellcheck clean; deploy then `changed=0`; verify.yml passed (16 ok, incl.
  the talk bridge, tunnel service, quick name and public-site checks). End to end from the internet side
  (requests to `https://<name>.trycloudflare.com` out through Cloudflare and back in), test productions
  `zz-tunnel-test` and `zz-end-test`, deleted afterwards:

  | Check | Result |
  |---|---|
  | `/`, `/crew/`, `/crew/` with a forged `Remote-User`, `/api/v1/productions`, `/studio/`, bad token | 404 (the `/crew/p/` root is 403) |
  | Personal pages (guest, encoder, director) through the tunnel | 200; every link on the tunnel name, none to LAN/tailnet; talk panel on encoder + director |
  | Guest join through the tunnel | 200, `whipUrl` on the tunnel name (after the wildcard patch was really built, see below) |
  | Encoder: page view joins for it, WHIP POST with the invite token | slot ready; WHIP 201 through the tunnel, Location on the tunnel path |
  | Encoder media (aiortc test client → Strom) | ICE completes, DTLS does not: **the same on the LAN path**, so it is aiortc ↔ Strom, not the tunnel. Needs a real OBS/Larix test |
  | Talkback: config, wrong line, foreign Origin | 200 (STUN only), 403, 403 |
  | Talkback: session through the tunnel | connected; heard the Radio line (150 frames, real audio); on the line as *Anne Test - remote* (WHIP + WHEP, no echo); stop left nothing behind |
  | End with the radio bridge on the Radio line | Open Live + Intercom productions deleted, crew data empty, radio feed carries on in *Crew* |

  Found and fixed on the way:
  - **Rebuild flag lost in a loop (old bug):** `git_patched.yml` runs per repo in a loop, and the roles read
    `git_patched_changed` after the loop, i.e. only the *last* repo's answer. A patch change in `open-live` never
    rebuilt the image. New `git_patched_any_changed`, reset before each loop (openlive, intercom). This run needed
    one `-e openlive_rebuild=true`, because the tree already carried the patch.
  - **aiortc DTLS broken by newer dependencies:** a fresh build pulled pyOpenSSL 26.5.1 / cryptography 51.0.0, and
    aiortc peers then stay "connecting" (ICE completes, DTLS never does). Pinned pyOpenSSL 26.4.0, cryptography
    50.0.2, aioice 0.15.1, pylibsrtp 1.1.0 in both bridges (the radio bridge would have broken on its next rebuild).
  - **Stopping a production revokes its guest invites** (Open Live does this on deactivate, also after its own
    restart). Go live and opening a personal page now renew missing invites; the personal link stays the same.
    An encoder's Bearer token changes then (said on its page).
  - **End failed on quick productions with a Radio line** (task 018): the Intercom manager refuses to delete a
    production with participants, and the radio bridge joins every line called Radio. End now ends WHIP/WHEP
    participants first and retries (the radio bridge rejoins within 10 s).

  Still open (step 7 and follow-ups):
  - **TURN for Open Live media (Strom):** guests and phone cameras use STUN only. Strom takes static
    `turn:user:pass@host` entries (`STROM_SERVER_ICE_SERVERS`); with Cloudflare's short-lived credentials that
    needs a refresh plan that doesn't restart Strom mid-show. Needs the owner's TURN key first.
  - **Quick tunnel name changes on restart** (and after every reboot): links sent earlier die. A named tunnel
    fixes it; needs the owner's Cloudflare account and domain.
  - **Real test** from a phone on mobile data: guest page, talk panel, OBS/Larix as encoder.
