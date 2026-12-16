#!/usr/bin/env python3
"""
Firmware tests in an ESP32 emulator: the real firmware, booted in esp32sim, talking to a fake
Sentry over the emulator's virtual Wi-Fi.

The host tests cover the portable C core and the release scripts. They cannot show that the
pieces work together on a chip: that a panic is written to the core dump partition, that
the next boot finds it and builds an event, that the event reaches ingest over Wi-Fi, and
that its frames and debug id resolve against the ELF the release chain stamped. Until now
that was checked by hand on a board. This boots the same firmware, built by
scripts/release.sh as a release would be, and checks each of those steps.

    test/emu/setup-esp32sim.sh     # once: clone, build esp32sim, fetch the mask ROMs
    test/emu/run.py                # build, boot, crash, report, check (~1 min, most of it the build)
    test/emu/run.py --no-build     # reuse the last build

Each emulator run's console is saved to test/emu/out/<scenario>.log, and every envelope the
fake ingest received to test/emu/out/<scenario>.envelopes.

How the firmware reaches the host: esp32sim's NAT relays the guest's TCP to whatever address
it dials, over host sockets. It does not map its gateway (10.0.2.2) to the host's loopback,
and 127.0.0.1 inside the guest is the guest's own. So the fake ingest listens on the host's
outbound address, and that address is compiled into the DSN.
"""

import argparse
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(HERE))
from fake_ingest import IngestServer  # noqa: E402

ENV = "esp32-s3-emu"
BUILD = HERE / ".pio" / "build" / ENV
SIM_DIR = Path(os.environ.get("ESP32SIM_DIR", HERE / ".esp32sim"))
SIM = SIM_DIR / "target" / "release" / "esp32sim"
ROM = SIM_DIR / "web" / "wasm" / "fw" / "esp32s3_rev0_rom.elf"
OUT = HERE / "out"
SUMMARY = OUT / "build.json"
MAIN_CPP = REPO / "examples" / "wifi_basic" / "src" / "main.cpp"

RELEASE = "sentry-micro-emu@test"
WIFI_SSID, WIFI_PASSWORD = "esp32sim", "esp32sim-pass"
SENTRY_KEY = "emukey"
PROJECT_ID = "1"

# Console lines that mean the firmware went wrong in a way the scenario did not ask for.
# The deliberate crash prints one Guru Meditation; the checks count them rather than ban them.
FATAL_PATTERNS = (
    "abort() was called",
    "assert failed:",
    "Task watchdog got triggered",
    "CORRUPT HEAP",
    "Stack canary watchpoint triggered",
    "stack overflow",
)


class Failure(Exception):
    pass


def host_address() -> str:
    """The address this host's outbound traffic leaves from, which the NAT can reach."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        # UDP connect sends nothing; it only selects a route and a source address.
        probe.connect(("192.0.2.1", 9))
        return probe.getsockname()[0]


def addr2line() -> str:
    found = sorted(Path.home().glob(".platformio/packages/toolchain-xtensa-esp*/bin/*-addr2line"))
    if not found:
        raise Failure("no xtensa addr2line under ~/.platformio/packages; build the firmware first")
    return str(found[0])


def build(dsn: str) -> dict[str, str]:
    """Build and stamp the emulator firmware through the release chain, without uploading."""
    OUT.mkdir(exist_ok=True)
    env = dict(os.environ, SENTRY_MICRO_WIFI_SSID=WIFI_SSID,
               SENTRY_MICRO_WIFI_PASSWORD=WIFI_PASSWORD, SENTRY_MICRO_DSN=dsn)
    log = OUT / "build.log"
    with log.open("w") as handle:
        result = subprocess.run(
            [str(REPO / "scripts" / "release.sh"), "--project-dir", "test/emu", "--env", ENV,
             "--release", RELEASE, "--no-upload", "--json-summary", str(SUMMARY)],
            cwd=REPO, env=env, stdout=handle, stderr=subprocess.STDOUT, check=False)
    if result.returncode != 0:
        raise Failure(f"release.sh failed (exit {result.returncode}); see {log}")
    return json.loads(SUMMARY.read_text())


def run_emulator(name: str, flash_out: Path, exit_on: str, max_seconds: int = 120) -> str:
    """Boot the build on a blank 8 MB flash and return the console once `exit_on` appears."""
    if not SIM.exists() or not ROM.exists():
        raise Failure(f"esp32sim not found in {SIM_DIR}; run test/emu/setup-esp32sim.sh")
    log = OUT / f"{name}.log"
    command = [
        str(SIM), "--board", "none", "--boot", "rom", "--rom", str(ROM),
        # The image header asks for 8 MB (the devkit board's flash); with less the bootloader
        # refuses to start.
        "--flash-mb", "8",
        "--bootloader", str(BUILD / "bootloader.bin"), "--ptable", str(BUILD / "partitions.bin"),
        "--app", str(BUILD / "firmware.bin"), "--elf", str(BUILD / "firmware.elf"),
        "--console", "usb",
        "--wifi", f"ssid={WIFI_SSID},psk={WIFI_PASSWORD}",
        "--max-seconds", str(max_seconds), "--timeout", "180s",
        "--exit-on", exit_on,
        "--flash-out", str(flash_out), "--no-dump",
    ]
    with log.open("w") as handle:
        result = subprocess.run(command, stdout=handle, stderr=subprocess.STDOUT, check=False)
    console = log.read_text(errors="replace")
    if result.returncode != 0:
        raise Failure(f"the emulator stopped before the console printed {exit_on!r} "
                      f"(exit {result.returncode}); see {log}")
    return console


def check_console(console: str) -> None:
    for pattern in FATAL_PATTERNS:
        if pattern in console:
            raise Failure(f"console shows {pattern!r}")
    panics = re.findall(r"Guru Meditation Error: .*\((\w+)\)", console)
    if panics != ["StoreProhibited"]:
        raise Failure(f"expected exactly one StoreProhibited panic, the deliberate one; saw {panics}")
    boots = re.findall(r"reset reason: (\w+)", console)
    if boots != ["poweron", "panic"]:
        raise Failure(f"expected a power-on boot, then one boot after the panic; saw {boots}")


def crash_line() -> int:
    """The line of the deliberate null store in main.cpp, so the check survives edits above it."""
    for number, line in enumerate(MAIN_CPP.read_text().splitlines(), 1):
        if "*nowhere = 0xdeadbeef;" in line:
            return number
    raise Failure(f"the deliberate crash is no longer in {MAIN_CPP.name}")


def symbolicate(elf: str, addresses: list[str]) -> list[tuple[str, str, int]]:
    """(function, file, line) for each address, as addr2line reads the stamped ELF."""
    result = subprocess.run([addr2line(), "-f", "-C", "-e", elf, *addresses],
                            capture_output=True, text=True, check=True)
    lines = result.stdout.splitlines()
    resolved = []
    for function, location in zip(lines[0::2], lines[1::2]):
        path, _, line = location.partition(":")
        number = re.match(r"\d+", line)
        resolved.append((function, Path(path).name, int(number.group()) if number else 0))
    return resolved


def scenario_crash(summary: dict[str, str], ingest: IngestServer) -> None:
    """
    A panic on one boot becomes a symbolicated fatal event on the next.

    The example, built with SENTRY_DEMO_CRASH, crashes three calls deep once per power-on.
    The core dump survives the reboot in flash; the next boot recovers it and sends it.
    """
    console = run_emulator("crash", OUT / "crash.flash.bin", exit_on="[sentry] crash event")
    (OUT / "crash.envelopes").write_bytes(b"\n\n".join(e.raw for e in ingest.envelopes))
    check_console(console)

    crashes = [(envelope, event) for envelope, event in ingest.events()
               if event.get("level") == "fatal"
               and event.get("tags", {}).get("reset_reason") == "panic"]
    if len(crashes) != 1:
        raise Failure(f"expected one crash event at ingest, got {len(crashes)}")
    envelope, event = crashes[0]

    # Delivered to the DSN's project with its key, as ingest would require.
    if envelope.path != f"/api/{PROJECT_ID}/envelope/":
        raise Failure(f"posted to {envelope.path}")
    if f"sentry_key={SENTRY_KEY}" not in envelope.headers.get("X-Sentry-Auth", ""):
        raise Failure(f"auth header {envelope.headers.get('X-Sentry-Auth')!r}")

    if event.get("release") != RELEASE:
        raise Failure(f"release {event.get('release')!r}, built as {RELEASE!r}")

    exception = event["exception"]["values"][0]
    if exception.get("type") != "StoreProhibited":
        raise Failure(f"exception type {exception.get('type')!r}")
    if exception.get("value") != "accessing 0x00000000":
        raise Failure(f"exception value {exception.get('value')!r}")

    # The ids Sentry matches the uploaded ELF by. A mismatch would still deliver the event and
    # leave every frame <unknown>, which is why it is checked here and not left to Sentry.
    images = event.get("debug_meta", {}).get("images", [])
    if len(images) != 1:
        raise Failure(f"expected one debug image, got {images}")
    for key in ("debug_id", "code_id", "image_addr"):
        if images[0].get(key) != summary[key]:
            raise Failure(f"debug image {key} {images[0].get(key)!r}, but the stamped ELF has "
                          f"{summary[key]!r}")

    # Frames run outermost first. Resolve them against the stamped ELF, as Sentry would.
    frames = exception["stacktrace"]["frames"]
    resolved = symbolicate(summary["elf"], [f["instruction_addr"] for f in frames])
    functions = [function for function, _, _ in resolved]
    expected = ["setup()", "demo_crash_outer()", "demo_crash_middle()", "demo_crash_innermost()"]
    if functions[-len(expected):] != expected:
        raise Failure("frames resolve to\n  " + "\n  ".join(
            f"{f} {path}:{line}" for f, path, line in resolved) + f"\nexpected to end in {expected}")
    _, path, line = resolved[-1]
    if (path, line) != (MAIN_CPP.name, crash_line()):
        raise Failure(f"crashing frame resolves to {path}:{line}, not the null store at "
                      f"{MAIN_CPP.name}:{crash_line()}")

    # The crash joins the trace that was active when it happened, across the reboot.
    began = re.search(r"transaction demo-crash began on trace (\w+)", console)
    trace_id = event.get("contexts", {}).get("trace", {}).get("trace_id")
    if not began or trace_id != began.group(1):
        raise Failure(f"crash event trace {trace_id!r}, but the crash happened in trace "
                      f"{began.group(1) if began else None!r}")

    print(f"  {len(frames)} frames, crashing frame {path}:{line}, debug_id {summary['debug_id']}")


SCENARIOS = {"crash": scenario_crash}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("scenarios", nargs="*", help=f"default: all ({', '.join(SCENARIOS)})")
    parser.add_argument("--no-build", action="store_true",
                        help="reuse the last build (its DSN must still point at this host)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("SENTRY_EMU_PORT", 8765)),
                        help="fake ingest port, compiled into the DSN (default 8765)")
    args = parser.parse_args()
    unknown = set(args.scenarios) - set(SCENARIOS)
    if unknown:
        parser.error(f"unknown scenario(s): {', '.join(sorted(unknown))}")

    OUT.mkdir(exist_ok=True)
    address = host_address()
    dsn = f"http://{SENTRY_KEY}@{address}:{args.port}/{PROJECT_ID}"
    try:
        if args.no_build:
            summary = json.loads(SUMMARY.read_text())
        else:
            print(f"building {ENV} through scripts/release.sh (DSN host {address}:{args.port})")
            summary = build(dsn)
    except (Failure, FileNotFoundError) as error:
        print(f"FAIL  build: {error}")
        return 1

    failed = 0
    for name in args.scenarios or SCENARIOS:
        # A fresh server per scenario, so one scenario's envelopes never satisfy another's.
        # Bound to the one address the DSN names, not every interface.
        with IngestServer(host=address, port=args.port) as ingest:
            try:
                SCENARIOS[name](summary, ingest)
                print(f"ok    {name}")
            except Failure as error:
                failed += 1
                print(f"FAIL  {name}: {error}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
