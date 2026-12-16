# Firmware tests in an ESP32 emulator

The host tests (`pio test`) cover the portable C core. They cannot show that the pieces work
together on a chip: that a panic lands in the core dump partition, that the next boot finds it
and builds an event, that the event reaches ingest over Wi-Fi, and that its frames and debug id
resolve against the ELF the release chain stamped. Until now that was checked by hand, on a
board. These tests boot the real firmware in
[esp32sim](https://github.com/mikroverk/esp32sim), an ESP32 emulator that runs the mask ROM,
the bootloader and an unmodified application image, with a virtual Wi-Fi access point and a
NAT to the host.

```bash
test/emu/setup-esp32sim.sh     # once: clone esp32sim at the pinned commit, build it, fetch the ROM
test/emu/run.py                # build, boot, crash, report, check
test/emu/run.py --no-build     # reuse the last build: about 2 s
```

`setup-esp32sim.sh` needs git, curl and cargo (<https://rustup.rs>), and puts the emulator in
`test/emu/.esp32sim` (or `$ESP32SIM_DIR`). The build needs PlatformIO, as the examples do.
Each run's console is saved to `test/emu/out/<scenario>.log`, and the envelopes the fake
ingest received to `out/<scenario>.envelopes`. CI uploads `out/` when the job fails.

## What is checked

| Scenario | Guards |
| --- | --- |
| `crash` | The `wifi_basic` example, built with `SENTRY_DEMO_CRASH`, panics three calls deep on a fresh flash (`StoreProhibited`, a null store). The core dump survives the reset, the next boot reports reset reason `panic`, recovers it and sends one fatal event over Wi-Fi to the DSN's project with its key. The event names the release it was built as, carries one debug image whose `debug_id`, `code_id` and `image_addr` are the stamped ELF's, and its frames, resolved against that ELF with `addr2line`, end `setup()` → `demo_crash_outer()` → `demo_crash_middle()` → `demo_crash_innermost()`, at the line of the null store. It joins the trace that was active when the device crashed. The console shows exactly that one panic and no abort, assert, watchdog or heap corruption. |

Checked against broken SDK code, each rebuilt and run:

- `sentry_coredump_read()` never finding the dump: no crash event is ever sent, and the run
  stops at the emulator's timeout.
- the stack trace serialized innermost-first: the frames resolve in the wrong order.

## How it fits together

- **The build.** `test/emu/platformio.ini` builds `examples/wifi_basic/src` unchanged, for
  the ESP32-S3, with `SENTRY_DEMO_CRASH=1` and `SENTRY_MICRO_WIFI_TLS=0`. It lives here, not
  in the example's `platformio.ini`, because the release workflow builds every environment
  that file declares. `run.py` builds it through `scripts/release.sh --no-upload`, so the
  firmware reports the build-id that is stamped into the ELF, exactly as a release does.
- **The network.** `fake_ingest.py` accepts envelopes over plain HTTP, records them and
  answers 200, and validates nothing: the test reads what arrived. esp32sim's NAT relays the
  guest's TCP to whatever address it dials, over host sockets. It does not map its gateway
  (10.0.2.2) to the host's loopback, and 127.0.0.1 inside the guest is the guest's own. So
  the fake ingest listens on the host's outbound address, and `run.py` compiles that address
  into the DSN. A `--no-build` run therefore needs the same host address and port as the
  build it reuses.
- **Flash.** The devkit board's image header asks for 8 MB, so the emulator gets 8 MB. Every
  run starts on a blank flash; the panic and the report both happen inside one emulator run,
  through the chip reset esp32sim models.
- **Time.** The emulator runs well ahead of real time (the crash scenario's ~10 emulated
  seconds take about one), and the HTTP exchanges complete within it.

## Limits

- ESP32-S3 only. esp32sim's C3 and C6 support is marked draft and the classic ESP32 early;
  the RISC-V crash path (no unwound backtrace, two frames from the stack dump) is a natural
  next scenario once one of those boots this firmware.
- A crash is reported once and erased, but the run stops at the first report, so a regression
  that never erases the dump (and reports it on every boot) is not caught yet.
- The serial relay transport, offline buffering across reboots, and rate limiting (429 and
  `Retry-After`) are not exercised yet; the fake ingest can answer with any status, so these
  are scenarios rather than new infrastructure.
