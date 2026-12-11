# Changelog

All notable changes to the **ReFragmented Linux Toolkit** since the Wine-only release are documented in this file.

## [Patch 4.10] - Steam Deck Gaming Mode confirmed

No worker reinstall is needed: the worker is unchanged from Patch 4.4. Confirmed working on a Steam Deck in Desktop Mode and Gaming Mode (mouse look, L4/R4 toggles, scroll zoom, Exit game). Rechecked on a desktop: X11 with the real game under both file names, key remapping, `--block-real-keys`, Wine and Proton runner handling, and the Wayland worker's tests.

### Fixed
- Mouse look on XWayland (Steam Deck Desktop and Gaming Mode): the pointer drifted to the screen edge instead of staying centred, because XWayland ignores pointer warps unless the cursor is hidden while the pointer is confined. The helper now hides the cursor with XFixes while mouse look is on, so XWayland locks the pointer and keeps it centred, and shows it again when mouse look ends (the X server also does so if the helper dies). On X11 desktops the cursor is now hidden during mouse look too.
- A runner saved as the real file behind the system `wine` (such as `/usr/bin/wine-stable` reached through Debian/Ubuntu alternatives) was shown as `usr`. It is now shown as **System Wine**. It always ran the right Wine.

### Added
- The helper logs `Scroll wheel input received.` the first time a wheel event arrives, so `last-run.log` shows whether the Deck sends any.
- Turning scroll zoom on while mouse look is off prints a note that the wheel is only read during mouse look.
- Steam Deck advice (in the helper's hint and the README): set the left trackpad to Scroll Wheel for scroll zoom.
- The helper logs `Ignored f9 (scroll zoom): ...` (or the mouse look key) when the key arrives while no game window has focus, and says whether the game is running, so `last-run.log` shows why a toggle did nothing.
- README: the exact Steam Input bindings confirmed on a Deck (trackpad click, left trackpad as Scroll Wheel, L4/R4 = F8/F9), and a note to turn mouse look off before using menus or quitting.
- The helper logs `Sending the first virtual key press (...)` once per run, so a log shows whether a problem started at the first virtual input.

### Changed
- **Gamescope mitigation.** One Deck run froze the whole system at the helper's first virtual input in Gaming Mode (gamescope logged `gamescope_ei: Unhandled libei event!`); the next run was fine, so it looks like an intermittent gamescope bug. Under gamescope the helper now waits 0.5 s after the game window first has focus before sending any virtual input, and warps the pointer back to the centre at most 20 times a second unless it is more than 48 px away. Pointer motion between warps is tracked, so camera movement is unchanged (checked against the real game under X11: the same tap rate with and without the gamescope path). This is a mitigation, not a confirmed fix, but the freeze has not come back in later Deck tests.
- The renderer hint from Patch 4.9 now warns about **Automatic** only with Proton, where it failed on the Deck. Under Wine on desktops Automatic worked, so the hint was noise there. **DirectX 12** is still flagged for every runner.
- Tests: checks for the 4.9 additions (renamed game files, runner ranking, the most recent Steam account, the renderer hint for each runner, a quoted `ID="steamos"`) and the System Wine label.

## [Patch 4.9] - Steam Deck test fixes and the game's new file names

Built during the first Steam Deck test; its changes ship in Patch 4.10.

No worker reinstall is needed: the worker is unchanged from Patch 4.4. Tested on a real Steam Deck (SteamOS, GE-Proton9-5) in Desktop Mode and Gaming Mode.

### Fixed
- **The game's new file names.** Client v0.1.753a renamed `Re-Fragment Launcher.exe` to `Epitaph Launcher.exe` and `Data/Re-Fragment.exe` to `Data/Epitaph.exe`, and the launcher renames them itself when it updates. The installation check, prefix discovery, the launch, the setup help and game window detection now accept both names. Before, an updated install failed `--check-only` and mouse look could not find the game window.
- Runner auto-selection ranked runners in reverse folder order, so a Steam Deck picked **Proton Hotfix** first. Runners are now ranked: System Wine, then GE-Proton and stable Valve Proton (newest first, GE-Proton on a tie), then Proton Experimental, then the rest (Hotfix, betas, tkg, ULWGL, ...).
- The "Wayland detected with X11 backend" warning no longer appears on SteamOS or under gamescope, where X11 is the intended backend.
- `--create-shortcuts` added the Steam shortcut to every account in `userdata`, creating a `shortcuts.vdf` for accounts that never had one. It now uses the account that signed in most recently (from `loginusers.vdf`), and falls back to all accounts only if that is unknown.
- The wrapper's SteamOS check now also matches `ID="steamos"` in `/etc/os-release`.
- `tests/test_x11.py` now finds the python-xlib copy from `--install-xlib`, so it runs on SteamOS.

### Added
- On SteamOS the helper prints how to reach F8/F9 on the Deck (map L4/R4 in the controller layout, or `--bind`), since the Deck has no F-keys.
- The X11 helper logs a line when Steam's **Exit game** or Ctrl+C stops it, so `last-run.log` shows that keys and the pointer were released.
- `--check-only` and the launch print a hint when the game's renderer is Automatic or DirectX 12, which fails under Proton with "Could not start the graphics device ... Parent device is lost". The README has a troubleshooting entry for it.
- README: installing .NET 4.8 into a Proton prefix, including with the Protontricks Flatpak on a Steam Deck.

## [Patch 4.8] - Steam Deck support

No worker reinstall is needed: the worker is unchanged from Patch 4.4. **Untested on real Steam Deck hardware**: tested on desktop Linux imitating SteamOS and Gaming Mode.

### Added
- **Steam Deck (SteamOS) support** for Desktop Mode and Gaming Mode, with no root and no changes to the read-only system. See the new Steam Deck section in the README for setup, the Gaming Mode shortcut, and a suggested Steam Input layout.
- `--install-xlib` installs python-xlib for your user only, into `~/.local/share/refragmented-linux/python-libs`, using a temporary venv and pip. The companion finds it automatically, and `--cleanup` removes it. It also helps on any distribution without root or without a python-xlib package.
- The launcher wrapper's output is saved to `~/.local/share/refragmented-linux/last-run.log` when it runs without a terminal (Gaming Mode, or the application menu). `--remove-shortcuts` and `--cleanup` remove it.

### Changed
- `--backend auto` now picks the X11 backend on SteamOS (in both modes) and in any gamescope session, because the game runs in XWayland there.
- In Gaming Mode the wrapper never tries to open a terminal, even on a first run: it runs without prompts and logs instead.
- Asking for the Wayland worker on SteamOS now stops with an explanation and points to the X11 backend.
- The missing-Xlib error lists the Fedora and Arch packages as well as apt, and mentions `--install-xlib`. On SteamOS it suggests `--install-xlib` only.

## [Patch 4.7] - Wine ntlm_auth check

No worker reinstall is needed: the worker is unchanged from Patch 4.4.

### Added
- When the runner is Wine and `ntlm_auth` is not installed, the companion now prints a hint before launch with the install command for each distribution (`sudo apt install winbind` on Debian, Ubuntu, Linux Mint and Pop!_OS, plus Fedora, Arch and openSUSE). Without it, Wine prints `err:winediag:ntlm_check_version ntlm_auth was not found` and `no NTLM support`. The game normally works anyway, as confirmed on Linux Mint 22.3 Xfce, but installing it removes the error. The hint also appears with `--check-only`, and it isn't shown for Proton.
- README troubleshooting table: entries for the `ntlm_auth` message and for the harmless .NET `AsyncCausalityTracer` / `RoGetActivationFactory` lines. The `CoGetContextToken` entry now says it's harmless when the launcher works.

## [Patch 4.6] - settings are remembered

No worker reinstall is needed: the worker is unchanged from Patch 4.4.

### Added
- **Command-line settings are remembered.** When the helper exits (the game closes, or Ctrl+C), every control, runner and prefix option you typed (`--sensitivity`, `--invert-y`, `--scroll-zoom`, `--scroll-step`, `--block-real-keys`, `--title`, `--backend`, `--runner`, `--proton-path`, `--steam-path`, `--wine-prefix`, `--install-dir`) is written to `config.json`, replacing the previous value, and the terminal lists what was saved. Later runs use them until you give a new value.
  - Only options you actually typed are saved, never detected values or built-in defaults.
  - Launch options (`--no-launch`, `--check-only`, `--no-auto-exit`, `--non-interactive`) are never saved, and `--check-only` runs save nothing.
  - Nothing is saved if the run ends with an error, so a setting that didn't work isn't kept.
  - The file is written atomically with mode 0600, and all other saved values and key bindings are kept.
  - `--cleanup` still removes `config.json` along with everything else; `--clear-defaults` still forgets the saved settings.

### Changed
- Closing the terminal or stopping the helper with `kill` now works like Ctrl+C: input is released cleanly and your settings are remembered.
- A scroll speed changed in game with Shift/Ctrl+F9 is now saved even if you haven't saved defaults yet, and it wins over a `--scroll-step` typed for the same run.
- `--help` explains what is remembered, and each option group says whether its options are saved.

## [Patch 4.5] - clearer messages, help, and test docs

No worker reinstall is needed: the worker is unchanged from Patch 4.4.

### Added
- **Troubleshooting table** in the README listing the messages people see most (from the helper, Wine, and Proton), what each one means, and what to do about it.
- **Hints in the tool:**
  - When starting Proton, a note that `Error while copying ... amdxcffx64.dll` (an optional AMD FSR 4 file) and `ntsync: up and running` are harmless.
  - On Wayland, `Waiting for the game (Re-Fragment.exe) to start ...` instead of `Game window focused: False (PIDs: [])` while only the launcher is open.
  - One-time `Hint:` lines for the worker's `missing keyboard or mouse`, `mouse grab failed` and `game window not focused` messages, and for X11 pointer grab failures.
  - A more specific message when the Wayland worker fails to start (sudo refused, or python3-evdev missing).
- **Detailed `--help`:** an overview, the in-game keys, a description for each option group, examples, the files used, and the exit codes.
- **`tests/README.md`** explains what each test script checks, what it needs, and how to run it. Every test script now has `--help`, finds the toolkit next to the `tests/` folder by default, and sets up its own throwaway home folder, so `python3 tests/test_companion.py` is all it takes.

### Fixed
- The harmless `Xlib.xauth: warning, no xauthority details available` notice is no longer printed. It's only hidden when the connection works; a real authorization problem still reports an error.
- X11: pressing Ctrl+C could interrupt the helper in the middle of an X request, so it hung instead of exiting. Ctrl+C now finishes the current step, then releases keys, key grabs and the mouse, and exits. Found by the new `--block-real-keys` X11 test.

## [Patch 4.4] - real-key blocking

**Wayland users:** this release uses worker version 4.4. Run `python3 refragmented-linux.py --reinstall-worker` once; the companion offers it at launch.

### Added
- **`--block-real-keys {off,mouselook,always}`** stops your physical `I J K L X Z F M` presses from reaching the game, while the helper's own presses of those keys still work. `mouselook` blocks them only while mouse look is on, so chat typing still works with mouse look off; `always` blocks them whenever the game window has focus. It's off by default, saved with `--save-defaults`, and kept in shortcuts made with `--create-shortcuts`. Other keys, mouse buttons, and controllers are never blocked.
  - **X11:** passive key grabs on the game window only, so other programs never lose those keys. The helper lifts a key's grab for the moment it presses that key itself. Tested under Xvfb with a window that records the keys it receives (real presses blocked, other keys passed through, the helper's own presses delivered, everything back to normal after exit) and against the real game window, where camera taps still ran at about 15 per second.
  - **Wayland:** while blocking is active, the worker grabs the keyboard and passes every other key on through a separate virtual keyboard. It grabs only once no key is held and releases any passed-on keys when it lets go, so no key gets stuck. Tested with the worker's fake-device tests.
- The startup message says when real keys are being blocked.

### Changed
- The worker's security notice now describes what changes when `--block-real-keys` is used.

## [Patch 4.3] - review and cleanup

No worker reinstall is needed: the worker program is unchanged from Patch 4.2 (version 4.2).

### Changed
- `--clear-defaults` now keeps your key bindings and only forgets the saved runner, prefix and control settings. `--reset-bindings` resets bindings, and `--cleanup` still removes everything.
- `--show-defaults` no longer prints the raw bindings data; it points to `--show-bindings` instead.
- `--non-interactive` now appears with the other launch options in `--help`.
- The README was proofread and reorganized: there's a table of contents, the Wayland worker has one section instead of being spread over three, repeated explanations (.NET, terminal rules, reinstall notes, examples) appear once, and outdated wording was corrected. It is about a quarter shorter.

### Fixed
- Pressing Ctrl+C at a prompt (choosing a runner, the save question, the sudo password, `--cleanup`) now exits quietly with "Cancelled." instead of a Python traceback.
- X11: mouse-button events still queued when mouse look turned off are now discarded, so they can't count as a held button the next time mouse look turns on.
- The installation check no longer stops with an error if a folder inside the game directory can't be inspected.
- `wayland-worker.sh` writes the worker to a temporary file and then moves it into place, so a failed or interrupted install never leaves a half-written worker.
- `wayland-worker.sh` help and security notice: the `--reinstall` description is clearer, and the notice now mentions remappable mouse look and that controllers are never opened.

### Tests
- New tests check that `--clear-defaults` keeps key bindings and that `--show-defaults` points to `--show-bindings`. The bindings were tested again against the real game window under X11, along with the defaults.

## [Patch 4.2] - remappable controls

### Added
- **Key remapping.** The helper's controls (mouse look, scroll zoom, and the Circle / Cross / Square / Triangle buttons) can be moved to other keys or mouse buttons, including the back and forward side buttons:
  - `--bind ACTION=INPUT[,INPUT...]` changes one action (repeat it for several; `none` unbinds a face button).
  - `--show-bindings` prints the bindings, the reserved keys, and every available input.
  - `--reset-bindings [ACTION ...]` puts some or all actions back to the defaults.
- Bindings are saved in `config.json` under `"bindings"`, and only the changed actions are stored. They work on X11 and in the Wayland worker. The defaults are exactly as before.
- Validation: every keyboard key the game uses is blocked automatically: `W A S D I J K L X Z F M`, the client hotkeys F2 (notifications), F12 (hide HUD), Enter (chat), Escape and Print Screen, plus Shift/Ctrl. Controllers are never touched, so gamepad and helper work together. Also, an input can belong to only one action, and mouse look and scroll zoom must stay on keyboard keys. A refused change leaves the saved bindings untouched. Invalid or conflicting saved bindings fall back to the defaults with a warning.
- The Wayland worker checks bindings again with its own allowlist, so it only accepts keyboard keys and the five mouse buttons, never a reserved key.
- New `tests/test_worker.py` runs the real worker code against fake input devices.

### Changed
- Wayland worker version 4.2: run `python3 refragmented-linux.py --reinstall-worker` once. Until you do, the companion uses the default bindings and says why.
- The Wayland worker explicitly skips gamepads and joysticks, so it never opens or grabs a controller.
- The Wayland worker now recognizes a keyboard by its letter and space keys instead of requiring F8, so a keyboard without F8 works once mouse look is bound to another key.
- On X11, the terminal now prints `Mouse look: False (game window lost focus)` when focus loss releases the mouse, instead of releasing it silently.
- The startup line lists your current bindings.
- A `config.json` that holds only bindings no longer counts as saved defaults, so the first-run prompts and the shortcut's first-run terminal still appear.

## [Patch 4.1] - fixes from real-hardware testing

Tested on Wayland (COSMIC) with Proton 11.0.

### Fixed
- **Camera turning is smooth.** The game turns the camera once per key-press message, so a held `I`/`J`/`K`/`L` gave one step, a pause for the system's key-repeat delay, then a burst. Camera keys are now tapped instead: 30 ms down and 30 ms up while movement is pending. Every new movement or reversal taps for at least 50 ms, so small nudges still register, and a press that has started always lasts its full 30 ms. Applies to both the Wayland worker and X11. The X11 version was measured against the real game window (17 taps per second of steady movement, 30 to 33 ms each).
- `wayland-worker.sh --reinstall` and `--uninstall` now refuse cleanly while the worker is running and change nothing. Before, `userdel` failed partway through the uninstall and left it half done. The service account is now removed first, so a failure leaves everything else in place.
- `--runner proton` (or `--runner wine`) now uses your saved build of that kind, such as your chosen Proton-GE, instead of the newest one detected.

### Added
- The worker now carries a version. If the installed worker doesn't match the companion, the companion says so and offers to run `--reinstall` (or prints the command when it can't ask).
- The shortcut launcher opens its terminal with `$TERMINAL` if you set one, then with `cosmic-term` on COSMIC, before trying the other terminals. `cosmic-term` was also added to the fallback list.

**Wayland users:** run `python3 refragmented-linux.py --reinstall-worker` once to get the tap fix (the companion offers this when it detects the old worker).

## [Patch 4] - merged release

This release merges the two development branches (Patch 3 with shortcuts, cleanup, and multi-runner discovery, and the scroll-zoom branch with the focus-locked Wayland worker), so every feature from both is available in one script, and fixes the safety issues found in review.

### Added

#### Camera scroll zoom
- Added `--scroll-zoom` / `--no-scroll-zoom`, `--scroll-step`, and the in-game **F9** toggle, which move the vertical camera keys (`I`/`K`) from vertical mouse movement to the mouse scroll wheel. Works on both X11 and Wayland.
- Scroll speed now follows mouse sensitivity. Each notch used to hold the camera key for only 0.05 s, half of what the mouse could, so scroll mode felt slow. Now a notch holds it for 0.1 s × sensitivity × scroll step, and notches add up to 0.5 s so steady scrolling keeps the key held. At the defaults, steady scrolling and steady mouse movement turn the camera at about the same speed (measured against the real game window under X11).
- Added **Shift+F9** / **Ctrl+F9** to make scrolling faster or slower in game (×1.25 per press, 0.1 to 10). The new value is saved to `config.json` right away on X11 and Wayland (the Wayland worker reports it to the companion). Wayland users need to reinstall the worker once (`--reinstall-worker`).

#### Game window detection and focus lock
- The game window is now found from `Re-Fragment.exe` through `WM_CLASS`, `_NET_WM_PID`, and matching the game process to the selected prefix in `/proc` (environment, working directory, or open files). `--title` is now optional and only adds a match; the launcher window is always excluded.
- X11: capture is released when the game window loses focus or the game process exits.
- Wayland: the companion checks game focus through XWayland and reports it to the worker (`FOCUS:1` / `FOCUS:0`); the worker only captures and sends keys while the game is running and focused, and releases everything otherwise.

#### Wayland worker
- `wayland-worker.sh` now contains the worker itself, so no separate `refragmented-input-worker.py` is needed. It supports `--install`, `--install-passwordless`, `--reinstall`, `--reinstall-passwordless`, `--uninstall`, and `--help`.
- Added an opt-in scoped passwordless rule (`/etc/sudoers.d/refragmented-worker`) that allows only the worker command as `refragmented-input`, shown with a security notice, confirmed interactively, and validated with `visudo -cf`. The companion detects it with `sudo -n -l` and then starts the worker with `sudo -n`.
- The companion offers to run `wayland-worker.sh` (normal or passwordless install) when the worker is missing on Wayland.
- Added `--reinstall-worker` to run `sudo sh wayland-worker.sh --reinstall` from the companion.

#### Runner and defaults options
- `--runner` now also accepts `wine` and `proton` (choose among runners of that kind; Proton lists the newest Proton-GE builds first) in addition to `auto`, runner names, and paths.
- Added `--proton-path` (a Proton build folder or its `proton` script) and `--steam-path` (Steam client folder for `STEAM_COMPAT_CLIENT_INSTALL_PATH`, runner discovery, and Steam shortcuts).
- Added `--save-defaults` (`--save-config` remains as an alias), `--show-defaults`, and `--clear-defaults`. Saved defaults now also include the Proton build, Steam path, backend, sensitivity, inversion, scroll settings, and title.
- Added `--no-invert-y` to override a saved `--invert-y`.
- Prefix discovery now also lists `~/.proton-refragmented` and this tool's default prefixes before the game is copied in, shows whether each prefix is Wine or Proton and has the game installed, and prefers a runner of the matching kind.
- With `--non-interactive`, the companion now says which option it picked when several were found.
- Added a test script (`tests/test_companion.py`).
- The Wine setup instructions printed by the companion, and the README, now include `winetricks -q dotnet48`, the confirmed fix for a launcher that won't open (the launcher is a .NET Framework 4.8 program).

### Changed
- `refragmented-linux.py` is restructured into functions with a `main()` entry point instead of running at import time, so it can be tested. User-facing errors are printed as `error: ...` with exit status 2.
- Proton launches now set `SteamAppId` / `SteamGameId` defaults and create `drive_c/windows/system32` and `syswow64` before Proton copies its runtime DLLs. Auto-exit uses Proton's own `wineserver` when the build ships one.
- `wayland-worker.sh` with no option now prints help instead of installing.
- `--title` no longer defaults to `re-fragment`; window detection no longer depends on the title.
- Saved config files are written with mode `0600` and include a `version` field. Configs from both earlier branches still load.

### Fixed
- The installation check no longer rejects symlinks above `drive_c`, which made it fail on every run where `/home` is a symlink (Fedora Atomic, Bazzite, Silverblue) or a Steam library is reached through a link. Links inside `drive_c` are still rejected.
- Prefix process matching compares whole paths, so `~/.wine` no longer matches `~/.wine-refragmented`, and a shell that only exports `WINEPREFIX` no longer keeps the helper waiting.
- A saved runner that has been uninstalled now gives a warning and falls back to detection instead of stopping every launch.
- A partial `--runner` name that matches several runners now asks (or reports the matches) instead of silently picking one.
- Unreadable runner or prefix folders no longer crash discovery.
- `--sensitivity` and `--scroll-step` reject `nan`, `inf`, zero, negative, and out-of-range values; invalid values in `config.json` are ignored instead of crashing.
- Fixed an invalid escape sequence warning in the generated launcher wrapper.
- `.desktop` `Exec=` quoting now follows the Desktop Entry spec for paths with spaces or special characters.

### Security
- `--cleanup` and `--reinstall-worker` only run `wayland-worker.sh` from the companion's own folder, never from the current directory, since it runs as root.
- Steam `shortcuts.vdf`: the shortcut is matched by its launch command (the wrapper path) instead of by name, so a user's own shortcut called "ReFragmented" is never overwritten or deleted. Updates keep Steam's appid, play time, and tags, and new shortcuts get the appid Steam itself would compute so artwork stays attached. Writes are atomic, the original file is kept once as `shortcuts.vdf.refragmented-orig.bak`, and a warning is shown if Steam is running.
- `config.json`, the `.desktop` files, and the launcher wrapper are written atomically.
- `wayland-worker.sh --reinstall` checks requirements before uninstalling, so a missing dependency can't leave the old worker removed with nothing installed. The legacy broad `/etc/sudoers.d/refragmented` rule is removed on every install, reinstall, and uninstall. The passwordless setup refuses user names with characters that aren't allowed in a sudoers rule.
- The launcher wrapper's password check now asks sudo about the exact worker command, so it is correct with the scoped passwordless rule.

## [Patch 3]

### Added

#### Desktop & Steam Shortcut Integration
- Added `--create-shortcuts` CLI option to generate both a Freedesktop application menu entry (`~/.local/share/applications/refragmented-linux.desktop`) and a Steam non-Steam game shortcut across detected Steam `userdata/*/config/shortcuts.vdf` profiles (creating a `.vdf.bak` backup before modifying).
- Added `--desktop-icon` CLI option to optionally copy the generated `.desktop` shortcut onto `~/Desktop` when running `--create-shortcuts`.
- Added `--remove-shortcuts` CLI option to remove the generated `.desktop` entries, launcher wrapper script, and Steam non-Steam game shortcut.
- Added a dynamic launcher wrapper (`~/.local/share/refragmented-linux/launch-refragmented.sh`) that forwards custom launch flags (`--sensitivity`, `--invert-y`, `--runner`, `--wine-prefix`, `--install-dir`, `--backend`, `--title`, `--no-auto-exit`) and automatically opens a terminal on first-time runs (whenever `~/.config/refragmented-linux/config.json` does not exist yet) or when `sudo` requires a password for the Wayland `evdev` worker, while launching silently without a terminal when `config.json` exists and no password is needed.

#### Full Toolkit Cleanup & Unified Wayland Worker Script
- Added `--cleanup` CLI option with an itemized warning and interactive `y/N` confirmation prompt that uninstalls the Wayland input worker (`sudo sh wayland-worker.sh --uninstall`), deletes `~/.config/refragmented-linux/config.json`, and removes all created `.desktop` entries, wrapper scripts, and Steam non-Steam game shortcuts while leaving Wine/Proton prefixes and game files intact.
- Consolidated `install-wayland.sh` and `uninstall-wayland.sh` into a unified `wayland-worker.sh` script supporting `--install` (default), `--uninstall`, `--reinstall`, and `--help`.

## [Multi-runner release]

### Added

#### Multi-Runner Support (System Wine, Valve Proton, Proton-GE, Lutris, Bottles, Heroic)
- Added automatic runner discovery across standard Linux paths, Steam libraries (`libraryfolders.vdf`), Lutris runners, Bottles runners, and Heroic Wine/Proton installations.
- Added `--runner` CLI option to select a runner by auto-detection, friendly name (e.g., `wine`, `Proton-GE`, `Proton Experimental`), or direct path to a `wine` binary or `proton` script.
- Added `--list-runners` CLI option to inspect all discovered Wine and Proton runners and exit.
- Added automatic Proton environment initialization (`STEAM_COMPAT_DATA_PATH`, `STEAM_COMPAT_CLIENT_INSTALL_PATH`, and `compatdata/pfx` prefix mapping).
- Added Proton lifecycle monitoring by polling running processes inside the target prefix when `wineserver -w` is unavailable or incompatible with the Proton build.

#### Automatic Prefix & Game Installation Discovery
- Added automatic scanning for existing prefixes containing `drive_c/Games/Re-Fragmented` across `~/.wine-refragmented`, `~/.wine`, Steam `compatdata`, Lutris prefixes, Bottles prefixes, and Heroic prefixes.
- Added interactive selection prompts when multiple runners or prefixes are detected on a TTY.

#### Automatic Save Prompt & Persistent Default Configuration
- Added persistent configuration storage at `~/.config/refragmented-linux/config.json` (`$XDG_CONFIG_HOME/refragmented-linux/config.json`).
- Added an automatic save prompt (`Save this configuration as your default for future launches? [Y/n]:`) that runs whenever `config.json` does not exist yet (even when only one runner and prefix are detected and no selection menu was shown), unless `--non-interactive` is passed.
- Added automatic loading of saved `runner`, `wine_prefix`, and `install_dir` defaults on subsequent launches without re-prompting.
- Added `--save-config` to explicitly save or overwrite default configuration values and `--non-interactive` to skip interactive selection and save prompts.

### Changed
- **Launcher Execution**: Replaced hardcoded `wine` invocation with unified runner execution supporting both standard `wine` binaries and Valve Proton / Proton-GE `proton run` workflows.
- **Prefix Path Resolution**: Normalized prefix paths so Proton `compatdata` directories automatically resolve their inner `pfx/` directory for `drive_c` validation and launcher startup.
- **Wine Availability Validation**: Updated `--check-only` and startup checks to validate the selected Wine or Proton runner rather than requiring `wine` on `PATH`.
- **Setup Guidance**: Updated `setup_help()` instructions to display runner-aware initialization and launch commands (`wineboot -u` / `wine` for Wine, or `STEAM_COMPAT_DATA_PATH` + `proton run` for Proton).
- **Documentation**: Updated `README.md` with Proton / Proton-GE setup guides, runner/prefix auto-discovery details, persistent configuration instructions, and new CLI options (`--runner`, `--list-runners`, `--save-config`, `--non-interactive`).
