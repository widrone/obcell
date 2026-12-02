---
id: 018
title: Quick production and production staff — a show running from one form, without the Studio panels
status: in-progress
where: obcell (dev box)
needs_human: yes      # a real show from the form; which follow-ups to do
depends_on: [017]
---

## Goal

A producer gets a production up and running in one step: one form on the crew dashboard creates the
Open Live production and its Intercom production, adds everyone (guests, camera operators and production
staff) with their own pages, and goes live. Ending it cleans everything up again.

## Context

Requested by the owner, 2026-12-02: "the ability to quick spin up Productions without using the open live
panels. One easy quick up and running workflow", plus production personnel onboarding next to guests.

Built into `roles/crew/files/crew.py` (no new service):

- **Quick production** form: name, Intercom lines (default *Talkback, Production, Radio*), roster pasted one
  per line as `Name, role[, tracker ID]`, *Go live now*. The roster is checked before anything is created
  (max 60 people, no duplicate names, no duplicate production name). Failures for single people or for the
  Intercom production are listed afterwards; the rest still happens.
- **Staff role** (any roster word other than guest/camera): no Open Live source; page with Intercom lines,
  a Studio link and OwnTracks. Stored with `position` (new column, migrated in place).
- **Go live / Stop / Studio / End** per production on the dashboard. Activation sends `X-Forwarded-Host` =
  the operator's name on :7443 (the LAN IP falls back to the mDNS name: Open Live only accepts its
  `TRUSTED_HOSTS`), the same as activating from Studio.
- **End** removes every person, deletes the Open Live production, and deletes the Intercom production only
  when the dashboard made it (`links.owned`).
- Intercom links on personal pages use `?guest=1` and an *All lines* button.
- The service now holds the Intercom manager API key (`smb_apikey`) in its config, mode 640.

## Steps

1. ~~Quick production, staff role, live controls; unit tests (`tests/unit/test_crew.py`); runbook, config doc,
   Homepage tile text.~~
2. ~~End-to-end on obcell (create → live → stop → live from the LAN IP → end, from LAN and tailnet).~~
3. A real show from the form: phones as guest and staff, an SRT encoder, Intercom *All lines* on a phone.
4. Run `tests/matrix.sh` on the dev box (together with 017).
5. Follow-ups, each as its own task when picked up:
   - **Backups:** `obcell backup` does not include `/var/lib/obcell-crew/crew.db` yet.
   - **Show templates:** save a roster + lines as a reusable template (Open Live has `production-configs`).
   - **Program output:** the form makes no output (SRT/RTMP out, recording); that is still set in Studio.
   - **Intercom name prefill** (from 017): the frontend has no `?name=`, people type their name once.
   - **CLI:** `obcell production quick …` for the same workflow from a terminal.

## Done when

- The owner has run a real production that was set up with the form.
- `verify.yml` passes and a second `site.yml` run reports `changed=0`.
- `tests/matrix.sh` passes on all three releases.

## Findings

- 2026-12-02 (obcell, branch `crew-onboarding`): unit tests 11/11; ansible-lint production profile 0 failures,
  0 warnings; deploy `--tags crew` changed=3, then `--tags crew,openlive,monitoring` changed=0; verify.yml passed.
  End to end through the service with test production `zz-quick-test`:

  | Check | Result |
  |---|---|
  | Roster with a duplicate name | refused, nothing created |
  | Quick production, 5 people, *Go live* | active in < 5 s; video_in_0 guest slot + invite, video_in_1 SRT :9010, video_in_2 browser camera + invite, 2 staff; Intercom production with 2 lines, linked, owned |
  | Personal pages (guest, SRT camera, director) via 10.0.7.50:5443 and the tailnet | 200; right sections; Intercom links `guest=1`, Studio link on staff only |
  | Stop, then Go live with the LAN IP as host | `ended`, then `active` (activated as obcell.local) |
  | End | first run: Open Live + Intercom deleted but a link row was left (Intercom DELETE answers plain text, not JSON); fixed `api()`, re-ran from the tailnet: 0 productions, 0 sources, 0 people, 0 links; production *Crew* untouched |
