"""What `--log-dir` does to cicd/run_appliance_tests.sh's output.

The NixOS test driver mirrors every guest's console, so a full run is tens of thousands
of lines and a CI trace is cut off partway through -- taking the verdicts and the
summary with it. The flag routes the bulk to a file per target and leaves the milestones
in the stream, and what can go wrong is all here: the filter keeping the wrong lines, a
failure no longer being diagnosable from the stream, and the new last stage of the
pipeline deciding a target's status instead of nix-build -- in either direction, a
failure swallowed or a milestone-free target turned red.

Driven with a stub `nix-build` on PATH, so no appliance is built. `hardware` is the
target because it boots nothing, which lifts the KVM and architecture requirements.
"""

import os
import subprocess
from pathlib import Path
from typing import NamedTuple

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "cicd" / "run_appliance_tests.sh"

# A run as the driver prints one: nix's own progress, a guest's mirrored console, and
# the driver's step boundaries in between. Split so that a console line carrying NUL
# bytes sits between the two -- a kernel ring buffer holds them and the driver decodes
# with errors="ignore", which passes \x00 through untouched. GNU grep calls the stream
# binary from the first one and prints nothing after it, so everything in
# TRANSCRIPT_DRIVER is what `--text` rescues.
TRANSCRIPT_BOOT = """\
copying path '/nix/store/aaaa-foo' from 'https://cache.nixos.org'...
building '/nix/store/bbbb-vm-test-run-appliance.drv'...
appliance: starting vm
appliance # [    0.000000] Linux version 6.12.0
appliance # [    1.234567] systemd[1]: Reached target multi-user.target
"""

CONSOLE_NUL_LINE = r"appliance # [    2.000000] random: crng init done\000\000"

TRANSCRIPT_DRIVER = """\
subtest: the key guard arms
(finished: subtest: the key guard arms, in 3.21 seconds)
(finished: run the VM test script, in 42.00 seconds)
test script finished in 42.10s
"""

# How a run that failed ends: the driver's own verdict, then nix's.
FAILURE_TAIL = """\
appliance: waiting for the key guard
!!! the key guard did not arm
error: build of '/nix/store/bbbb-vm-test-run-appliance.drv' failed
"""

CONSOLE_LINE = "appliance # [    1.234567] systemd[1]: Reached target multi-user.target"
MILESTONE_LINE = "(finished: subtest: the key guard arms, in 3.21 seconds)"
TEST_ERROR_LINE = "!!! the key guard did not arm"
NIX_ERROR_LINE = "error: build of '/nix/store/bbbb-vm-test-run-appliance.drv' failed"


class Rig(NamedTuple):
    """What a run needs that is not the flag under test."""

    path: str
    nixpkgs: Path
    nixos_hardware: Path
    stub: Path


@pytest.fixture(name="rig")
def fixture_rig(tmp_path: Path) -> Rig:
    """A stub `nix-build` on PATH, and the two source trees the script checks for."""
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "nix-build"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f"cat >&2 <<'BOOT'\n{TRANSCRIPT_BOOT}BOOT\n"
        f"printf '{CONSOLE_NUL_LINE}\\n' >&2\n"
        f"cat >&2 <<'DRIVER'\n{TRANSCRIPT_DRIVER}DRIVER\n"
        'status="${FAKE_NIX_BUILD_STATUS:-0}"\n'
        'if [[ "${status}" != 0 ]]; then\n'
        f"cat >&2 <<'FAILURE'\n{FAILURE_TAIL}FAILURE\n"
        "fi\n"
        'exit "${status}"\n'
    )
    stub.chmod(0o755)

    nixpkgs = tmp_path / "nixpkgs"
    (nixpkgs / "nixos" / "lib").mkdir(parents=True)
    (nixpkgs / "nixos" / "lib" / "eval-config.nix").touch()

    nixos_hardware = tmp_path / "nixos-hardware"
    (nixos_hardware / "common" / "pc" / "ssd").mkdir(parents=True)
    (nixos_hardware / "common" / "pc" / "ssd" / "default.nix").touch()

    return Rig(
        path=f"{stub_dir}{os.pathsep}{os.environ['PATH']}",
        nixpkgs=nixpkgs,
        nixos_hardware=nixos_hardware,
        stub=stub,
    )


def run_tests(
    rig: Rig, *extra: str, nix_build_status: int = 0
) -> subprocess.CompletedProcess[str]:
    """Run one eval-only target against the stub."""
    environment = dict(
        os.environ, PATH=rig.path, FAKE_NIX_BUILD_STATUS=str(nix_build_status)
    )
    return subprocess.run(
        [
            str(SCRIPT),
            "hardware",
            "--platform",
            "evo-x2",
            "--min-free",
            "0",
            "--nixpkgs",
            str(rig.nixpkgs),
            "--nixos-hardware",
            str(rig.nixos_hardware),
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
        env=environment,
        stdin=subprocess.DEVNULL,
    )


def test_log_dir_keeps_the_milestones_and_files_the_rest(
    rig: Rig, tmp_path: Path
) -> None:
    log_dir = tmp_path / "appliance-logs"
    result = run_tests(rig, "--log-dir", str(log_dir))

    assert result.returncode == 0, result.stdout + result.stderr
    # After the NUL-bearing console line, so it is also what says the filter did not
    # give up on the stream as binary.
    assert MILESTONE_LINE in result.stdout
    assert "binary file matches" not in result.stdout + result.stderr
    assert "[*] All 1 passed" in result.stdout
    assert CONSOLE_LINE not in result.stdout
    assert "copying path" not in result.stdout

    log = (log_dir / "hardware-evo-x2.log").read_text()
    assert CONSOLE_LINE in log
    assert "copying path" in log


def test_a_failed_target_reports_its_tail_and_nix_builds_status(
    rig: Rig, tmp_path: Path
) -> None:
    log_dir = tmp_path / "appliance-logs"
    result = run_tests(rig, "--log-dir", str(log_dir), nix_build_status=1)

    assert result.returncode == 1
    assert "[!] Failed: hardware (evo-x2)" in result.stdout
    # Split on the verdict: what precedes it is the filtered stream, what follows
    # is the tail the script prints out of the log.
    streamed, _, tailed = result.stdout.partition("[!] Failed: hardware (evo-x2)")
    # Both verdict lines reach the stream as they happen -- they are what a
    # failure that never got as far as the driver leaves behind.
    assert TEST_ERROR_LINE in streamed
    assert NIX_ERROR_LINE in streamed
    # The tail is what makes a filtered stream enough to diagnose a failure.
    assert CONSOLE_LINE in tailed
    assert (log_dir / "hardware-evo-x2.log").exists()


def test_a_target_with_no_milestone_still_passes(rig: Rig, tmp_path: Path) -> None:
    """The eval-only targets never start the driver, so the filter matches nothing.

    `grep` answers 1 for that, and `pipefail` would make it the target's verdict.
    """
    rig.stub.write_text(
        "#!/usr/bin/env bash\n"
        "echo \"copying path '/nix/store/aaaa-foo' from 'https://cache.nixos.org'...\" >&2\n"
        "exit 0\n"
    )

    result = run_tests(rig, "--log-dir", str(tmp_path / "appliance-logs"))

    assert result.returncode == 0, result.stdout + result.stderr
    assert "[*] All 1 passed" in result.stdout


def test_without_the_flag_everything_streams(rig: Rig) -> None:
    result = run_tests(rig)

    assert result.returncode == 0, result.stdout + result.stderr
    assert CONSOLE_LINE in result.stdout
    assert MILESTONE_LINE in result.stdout
