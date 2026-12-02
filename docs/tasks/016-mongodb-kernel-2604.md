---
id: 016
title: MongoDB 8.0 refuses to start on Ubuntu 26.04's own kernels (SERVER-121912)
status: todo
where: anywhere
needs_human: yes      # which fix the repo should carry (kernel, MongoDB series, or tunable)
depends_on: [004]
---

## Goal

A fresh install on bare-metal Ubuntu 26.04 gets a running `mongod` without manual steps,
or stops early with a clear message that says what to do.

## Context

Found on the first bare-metal 26.04 Obcell (`obcell`, HP ProDesk 405 G8, 2026-11-30).

- `site.yml` failed at `open5gs : MongoDB running`. `mongod` (mongodb-org-server 8.0.38) exits at
  start-up with: "MongoDB cannot start: Linux kernel versions 6.19.0 through 7.0.13 have a known
  incompatibility with this version of MongoDB" (SERVER-121912, TCMalloc + rseq).
- Ubuntu 26.04's generic, HWE and `linux-oem-26.04`/`26.04a` kernels all report `7.0.0-NN`,
  so `mongod` refuses them whatever fixes Ubuntu has backported.
- The test matrix didn't see this: LXD containers use the test machine's kernel, which was
  outside the range.
- MongoDB 7.0 is not affected. `GLIBC_TUNABLES=glibc.pthread.rseq=1` makes 8.0 start, but
  MongoDB considers it a workaround (the allocator bug can still bite at runtime).

## Steps

1. Pick the fix:
   - **a.** Require a kernel ≥ 7.0.14 on 26.04: the signed `linux-oem-26.04b` (7.3.0-1004) works.
   - **b.** Use `mongodb_version: "7.0"` on 26.04.
   - **c.** Set the rseq tunable in a `mongod` drop-in.
2. Add a pre-flight assert in `roles/open5gs` (or `roles/base`) that checks `uname -r` against
   the range, so the run fails early with the fix in the message.
3. Note it in `docs/ubuntu-releases.md`.

## Done when

- A fresh 26.04 install on a 7.0.0-NN kernel either succeeds, or stops before any change with a
  message naming the fix.
- `docs/ubuntu-releases.md` mentions the kernel range.

## Findings

- 2026-11-30 (obcell): installed `linux-oem-26.04b` (7.3.0-1004-oem, signed, Secure Boot on),
  rebooted, and `mongod` 8.0.38 starts. The build was then re-run from the start.
