#!/usr/bin/env python3
"""
Install the Sentry CLI (`sentry`) for the upload-debug-files action.

Skipped when `sentry` is already on PATH, so a workflow that installs the CLI itself keeps
control of the version. Otherwise this runs the official installer into
$RUNNER_TEMP/sentry and adds that directory to $GITHUB_PATH for the steps that follow.

    INPUT_VERSION=latest scripts/install_sentry_cli.py

INPUT_VERSION is "latest", "nightly", or a release of the `sentry` CLI such as 4.0.0.
"""

import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

INSTALLER_URL = "https://cli.sentry.dev/install"
INSTALLER_FLAGS = ("--no-modify-path", "--no-completions", "--no-agent-skills")

# sentry-cli 1.x to 3.x is the `sentry-cli` binary, which the scripts here no longer call.
# Refusing those versions here says why; the installer would only report them as unknown.
LEGACY_MAJORS = ("1", "2", "3")


def main() -> int:
    version = os.environ.get("INPUT_VERSION", "latest").strip() or "latest"
    if version.removeprefix("v").split(".")[0] in LEGACY_MAJORS:
        print(f"error: sentry-cli-version {version} is a sentry-cli v3 (or older) release.\n"
              "       This action runs the `sentry` CLI, version 4 or later. Set\n"
              "       sentry-cli-version to latest, or to a `sentry` release such as 4.0.0.",
              file=sys.stderr)
        return 1

    existing = shutil.which("sentry")
    if existing is not None:
        result = subprocess.run([existing, "--version"], capture_output=True, text=True,
                                check=False)
        print(f"already installed: {existing} {result.stdout.strip()}")
        return 0

    install_dir = Path(os.environ["RUNNER_TEMP"]) / "sentry"
    with urllib.request.urlopen(INSTALLER_URL, timeout=60) as response:
        installer = response.read()
    assert isinstance(installer, bytes)  # urlopen is typed as returning Any

    env = dict(os.environ, SENTRY_INSTALL_DIR=str(install_dir))
    if version != "latest":
        env["SENTRY_VERSION"] = version
    result = subprocess.run(["bash", "-s", "--", *INSTALLER_FLAGS], input=installer, env=env,
                            check=False, timeout=600)
    if result.returncode != 0:
        print(f"error: the Sentry CLI installer exited {result.returncode}", file=sys.stderr)
        return 1

    with open(os.environ["GITHUB_PATH"], "a", encoding="utf-8") as github_path:
        github_path.write(f"{install_dir}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
