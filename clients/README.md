# Freefall clients for Windows and Linux

Rust workspace: `core` (shared, OS-neutral), `windows`, `linux`. The macOS
client is the Swift package in `app/` (moving to `clients/macos/`). Layout,
technology choice and first tasks: `MONOREPO.md`.

```
make test-clients       # every Rust test, plus end-to-end runs against the real brain with the fake model
make test-windows       # Windows crate only
make check-windows      # type-check the real Windows backends from any OS (needs the msvc target in rustup)
make test-linux         # Linux crate only
make check-linux        # type-check the Linux backends for x86_64 Linux from any OS (rustup target)
make e2e-linux          # Linux only: real backends against Xvfb, at-spi2-core and GTK windows
make appimage-linux     # Linux x86_64 or aarch64: native AppImage with the bundled brain
make build-clients      # release binaries
```

The Windows client's real backends, its fixture app, end-to-end test and MSI
packaging: `windows/README.md`.

Every test runs on any OS: the OS seams (`core/src/backend.rs`: capture,
accessibility, input, process identity) have fakes (`core/src/fakes.rs`) that
never capture the real screen or touch the real pointer or keyboard. The
end-to-end tests start the brain with the scripted fake model
(`scripts/fake_brain.py`, loopback only, no key) when `FREEFALL_PYTHON` points
at a Python with the brain installed; `make test-clients` sets it.

Try a client against a local brain, with the fakes:

```
cargo run --manifest-path clients/Cargo.toml -p freefall-linux -- --fake --text "show me a dry run"
```

Both clients require valid Unicode in command-line arguments. If an argument
cannot be decoded, the client exits with code 2 before connecting and does
not print the argument.

Modes: dry-run (the default), background (needs `--private`: it acts only on
the bound app), guide (explain, point and draw; the client refuses every
acting command itself) and drive. Linux Drive asks for a typed `yes` on each
run and still needs `drive_allowed = true` in the brain's config. Windows
continues to refuse Drive mode.

Both clients accept up to 256 Unicode characters for `--private`, the
limit for `target_app` in `session.create`. A longer value fails before
the client connects. The client never shortens the target name.

## Linux client

```
freefall-linux [--brain URL] [--text TEXT | --stay [SECONDS]] [--mode dry-run|background|guide|drive]
               [--private NAME|pid:N]
               [--window-title TITLE]
               [--max-width N] [--remember-drive]
freefall-linux --forget-grants
```

Use `--private APP --window-title TITLE` to target one visible top-level
window of an app, including an app with several windows in one process. The
title must identify exactly one window. Freefall shares its accessibility
controls with a blank frame, not the window's pixels; this consent is kept
separately from screen consent. Use dry-run to check the controls and
Background mode to act through them. Closing or hiding the selected window
ends the run. In an X11 `--stay` session, safety confirmations appear only
while that exact app window is focused and are refused if its process or title
changes before the approved action. Wayland confirmations are refused.

On Linux, if `--brain URL` selects an endpoint other than the default
`ws://127.0.0.1:8765/v1/session`, the AppImage connects the client directly.
Start the brain at that endpoint separately.

Screenshots are scaled down by a whole factor to at most 1920 px wide.
`--max-width N` (320 to 7680) sets another cap. A vision model on this
computer (Ollama, LM Studio, vLLM) can take over a minute to read a 1920 px
screenshot on a small GPU or the CPU; `--max-width 1280` sends 960 px on a
1920-wide screen and answers much sooner (public #1225). The brain gives a
model server on this computer up to 300 s per read, and a timeout with one
names this flag.

With no `--text` or `--stay`, the client only checks the brain connection and
sends no screen. `--stay` keeps a real capture session open for MCP clients;
frames refresh about once a second, and `freefall_observe` returns the current
image plus the accessibility `#N` element rows when the bound app provides
them. `freefall_act` sends its commands through the same client. Press Esc
twice or Ctrl+C to stop and release held input. Add a number after `--stay`
to stop after that many seconds; bare `--stay` runs until stopped.

On X11, safety-gate questions use desktop notifications with Allow and Deny.
An approval names the window that had focus and is refused if another window
has focus when the command runs. If notifications are unavailable, the answer
is no. On Wayland, where this client cannot distinguish the focused window,
confirmation requests are denied.

Drive mode uses the real mouse and keyboard. It asks for a typed `yes` on each
run (`--yes` does not apply and the answer is not saved). The brain must also
have `drive_allowed = true` in its own config unless this launch started it.

| Part | X11 | Wayland |
|---|---|---|
| Full screen (default) | root window, RandR monitors | ScreenCast portal, monitor source, PipeWire (`pipewire` feature) |
| Private mode (fail closed) | the target's own window pixmaps (Composite) on a black frame; windows by `_NET_WM_PID` plus /proc start time; a window shows only after Damage reports the app redrew all of it since its pixmap was made (first redirect, map, resize) | ScreenCast portal, window source (the compositor streams that one window) |
| `--private APP --window-title TITLE` | selected AT-SPI window only, with a synthetic blank frame; no screen pixels | same, without opening the ScreenCast portal |
| Accessibility (Private mode only) | AT-SPI over zbus, only connections whose pid (and start time) is the target, checked again for every bus name met while walking; password text never read; full-screen runs never touch AT-SPI | same |
| Background mode | AT-SPI Action (a press-like action only, never "action 0"), EditableText, Component.GrabFocus; pointer and keyboard untouched; coordinate input refused | same |
| Drive mode | XTest (refused while the user holds a modifier) | RemoteDesktop portal |
| Esc twice | XInput2 raw events; XTest input is tagged as the agent's | GlobalShortcuts portal stop shortcut (default Super+Esc), stops everything at once; counts only when the compositor reports the keys it bound |

Background mode needs a working stop monitor: without one (no XInput2, or a
stop shortcut the compositor did not bind) only dry-run and guide run.
Portal calls time out (10 s for a call, 120 s for a dialog answer).
After the Wayland portal opens the stream, Freefall waits up to 5 seconds
for the first usable PipeWire frame. If the portal omits the stream size
or reports an empty size, Freefall uses the frame dimensions.
The capture links only to the portal's own stream: by its `pipewire-serial`
(ScreenCast v6), or, from an older portal, by the node id that session
returned, and only when the portal's PipeWire remote lists that node. If it
does not, capture is refused; it never falls back to another node, such as
a camera.
Frames come as 32-bit RGB in shared memory or, for compositors that share
only DMA-BUFs and require a modifier (niri), as linear DMA-BUFs, which the
CPU reads directly. Tiled DMA-BUF layouts are not offered. If the compositor
and Freefall find no format in common, PipeWire's error ("no more input
formats") stops capture at once instead of after the 5 seconds.
The portal keeps a full-screen ScreenCast grant (ScreenCast version 4 or
later) until the user revokes it, so the dialog shows on the first run only.
A Private-mode window pick is never kept. Drive mode's RemoteDesktop grant
(version 2 or later) is kept only when you pass `--remember-drive`; without
it Drive mode shows the dialog every time and any grant an earlier
`--remember-drive` run kept is deleted. The restore tokens are kept in
`$XDG_STATE_HOME/freefall/` (or `~/.local/state/freefall/`): each file is
written to a new 0600 file and renamed into place, links are never followed,
and the folder is set to 0700. A folder or file that another user owns, or
that has group or other bits, is not used: the dialog shows instead. When the
portal returns no token (you did not choose to remember), the old one is
deleted. To forget every kept grant:

```
freefall-linux --forget-grants
```

A restored session is the same portal session as one approved in the
dialog, only without the dialog: the consent step before the first frame
still runs (it asks unless these recipients were accepted before or `--yes`
is given) and prints the sharing notice on every run, the compositor shows
its screen-sharing (and remote-control) indicator while the session is open
as it does for any portal session, and the stop shortcut still stops
everything. The stop shortcut is bound in its
own GlobalShortcuts session on every run, apart from the restored grant, and
acting modes are refused without it.

`--private NAME` matches /proc comm, the executable name, X11 WM_CLASS or the
AT-SPI application name; two running instances are refused (use `pid:N`).
The client sends `platform: "linux"` in session.create (the core derives it
from the client name).

What has run where:

- macOS: every pure part (pixels and JPEG, window ownership, paint tracking,
  the AT-SPI walk over a scripted bus, key maps, XInput2 mapping, portal
  parsing, target resolution, the stop-monitor rule) is unit-tested;
  `make check-linux` type-checks the Linux backends except the
  `pipewire` module.
- Real Linux (Ubuntu 24.04, Xvfb, throwaway machine): `scripts/e2e.sh`
  passes, and `pw.rs` type-checks against libpipewire. The Wayland portals
  at runtime have not run; the AppImage script has run there (see the PR).
- Wayland Private mode: the portal does not say which process owns the
  window the user picked, so the binding is the user's pick in the dialog.

### Building a Linux AppImage

`make appimage-linux` builds for the machine running it, on Linux x86_64
or ARM64 (`aarch64`). The release download is still x86_64. Use the Rust
toolchain in [CONTRIBUTING.md](../CONTRIBUTING.md). On Ubuntu, install
`build-essential pkg-config libpipewire-0.3-dev clang curl file` first.
From the repository root, build and try a dry run with a simulated screen
and the offline model (start with no other brain running):

```sh
make appimage-linux
image=".scratch/appimage/Freefall-$(uname -m).AppImage"
FREEFALL_PROVIDER=fake:demo FREEFALL_DECIDER=local FREEFALL_STT=off \
  "$image" --appimage-extract-and-run --fake --mode dry-run --text hi
```

The AppImage script remaps build paths in the binary (`--remap-path-prefix`),
drops pip's `direct_url.json`, and fails if the home or repo path appears in
the client, the brain or its metadata.

Hosted services (public #1250): the brain the AppImage or the Windows client
starts by itself keeps the shell's keys but runs with `serve
--only-named-hosted`, so the safety check and speech-to-text use a hosted
model only when you named one (`decider` / `stt` in the config file,
`FREEFALL_DECIDER` / `FREEFALL_STT`, `--decider` / `--stt`). Both
clients print at the start of every run which hosted services the brain sends
the screen, text or audio to, from its `session.created`; a job an older brain
does not report is printed as "an unknown service". `Freefall.AppImage brain`
and `freefall-brain.cmd` run by hand do not add the flag.

Consent before sending the first frame: a run without `--text` connects, prints
"connected, no screen sent" and exits. It sends no frame, and the client
builds no screen or input backend for it (on Wayland no screen-share dialog).
A real run with `--text` names those hosted services, and the brain itself
when `--brain` is on another machine, then waits for Enter before its first
frame (`--yes` accepts without asking; no terminal and no `--yes` sends no
frame). What is shared and how to stop is printed after the yes. The yes is
kept per recipient in `~/.freefall/client-consent.json`
(`%USERPROFILE%\.freefall` on Windows), and a run that names a service not
accepted yet asks again, as the Mac app's disclosure does. `--fake` runs send
the fixture frame and do not ask.

On Wayland, the system picker starts local capture before the terminal asks
about services. In Private mode, pick a window of the requested app. The
portal does not identify its owner. If no stop shortcut is available in
dry-run or guide mode, press Ctrl+C in the terminal to exit.

Owner proof: a launcher that starts the brain (AppRun, `freefall.cmd`, the
Windows client's own start) gives it a fresh 32-byte token. The Windows
client writes it to the brain's stdin (`serve --owner-token-stdin`); AppRun and
`freefall.cmd` pass it in `FREEFALL_OWNER_TOKEN`, and the client the same token with
`FREEFALL_OWNER_BRAIN` naming that brain's URL. The client proves the token
with HMAC-SHA256 over a fresh nonce in `session.create` and stops with "brain
not verified" before any frame unless the brain proves it back in
`session.created` (the Mac app's handshake, `core/src/owner.rs`). A brain the
launch did not start is used but named: "brain not verified: this launch did
not start the brain". The Windows client starts its brain on the next free
port when another program (not a Freefall brain) holds the asked one.
`FREEFALL_OWNER_BRAIN` names the brain the token is for, so a token in the
environment is never offered to a brain at another address. Until the proof
matches, the client acts on nothing the brain sends. A brain started with a
token serves only the Freefall that started it, so a second launch while it
runs (a second AppImage, Start menu entry or terminal run) is refused: the
client says another Freefall is running and to close it first, and exits 3.

Dependencies are pinned exactly in `Cargo.toml` and fixed with checksums in
`Cargo.lock`; build with `--locked`. Add one only pinned, with a reason.
Linux: `x11rb` 0.13.2, `zbus` 5.13.2 (pure Rust), `jpeg-encoder` 0.6.1 (pure
Rust, all OSes), `pipewire` 0.9.2 (optional, needs libpipewire-0.3 and clang).
