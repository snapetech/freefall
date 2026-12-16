"""Choose the OS input backend: dry-run records events, live posts them."""

from __future__ import annotations

import sys

from .quartz import DryRunBackend


def live_backend():
    if sys.platform == "win32":
        from .windows import WindowsBackend

        return WindowsBackend()
    if sys.platform == "darwin":
        from .quartz import QuartzBackend

        return QuartzBackend()
    # Only macOS and Windows have a Python input injector. A Linux client (the
    # AppImage) injects input itself in Rust, so a local live run has nothing
    # to post with: say so instead of importing Quartz and dying with
    # ModuleNotFoundError.
    raise RuntimeError(
        f"live input injection is not supported on {sys.platform}: "
        "run without --live, or use the client that injects input on its own machine"
    )


def make_input_backend(live: bool):
    return live_backend() if live else DryRunBackend()
