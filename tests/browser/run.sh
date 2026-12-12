#!/bin/bash
# Run a browser test from this directory in Docker: Playwright with Google Chrome (H.264) and a fake camera and
# microphone. Host network, so 127.0.0.1 services and the box's own names work. Outputs (screenshots) land here.
#   tests/browser/run.sh cam_live.py '<guest or camera URL>' 30
#   ADD_HOST=obcell.example.ts.net:100.64.0.1 tests/browser/run.sh talk.py '<personal page URL>' 1 talk.png 30
# ADD_HOST (name:ip, comma separated) helps when the container can't resolve tailnet names.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
image=obcell-browser-test
docker image inspect "$image" >/dev/null 2>&1 || docker build -q -t "$image" "$here" >/dev/null
hosts=()
IFS=',' read -ra pairs <<< "${ADD_HOST:-}"
for h in "${pairs[@]}"; do [ -n "$h" ] && hosts+=(--add-host "$h"); done
exec docker run --rm --network host "${hosts[@]}" -v "$here:/work" -w /work -e PW_CHANNEL="${PW_CHANNEL:-chrome}" \
  "$image" python "/work/$1" "${@:2}"
