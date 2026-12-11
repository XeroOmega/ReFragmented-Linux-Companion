# Tests

These scripts check the toolkit without touching your real setup. None of them needs root, Wine, Steam, or the game, and none installs anything. Each one prints one `PASS` or `FAIL` line per check, then the number of failures, and exits with status 0 when everything passes and 1 otherwise. Run any of them with `--help` for details.

By default each script tests the `refragmented-linux.py` and `wayland-worker.sh` in the folder above `tests/`. Pass other paths as arguments to test different copies.

| Script | What it tests | Needs |
| --- | --- | --- |
| `test_companion.py` | The companion's logic and command line | Python 3.10+ |
| `test_worker.py` | The Wayland input worker inside `wayland-worker.sh` | `python3-evdev` |
| `test_x11.py` | Window detection and the X11 backend | `python3-xlib` and an X server, such as Xvfb |

## Running them

```bash
python3 tests/test_companion.py
python3 tests/test_worker.py
Xvfb :1 -screen 0 1280x800x24 &        # a separate, invisible X server
DISPLAY=:1 python3 tests/test_x11.py
```

## `test_companion.py`

Unit and end-to-end tests for `refragmented-linux.py`. It runs inside a throwaway home folder: if `HOME` isn't already a temporary folder, the script creates one and restarts itself there. Fake Steam, Proton, Wine, Lutris, and Bottles folders are built inside it.

It checks:

- **Command line:** option parsing, invalid values, options that can't be combined.
- **Saved defaults:** loading and validating `config.json`, flags overriding saved values, file permissions (`0600`), `--clear-defaults` keeping key bindings, `--show-defaults`, and remembering typed options at exit (only typed options, overwriting old values, keeping everything else, in-game scroll speed winning).
- **Scroll speed and camera taps:** Shift/Ctrl+F9 steps and limits, scroll hold times, and the 30 ms tap pattern (tiny nudges, finishing a started press, reversals).
- **Runners and prefixes:** discovery, Proton-GE version ordering, name and path matching, the saved Proton build winning for `--runner proton`, older config formats.
- **Worker version:** the version in `wayland-worker.sh` matches the companion's.
- **Installation check:** links inside `drive_c` are reported, links above it are allowed.
- **Process matching:** a process in another prefix (such as `~/.wine` versus `~/.wine-refragmented`) is never mistaken for the game.
- **Steam shortcuts:** reading and writing `shortcuts.vdf`, keeping Steam's own fields, backups, and never touching your own shortcuts.
- **Launcher wrapper and `.desktop` entry:** `bash -n` and (if installed) `shellcheck` on the wrapper, and quoting of unusual paths.
- **Runner hints:** the `ntlm_auth` / winbind hint appears for Wine when it is missing, and not for Proton or when it is installed.
- **Key bindings:** defaults, reserved keys, duplicates, saving only changes, resetting, and the arguments passed to the worker.
- **`--block-real-keys`:** loading, validation, command-line override, shortcuts, worker arguments.
- **Game file names:** the installation check, launcher lookup and setup help accept both `Epitaph Launcher.exe` / `Data/Epitaph.exe` and the older `Re-Fragment` names.
- **Runner choice and Steam account:** runner ranking (System Wine, then GE-Proton and stable Proton newest first, then Experimental, then the rest), a saved system Wine path keeping the name System Wine, and the Steam shortcut going to the most recently signed-in account from `loginusers.vdf`.
- **Renderer hint:** DirectX 12 is flagged for every runner, Automatic only for Proton, and nothing without a settings file.
- **Steam Deck:** SteamOS detection from an `os-release` file (with and without quotes, in Python and in the wrapper), Gaming Mode (gamescope) detection, `auto` choosing the X11 backend on SteamOS and in gamescope, the Wayland worker being refused on SteamOS, the wrapper running without a terminal in Gaming Mode and writing `last-run.log`, python-xlib being found in the `--install-xlib` folder, and `--cleanup` removing that folder and the log. It doesn't download anything; a real `--install-xlib` run is described under [Testing with the real game](#testing-with-the-real-game).
- **End to end:** real runs of the CLI for `--check-only`, `--create-shortcuts`, `--remove-shortcuts`, `--bind`, `--reset-bindings`, `--show-bindings`, `--cleanup` (refused without a terminal), and the setup help printed when the check fails.

## `test_worker.py`

Takes the worker program out of `wayland-worker.sh` and runs it for real, but with fake keyboard and mouse devices and a fake uinput device that records every key the worker would send. It uses `python3-evdev` only for its key code tables; it doesn't open `/dev/input` or `/dev/uinput`. Without `python3-evdev` it prints `SKIP` and exits 0.

It checks:

- The default controls send the right game keys (Tab → `M`, Space and right button → `Z` held as one press, left → `X`, middle → `F`).
- Remapped controls work, and the old inputs no longer do.
- `--bind` refuses reserved keys, mouse buttons for `capture`, unknown or unsafe codes, and duplicates.
- Every key the companion reserves is also reserved in the worker, and the worker knows every input the companion offers.
- Controllers are never treated as a keyboard or mouse.
- `--block-real-keys`: the keyboard is grabbed only once no key is held, real `I J K L X Z F M` presses are dropped, other keys are passed on, keys still held are released when blocking ends, `always` works without mouse look, and `off` grabs nothing.

You may see worker status lines such as `Mouse look: True` between the results; that's normal.

## `test_x11.py`

Runs against a real X server. It creates its own windows and sends fake key and mouse events there, so use a separate server such as Xvfb rather than your desktop. Like `test_companion.py`, it restarts itself in a throwaway home folder if needed.

It checks:

- **Window detection:** by `WM_CLASS`, by `_NET_WM_PID`, and by `--title`; the launcher window is ignored, and the EWMH active window is used.
- **Backend:** the X11 helper starts and exits cleanly on Ctrl+C, remembers the options it was given, and a rerun overwrites them.
- **`--block-real-keys`:** with a test window that records the keys it receives, real `I` and `L` presses are blocked and `Q` gets through, the helper's own camera presses still arrive, `mouselook` blocks only while mouse look is on, and keys work normally again once the helper exits.

If python-xlib was installed with `--install-xlib` (as on a Steam Deck, where there is no system package), the test finds that copy too.

## Testing with the real game

These scripts don't need the game. To check the controls against the real game window, run the companion under Xvfb with your prefix, start `Data/Re-Fragment.exe`, and watch the key state with `xdotool` or a small Xlib script. Keep the network off for such tests (for example with `unshare -n`) so the launcher can't update anything.

To check `--install-xlib` for real, run it with `HOME` and `XDG_DATA_HOME` pointing at a temporary folder (it needs internet access to PyPI), then confirm that `python3 -I -S` (which hides your system packages) can still load Xlib through the companion's `import_xlib()`. Nothing here can stand in for a real Steam Deck: Gaming Mode, gamescope's XWayland, and Steam Input layouts have to be checked on the device.
