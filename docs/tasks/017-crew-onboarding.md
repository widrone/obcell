---
id: 017
title: Crew onboarding — guests and camera operators get their links from one dashboard
status: in-progress
where: obcell (dev box)
needs_human: yes      # real-world trial with phones and encoders; which follow-ups to do
depends_on: []
---

## Goal

A producer adds the people who contribute signals to a production on one dashboard. Each person gets a
personal page with everything they need, and removing them revokes it all again.

## Context

Requested by the owner, 2026-11-30. Decisions made then:

- Developed and deployed on the dev box `obcell` with `--tags crew,openlive,monitoring`. The full LXD
  matrix has not been run for this yet.
- Camera feeds in v1: **SRT** (own listener port + passphrase per operator) and **WHIP** (browser/phone,
  through Open Live's guest page). RTMP, RTSP and NDI later.
- Intercom: **personal line links** to the linked Intercom production (Open Intercom has no accounts).
- Personal pages: **secret token links** (`/crew/p/<token>`), no login. The dashboard needs the operator login.

What a person gets:

| Role | Open Live | Intercom | OwnTracks |
|---|---|---|---|
| Guest | WHIP source on a guest slot (program-minus return) + guest invite (7 days, renewable) | – | QR / one-tap setup with their name and tracker ID |
| Camera, SRT | SRT listener source `srt://:<port>?mode=listener&passphrase=…` (ports `crew_srt_ports`) | buttons for each line | same |
| Camera, browser | as a guest | buttons for each line | same |

Code: `roles/crew` (`files/crew.py`, stdlib + SQLite, 127.0.0.1:`crew_port`); Caddy routes in the portal
site; Homepage tile; checks in `verify.yml`.

## Steps

1. ~~Role, Caddy routes, Homepage tile, verify checks.~~
2. ~~End-to-end on obcell: add guest / SRT camera / browser camera, check Open Live state, the pages
   through Caddy (LAN and tailnet), renew, remove, Open Live left clean.~~
3. Real-world trial: a phone as a guest, an encoder (OBS/Larix) on SRT, OwnTracks QR on iOS and Android.
4. Run `tests/matrix.sh` on the dev box.
5. Follow-ups, each as its own task when picked up:
   - **Reach from outside the LAN/tailnet:** pages, invites and SRT are LAN + tailnet only, and phones
     need the Obcell root CA. Needs Funnel or another public front door (see task 012).
   - **RTMP ingest** (relay to SRT per operator), **RTSP pull**, **NDI** (SDK licence).
   - **Intercom name prefill:** the frontend has no `?name=`; people type their name once.
   - **OwnTracks per person:** all phones share one post token, so removing a person does not stop
     their phone posting, and their track stays in the Recorder.
   - **Open Live:** `POST /guests/invites` with an untrusted Host stores the invite *before* failing
     with 400 (orphan invite); its `joinUrl` has no scheme/port for the :7443 front door, so crew.py
     builds the link itself.

## Done when

- The owner has onboarded at least one real guest and one real camera operator with it.
- `verify.yml` passes and a second `site.yml` run reports `changed=0`.
- `tests/matrix.sh` passes on all three releases.

## Findings

- 2026-11-30 (obcell, branch `crew-onboarding`): ansible-lint production profile passed (0 failures, 0 warnings);
  syntax-check passed. Deploy `--tags crew,openlive,monitoring`: changed=11, then changed=0 on re-run.
  verify.yml passed (12 ok, incl. the 3 crew checks). End-to-end via the service: 3 people → Open Live
  video_in_0 guest slot + invite, video_in_1 SRT :9010, video_in_2 guest slot + invite; pages 200 on
  https://10.0.7.50:5443 and https://obcell.jackal-sun.ts.net without login, wrong token 404, dashboard 401
  → Authelia; POST without login or with a foreign Origin 403; Intercom production "Crew" linked → camera
  pages show Talkback (`/calls?lines=1:1`) and Radio; renew replaced the invite; removing all three left
  no sources, assignments or invites. Test production deleted.
