#!/usr/bin/env bash
#
# Fetch and build esp32sim (https://github.com/mikroverk/esp32sim, MIT) at a pinned commit,
# plus the ESP32-S3 mask ROM it boots from. test/emu/run.py finds the result.
#
#   test/emu/setup-esp32sim.sh [DIR]       # default: test/emu/.esp32sim, or $ESP32SIM_DIR
#
# Idempotent: a checkout already at the pinned commit is reused, and cargo only rebuilds what
# changed. Needs git, cargo (https://rustup.rs) and curl.

set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
# Bumping this rebuilds the emulator in CI too: the cache key hashes this file.
ESP32SIM_REPO="https://github.com/mikroverk/esp32sim"
ESP32SIM_COMMIT="09d6678441d15be65fe33c1a1f292c8996dc0d6a"
DIR="${1:-${ESP32SIM_DIR:-$HERE/.esp32sim}}"

if [ ! -d "$DIR/.git" ]; then
    git clone --quiet "$ESP32SIM_REPO" "$DIR"
fi
cd "$DIR"
if [ "$(git rev-parse HEAD)" != "$ESP32SIM_COMMIT" ]; then
    git fetch --quiet origin "$ESP32SIM_COMMIT" 2>/dev/null || git fetch --quiet origin
    git checkout --quiet --force "$ESP32SIM_COMMIT"
fi

cargo build --release --quiet --bin esp32sim

# The mask ROMs come from espressif/esp-rom-elfs, pinned by release and SHA-256 in
# esp32sim's own fetch script; it keeps files that already match.
tools/fetch-rom-elfs.sh web/wasm/fw >/dev/null
if [ ! -f web/wasm/fw/esp32s3_rev0_rom.elf ]; then
    echo "[setup-esp32sim] the ESP32-S3 mask ROM is missing after the fetch" >&2
    exit 1
fi
echo "[setup-esp32sim] ready: $DIR/target/release/esp32sim"
