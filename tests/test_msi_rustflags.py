"""MSI remaps keep paths intact and are temporary, even when Cargo fails."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path("clients/windows/packaging/build-msi.ps1")


@pytest.mark.skipif(sys.platform != "win32" and not shutil.which("pwsh"), reason="needs PowerShell")
@pytest.mark.parametrize("original", [None, "-C debuginfo=2"])
@pytest.mark.parametrize("outcome", ["success", "failure", "throw"])
def test_msi_restores_rustflags(tmp_path, original, outcome):
    checkout = tmp_path / "Freefall Checkout"
    script = checkout / SCRIPT
    script.parent.mkdir(parents=True)
    shutil.copyfile(Path(__file__).resolve().parents[1] / SCRIPT, script)
    client = checkout / "clients/target/release/freefall-windows.exe"
    client.parent.mkdir(parents=True)
    client.write_bytes(b"fixture")
    env = dict(os.environ, CARGO_OUTCOME=outcome, CARGO_HOME=str(tmp_path / "Cargo Home"))
    if original is None:
        env.pop("RUSTFLAGS", None)
        env.pop("CARGO_ENCODED_RUSTFLAGS", None)
    else:
        env["RUSTFLAGS"] = original
        env["CARGO_ENCODED_RUSTFLAGS"] = "-C\x1fdebuginfo=1"

    command = r"""
    $ErrorActionPreference = 'Stop'
    $before = $env:RUSTFLAGS
    $beforeEncoded = $env:CARGO_ENCODED_RUSTFLAGS
    function cargo {
        # Cargo prefers encoded flags and splits plain RUSTFLAGS at spaces.
        $global:observed = if ($null -ne $env:CARGO_ENCODED_RUSTFLAGS) {
            $env:CARGO_ENCODED_RUSTFLAGS.Split([char]0x1f)
        } else {
            $env:RUSTFLAGS -split ' '
        }
        if ($env:CARGO_OUTCOME -eq 'throw') { throw 'cannot start cargo' }
        $global:LASTEXITCODE = if ($env:CARGO_OUTCOME -eq 'failure') { 1 } else { 0 }
        $exe = Join-Path (Get-Location) 'clients\target\release\freefall-windows.exe'
        @{ reason = 'compiler-artifact'; target = @{ name = 'freefall-windows' }; executable = $exe } |
            ConvertTo-Json -Compress
    }
    function Invoke-WebRequest { throw 'stopped before download' }
    $expected = @{ success = 'stopped before download'; failure = 'cargo build failed'; throw = 'cannot start cargo' }
    try {
        & .\clients\windows\packaging\build-msi.ps1 -PythonUrl offline -PythonSha256 ('0' * 64)
    } catch {
        if ($_.Exception.Message -ne $expected[$env:CARGO_OUTCOME]) { throw }
        if ($observed.Count -ne 2 -or
            $observed[0] -cne "--remap-path-prefix=$((Get-Location).Path)=freefall" -or
            $observed[1] -cne "--remap-path-prefix=$env:CARGO_HOME=cargo") {
            throw "unexpected Cargo arguments: $($observed -join ' | ')"
        }
        if ($before -cne $env:RUSTFLAGS) { throw 'RUSTFLAGS changed' }
        if ($beforeEncoded -cne $env:CARGO_ENCODED_RUSTFLAGS) { throw 'CARGO_ENCODED_RUSTFLAGS changed' }
        exit 0
    }
    exit 1
    """
    subprocess.run(
        [shutil.which("pwsh") or "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        cwd=checkout,
        env=env,
        timeout=30,
        check=True,
    )
