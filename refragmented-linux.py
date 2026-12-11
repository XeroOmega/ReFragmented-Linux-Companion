#!/usr/bin/env python3
"""X11 and Wayland (evdev) mouse-to-key camera helper for Re-Fragmented under Wine or Proton."""
from __future__ import annotations

import argparse
import binascii
import contextlib
import io
import dataclasses
import json
import math
import os
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

APP_NAME = "ReFragmented"
# The game renamed its files in client v0.1.753a (December 2026): the launcher updates itself in
# place, so one install can have either name. Newest name first; both are always accepted.
LAUNCHER_EXES = ("Epitaph Launcher.exe", "Re-Fragment Launcher.exe")
GAME_EXES = ("Epitaph.exe", "Re-Fragment.exe")
LAUNCHER_EXE = LAUNCHER_EXES[0]
GAME_EXE = GAME_EXES[0]
GAME_EXE_NAMES = frozenset(name.lower() for name in GAME_EXES)
GAME_SUBDIR = Path("drive_c/Games/Re-Fragmented")

WORKER_ACCOUNT = "refragmented-input"
WORKER_PYTHON = "/usr/bin/python3"
WORKER_DIR = Path("/usr/local/libexec/refragmented")
WORKER_PATH = WORKER_DIR / "input-worker.py"
WORKER_UDEV_RULE = Path("/etc/udev/rules.d/99-refragmented-worker-uinput.rules")
WORKER_MODULE_CONF = Path("/etc/modules-load.d/refragmented-uinput.conf")
WORKER_SCRIPT_NAME = "wayland-worker.sh"
WORKER_VERSION = "4.4"  # must match WORKER_VERSION inside wayland-worker.sh
WORKER_SCROLL_STEP_PREFIX = "REFRAGMENTED_SCROLL_STEP="  # the worker reports Shift/Ctrl+F9 changes
LEGACY_UNINSTALL_SCRIPT_NAME = "uninstall-wayland.sh"

DEFAULT_SENSITIVITY = 1.0
MAX_SENSITIVITY = 100.0
DEFAULT_SCROLL_STEP = 1.0  # scroll speed relative to mouse sensitivity (1.0 = matches the mouse)
MIN_SCROLL_STEP = 0.1  # lowest value the in-game Ctrl+F9 hotkey goes down to
MAX_SCROLL_STEP = 10.0
SCROLL_STEP_FACTOR = 1.25  # Shift+F9 multiplies scroll speed by this, Ctrl+F9 divides by it
# One scroll notch holds the vertical camera key for this many seconds at sensitivity 1.0 and
# scroll step 1.0, about as long as a quick mouse flick at the same sensitivity. Holds from
# several notches add up to SCROLL_MAX_HOLD, so steady scrolling keeps the key held.
SCROLL_NOTCH_HOLD = 0.10
SCROLL_MAX_HOLD = 0.5
# The game turns the camera once per key-press message, like typing, so a held I/J/K/L gives one
# step, the system autorepeat delay, then a burst. Camera keys are therefore tapped instead of
# held: down for CAMERA_TAP_HALF seconds, up for as long, while movement is pending. Every
# movement taps for at least CAMERA_MIN_MOVE seconds, so a small nudge is never lost.
# Keep these in step with the worker in wayland-worker.sh.
CAMERA_TAP_HALF = 0.03
CAMERA_MIN_MOVE = 0.05
CONFIG_VERSION = 2
# --block-real-keys: stop the physical game keys the helper presses itself (GAME_KEYS) from
# reaching the game, so only the helper's own presses count. Off by default.
BLOCK_MODES = ("off", "mouselook", "always")
GAME_KEYS = ("i", "j", "k", "l", "x", "z", "f", "m")


def _xdg_dir(var: str, fallback: str) -> Path:
    value = os.environ.get(var)
    # The XDG spec says relative paths must be ignored.
    if value and os.path.isabs(value):
        return Path(value)
    return Path.home() / fallback


CONFIG_DIR = _xdg_dir("XDG_CONFIG_HOME", ".config") / "refragmented-linux"
CONFIG_PATH = CONFIG_DIR / "config.json"
DATA_HOME = _xdg_dir("XDG_DATA_HOME", ".local/share")
DESKTOP_DIR = DATA_HOME / "applications"
DESKTOP_FILE = DESKTOP_DIR / "refragmented-linux.desktop"
WRAPPER_DIR = DATA_HOME / "refragmented-linux"
WRAPPER_SCRIPT = WRAPPER_DIR / "launch-refragmented.sh"
WRAPPER_LOG = WRAPPER_DIR / "last-run.log"  # output of launches without a terminal (Gaming Mode, menus)
# python-xlib installed by --install-xlib for systems without a package manager (SteamOS).
USER_LIBS = WRAPPER_DIR / "python-libs"
OS_RELEASE = Path("/etc/os-release")

# Steam client locations relative to the home directory, most common first.
STEAM_ROOT_CANDIDATES = (
    ".local/share/Steam",
    ".steam/steam",
    ".steam/debian-installation",
    ".var/app/com.valvesoftware.Steam/.local/share/Steam",
)


class ToolError(Exception):
    """A user-facing error: printed without a traceback, exit status 2."""


def fail(message: str) -> NoReturn:
    raise ToolError(message)


def warn(message: str) -> None:
    print(f"Warning: {message}", file=sys.stderr, flush=True)


# --- Small filesystem helpers ---


def safe_listdir(path: Path) -> list[Path]:
    """Sorted directory entries, or an empty list if the directory is missing or unreadable."""
    try:
        return sorted(path.iterdir())
    except OSError:
        return []


def is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def is_symlink(path: Path) -> bool:
    try:
        return path.is_symlink()
    except OSError:
        return False


def atomic_write(path: Path, data: bytes, mode: int | None = None) -> None:
    """Write a file so that readers see either the old or the new content, never a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        try:
            mode = path.stat().st_mode & 0o7777
        except OSError:
            mode = 0o644
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_text(path: Path, text: str, mode: int | None = None) -> None:
    atomic_write(path, text.encode("utf-8"), mode)


def companion_path() -> Path:
    return Path(__file__).resolve()


# --- Runners ---


@dataclass(frozen=True)
class Runner:
    name: str
    kind: str  # "wine" or "proton"
    executable: Path
    steam_root: Path | None = None


def parse_vdf_paths(vdf_path: Path) -> list[Path]:
    """Extract Steam library folder paths from libraryfolders.vdf."""
    try:
        text = vdf_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    paths: list[Path] = []
    for match in re.finditer(r'"path"\s+"([^"]+)"', text):
        raw = match.group(1).replace("\\\\", "\\")
        candidate = Path(raw).expanduser()
        if is_dir(candidate) and candidate not in paths:
            paths.append(candidate)
    return paths


def steam_client_dirs(extra: Path | None = None) -> list[Path]:
    """Existing Steam client directories (deduplicated by real path), an explicit one first."""
    bases = ([extra] if extra else []) + [Path.home() / rel for rel in STEAM_ROOT_CANDIDATES]
    result: list[Path] = []
    seen: set[Path] = set()
    for base in bases:
        if not is_dir(base):
            continue
        real = base.resolve()
        if real not in seen:
            seen.add(real)
            result.append(base)
    return result


def find_steam_roots(extra: Path | None = None) -> list[Path]:
    """Steam client directories plus every Steam library folder they list."""
    roots: list[Path] = []
    seen: set[Path] = set()
    for base in steam_client_dirs(extra):
        for candidate in (base, *parse_vdf_paths(base / "steamapps/libraryfolders.vdf")):
            real = candidate.resolve()
            if real not in seen:
                seen.add(real)
                roots.append(candidate)
    return roots


def discover_runners(steam_path: Path | None = None) -> list[Runner]:
    runners: list[Runner] = []
    seen_execs: set[Path] = set()

    def add_runner(name: str, kind: str, exe: Path, steam_root: Path | None = None) -> None:
        if not is_file(exe):
            return
        real = exe.resolve()
        if real in seen_execs:
            return
        seen_execs.add(real)
        runners.append(Runner(name=name, kind=kind, executable=exe, steam_root=steam_root))

    # 1. System Wine on PATH
    sys_wine = shutil.which("wine")
    if sys_wine:
        add_runner("System Wine", "wine", Path(sys_wine))

    # 2. Steam Proton & Proton-GE across Steam libraries and compatibilitytools.d
    clients = steam_client_dirs(steam_path)
    primary_steam = clients[0] if clients else None
    compat_dirs = [
        Path.home() / ".steam/root/compatibilitytools.d",
        *(client / "compatibilitytools.d" for client in clients),
        Path("/usr/share/steam/compatibilitytools.d"),
    ]
    for sroot in find_steam_roots(steam_path):
        for entry in reversed(safe_listdir(sroot / "steamapps/common")):
            add_runner(entry.name, "proton", entry / "proton", steam_root=primary_steam)
    for cdir in compat_dirs:
        for entry in reversed(safe_listdir(cdir)):
            add_runner(entry.name, "proton", entry / "proton", steam_root=primary_steam)

    # 3. Lutris and 4. Bottles Wine runners
    for label, rdir in (
        ("Lutris", Path.home() / ".local/share/lutris/runners/wine"),
        ("Bottles", Path.home() / ".local/share/bottles/runners"),
    ):
        for entry in reversed(safe_listdir(rdir)):
            add_runner(f"{label} ({entry.name})", "wine", entry / "bin/wine")

    # 5. Heroic Wine / Proton runners
    heroic_tools = Path.home() / ".config/heroic/tools"
    for sub, kind, rel in (("wine", "wine", "bin/wine"), ("proton", "proton", "proton")):
        for entry in reversed(safe_listdir(heroic_tools / sub)):
            add_runner(
                f"Heroic ({entry.name})",
                kind,
                entry / rel,
                steam_root=primary_steam if kind == "proton" else None,
            )

    return sorted(runners, key=runner_preference)  # stable: same rank keeps discovery order


_RUNNER_VERSION = re.compile(r"(\d+)(?:[.-](\d+))?")


def runner_preference(runner: Runner) -> tuple:
    """Sort key, best default first. System Wine stays first (it is only there when installed on
    purpose); then GE-Proton and stable Valve Proton, newest first (GE wins a tie); then Proton
    Experimental; then the rest (Hotfix, betas, tkg, ULWGL, Lutris, Heroic...), newest first."""
    name = runner.name.lower()
    match = _RUNNER_VERSION.search(name)
    version = (int(match.group(1)), int(match.group(2) or 0)) if match else (0, 0)
    if runner.name == "System Wine":
        tier = 0
    elif name.startswith("ge-proton") or re.fullmatch(r"proton \d+(\.\d+)?", name):
        tier = 1
    elif name == "proton - experimental":
        tier = 2
    else:
        tier = 3
    return (tier, -version[0], -version[1], not name.startswith("ge-proton"))


def runner_from_path(path: Path, steam_path: Path | None) -> Runner:
    path = path.expanduser()
    if is_dir(path):
        if is_file(path / "proton"):
            path = path / "proton"
        elif is_file(path / "bin/wine"):
            path = path / "bin/wine"
    if not is_file(path):
        fail(f"Runner not found: {path}")
    if not os.access(path, os.X_OK):
        fail(f"Runner is not executable: {path}")
    kind = "proton" if path.name == "proton" else "wine"
    clients = steam_client_dirs(steam_path)
    if kind == "proton":
        name = path.parent.name
    else:
        name = path.parent.parent.name if path.parent.name == "bin" else path.name
        sys_wine = shutil.which("wine")
        if sys_wine and Path(sys_wine).resolve() == path.resolve():
            name = "System Wine"  # e.g. a saved /usr/bin/wine-stable reached through alternatives
    return Runner(
        name=name or str(path),
        kind=kind,
        executable=path.resolve(),
        steam_root=(clients[0] if clients else None) if kind == "proton" else None,
    )


def prompt_choice(title: str, items: list[str]) -> int:
    print(f"\n{title}")
    for idx, label in enumerate(items, 1):
        print(f"  [{idx}] {label}")
    while True:
        try:
            raw = input(f"Select [1-{len(items)}] (default 1): ").strip()
        except EOFError:
            return 0
        if not raw:
            return 0
        if raw.isdigit() and 1 <= int(raw) <= len(items):
            return int(raw) - 1
        print("Invalid selection. Please enter a number from the list.")


def choose(title: str, labels: list[str], interactive: bool) -> int:
    """Index of the chosen item: a numbered prompt on a terminal, otherwise the first item."""
    if len(labels) <= 1:
        return 0
    if not interactive:
        print(f"{title} auto-selecting #1 ({labels[0]}).", flush=True)
        return 0
    return prompt_choice(title, labels)


def pick_runner(title: str, runners: list[Runner], interactive: bool) -> Runner:
    return runners[choose(title, [f"{r.name} ({r.executable})" for r in runners], interactive)]


def natural_key(runner: Runner) -> list:
    """Sort key so GE-Proton10-3 comes after GE-Proton9-27."""
    return [(0, int(part), "") if part.isdigit() else (1, 0, part) for part in re.split(r"(\d+)", runner.name.lower())]


def is_proton_ge(runner: Runner) -> bool:
    name = runner.name.lower()
    return "ge-proton" in name or "proton-ge" in name


def resolve_runner(
    spec: str | None,
    runners: list[Runner],
    interactive: bool,
    steam_path: Path | None = None,
) -> Runner | None:
    """Resolve a runner from auto, wine, proton, a name, or a path to wine/proton."""
    spec = (spec or "auto").strip()
    low = spec.lower()
    if low == "auto":
        return pick_runner("Multiple Wine/Proton runners detected:", runners, interactive) if runners else None
    if low in ("wine", "proton"):
        matching = [r for r in runners if r.kind == low]
        if low == "proton":
            # Proton-GE builds first (newest name first), then the rest in discovery order.
            ge = sorted((r for r in matching if is_proton_ge(r)), key=natural_key, reverse=True)
            matching = ge + [r for r in matching if not is_proton_ge(r)]
        if not matching:
            fail(f"No {low.capitalize()} runner detected. Run --list-runners or pass a path.")
        title = "Multiple Proton builds detected:" if low == "proton" else "Multiple Wine runners detected:"
        return pick_runner(title, matching, interactive)
    if "/" in spec or spec.startswith("~"):
        runner = runner_from_path(Path(spec), steam_path)
        # Keep the friendly name when the path is one of the detected runners.
        return next((r for r in runners if r.executable.resolve() == runner.executable), runner)
    exact = [r for r in runners if r.name.lower() == low]
    if exact:
        return exact[0]
    partial = [r for r in runners if low in r.name.lower()]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        if interactive:
            return pick_runner(f"Several runners match '{spec}':", partial, True)
        names = ", ".join(r.name for r in partial)
        fail(f"Runner name '{spec}' is ambiguous ({names}). Use the full name or a path.")
    fail(f"Requested runner not found: {spec}. Run --list-runners to see detected runners.")


# --- Prefixes ---


def normalize_prefix(raw_prefix: Path, runner: Runner | None) -> tuple[Path, Path]:
    """Return (wine prefix containing drive_c, Proton compat data dir)."""
    p = raw_prefix.expanduser().absolute()
    if p.name == "pfx":
        return p, p.parent
    if is_dir(p / "pfx/drive_c") and not is_dir(p / "drive_c"):
        return p / "pfx", p
    if runner and runner.kind == "proton" and not is_dir(p / "drive_c"):
        return p / "pfx", p
    return p, p


def prefix_kind(path: Path) -> str | None:
    """Guess whether a prefix belongs to Proton (compatdata layout) or plain Wine."""
    if path.name == "pfx" or is_dir(path / "pfx") or is_file(path / "config_info") or is_file(path / "version"):
        return "proton"
    if is_dir(path / "drive_c"):
        return "wine"
    return None


@dataclass(frozen=True)
class PrefixCandidate:
    path: Path
    kind: str | None
    has_game: bool

    def label(self) -> str:
        kind = (self.kind or "unknown").upper()
        return f"{self.path} [{kind}{' - game installed' if self.has_game else ''}]"


def discover_prefixes(steam_path: Path | None = None) -> list[PrefixCandidate]:
    """Find Wine/Proton prefixes containing Re-Fragmented, plus this tool's default prefixes."""
    candidates: list[PrefixCandidate] = []
    seen: set[Path] = set()
    named_defaults = (Path.home() / ".wine-refragmented", Path.home() / ".proton-refragmented")

    def check_dir(base: Path) -> None:
        if not is_dir(base):
            return
        real = base.resolve()
        if real in seen:
            return
        kind = prefix_kind(base)
        has_game = any(launcher_in(pf / GAME_SUBDIR) for pf in (base, base / "pfx"))
        if has_game or base in named_defaults:
            seen.add(real)
            candidates.append(PrefixCandidate(base, kind, has_game))

    for base in (*named_defaults, Path.home() / ".wine"):
        check_dir(base)
    for sroot in find_steam_roots(steam_path):
        for entry in safe_listdir(sroot / "steamapps/compatdata"):
            check_dir(entry)
    for extra_root in (
        Path.home() / "Games",
        Path.home() / ".local/share/bottles/bottles",
        Path.home() / "Games/Heroic/Prefixes/default",
    ):
        for entry in safe_listdir(extra_root):
            check_dir(entry)
    # Prefixes with the game installed first.
    candidates.sort(key=lambda c: not c.has_game)
    return candidates


# --- Saved defaults (config.json) ---


def load_saved_config(config_path: Path = CONFIG_PATH) -> dict:
    """Load config.json, keeping only keys with the expected types."""
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        warn(f"ignoring unreadable {config_path}: {exc}")
        return {}
    if not isinstance(data, dict):
        warn(f"ignoring {config_path}: not a JSON object")
        return {}
    clean: dict = {}
    for key in ("runner", "runner_name", "runner_kind", "proton_path", "wine_prefix",
                "install_dir", "steam_path", "backend", "title"):
        if isinstance(data.get(key), str) and data[key]:
            clean[key] = data[key]
    if isinstance(data.get("bindings"), dict):
        clean["bindings"] = data["bindings"]  # validated by load_bindings
    if clean.get("backend") not in (None, "auto", "x11", "evdev"):
        clean.pop("backend")
    if data.get("block_real_keys") in BLOCK_MODES:
        clean["block_real_keys"] = data["block_real_keys"]
    for key in ("invert_y", "scroll_zoom"):
        if isinstance(data.get(key), bool):
            clean[key] = data[key]
    for key, upper in (("sensitivity", MAX_SENSITIVITY), ("scroll_step", MAX_SCROLL_STEP)):
        value = data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if math.isfinite(value) and 0 < value <= upper:
                clean[key] = float(value)
    return clean


def save_config(payload: dict, config_path: Path = CONFIG_PATH) -> None:
    body = {"version": CONFIG_VERSION, **{k: v for k, v in payload.items() if v is not None}}
    atomic_write_text(config_path, json.dumps(body, indent=2) + "\n", mode=0o600)


@dataclass
class Settings:
    """Effective settings after merging command-line flags over saved defaults."""

    sensitivity: float
    invert_y: bool
    scroll_zoom: bool
    scroll_step: float
    backend: str
    title: str | None
    steam_path: Path | None
    install_dir: Path | None
    block_real_keys: str = "off"
    bindings: dict = dataclasses.field(default_factory=lambda: dict(DEFAULT_BINDINGS))


def merge_settings(args: argparse.Namespace, saved: dict) -> Settings:
    def pick(name: str, default):
        value = getattr(args, name)
        return value if value is not None else saved.get(name, default)

    steam = args.steam_path or (Path(saved["steam_path"]) if "steam_path" in saved else None)
    install = args.install_dir or (Path(saved["install_dir"]) if "install_dir" in saved else None)
    return Settings(
        sensitivity=pick("sensitivity", DEFAULT_SENSITIVITY),
        invert_y=pick("invert_y", False),
        scroll_zoom=pick("scroll_zoom", False),
        scroll_step=pick("scroll_step", DEFAULT_SCROLL_STEP),
        backend=pick("backend", "auto"),
        title=pick("title", None),
        steam_path=steam.expanduser().absolute() if steam else None,
        install_dir=install.expanduser().absolute() if install else None,
        block_real_keys=pick("block_real_keys", "off"),
        bindings=load_bindings(saved.get("bindings")),
    )


def config_payload(settings: Settings, runner: Runner | None, prefix: Path) -> dict:
    return {
        "runner": str(runner.executable) if runner else None,
        "runner_name": runner.name if runner else None,
        "runner_kind": runner.kind if runner else None,
        # Older releases read proton_path; keep writing it so configs stay compatible.
        "proton_path": str(runner.executable.parent) if runner and runner.kind == "proton" else None,
        "wine_prefix": str(prefix),
        "install_dir": str(settings.install_dir) if settings.install_dir else None,
        "steam_path": str(settings.steam_path) if settings.steam_path else None,
        "backend": settings.backend,
        "title": settings.title,
        "sensitivity": settings.sensitivity,
        "invert_y": settings.invert_y,
        "scroll_zoom": settings.scroll_zoom,
        "scroll_step": settings.scroll_step,
        "block_real_keys": settings.block_real_keys,
        "bindings": changed_bindings(settings.bindings) or None,
    }


def update_saved_settings(changes: dict, config_path: Path = CONFIG_PATH) -> bool:
    """Write these values into config.json (creating it if needed), keeping every other key as it is."""
    try:
        data = json.loads(config_path.read_text(encoding="utf-8")) if is_file(config_path) else {}
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
        data.setdefault("version", CONFIG_VERSION)
        data.update(changes)
        atomic_write_text(config_path, json.dumps(data, indent=2) + "\n", mode=0o600)
    except (OSError, ValueError) as exc:
        warn(f"could not save {', '.join(changes)} to {config_path}: {exc}")
        return False
    return True


def update_saved_setting(key: str, value: object, config_path: Path = CONFIG_PATH) -> bool:
    return update_saved_settings({key: value}, config_path)


# Settings given on the command line are remembered when the helper exits (see
# remembered_settings). Launch-only options (--no-launch, --check-only, --no-auto-exit,
# --non-interactive) and the one-shot actions are never saved.
REMEMBERED_OPTIONS = ("sensitivity", "invert_y", "scroll_zoom", "scroll_step", "block_real_keys", "title",
                      "backend", "runner", "proton_path", "steam_path", "wine_prefix", "install_dir")
scroll_step_changed_in_game = False  # set when Shift/Ctrl+F9 saved a newer value during this run


def remembered_settings(args: argparse.Namespace, settings: Settings, runner: Runner | None,
                        prefix: Path) -> dict:
    """The config.json values for the options the user gave on the command line."""
    given = {name for name in REMEMBERED_OPTIONS if getattr(args, name, None) is not None}
    payload = config_payload(settings, runner, prefix)
    changes: dict = {}
    for name in ("sensitivity", "invert_y", "scroll_zoom", "scroll_step", "block_real_keys", "title",
                 "backend", "steam_path", "install_dir", "wine_prefix"):
        if name in given:
            changes[name] = payload[name]
    if given & {"runner", "proton_path"} and runner is not None:
        for name in ("runner", "runner_name", "runner_kind", "proton_path"):
            changes[name] = payload[name]
    return changes


def remember_settings(changes: dict) -> None:
    """Save the command-line settings at exit; a scroll speed changed in game wins over --scroll-step."""
    if scroll_step_changed_in_game:
        changes.pop("scroll_step", None)
    if changes and update_saved_settings(changes):
        print(f"Remembered for next time in {CONFIG_PATH}: {', '.join(sorted(changes))}.", flush=True)


def adjust_scroll_step(step: float, faster: bool) -> float:
    step = step * SCROLL_STEP_FACTOR if faster else step / SCROLL_STEP_FACTOR
    return round(min(MAX_SCROLL_STEP, max(MIN_SCROLL_STEP, step)), 2)


def save_scroll_step(step: float) -> None:
    """Remember a scroll speed changed with Shift+F9 / Ctrl+F9."""
    global scroll_step_changed_in_game
    if update_saved_setting("scroll_step", step):
        scroll_step_changed_in_game = True
        print(f"Scroll speed: {step:g} (saved)", flush=True)
    else:
        print(f"Scroll speed: {step:g} (not saved)", flush=True)


def scroll_notch_hold(settings_sensitivity: float, step: float) -> float:
    return SCROLL_NOTCH_HOLD * settings_sensitivity * step


def handle_show_defaults() -> None:
    if not is_file(CONFIG_PATH):
        print(f"No saved defaults ({CONFIG_PATH} does not exist).")
        return
    saved = load_saved_config()
    bindings = saved.pop("bindings", None)
    print(f"Saved defaults ({CONFIG_PATH}):")
    if not saved:
        print("  (none)")
    for key, value in saved.items():
        print(f"  {key}: {value}")
    if bindings:
        print("  key bindings: changed (see --show-bindings)")


def remove_config() -> bool:
    """Delete config.json (and its folder when empty). False if there was nothing to delete."""
    try:
        CONFIG_PATH.unlink()
    except FileNotFoundError:
        return False
    with contextlib.suppress(OSError):
        CONFIG_DIR.rmdir()
    return True


def handle_clear_defaults() -> None:
    """Forget the saved runner, prefix and control settings. Key bindings have --reset-bindings."""
    if not is_file(CONFIG_PATH):
        print(f"No saved defaults to clear ({CONFIG_PATH} does not exist).")
        return
    bindings = changed_bindings(load_bindings(load_saved_config().get("bindings")))
    if bindings:
        atomic_write_text(CONFIG_PATH, json.dumps({"version": CONFIG_VERSION, "bindings": bindings}, indent=2) + "\n",
                          mode=0o600)
        print(f"Removed saved defaults from {CONFIG_PATH}; your key bindings were kept "
              "(--reset-bindings resets them).")
    elif remove_config():
        print(f"Removed saved defaults: {CONFIG_PATH}")


# --- Key bindings ---
#
# Each action sends one fixed key to the game (the game's own keymap) or toggles a helper mode.
# Only the inputs that trigger an action can be changed; the keys the game itself uses stay
# reserved so a binding can never fight the game's keymap.

@dataclass(frozen=True)
class Action:
    output: str | None  # game key the action sends, or None for a helper toggle
    default: tuple[str, ...]
    keyboard_only: bool  # helper toggles must be keys: mouse buttons are only read during capture
    description: str


ACTIONS: dict[str, Action] = {
    "capture": Action(None, ("f8",), True, "Toggle mouse look"),
    "scroll_mode": Action(None, ("f9",), True, "Toggle scroll zoom; with Shift / Ctrl: faster / slower scrolling"),
    "circle": Action("x", ("mouse_left",), False, "Circle / confirm (sends X)"),
    "cross": Action("z", ("mouse_right", "space"), False, "Cross / cancel (sends Z)"),
    "square": Action("f", ("mouse_middle",), False, "Square (sends F)"),
    "triangle": Action("m", ("tab",), False, "Triangle / menu (sends M)"),
}
DEFAULT_BINDINGS: dict[str, tuple[str, ...]] = {name: a.default for name, a in ACTIONS.items()}

# Keys the game itself uses, which can never be bound: movement W/A/S/D, camera I/J/K/L, actions
# X/Z/F/M, and the client's own hotkeys (F2 notifications, F12 hide HUD, Enter chat). Escape and
# Print Screen are never offered. Shift and Ctrl are not offered at all because they adjust scroll
# speed together with the scroll_mode key. Keep in step with RESERVED_CODES in wayland-worker.sh.
RESERVED_KEYS = frozenset([*"wasdijklxzfm", "f2", "f12", "enter"])


def _input_table() -> dict[str, tuple[object, str]]:
    """Input name -> (X11 keysym name or ("button", number), evdev code name)."""
    table: dict[str, tuple[object, str]] = {}
    for c in "abcdefghijklmnopqrstuvwxyz":
        table[c] = (c, f"KEY_{c.upper()}")
    for d in "0123456789":
        table[d] = (d, f"KEY_{d}")
        table[f"kp{d}"] = (f"KP_{d}", f"KEY_KP{d}")
    for n in range(1, 13):
        table[f"f{n}"] = (f"F{n}", f"KEY_F{n}")
    for name, keysym, code in (
        ("tab", "Tab", "KEY_TAB"), ("space", "space", "KEY_SPACE"), ("enter", "Return", "KEY_ENTER"),
        ("backspace", "BackSpace", "KEY_BACKSPACE"), ("capslock", "Caps_Lock", "KEY_CAPSLOCK"),
        ("grave", "grave", "KEY_GRAVE"), ("minus", "minus", "KEY_MINUS"), ("equal", "equal", "KEY_EQUAL"),
        ("bracketleft", "bracketleft", "KEY_LEFTBRACE"), ("bracketright", "bracketright", "KEY_RIGHTBRACE"),
        ("backslash", "backslash", "KEY_BACKSLASH"), ("semicolon", "semicolon", "KEY_SEMICOLON"),
        ("apostrophe", "apostrophe", "KEY_APOSTROPHE"), ("comma", "comma", "KEY_COMMA"),
        ("period", "period", "KEY_DOT"), ("slash", "slash", "KEY_SLASH"),
        ("insert", "Insert", "KEY_INSERT"), ("delete", "Delete", "KEY_DELETE"), ("home", "Home", "KEY_HOME"),
        ("end", "End", "KEY_END"), ("pageup", "Prior", "KEY_PAGEUP"), ("pagedown", "Next", "KEY_PAGEDOWN"),
        ("up", "Up", "KEY_UP"), ("down", "Down", "KEY_DOWN"), ("left", "Left", "KEY_LEFT"),
        ("right", "Right", "KEY_RIGHT"), ("alt_l", "Alt_L", "KEY_LEFTALT"), ("alt_r", "Alt_R", "KEY_RIGHTALT"),
    ):
        table[name] = (keysym, code)
    for name, button, code in (
        ("mouse_left", 1, "BTN_LEFT"), ("mouse_middle", 2, "BTN_MIDDLE"), ("mouse_right", 3, "BTN_RIGHT"),
        ("mouse_back", 8, "BTN_SIDE"), ("mouse_forward", 9, "BTN_EXTRA"),
    ):
        table[name] = (("button", button), code)
    return table


INPUTS = _input_table()


def is_mouse_input(name: str) -> bool:
    return name.startswith("mouse_")


class BindingError(ValueError):
    pass


def parse_binding_inputs(action: str, text: str | list | tuple) -> tuple[str, ...]:
    """Validate the inputs for one action; 'none' unbinds an action that may be left unbound."""
    if action not in ACTIONS:
        raise BindingError(f"unknown action '{action}' (choose from {', '.join(ACTIONS)})")
    items = text.split(",") if isinstance(text, str) else list(text)
    names = [str(item).strip().lower() for item in items if str(item).strip()]
    if names == ["none"]:
        if ACTIONS[action].keyboard_only:
            raise BindingError(f"'{action}' needs at least one key")
        return ()
    if not names:
        raise BindingError(f"no inputs given for '{action}'")
    for name in names:
        if name in RESERVED_KEYS:
            raise BindingError(f"'{name}' is reserved by the game's keymap and can't be bound")
        if name not in INPUTS:
            raise BindingError(f"unknown input '{name}' (run --show-bindings for the list)")
        if ACTIONS[action].keyboard_only and is_mouse_input(name):
            raise BindingError(f"'{action}' must be a keyboard key, not a mouse button")
    return tuple(dict.fromkeys(names))  # keep order, drop repeats


def check_binding_conflicts(bindings: dict[str, tuple[str, ...]]) -> None:
    owner: dict[str, str] = {}
    for action, names in bindings.items():
        for name in names:
            if name in owner:
                raise BindingError(f"'{name}' is bound to both '{owner[name]}' and '{action}'")
            owner[name] = action


def load_bindings(raw: object) -> dict[str, tuple[str, ...]]:
    """Defaults with valid saved overrides applied; invalid entries are ignored with a warning."""
    bindings = dict(DEFAULT_BINDINGS)
    if not isinstance(raw, dict):
        return bindings
    for action, value in raw.items():
        try:
            if not isinstance(value, list):
                raise BindingError("expected a list of inputs")
            bindings[action] = parse_binding_inputs(action, value)
        except BindingError as exc:
            warn(f"ignoring saved binding for {action}: {exc}")
    try:
        check_binding_conflicts(bindings)
    except BindingError as exc:
        warn(f"saved key bindings conflict ({exc}); using the defaults.")
        return dict(DEFAULT_BINDINGS)
    return bindings


def changed_bindings(bindings: dict[str, tuple[str, ...]]) -> dict[str, list[str]]:
    return {a: list(v) for a, v in bindings.items() if v != DEFAULT_BINDINGS[a]}


def format_inputs(names: tuple[str, ...]) -> str:
    return ", ".join(names) if names else "(none)"


def handle_show_bindings() -> None:
    bindings = load_bindings(load_saved_config().get("bindings"))
    print("Key bindings (action: inputs):")
    for action, info in ACTIONS.items():
        mark = "" if bindings[action] == info.default else f"   [default: {format_inputs(info.default)}]"
        print(f"  {action:<12} {format_inputs(bindings[action]):<24} {info.description}{mark}")
    print(f"\nReserved by the game (can't be bound): {', '.join(n for n in INPUTS if n in RESERVED_KEYS)}, "
          "escape, print screen, shift, ctrl")
    print("Available inputs: " + ", ".join(n for n in INPUTS if n not in RESERVED_KEYS))
    print("\nChange with --bind ACTION=INPUT[,INPUT...] (use 'none' to unbind a face button); "
          "reset with --reset-bindings [ACTION ...].")


def save_bindings(bindings: dict[str, tuple[str, ...]]) -> None:
    """Store only the changed actions in config.json, creating it if needed."""
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8")) if is_file(CONFIG_PATH) else {}
    except (OSError, ValueError) as exc:
        fail(f"cannot update {CONFIG_PATH}: {exc}")
    if not isinstance(data, dict):
        fail(f"cannot update {CONFIG_PATH}: not a JSON object")
    data.setdefault("version", CONFIG_VERSION)
    changed = changed_bindings(bindings)
    if changed:
        data["bindings"] = changed
    else:
        data.pop("bindings", None)
    atomic_write_text(CONFIG_PATH, json.dumps(data, indent=2) + "\n", mode=0o600)


def block_message(mode: str) -> str:
    when = "while mouse look is on" if mode == "mouselook" else "while the game has focus"
    return f"Real {'/'.join(k.upper() for k in GAME_KEYS)} presses are blocked {when}; the helper's own presses still work."


def describe_bindings(bindings: dict[str, tuple[str, ...]]) -> str:
    labels = {"capture": "toggle mouse look", "scroll_mode": "toggle scroll zoom (Shift/Ctrl: faster/slower)",
              "circle": "Circle", "cross": "Cross", "square": "Square", "triangle": "Triangle"}
    return "; ".join(f"{format_inputs(bindings[a]).replace(', ', '/')}: {labels[a]}"
                     for a in ACTIONS if bindings[a])


def handle_bind(specs: list[str]) -> None:
    bindings = load_bindings(load_saved_config().get("bindings"))
    try:
        for spec in specs:
            action, sep, inputs = spec.partition("=")
            if not sep:
                raise BindingError(f"'{spec}' is not ACTION=INPUT[,INPUT...]")
            bindings[action.strip().lower()] = parse_binding_inputs(action.strip().lower(), inputs)
        check_binding_conflicts(bindings)
    except BindingError as exc:
        fail(f"{exc}. Nothing was changed.")
    save_bindings(bindings)
    print(f"Saved key bindings to {CONFIG_PATH}.")
    handle_show_bindings()


def handle_reset_bindings(actions: list[str]) -> None:
    bindings = load_bindings(load_saved_config().get("bindings"))
    unknown = [a for a in actions if a.lower() not in ACTIONS]
    if unknown:
        fail(f"unknown action(s): {', '.join(unknown)} (choose from {', '.join(ACTIONS)}). Nothing was changed.")
    for action in [a.lower() for a in actions] or list(ACTIONS):
        bindings[action] = DEFAULT_BINDINGS[action]
    try:
        check_binding_conflicts(bindings)
    except BindingError as exc:
        fail(f"resetting only those actions would conflict ({exc}); reset all with --reset-bindings. "
             "Nothing was changed.")
    save_bindings(bindings)
    print("Reset key bindings" + (f" for {', '.join(actions)}." if actions else " to the defaults."))
    handle_show_bindings()


# --- Session and sudo helpers ---


def detect_session() -> str:
    session = os.environ.get("XDG_SESSION_TYPE", "").lower()
    if session in ("x11", "wayland"):
        return session
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    try:
        return "wayland" if any(path.is_socket() for path in runtime.glob("wayland-*")) else "x11"
    except OSError:
        return "x11"


def os_release_id(path: Path | None = None) -> str:
    """The ID= field of /etc/os-release, lowercase ("steamos" on a Steam Deck), or "" if unknown."""
    try:
        path = path or OS_RELEASE
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("ID="):
                return line[3:].strip().strip('"').lower()
    except OSError:
        pass
    return ""


def is_steamos() -> bool:
    return os_release_id() == "steamos"


def in_gamescope_session() -> bool:
    """True in Steam Deck Gaming Mode (or any gamescope session), where games run in XWayland."""
    return "gamescope" in os.environ.get("XDG_CURRENT_DESKTOP", "").lower() or bool(
        os.environ.get("GAMESCOPE_WAYLAND_DISPLAY"))


# gamescope (Steam Deck Gaming Mode) passes XTEST input and pointer warps on through libei, and a
# Deck once froze at the helper's first virtual input there ("gamescope_ei: Unhandled libei
# event!"). Under gamescope the helper therefore waits briefly after the game window first has
# focus before its first virtual input, and warps the pointer back to the centre less often
# (motion is tracked between warps, so none is lost). This is a mitigation, not a known fix.
GAMESCOPE_FIRST_INPUT_DELAY = 0.5  # seconds after the game window first has focus
GAMESCOPE_WARP_INTERVAL = 0.05     # at most 20 warps a second...
GAMESCOPE_WARP_MARGIN = 48         # ...unless the pointer is this far (px) from the centre


STEAM_DECK_TOGGLE_HINT = (
    "Steam Deck: the built-in controls have no F8/F9. In Gaming Mode open the game's controller "
    "settings (Edit Layout > Back Grips) and set L4 to Keyboard F8 and R4 to Keyboard F9, or bind other "
    "keys with --bind capture=KEY --bind scroll_mode=KEY. The right trackpad is the mouse. For scroll "
    "zoom, set the left trackpad to Scroll Wheel there too: the Deck has no wheel by default, and the "
    "wheel only works while mouse look is on.")


def resolve_backend(requested: str) -> str:
    if requested != "auto":
        return requested
    # On SteamOS and under gamescope the game runs in XWayland, and the X11 backend there needs no
    # root, no installed worker and no extra packages besides python-xlib, so it is the default.
    if is_steamos() or in_gamescope_session():
        return "x11"
    return "evdev" if detect_session() == "wayland" else "x11"


def worker_args(settings: Settings | None = None) -> list[str]:
    """The worker command line. The passwordless sudoers rule allows exactly this prefix plus any arguments."""
    args = [WORKER_PYTHON, "-I", "-u", str(WORKER_PATH)]
    if settings is None:  # a representative command for permission checks
        return args + ["--sensitivity", "1.0"]
    args += ["--sensitivity", str(settings.sensitivity), "--scroll-step", str(settings.scroll_step)]
    if settings.invert_y:
        args.append("--invert-y")
    if settings.scroll_zoom:
        args.append("--scroll-zoom")
    if settings.block_real_keys != "off":
        args += ["--block-real-keys", settings.block_real_keys]
    for action, names in changed_bindings(settings.bindings).items():
        codes = ",".join(INPUTS[n][1] for n in names) or "none"
        args += ["--bind", f"{action}={codes}"]
    return args


def can_run_worker_passwordless(sudo: str | None = None) -> bool:
    """True if sudo allows the worker command without a password (wayland-worker.sh --install-passwordless)."""
    sudo = sudo or shutil.which("sudo")
    if not sudo:
        return False
    check = [sudo, "-n", "-l", "-u", WORKER_ACCOUNT, "--", *worker_args()]
    try:
        res = subprocess.run(check, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 0


def sudo_password_required() -> bool:
    return not can_run_worker_passwordless()


# --- Launcher wrapper, .desktop entry and Steam shortcuts ---


def build_wrapper_script(companion: Path, extra_args: list[str], config_path: Path) -> str:
    """Create a launcher wrapper that opens a terminal on first run or when sudo needs a password."""
    q = shlex.quote
    companion_q = q(str(companion))
    extra_q = " ".join(q(arg) for arg in extra_args)
    check_q = " ".join(q(x) for x in worker_args())

    return f"""#!/usr/bin/env bash
# Generated by refragmented-linux.py --create-shortcuts. Re-run that command to update it.
set -euo pipefail

COMPANION={companion_q}
CONFIG_FILE={q(str(config_path))}
EXTRA_ARGS=({extra_q})

detect_session() {{
    local s="${{XDG_SESSION_TYPE:-}}"
    s="${{s,,}}"
    if [[ "$s" == "x11" || "$s" == "wayland" ]]; then
        printf '%s' "$s"
        return
    fi
    if [[ -n "${{WAYLAND_DISPLAY:-}}" ]]; then
        printf 'wayland'
        return
    fi
    if [[ -n "${{DISPLAY:-}}" ]]; then
        printf 'x11'
        return
    fi
    local runtime="${{XDG_RUNTIME_DIR:-/run/user/$(id -u)}}"
    if compgen -G "$runtime/wayland-*" >/dev/null; then
        printf 'wayland'
    else
        printf 'x11'
    fi
}}

requested_backend() {{
    local prev=""
    for arg in "${{EXTRA_ARGS[@]}}"; do
        if [[ "$prev" == "--backend" ]]; then
            printf '%s' "$arg"
            return
        fi
        case "$arg" in
            --backend=*)
                printf '%s' "${{arg#--backend=}}"
                return
                ;;
        esac
        prev="$arg"
    done
    printf 'auto'
}}

in_gamescope() {{
    [[ "${{XDG_CURRENT_DESKTOP:-}}" == *[Gg]amescope* || -n "${{GAMESCOPE_WAYLAND_DISPLAY:-}}" ]]
}}

is_steamos() {{
    grep -qxE 'ID="?steamos"?' /etc/os-release 2>/dev/null
}}

needs_terminal() {{
    # Steam Deck Gaming Mode has no terminal to open: run without one (output goes to the log).
    if in_gamescope; then
        return 1
    fi
    # First-time run: no saved runner/prefix yet -> open a terminal for setup and the save prompt
    if [[ ! -f "$CONFIG_FILE" ]] || ! grep -q '"wine_prefix"' "$CONFIG_FILE"; then
        return 0
    fi

    local backend
    backend="$(requested_backend)"
    if [[ "$backend" == "auto" ]]; then
        if is_steamos; then
            backend="x11"
        elif [[ "$(detect_session)" == "wayland" ]]; then
            backend="evdev"
        else
            backend="x11"
        fi
    fi

    if [[ "$backend" == "evdev" ]]; then
        if ! command -v sudo >/dev/null 2>&1; then
            return 0
        fi
        if ! sudo -n -l -u {WORKER_ACCOUNT} -- {check_q} >/dev/null 2>&1; then
            return 0
        fi
    fi

    return 1
}}

run_in_terminal() {{
    local cmd_str
    printf -v cmd_str '%q ' python3 "$COMPANION" "${{EXTRA_ARGS[@]}}"
    cmd_str="${{cmd_str% }}"
    local wrapped="$cmd_str; status=\\$?; if [ \\$status -ne 0 ]; then echo; read -rp 'Exited with error (status '\\$status'). Press Enter to close...'; fi"

    # The user's own choice first, then the desktop's own terminal on COSMIC.
    if [[ -n "${{TERMINAL:-}}" ]] && command -v "${{TERMINAL%% *}}" >/dev/null 2>&1; then
        # shellcheck disable=SC2086
        exec ${{TERMINAL}} -e bash -lc "$wrapped"
    fi
    if [[ "${{XDG_CURRENT_DESKTOP:-}}" == *COSMIC* ]] && command -v cosmic-term >/dev/null 2>&1; then
        exec cosmic-term -e bash -lc "$wrapped"
    fi

    if command -v x-terminal-emulator >/dev/null 2>&1; then
        exec x-terminal-emulator -e bash -lc "$wrapped"
    elif command -v kitty >/dev/null 2>&1; then
        exec kitty bash -lc "$wrapped"
    elif command -v alacritty >/dev/null 2>&1; then
        exec alacritty -e bash -lc "$wrapped"
    elif command -v wezterm >/dev/null 2>&1; then
        exec wezterm start -- bash -lc "$wrapped"
    elif command -v konsole >/dev/null 2>&1; then
        exec konsole -e bash -lc "$wrapped"
    elif command -v gnome-terminal >/dev/null 2>&1; then
        exec gnome-terminal -- bash -lc "$wrapped"
    elif command -v xfce4-terminal >/dev/null 2>&1; then
        exec xfce4-terminal --command="bash -lc $(printf '%q' "$wrapped")"
    elif command -v mate-terminal >/dev/null 2>&1; then
        exec mate-terminal -- bash -lc "$wrapped"
    elif command -v lxterminal >/dev/null 2>&1; then
        exec lxterminal -e "bash -lc $(printf '%q' "$wrapped")"
    elif command -v cosmic-term >/dev/null 2>&1; then
        exec cosmic-term -e bash -lc "$wrapped"
    elif command -v xterm >/dev/null 2>&1; then
        exec xterm -e bash -lc "$wrapped"
    else
        exec python3 "$COMPANION" "${{EXTRA_ARGS[@]}}"
    fi
}}

if [ -t 0 ] && [ -t 1 ]; then
    exec python3 "$COMPANION" "${{EXTRA_ARGS[@]}}" "$@"
fi

if needs_terminal; then
    run_in_terminal
else
    # No terminal (Gaming Mode, or a saved setup started from a menu): keep the output for troubleshooting.
    exec python3 "$COMPANION" "${{EXTRA_ARGS[@]}}" "$@" >{q(str(WRAPPER_LOG))} 2>&1
fi
"""


def find_icon(companion: Path) -> str:
    base = companion.parent
    for name in ("refragmented.png", "refragmented.svg", "icon.png", "icon.svg"):
        if is_file(base / name):
            return str(base / name)
    return "input-gaming"


def desktop_exec_quote(arg: str) -> str:
    """Quote one argument for a .desktop Exec= key (Desktop Entry spec, 'The Exec key')."""
    if not any(ch in arg for ch in ' \t\n"\\\'><~|&;$*?#()`'):
        return arg.replace("%", "%%")
    inner = (
        arg.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
        .replace("%", "%%")
    )
    # The whole value is also a desktop "string": backslashes are escaped once more.
    return '"' + inner.replace("\\", "\\\\") + '"'


def desktop_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace("\t", "\\t")


def create_desktop_entry(wrapper: Path, companion: Path, desktop_copy: bool = False) -> list[Path]:
    content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Version=1.0\n"
        f"Name={APP_NAME}\n"
        "Comment=Launch .hack//Re-Fragment with mouse and keyboard controls\n"
        f"Exec={desktop_exec_quote(str(wrapper))}\n"
        f"Path={desktop_string(str(companion.parent))}\n"
        f"Icon={desktop_string(find_icon(companion))}\n"
        "Terminal=false\n"
        "Categories=Game;\n"
        "StartupNotify=true\n"
    )
    atomic_write_text(DESKTOP_FILE, content, mode=0o755)
    created = [DESKTOP_FILE]
    refresh_desktop_database()
    if desktop_copy:
        user_desktop = Path.home() / "Desktop"
        if is_dir(user_desktop):
            dest = user_desktop / DESKTOP_FILE.name
            atomic_write_text(dest, content, mode=0o755)
            created.append(dest)
        else:
            warn(f"{user_desktop} does not exist; skipped the desktop icon.")
    return created


def refresh_desktop_database() -> None:
    try:
        subprocess.run(
            ["update-desktop-database", str(DESKTOP_DIR)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        pass


class VDFParseError(Exception):
    pass


def _read_cstring(buf: bytes, pos: int) -> tuple[str, int]:
    end = buf.find(b"\x00", pos)
    if end == -1:
        raise VDFParseError("Unterminated string in shortcuts.vdf")
    return buf[pos:end].decode("utf-8", errors="surrogateescape"), end + 1


def _parse_vdf_map(buf: bytes, pos: int, depth: int = 0) -> tuple[dict, int]:
    if depth > 32:
        raise VDFParseError("shortcuts.vdf is nested too deeply")
    result: dict = {}
    while pos < len(buf):
        tag = buf[pos]
        pos += 1
        if tag == 0x08:
            return result, pos
        key, pos = _read_cstring(buf, pos)
        if tag == 0x00:
            result[key], pos = _parse_vdf_map(buf, pos, depth + 1)
        elif tag == 0x01:
            result[key], pos = _read_cstring(buf, pos)
        elif tag == 0x02:
            if pos + 4 > len(buf):
                raise VDFParseError("Truncated integer in shortcuts.vdf")
            result[key] = struct.unpack("<I", buf[pos : pos + 4])[0]
            pos += 4
        else:
            raise VDFParseError(f"Unknown VDF type tag 0x{tag:02x}")
    if depth > 0:
        raise VDFParseError("Truncated shortcuts.vdf")
    return result, pos


def load_shortcuts_vdf(path: Path) -> dict:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {"shortcuts": {}}
    if not raw:
        return {"shortcuts": {}}
    data, _ = _parse_vdf_map(raw, 0)
    if not isinstance(data.get("shortcuts"), dict):
        data["shortcuts"] = {}
    return data


def _encode_vdf_map(mapping: dict) -> bytes:
    out = bytearray()
    for key, val in mapping.items():
        key_bytes = str(key).encode("utf-8", errors="surrogateescape") + b"\x00"
        if isinstance(val, dict):
            out.append(0x00)
            out.extend(key_bytes)
            out.extend(_encode_vdf_map(val))
        elif isinstance(val, int):
            out.append(0x02)
            out.extend(key_bytes)
            out.extend(struct.pack("<I", val & 0xFFFFFFFF))
        else:
            out.append(0x01)
            out.extend(key_bytes)
            out.extend(str(val).encode("utf-8", errors="surrogateescape") + b"\x00")
    out.append(0x08)
    return bytes(out)


def save_shortcuts_vdf(path: Path, data: dict) -> None:
    """Back up and atomically rewrite shortcuts.vdf.

    shortcuts.vdf.refragmented-orig.bak keeps the file as it was before this tool first
    touched it and is never overwritten; shortcuts.vdf.bak holds the previous version.
    """
    if is_file(path):
        original = path.with_name(path.name + ".refragmented-orig.bak")
        if not original.exists():
            shutil.copy2(path, original)
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    atomic_write(path, _encode_vdf_map(data))


def find_steam_userdata_dirs(steam_path: Path | None = None) -> list[Path]:
    seen_real: set[Path] = set()
    user_dirs: list[Path] = []
    for client in steam_client_dirs(steam_path):
        for entry in safe_listdir(client / "userdata"):
            if is_dir(entry) and entry.name.isdigit() and entry.name != "0":
                real = entry.resolve()
                if real not in seen_real:
                    seen_real.add(real)
                    user_dirs.append(entry)
    return user_dirs


STEAM_ID64_BASE = 76561197960265728


def most_recent_steam_account(client: Path) -> str | None:
    """The userdata folder name (account id) of the latest Steam sign-in, from loginusers.vdf."""
    try:
        text = (client / "config/loginusers.vdf").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    best: tuple[int, int, str] | None = None
    for steam_id, body in re.findall(r'"(\d{17})"\s*\{([^{}]*)\}', text):
        fields = {k.lower(): v for k, v in re.findall(r'"([^"]+)"\s+"([^"]*)"', body)}
        stamp = fields.get("timestamp", "0")
        rank = (int(fields.get("mostrecent") == "1"), int(stamp) if stamp.isdigit() else 0,
                str(int(steam_id) - STEAM_ID64_BASE))
        best = max(best, rank) if best else rank
    return best[2] if best else None


def shortcut_userdata_dirs(steam_path: Path | None = None) -> list[Path]:
    """Where to add the Steam shortcut: the last signed-in account if known, else every account."""
    dirs = find_steam_userdata_dirs(steam_path)
    recent = {acc for client in steam_client_dirs(steam_path) if (acc := most_recent_steam_account(client))}
    return [d for d in dirs if d.name in recent] or dirs


def steam_shortcut_appid(exe: str, name: str) -> int:
    """The id Steam derives for a non-Steam shortcut, so artwork and collections stay attached."""
    return (binascii.crc32((exe + name).encode("utf-8")) & 0xFFFFFFFF) | 0x80000000


def is_our_shortcut(item: object, wrapper: Path) -> bool:
    """Match only shortcuts that launch our wrapper, never a user's own entry with the same name."""
    if not isinstance(item, dict):
        return False
    return str(item.get("Exe", "")).strip().strip('"') == str(wrapper)


def is_steam_running() -> bool:
    for entry in safe_listdir(Path("/proc")):
        if not entry.name.isdigit():
            continue
        try:
            if (entry / "comm").read_text().strip() in ("steam", "steamwebhelper"):
                return True
        except OSError:
            continue
    return False


def upsert_steam_shortcut(userdata_dir: Path, wrapper: Path, companion: Path) -> Path:
    vdf_path = userdata_dir / "config" / "shortcuts.vdf"
    data = load_shortcuts_vdf(vdf_path)
    shortcuts: dict = data["shortcuts"]

    icon = find_icon(companion)
    exe = f'"{wrapper}"'
    owned = {
        "AppName": APP_NAME,
        "Exe": exe,
        "StartDir": f'"{companion.parent}"',
        "icon": icon if is_file(Path(icon)) else "",
    }
    existing_key = next((k for k, item in shortcuts.items() if is_our_shortcut(item, wrapper)), None)
    if existing_key is not None:
        # Keep Steam's own fields (appid, play time, tags, hidden state); refresh only ours.
        shortcuts[existing_key].update(owned)
    else:
        numeric_keys = [int(k) for k in shortcuts if str(k).isdigit()]
        shortcuts[str(max(numeric_keys) + 1 if numeric_keys else 0)] = {
            "appid": steam_shortcut_appid(exe, APP_NAME),
            **owned,
            "ShortcutPath": "",
            "LaunchOptions": "",
            "IsHidden": 0,
            "AllowDesktopConfig": 1,
            "AllowOverlay": 1,
            "OpenVR": 0,
            "Devkit": 0,
            "DevkitGameID": "",
            "DevkitOverrideAppID": 0,
            "LastPlayTime": 0,
            "FlatpakAppID": "",
            "tags": {"0": "ReFragmented"},
        }
    save_shortcuts_vdf(vdf_path, data)
    return vdf_path


def forward_shortcut_args(args: argparse.Namespace) -> list[str]:
    """Flags given alongside --create-shortcuts that the wrapper passes on every launch."""
    forwarded: list[str] = []
    if args.sensitivity is not None:
        forwarded += ["--sensitivity", str(args.sensitivity)]
    if args.invert_y is not None:
        forwarded.append("--invert-y" if args.invert_y else "--no-invert-y")
    if args.scroll_zoom is not None:
        forwarded.append("--scroll-zoom" if args.scroll_zoom else "--no-scroll-zoom")
    if args.scroll_step is not None:
        forwarded += ["--scroll-step", str(args.scroll_step)]
    if args.title is not None:
        forwarded += ["--title", args.title]
    if args.block_real_keys is not None:
        forwarded += ["--block-real-keys", args.block_real_keys]
    for flag, value in (
        ("--wine-prefix", args.wine_prefix),
        ("--install-dir", args.install_dir),
        ("--proton-path", args.proton_path),
        ("--steam-path", args.steam_path),
    ):
        if value is not None:
            forwarded += [flag, str(value.expanduser().absolute())]
    if args.runner is not None:
        runner = args.runner
        if "/" in runner or runner.startswith("~"):
            runner = str(Path(runner).expanduser().absolute())
        forwarded += ["--runner", runner]
    if args.backend is not None:
        forwarded += ["--backend", args.backend]
    if args.no_auto_exit:
        forwarded.append("--no-auto-exit")
    return forwarded


def handle_create_shortcuts(args: argparse.Namespace) -> None:
    companion = companion_path()
    atomic_write_text(
        WRAPPER_SCRIPT,
        build_wrapper_script(companion, forward_shortcut_args(args), CONFIG_PATH),
        mode=0o755,
    )

    first_run = "wine_prefix" not in load_saved_config()
    resolved_backend = resolve_backend(args.backend or load_saved_config().get("backend", "auto"))
    pw_needed = sudo_password_required() if resolved_backend == "evdev" else False

    print(f"Installed launcher wrapper: {WRAPPER_SCRIPT}")
    print(f"  First-time run (config missing): {'Yes' if first_run else 'No'}")
    print(f"  Password required ({resolved_backend}):     {'Yes' if pw_needed else 'No'}")
    print(
        "  Launch mode right now:           "
        + ("With terminal" if first_run or pw_needed else "Without terminal (background)")
    )

    for path in create_desktop_entry(WRAPPER_SCRIPT, companion, desktop_copy=args.desktop_icon):
        print(f"Created .desktop shortcut:  {path}")

    userdata_dirs = shortcut_userdata_dirs(args.steam_path)
    if not userdata_dirs:
        print("Steam userdata directory not found; skipped Steam shortcut.")
        return
    if is_steam_running():
        warn("Steam is running and may overwrite shortcuts.vdf when it exits. "
             "Close Steam and re-run --create-shortcuts if the shortcut does not appear.")
    for udir in userdata_dirs:
        try:
            print(f"Updated Steam shortcuts:    {upsert_steam_shortcut(udir, WRAPPER_SCRIPT, companion)}")
        except (VDFParseError, OSError) as exc:
            warn(f"failed to update {udir}: {exc}")
    print("Note: Restart Steam if it is currently running so the shortcut appears in your Library.")


def remove_shortcuts_items(steam_path: Path | None = None) -> list[str]:
    removed: list[str] = []
    for path in (DESKTOP_FILE, Path.home() / "Desktop" / DESKTOP_FILE.name, WRAPPER_SCRIPT, WRAPPER_LOG):
        if is_file(path):
            path.unlink()
            removed.append(str(path))
    try:
        WRAPPER_DIR.rmdir()
    except OSError:
        pass
    refresh_desktop_database()
    for udir in find_steam_userdata_dirs(steam_path):
        vdf = udir / "config" / "shortcuts.vdf"
        if not is_file(vdf):
            continue
        try:
            data = load_shortcuts_vdf(vdf)
            kept = [item for item in data["shortcuts"].values() if not is_our_shortcut(item, WRAPPER_SCRIPT)]
            if len(kept) != len(data["shortcuts"]):
                data["shortcuts"] = {str(i): item for i, item in enumerate(kept)}
                save_shortcuts_vdf(vdf, data)
                removed.append(f"Steam shortcut in {vdf}")
        except (VDFParseError, OSError) as exc:
            warn(f"could not update {vdf}: {exc}")
    return removed


def handle_remove_shortcuts(steam_path: Path | None) -> None:
    removed = remove_shortcuts_items(steam_path)
    if removed:
        print("Removed:")
        for item in removed:
            print(f"  - {item}")
    else:
        print("No shortcuts found to remove.")


# --- Wayland worker management ---


def find_wayland_worker_script() -> Path | None:
    """Locate the worker script next to this companion only.

    The current directory is deliberately not searched: these scripts run as root.
    """
    base = companion_path().parent
    for name in (WORKER_SCRIPT_NAME, LEGACY_UNINSTALL_SCRIPT_NAME):
        if is_file(base / name):
            return base / name
    return None


def is_wayland_worker_installed() -> bool:
    return any(is_file(p) for p in (WORKER_PATH, WORKER_UDEV_RULE, WORKER_MODULE_CONF))


def run_worker_script(script: Path, action: str | None) -> int:
    sudo = shutil.which("sudo")
    if not sudo:
        suffix = f" {action}" if action else ""
        warn(f"sudo not found; run 'sh {script}{suffix}' as root manually.")
        return 1
    cmd = [sudo, "sh", str(script)] + ([action] if action else [])
    print(f"Running: {shlex.join(cmd)}", flush=True)
    return subprocess.run(cmd).returncode


def handle_reinstall_worker() -> None:
    if os.geteuid() == 0:
        fail("Run --reinstall-worker as your normal desktop user; it asks sudo for root itself.")
    script = companion_path().parent / WORKER_SCRIPT_NAME
    if not is_file(script):
        fail(f"{WORKER_SCRIPT_NAME} was not found next to {companion_path().name}.")
    status = run_worker_script(script, "--reinstall")
    if status != 0:
        fail(f"{WORKER_SCRIPT_NAME} --reinstall exited with status {status}.")


def ask_yes_no(question: str, default: bool = False) -> bool:
    """Ask until the answer is yes or no; Enter picks the default, end of input picks no."""
    while True:
        try:
            answer = input(question).strip().lower()
        except EOFError:
            return False
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print("Invalid response. Enter Y or N.", flush=True)


def handle_cleanup(non_interactive: bool, steam_path: Path | None) -> None:
    worker_script = find_wayland_worker_script()
    worker_installed = is_wayland_worker_installed()
    worker_action = "--uninstall" if worker_script and worker_script.name == WORKER_SCRIPT_NAME else None

    print("WARNING: Complete toolkit cleanup requested.")
    print("This action will perform the following removals:")
    if not worker_installed:
        print("  1. Wayland input worker: not installed (nothing to uninstall)")
    elif worker_script:
        suffix = f" {worker_action}" if worker_action else ""
        print(f"  1. Uninstall the Wayland input worker via: sudo sh {worker_script}{suffix}")
    else:
        print(f"  1. Uninstall the Wayland input worker ({WORKER_SCRIPT_NAME} not found next to this script)")
    print(f"  2. Delete saved configuration file: {CONFIG_PATH}")
    print(f"  3. Remove created .desktop entries ({DESKTOP_FILE} and ~/Desktop copy if present)")
    print(f"  4. Remove launcher wrapper script ({WRAPPER_SCRIPT})")
    print("  5. Remove ReFragmented non-Steam game shortcuts from Steam (shortcuts.vdf)")
    print(f"  6. Remove python-xlib installed with --install-xlib ({USER_LIBS}) if present")
    print("Note: Your Wine/Proton prefix and game files will NOT be deleted.\n")

    if non_interactive:
        fail("--cleanup requires interactive confirmation (do not pass --non-interactive).")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        fail("--cleanup must be run from an interactive terminal to confirm.")
    if not ask_yes_no("Are you sure you want to proceed with cleanup? [y/N]: "):
        print("Cleanup cancelled.")
        return
    print()

    if worker_installed:
        if worker_script is None:
            warn(f"Wayland worker files appear installed, but {WORKER_SCRIPT_NAME} was not found "
                 "next to refragmented-linux.py.")
        else:
            status = run_worker_script(worker_script, worker_action)
            if status != 0:
                warn(f"Wayland worker uninstaller exited with status {status}.")

    if remove_config():
        print(f"Removed configuration: {CONFIG_PATH}")
    else:
        print(f"Configuration not present: {CONFIG_PATH}")
    if is_dir(USER_LIBS) and not is_symlink(USER_LIBS):
        shutil.rmtree(USER_LIBS)
        print(f"Removed python-xlib installed for this toolkit: {USER_LIBS}")

    removed = remove_shortcuts_items(steam_path)
    for item in removed:
        print(f"Removed shortcut item: {item}")
    if not removed:
        print("No .desktop or Steam shortcuts found.")
    print("\nCleanup complete.")


# --- Process inspection ---


def _proc_environ(pid_dir: Path) -> set[bytes]:
    try:
        return set((pid_dir / "environ").read_bytes().split(b"\0"))
    except OSError:
        return set()


def _proc_cmdline(pid_dir: Path) -> list[str]:
    try:
        raw = (pid_dir / "cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode(errors="replace") for part in raw.split(b"\0") if part]


def _win_basename(arg: str) -> str:
    return re.split(r"[\\/]", arg)[-1].lower()


def _looks_like_wine_process(cmdline: list[str]) -> bool:
    if not cmdline:
        return False
    first = _win_basename(cmdline[0])
    return (
        first.startswith("wine")
        or first in ("proton", "pressure-vessel-wrap")
        or any(arg.lower().endswith(".exe") for arg in cmdline)
    )


def _env_value(environ: set[bytes], name: str) -> str | None:
    prefix = name.encode() + b"="
    for item in environ:
        if item.startswith(prefix):
            return item[len(prefix):].decode(errors="replace")
    return None


def _resolved(path: str | Path) -> str:
    try:
        return str(Path(path).expanduser().resolve())
    except (OSError, RuntimeError):
        return str(path)


@dataclass(frozen=True)
class PrefixMatcher:
    """Decides whether a process belongs to the selected Wine prefix or Proton compatdata."""

    dirs: frozenset[str]  # resolved prefix and compatdata directories
    install: str

    @classmethod
    def for_prefix(cls, prefix: Path, compat_data_dir: Path, install: Path) -> "PrefixMatcher":
        return cls(frozenset({_resolved(prefix), _resolved(compat_data_dir)}), _resolved(install))

    def env_match(self, environ: set[bytes]) -> bool | None:
        """True/False when the process names a prefix in its environment; None when it names none.

        Values are compared as whole resolved paths, so ~/.wine never matches ~/.wine-refragmented.
        """
        for name in ("WINEPREFIX", "STEAM_COMPAT_DATA_PATH"):
            value = _env_value(environ, name)
            if value is not None:
                return _resolved(value) in self.dirs
        return None

    def matches(self, pid_dir: Path) -> bool:
        return bool(self.env_match(_proc_environ(pid_dir)))

    def _inside(self, target: str) -> bool:
        return target == self.install or any(target.startswith(d + os.sep) for d in self.dirs)

    def files_match(self, pid_dir: Path) -> bool:
        """Fallback for processes without prefix variables: working directory or open files."""
        try:
            if self._inside(os.readlink(pid_dir / "cwd")):
                return True
        except OSError:
            pass
        for fd in safe_listdir(pid_dir / "fd"):
            try:
                if self._inside(os.readlink(fd)):
                    return True
            except OSError:
                continue
        return False


def _own_processes():
    uid = os.getuid()
    me = os.getpid()
    for entry in safe_listdir(Path("/proc")):
        if not entry.name.isdigit() or int(entry.name) == me:
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
        except OSError:
            continue
        yield entry


def prefix_has_running_processes(matcher: PrefixMatcher) -> bool:
    """True while any Wine/Proton process of ours is running in the prefix.

    Environment entries are compared exactly, so ~/.wine does not match ~/.wine-refragmented,
    and shells that merely export WINEPREFIX are ignored.
    """
    return any(
        matcher.matches(entry) and _looks_like_wine_process(_proc_cmdline(entry))
        for entry in _own_processes()
    )


def find_game_pids(matcher: PrefixMatcher) -> set[int]:
    """PIDs of our own game client processes (Epitaph.exe or Re-Fragment.exe) in the selected prefix."""
    pids: set[int] = set()
    for entry in _own_processes():
        if not any(_win_basename(arg) in GAME_EXE_NAMES for arg in _proc_cmdline(entry)):
            continue
        in_prefix = matcher.env_match(_proc_environ(entry))
        if in_prefix or (in_prefix is None and matcher.files_match(entry)):
            pids.add(int(entry.name))
    return pids


# --- Installation checks and setup help ---


def launcher_in(folder: Path) -> Path | None:
    """The game launcher in folder, under its current or its old name, or None."""
    return next((folder / name for name in LAUNCHER_EXES if is_file(folder / name)), None)


def launcher_name(folder: Path) -> str:
    found = launcher_in(folder)
    return found.name if found else LAUNCHER_EXE


def check_installation(prefix: Path, install: Path) -> list[str]:
    problems: list[str] = []
    drive_c = prefix / "drive_c"
    try:
        install.relative_to(drive_c)
        install.resolve().relative_to(drive_c.resolve())
    except ValueError:
        problems.append("Installation must be inside the selected prefix drive_c.")
    else:
        # Only links inside drive_c matter to the launcher. Links above it, such as /home on
        # Fedora Atomic or a Steam library reached through a symlink, are fine.
        path = install
        while True:
            if is_symlink(path):
                problems.append(f"Linked directory: {path}")
            if path == drive_c:
                break
            path = path.parent
    for folder, names in ((install, LAUNCHER_EXES), (install / "Data", GAME_EXES)):
        if not any(is_file(folder / name) for name in names):
            problems.append(f"Missing required file: {folder / names[0]} (or the older {names[1]})")
    if is_dir(install):
        for folder, dirs, files in os.walk(install, followlinks=False):
            for name in dirs + files:
                path = Path(folder) / name
                if is_symlink(path):
                    problems.append(f"Linked installation entry: {path}")
    return problems


def setup_help(runner: Runner | None, prefix: Path, compat_data_dir: Path, install: Path) -> None:
    q = shlex.quote
    candidates = [
        Path.cwd(),
        companion_path().parent,
        Path.home() / "Downloads/Re-Fragmented",
        Path.home() / "Downloads/Client",
    ]
    source = next((x for x in candidates if x != install and launcher_in(x)), None)
    launcher = launcher_name(source or install)

    def copy_lines() -> None:
        print(f"mkdir -p {q(str(install))}")
        if source is not None:
            print(f"cp -rL {q(str(source) + '/.')} {q(str(install) + '/')}")
        else:
            print(f"# Change this path to the folder containing {' or '.join(LAUNCHER_EXES)}:")
            print('SOURCE="$HOME/Downloads/Re-Fragmented"')
            print(f'cp -rL "$SOURCE/." {q(str(install) + "/")}')

    print("\nSetup instructions (run in a terminal):")
    if runner and runner.kind == "proton":
        steam_root = runner.steam_root or (Path.home() / ".local/share/Steam")
        print(f"export STEAM_COMPAT_DATA_PATH={q(str(compat_data_dir))}")
        print(f"export STEAM_COMPAT_CLIENT_INSTALL_PATH={q(str(steam_root))}")
        print(f"mkdir -p {q(str(compat_data_dir))}")
        print(f"{q(str(runner.executable))} run cmd /c exit")
        copy_lines()
        print(f"cd {q(str(install))}")
        print(f'{q(str(runner.executable))} run "{launcher}"')
    else:
        print(f"export WINEPREFIX={q(str(prefix))}")
        copy_lines()
        print("# If this is a new Wine prefix, initialize it with wineboot -u.")
        print("# The launcher is a .NET Framework 4.8 program. If it does not open, install .NET 4.8:")
        print(f"WINEPREFIX={q(str(prefix))} winetricks -q dotnet48")
        print("# Retain your working launcher configuration when copying the game.")
        print(f"cd {q(str(install))}")
        print(f'{q(str(runner.executable)) if runner else "wine"} "{launcher}"')
    print("# Once the launcher works, close it and rerun this script.")
    print(
        "The copy command dereferences symlinks; it does not delete the original.\n"
        "If the destination is itself linked, choose a real directory inside drive_c first."
    )


# Package that provides ntlm_auth, which Wine uses for NTLM sign-in, by distribution family.
NTLM_AUTH_PACKAGES = (
    ("Debian, Ubuntu, Linux Mint, Pop!_OS", "sudo apt install winbind"),
    ("Fedora", "sudo dnf install samba-winbind-clients"),
    ("Arch, Manjaro, CachyOS", "sudo pacman -S samba"),
    ("openSUSE", "sudo zypper install samba-winbind"),
)


def game_renderer(install: Path) -> str | None:
    """The renderer in the game's settings.xml (auto, dx12, vulkan, opengl), or None if unknown."""
    try:
        text = (install / "Settings/Public/settings.xml").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r"<backend>\s*([A-Za-z0-9]+)\s*</backend>", text)
    return match.group(1).lower() if match else None


def renderer_hints(install: Path, runner_kind: str = "proton") -> list[str]:
    """Warn about DirectX 12: it failed under Proton on a Steam Deck. 'auto' worked under Wine on
    desktops, so it is only flagged for Proton."""
    renderer = game_renderer(install)
    if renderer == "dx12" or (renderer == "auto" and runner_kind == "proton"):
        return [f"The game's renderer is '{renderer}'. Under Wine/Proton that can pick DirectX 12 and fail with "
                "'Could not start the graphics device ... Parent device is lost'. If it does, set Renderer to "
                f"Vulkan in the game's settings, or change <backend> to vulkan in "
                f"{install / 'Settings/Public/settings.xml'}."]
    return []


def runner_hints(runner: Runner, which=shutil.which) -> list[str]:
    """Fixes for known runner problems that can be spotted before launch."""
    hints = []
    if runner.kind == "wine" and which("ntlm_auth") is None:
        installs = "; ".join(f"{distro}: {cmd}" for distro, cmd in NTLM_AUTH_PACKAGES)
        hints.append("ntlm_auth (from Samba's winbind) is not installed, so Wine will print "
                     "'ntlm_auth was not found' and 'no NTLM support'. The game normally works without it, "
                     f"but installing it removes the error. {installs}.")
    return hints


# --- Game launch and lifetime ---


@dataclass
class GameContext:
    runner: Runner | None
    prefix: Path
    compat_data_dir: Path
    install: Path
    launch: bool
    auto_exit: bool
    matcher: PrefixMatcher
    exited: threading.Event = dataclasses.field(default_factory=threading.Event)


def find_wineserver(runner: Runner | None) -> str | None:
    """The wineserver that belongs to the runner, so 'wineserver -w' waits on the right server."""
    if runner is None:
        return shutil.which("wineserver")
    if runner.kind == "proton":
        for rel in ("files/bin/wineserver", "dist/bin/wineserver"):
            if is_file(runner.executable.parent / rel):
                return str(runner.executable.parent / rel)
        return None  # a system wineserver would not match Proton's build; poll instead
    sibling = runner.executable.parent / "wineserver"
    return str(sibling) if is_file(sibling) else shutil.which("wineserver")


def watch_wine(ctx: GameContext, wine_env: dict[str, str], launcher: subprocess.Popen) -> None:
    try:
        launcher.wait()
        wineserver = find_wineserver(ctx.runner)
        if wineserver:
            if subprocess.run([wineserver, "-w"], env=wine_env).returncode == 0:
                ctx.exited.set()
                return
        # Fallback / Proton lifecycle monitoring via prefix process polling
        time.sleep(2.0)
        while prefix_has_running_processes(ctx.matcher):
            time.sleep(1.0)
        ctx.exited.set()
    except OSError as exc:
        warn(f"unable to wait for prefix exit: {exc}; automatic exit disabled.")


def start_launcher(ctx: GameContext) -> subprocess.Popen | None:
    if not ctx.launch:
        return None
    runner = ctx.runner
    assert runner is not None
    env = os.environ.copy()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    # Also set for Proton so its wineserver -w (used for auto-exit) targets the right prefix.
    env["WINEPREFIX"] = str(ctx.prefix)
    relative = ctx.install.relative_to(ctx.prefix / "drive_c")
    win_exe = "C:\\" + "\\".join((*relative.parts, launcher_name(ctx.install)))
    if runner.kind == "proton":
        ctx.compat_data_dir.mkdir(parents=True, exist_ok=True)
        # Make sure Windows system directories exist before Proton copies its runtime DLLs.
        for sub in ("system32", "syswow64"):
            (ctx.prefix / "drive_c/windows" / sub).mkdir(parents=True, exist_ok=True)
        env["STEAM_COMPAT_DATA_PATH"] = str(ctx.compat_data_dir)
        env["STEAM_COMPAT_CLIENT_INSTALL_PATH"] = str(
            runner.steam_root or (Path.home() / ".local/share/Steam")
        )
        env.setdefault("SteamAppId", "0")
        env.setdefault("SteamGameId", "refragmented")
        cmd = [str(runner.executable), "run", win_exe]
    else:
        cmd = [str(runner.executable), win_exe]
    try:
        proc = subprocess.Popen(cmd, cwd=ctx.install, env=env, start_new_session=True)
    except OSError as exc:
        fail(f"Unable to start {runner.name}: {exc}")
    print(f"Launcher started via {runner.name} (PID {proc.pid}).", flush=True)
    if runner.kind == "proton":
        print("Note: Proton may print 'Error while copying ... amdxcffx64.dll' (an optional AMD FSR 4 "
              "file it couldn't find) and 'ntsync: up and running'. Both are harmless for this game.",
              flush=True)
    if ctx.auto_exit:
        threading.Thread(target=watch_wine, args=(ctx, env, proc), daemon=True).start()
    return proc


# --- Game window detection (X11 and XWayland) ---


def get_window_title(disp, win) -> str:
    try:
        name = win.get_wm_name()
        if name:
            return name.decode(errors="replace") if isinstance(name, bytes) else str(name)
    except Exception:  # Xlib raises many error types for vanished windows
        pass
    try:
        prop = win.get_full_property(disp.intern_atom("_NET_WM_NAME"), disp.intern_atom("UTF8_STRING"))
        if prop and prop.value:
            value = prop.value
            return value.decode(errors="replace") if isinstance(value, bytes) else str(value)
    except Exception:
        pass
    return ""


def is_game_window(disp, win, game_pids: set[int], title: str | None) -> bool:
    """Match the game window by game client PID, WM_CLASS, or an optional --title substring."""
    window_title = get_window_title(disp, win).lower()
    if "launcher" in window_title:
        return False
    if title and title.lower() in window_title:
        return True
    try:
        prop = win.get_full_property(disp.intern_atom("_NET_WM_PID"), 0)
        if prop and len(prop.value) and int(prop.value[0]) in game_pids:
            return True
    except Exception:
        pass
    try:
        wm_class = win.get_wm_class() or ()
        if any(exe in str(part).lower() for part in wm_class for exe in GAME_EXE_NAMES):
            return True
    except Exception:
        pass
    return False


def focused_game_window(disp, game_pids: set[int], title: str | None):
    """The focused game window (walking up from the focus to the root), or None."""
    try:
        root = disp.screen().root
        win = disp.get_input_focus().focus
        while hasattr(win, "id") and win.id != root.id:
            if is_game_window(disp, win, game_pids, title):
                return win
            win = win.query_tree().parent
    except Exception:
        pass
    return None


def active_game_window(disp, game_pids: set[int], title: str | None) -> bool:
    """True if the EWMH active window or the X input focus is the game (used under XWayland)."""
    try:
        root = disp.screen().root
        prop = root.get_full_property(disp.intern_atom("_NET_ACTIVE_WINDOW"), 0)
        if prop and len(prop.value) and prop.value[0]:
            active = disp.create_resource_object("window", prop.value[0])
            if is_game_window(disp, active, game_pids, title):
                return True
    except Exception:
        pass
    return focused_game_window(disp, game_pids, title) is not None


# --- X11 backend ---


class EdgeToggle:
    """Fires once per key press, re-arming only after the key has been released for a moment."""

    def __init__(self, rearm_delay: float = 0.25) -> None:
        self.armed = True
        self.released_at: float | None = None
        self.rearm_delay = rearm_delay

    def update(self, is_down: bool, now: float) -> bool:
        if is_down:
            self.released_at = None
            fired = self.armed
            self.armed = False
            return fired
        if self.released_at is None:
            self.released_at = now
        if now - self.released_at >= self.rearm_delay:
            self.armed = True
        return False


def clamp(value: float, limit: float = 0.12) -> float:
    return max(-limit, min(limit, value))


def import_xlib():
    if is_dir(USER_LIBS) and str(USER_LIBS) not in sys.path:
        sys.path.append(str(USER_LIBS))  # installed by --install-xlib; system packages win
    try:
        from Xlib import X, XK, display
        from Xlib.ext import xtest
    except ImportError:
        if is_steamos():
            fail("Python Xlib is missing. SteamOS has no package manager for it, so install it for your user "
                 "(no root needed): python3 refragmented-linux.py --install-xlib")
        fail("Python Xlib is missing. On Ubuntu/Debian/Mint/Pop!_OS: sudo apt install python3-xlib; "
             "Fedora: sudo dnf install python3-xlib; Arch: sudo pacman -S python-xlib. "
             "Without root: python3 refragmented-linux.py --install-xlib")
    return X, XK, display, xtest


def handle_install_xlib() -> None:
    """Install python-xlib for this user only, into USER_LIBS (no root, works on SteamOS)."""
    with tempfile.TemporaryDirectory(prefix="refragmented-venv-") as venv:
        print(f"Installing python-xlib into {USER_LIBS} (downloads it from PyPI)...", flush=True)
        steps = (
            [sys.executable, "-m", "venv", venv],
            [str(Path(venv) / "bin/python"), "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
             "--upgrade", "--target", str(USER_LIBS), "python-xlib"],
        )
        for cmd in steps:
            try:
                status = subprocess.run(cmd).returncode
            except OSError as exc:
                fail(f"could not run {cmd[0]}: {exc}")
            if status != 0:
                fail(f"'{shlex.join(cmd[:4])} ...' failed with status {status}. Check your internet connection; "
                     "if Python's venv module is missing, install python-xlib with your package manager instead.")
    print(f"Installed. The companion finds it in {USER_LIBS} automatically; --cleanup removes it.")


XAUTH_NOISE = "Xlib.xauth: warning, no xauthority details available"


def open_display(display_module):
    """Connect to X11, hiding python-xlib's harmless 'no xauthority details' notice.

    XWayland and many X servers accept local connections without an Xauthority cookie, and
    python-xlib prints that notice even when the connection then works. If authorization is
    really needed, the connection fails with its own error, which is not hidden.
    """
    captured = io.StringIO()
    try:
        with contextlib.redirect_stdout(captured):
            return display_module.Display()
    finally:
        for line in captured.getvalue().splitlines():
            if line.strip() and line.strip() != XAUTH_NOISE:
                print(line, flush=True)


class CameraTapper:
    """Turns one camera axis's pending movement into key taps (see CAMERA_TAP_HALF)."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.active: str | None = None
        self.down = False
        self.next_toggle = 0.0

    def step(self, pending: float, neg: str, pos: str, now: float) -> tuple[float, str | None, bool]:
        """Return (pending, key to tap or None, whether that key is down now)."""
        if pending > 0.001 and self.active != pos:
            pending = max(pending, CAMERA_MIN_MOVE)
        elif pending < -0.001 and self.active != neg:
            pending = min(pending, -CAMERA_MIN_MOVE)
        wanted = pos if pending > 0.001 else neg if pending < -0.001 else None
        if self.down and now < self.next_toggle:
            # Let a press that has started last its full CAMERA_TAP_HALF before stopping or
            # reversing, so the game never sees a cut-short tap.
            return pending, self.active, True
        if wanted != self.active:  # started, stopped or reversed: start the taps over
            self.active, self.down, self.next_toggle = wanted, False, 0.0
        if wanted is not None and now >= self.next_toggle:
            self.down = not self.down
            self.next_toggle = now + CAMERA_TAP_HALF
        return pending, wanted, self.down and wanted is not None


def run_x11(ctx: GameContext, settings: Settings, session_type: str) -> None:
    X, XK, display, xtest = import_xlib()
    try:
        d = open_display(display)
    except Exception as exc:  # Xlib raises several unrelated exception types here
        fail(
            f"Cannot connect to X11: {exc}. Run from your graphical desktop "
            "(X11 recommended; try --backend evdev if running on Wayland)."
        )
    if not d.has_extension("XTEST"):
        d.close()
        fail("The X11 server does not support XTEST.")
    if session_type == "wayland" and not (is_steamos() or in_gamescope_session()):
        print(
            "Warning: Wayland detected with X11 backend. Mouse capture may require --backend evdev or an X11 session.",
            flush=True,
        )
    # Game keys the helper sends (fixed: they are the game's own keymap).
    keys = {k: d.keysym_to_keycode(XK.string_to_keysym(k)) for k in GAME_KEYS}
    missing = [k for k, code in keys.items() if not code]
    if missing:
        d.close()
        fail(f"The keyboard layout has no keycode for: {', '.join(missing)}")
    # Inputs from the key bindings: keyboard keycodes and mouse button numbers per action.
    input_codes: dict[str, list[int]] = {}
    input_buttons: dict[str, set[int]] = {}
    for action, names in settings.bindings.items():
        input_codes[action], input_buttons[action] = [], set()
        for name in names:
            source = INPUTS[name][0]
            if isinstance(source, tuple):
                input_buttons[action].add(source[1])
                continue
            code = d.keysym_to_keycode(XK.string_to_keysym(source))
            if code:
                input_codes[action].append(code)
            else:
                warn(f"the keyboard layout has no key for '{name}'; it won't trigger {action}.")
    if not input_codes["capture"]:
        d.close()
        fail("None of the keys bound to 'capture' exist on this keyboard layout. "
             "Run --reset-bindings capture or bind another key.")
    modifier_codes = {
        name: [c for c in (d.keysym_to_keycode(XK.string_to_keysym(f"{name}_L")),
                           d.keysym_to_keycode(XK.string_to_keysym(f"{name}_R"))) if c]
        for name in ("Shift", "Control")
    }

    y_sign = -1 if settings.invert_y else 1
    held: set[str] = set()
    enabled = False
    mouse_down: set[int] = set()  # mouse buttons held during capture
    wheel_seen = False  # logged once, so last-run.log shows whether scroll input arrives at all
    rem = [0.0, 0.0]
    taps = [CameraTapper(), CameraTapper()]
    last_tick = time.monotonic()
    retry_until = 0.0
    next_retry = 0.0
    cx = cy = 0
    px = py = 0  # last pointer position seen (or warped to) during capture
    gamescope = in_gamescope_session()
    last_warp = 0.0
    first_input_at = 0.0  # gamescope: virtual input waits until this time
    first_input_logged = False
    f8 = EdgeToggle()
    f9 = EdgeToggle()
    scroll_zoom = settings.scroll_zoom
    scroll_step = settings.scroll_step
    game_pids: set[int] = set()
    game_seen = False
    next_pid_scan = 0.0

    block_win = None  # the game window whose real game-key presses are blocked (--block-real-keys)

    def ignore_error(*_args) -> None:  # the window may vanish between checks
        return None

    def grab_game_keys(win, grab: bool) -> None:
        for code in keys.values():
            if grab:
                win.grab_key(code, X.AnyModifier, False, X.GrabModeAsync, X.GrabModeAsync, onerror=ignore_error)
            else:
                win.ungrab_key(code, X.AnyModifier, onerror=ignore_error)
        d.sync()

    def set_block(win) -> None:
        """Block real game-key presses on this window (None: block nothing).

        A passive key grab on the game window sends real presses of those keys to the helper
        instead of the game, and only while the game window has focus.
        """
        nonlocal block_win
        if (block_win.id if block_win else None) == (win.id if win else None):
            return
        if block_win is not None:
            grab_game_keys(block_win, False)
        if win is not None:
            grab_game_keys(win, True)
        block_win = win

    def key(k: str, on: bool) -> None:
        nonlocal first_input_logged
        if on == (k in held):
            return
        if on and gamescope and time.monotonic() < first_input_at:
            return  # retried on the next tick
        if on and not first_input_logged:
            first_input_logged = True
            print(f"Sending the first virtual key press ({k}).", flush=True)
        if block_win is not None:
            # Lift the grab for this one key so the helper's own press reaches the game.
            block_win.ungrab_key(keys[k], X.AnyModifier, onerror=ignore_error)
            d.sync()
        xtest.fake_input(d, X.KeyPress if on else X.KeyRelease, keys[k])
        d.sync()
        if block_win is not None:
            block_win.grab_key(keys[k], X.AnyModifier, False, X.GrabModeAsync, X.GrabModeAsync,
                               onerror=ignore_error)
            d.sync()
        if on:
            held.add(k)
        else:
            held.discard(k)

    def release() -> None:
        for k in list(held):
            key(k, False)
        for tapper in taps:
            tapper.reset()

    def code_down(n: int, bitmap) -> bool:
        return bool(bitmap[n // 8] & (1 << (n % 8)))

    def action_key_down(action: str, bitmap) -> bool:
        return any(code_down(n, bitmap) for n in input_codes[action])

    def modifier_down(name: str, bitmap) -> bool:
        return any(code_down(n, bitmap) for n in modifier_codes[name])

    # XWayland ignores pointer warps unless it can lock the Wayland pointer, which it does only
    # while the cursor is hidden (XFixes) and the pointer is confined to the window by the grab.
    # Without this the pointer drifts to the screen edge in Steam Deck Desktop and Gaming Mode.
    # XFixes hiding is per client, so the cursor comes back by itself if the helper dies.
    can_hide_cursor = d.has_extension("XFIXES")
    if can_hide_cursor:
        d.xfixes_query_version()
    hidden_cursor_window = None

    def set_cursor_hidden(win) -> None:
        """Hide the cursor over win while mouse look is on; None shows it again."""
        nonlocal hidden_cursor_window
        if hidden_cursor_window is not None:
            try:
                hidden_cursor_window.xfixes_show_cursor()
            except Exception:  # the window may already be gone
                pass
            hidden_cursor_window = None
        if win is not None and can_hide_cursor:
            try:
                win.xfixes_hide_cursor()
                hidden_cursor_window = win
            except Exception:
                pass

    def stop_capture() -> None:
        nonlocal enabled, retry_until
        retry_until = 0.0
        release()
        mouse_down.clear()
        if enabled:
            enabled = False
            set_cursor_hidden(None)
            d.ungrab_pointer(X.CurrentTime)
            d.sync()
            # Drop button events still queued from the grab, so they can't count at the next capture.
            while d.pending_events():
                d.next_event()

    launcher = start_launcher(ctx)
    print(f"X11 backend active. Focus the game and use {describe_bindings(settings.bindings)}. "
          "Ctrl+C here exits.", flush=True)
    if settings.block_real_keys != "off":
        print(block_message(settings.block_real_keys), flush=True)
    if is_steamos():
        print(STEAM_DECK_TOGGLE_HINT, flush=True)
    # Ctrl+C sets a flag instead of interrupting an X request halfway, which would leave the
    # connection unusable for the cleanup below (releasing keys, grabs and the pointer).
    stop_requested = threading.Event()
    stop_signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)  # Ctrl+C, kill, closing the terminal
    previous_handlers = {sig: signal.signal(sig, lambda *_: stop_requested.set()) for sig in stop_signals}
    try:
        while not stop_requested.is_set():
            if ctx.exited.is_set():
                print("Wine/Proton prefix closed. Exiting helper.", flush=True)
                break
            if launcher is not None:
                launcher.poll()
            now = time.monotonic()
            if now >= next_pid_scan:
                next_pid_scan = now + 1.0
                game_pids = find_game_pids(ctx.matcher)
                if game_pids:
                    game_seen = True
                elif game_seen:
                    game_seen = False
                    if enabled or retry_until:
                        stop_capture()
                        print("Game exited. Mouse look: False", flush=True)
            w = focused_game_window(d, game_pids, settings.title)
            if w and gamescope and not first_input_at:
                first_input_at = now + GAMESCOPE_FIRST_INPUT_DELAY  # the game window is ready first
            bitmap = d.query_keymap()
            f8_down = action_key_down("capture", bitmap)
            f8_pressed = f8.update(f8_down, now)
            f9_pressed = f9.update(action_key_down("scroll_mode", bitmap), now)
            if w and f9_pressed:
                if modifier_down("Shift", bitmap) or modifier_down("Control", bitmap):
                    scroll_step = adjust_scroll_step(scroll_step, faster=modifier_down("Shift", bitmap))
                    save_scroll_step(scroll_step)
                else:
                    scroll_zoom = not scroll_zoom
                    rem[1] = 0.0
                    key("i", False)
                    key("k", False)
                    print(f"Scroll zoom (I/K on wheel): {scroll_zoom}", flush=True)
                    if scroll_zoom and not enabled:
                        print("Note: the scroll wheel is only read while mouse look is on; "
                              "turn mouse look on too.", flush=True)
            if not w and (f8_pressed or f9_pressed):
                # Diagnostic for last-run.log: the key arrived, but no game window had focus.
                action = "capture" if f8_pressed else "scroll_mode"
                what = "mouse look" if f8_pressed else "scroll zoom"
                state = (f"game running (PIDs: {sorted(game_pids)}) but its window doesn't have focus"
                         if game_pids else "the game isn't running yet")
                print(f"Ignored {'/'.join(settings.bindings.get(action, [])) or action} ({what}): {state}.",
                      flush=True)
            if not w:
                if enabled:
                    print("Mouse look: False (game window lost focus)", flush=True)
                stop_capture()
            elif f8_pressed:
                if enabled or retry_until:
                    stop_capture()
                    print("Mouse look: False", flush=True)
                else:
                    retry_until = now + 3.0
                    next_retry = now
            if w and retry_until and now >= next_retry and f8.armed and not f8_down:
                result = w.grab_pointer(
                    False,
                    X.PointerMotionMask | X.ButtonPressMask | X.ButtonReleaseMask,
                    X.GrabModeAsync,
                    X.GrabModeAsync,
                    w,
                    X.NONE,
                    X.CurrentTime,
                )
                if result == X.GrabSuccess:
                    retry_until = 0.0
                    enabled = True
                    g = w.get_geometry()
                    cx = g.width // 2
                    cy = g.height // 2
                    set_cursor_hidden(w)
                    w.warp_pointer(cx, cy)
                    d.sync()
                    px, py, last_warp = cx, cy, now
                    rem = [0.0, 0.0]
                    print("Mouse look: True", flush=True)
                elif result in (X.AlreadyGrabbed, X.GrabFrozen) and now < retry_until:
                    next_retry = now + 0.1
                else:
                    retry_until = 0.0
                    print("Pointer grab failed:", result, flush=True)
                    print("Mouse look: False", flush=True)
                    print("Hint: another program may be holding the mouse (a screenshot tool, an open menu, "
                          "or a drag). Close it and press the capture key again.", flush=True)
            if retry_until and now >= retry_until:
                retry_until = 0.0
                print("Mouse look: False (capture timed out)", flush=True)

            mode = settings.block_real_keys
            if mode != "off":
                set_block(w if w and (mode == "always" or (mode == "mouselook" and enabled)) else None)
            while d.pending_events():
                event = d.next_event()
                if event.type == X.KeyPress:
                    # A blocked real key press: end the grab it started at once, so the helper's
                    # own key presses keep reaching the game while the real key is held.
                    d.ungrab_keyboard(X.CurrentTime)
                    continue
                if not (enabled and w) or event.type not in (X.ButtonPress, X.ButtonRelease):
                    continue
                if event.detail in (4, 5):  # scroll wheel up/down
                    if not wheel_seen:
                        wheel_seen = True
                        print("Scroll wheel input received.", flush=True)
                    if scroll_zoom and event.type == X.ButtonPress:
                        direction = -1 if (event.detail == 4) ^ settings.invert_y else 1
                        hold = scroll_notch_hold(settings.sensitivity, scroll_step)
                        rem[1] = clamp(rem[1] + direction * hold, SCROLL_MAX_HOLD)
                    continue
                if event.type == X.ButtonPress:
                    mouse_down.add(event.detail)
                else:
                    mouse_down.discard(event.detail)
            if enabled and w:
                pointer = w.query_pointer()
                dx = pointer.win_x - px
                dy = pointer.win_y - py
                px, py = pointer.win_x, pointer.win_y
                off_x, off_y = px - cx, py - cy
                if (off_x or off_y) and (not gamescope or now - last_warp >= GAMESCOPE_WARP_INTERVAL
                                         or max(abs(off_x), abs(off_y)) > GAMESCOPE_WARP_MARGIN):
                    w.warp_pointer(cx, cy)
                    d.sync()
                    px, py, last_warp = cx, cy, now
                rem[0] = clamp(rem[0] + dx * settings.sensitivity * 0.003)
                if not scroll_zoom:
                    rem[1] = clamp(rem[1] + dy * settings.sensitivity * 0.003 * y_sign)
                now = time.monotonic()
                elapsed = min(0.1, now - last_tick)
                last_tick = now
                for index, neg, pos in [(0, "j", "l"), (1, "i", "k")]:
                    rem[index], active, tap_down = taps[index].step(rem[index], neg, pos, now)
                    key(neg, active == neg and tap_down)
                    key(pos, active == pos and tap_down)
                    v = rem[index]
                    rem[index] = max(0, v - elapsed) if v > 0 else min(0, v + elapsed)
            if w:
                # Face buttons: bound keys work whenever the game has focus (as Tab and Space
                # always did); bound mouse buttons only during capture.
                for action, info in ACTIONS.items():
                    if info.output is not None:
                        key(info.output, action_key_down(action, bitmap)
                            or (enabled and bool(mouse_down & input_buttons[action])))
            time.sleep(0.01)
    except KeyboardInterrupt:
        pass
    finally:
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)
        release()
        set_block(None)
        set_cursor_hidden(None)
        d.ungrab_pointer(X.CurrentTime)
        d.sync()
        d.close()
        if stop_requested.is_set():
            print("Stop requested (Ctrl+C, or Steam's Exit game). Keys and pointer released.", flush=True)


# --- Wayland (evdev worker) backend ---

# Worker messages that get a one-time hint, with what usually fixes them.
WORKER_HINTS = (
    ("(missing keyboard or mouse)",
     "the worker found no separate keyboard or relative mouse. Check that both are plugged in; a device "
     "that reports keyboard and mouse on one node isn't used as the keyboard."),
    ("(mouse grab failed)",
     "another program has exclusive use of the mouse (for example a remapper such as input-remapper "
     "or a running game streaming tool). Close it and press the capture key again."),
    ("(game window not focused)",
     "click the game window first; the launcher window doesn't count."),
)


def ensure_wayland_worker_installed(interactive: bool) -> None:
    """Offer to run the installer next to this script when the worker is missing."""
    if is_file(WORKER_PATH):
        return
    helper = companion_path().parent / WORKER_SCRIPT_NAME
    if not is_file(helper):
        fail(f"Wayland input worker not installed and {WORKER_SCRIPT_NAME} was not found next to "
             f"{companion_path().name}. Run: sudo sh {WORKER_SCRIPT_NAME} --install")
    if not interactive:
        fail(f"Wayland input worker not installed. Run: sudo sh {shlex.quote(str(helper))} --install")

    print(f"\nWayland input worker is not installed ({WORKER_PATH}).", flush=True)
    print(f"Found installer: {helper}", flush=True)
    options = [
        "Install Wayland worker now (password required at each launch)",
        "Install Wayland worker with scoped passwordless sudoers rule (asks you to confirm)",
        "Cancel and exit",
    ]
    choice = prompt_choice("Choose an option:", options)
    if choice == 2:
        fail("Wayland worker installation cancelled.")
    status = run_worker_script(helper, "--install" if choice == 0 else "--install-passwordless")
    if status != 0 or not is_file(WORKER_PATH):
        fail(f"Wayland worker installation failed (exit code {status}).")


def installed_worker_version() -> str | None:
    try:
        text = WORKER_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r"^WORKER_VERSION = '([^']+)'", text, re.MULTILINE)
    return match.group(1) if match else None


def check_worker_version(interactive: bool) -> bool:
    """Offer a reinstall when the installed worker is older or newer than this companion expects.

    Returns True when the installed worker matches this companion.
    """
    installed = installed_worker_version()
    if installed == WORKER_VERSION:
        return True
    found = f"version {installed}" if installed else "an older version"
    print(f"The installed Wayland worker is {found}; this companion expects version {WORKER_VERSION}. "
          "Camera taps, scroll speed keys and key bindings need the matching worker.", flush=True)
    script = companion_path().parent / WORKER_SCRIPT_NAME
    if not interactive or not is_file(script):
        print("Run: python3 refragmented-linux.py --reinstall-worker", flush=True)
        return False
    if ask_yes_no(f"Reinstall the worker now with sudo sh {script} --reinstall? [Y/n]: ", default=True):
        status = run_worker_script(script, "--reinstall")
        if status != 0:
            warn(f"{WORKER_SCRIPT_NAME} --reinstall exited with status {status}; continuing with the installed worker.")
            return False
        return installed_worker_version() == WORKER_VERSION
    return False


def run_evdev(ctx: GameContext, settings: Settings, interactive: bool) -> None:
    if os.geteuid() == 0:
        fail("Run the companion as your normal desktop user, not root.")
    if is_steamos():
        fail("The Wayland input worker is not supported on SteamOS (its system files are read-only and get "
             "replaced by updates). Use --backend x11 (or auto): games run in XWayland on the Steam Deck.")
    sudo = shutil.which("sudo")
    if not sudo:
        fail("sudo is required to authorize and install the Wayland input worker.")
    ensure_wayland_worker_installed(interactive)
    worker_current = check_worker_version(interactive)
    if not worker_current and changed_bindings(settings.bindings):
        warn("the installed worker is too old for custom key bindings; using the default bindings until it is reinstalled.")
        settings = dataclasses.replace(settings, bindings=dict(DEFAULT_BINDINGS))
    if not worker_current and settings.block_real_keys != "off":
        warn("the installed worker is too old for --block-real-keys; real key presses are not blocked "
             "until it is reinstalled.")
        settings = dataclasses.replace(settings, block_real_keys="off")

    # The game runs under XWayland, so focus is checked through the X11 protocol.
    x11_disp = None
    if os.environ.get("DISPLAY"):
        _, _, display, _ = import_xlib()
        try:
            x11_disp = open_display(display)
        except Exception:
            x11_disp = None
    if x11_disp is None:
        fail("Cannot verify game window focus on Wayland: no XWayland display. "
             "Install python3-xlib and run from your desktop session.")

    args = worker_args(settings)
    passwordless = can_run_worker_passwordless(sudo)
    command = [sudo, "-n" if passwordless else "-k", "-u", WORKER_ACCOUNT, "-H", "--", *args]
    if passwordless:
        print("Starting the isolated Wayland input worker via scoped passwordless rule. "
              "Wine/Proton will run as your normal user.", flush=True)
    else:
        print("Authorizing the isolated Wayland input worker (password required). "
              "Wine/Proton will run as your normal user.", flush=True)
    try:
        worker = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    except OSError as exc:
        x11_disp.close()
        fail(f"Unable to start the Wayland input worker: {exc}")

    assert worker.stdin is not None and worker.stdout is not None

    hinted: set[str] = set()

    def drain_worker() -> None:
        try:
            for line in iter(worker.stdout.readline, b""):
                text = line.decode(errors="replace").rstrip()
                if text.startswith(WORKER_SCROLL_STEP_PREFIX):
                    try:
                        step = float(text[len(WORKER_SCROLL_STEP_PREFIX):])
                    except ValueError:
                        continue
                    if math.isfinite(step) and MIN_SCROLL_STEP <= step <= MAX_SCROLL_STEP:
                        save_scroll_step(step)
                    continue
                print(text, flush=True)
                for pattern, hint in WORKER_HINTS:
                    if pattern in text and pattern not in hinted:
                        hinted.add(pattern)
                        print(f"Hint: {hint}", flush=True)
        except (OSError, ValueError):
            pass

    def send(message: bytes) -> bool:
        try:
            os.write(worker.stdin.fileno(), message)
            return True
        except (OSError, ValueError):
            return False

    try:
        for line in iter(worker.stdout.readline, b""):
            if line.rstrip(b"\r\n") == b"REFRAGMENTED_INPUT_READY":
                break
            print(line.decode(errors="replace").rstrip(), flush=True)
        else:
            fail("Wayland input worker did not initialize. Check the messages above: 'a password is "
                 "required' or 'not allowed' means sudo refused (run --reinstall-worker), and "
                 "'No module named evdev' means python3-evdev is missing.")
        threading.Thread(target=drain_worker, daemon=True).start()
        os.set_blocking(worker.stdin.fileno(), False)
        if not send(b"FOCUS:0\n"):
            fail("Wayland input worker exited during startup.")
        launcher = start_launcher(ctx)
        print(f"Wayland backend active. Focus the game and use {describe_bindings(settings.bindings)}.",
              flush=True)
        if settings.block_real_keys != "off":
            print(block_message(settings.block_real_keys), flush=True)
        next_pid_scan = 0.0
        game_pids: set[int] = set()
        last_state: tuple[bool, frozenset[int]] | None = None
        while True:
            if ctx.exited.is_set():
                print("Wine/Proton prefix closed. Exiting helper.", flush=True)
                break
            if worker.poll() is not None:
                fail("Wayland input worker stopped. The game has not been terminated.")
            if launcher is not None:
                launcher.poll()
            now = time.monotonic()
            if now >= next_pid_scan:
                next_pid_scan = now + 1.0
                game_pids = find_game_pids(ctx.matcher)
            focused = bool(game_pids) and active_game_window(x11_disp, game_pids, settings.title)
            state = (focused, frozenset(game_pids))
            if state != last_state:
                if game_pids:
                    print(f"Game window focused: {focused} (PIDs: {sorted(game_pids)})", flush=True)
                else:
                    print(f"Waiting for the game ({' or '.join(GAME_EXES)}) to start; mouse look is available once "
                          "its window has focus.", flush=True)
                last_state = state
            # Doubles as the heartbeat: the worker releases everything after 10 s of silence.
            if not send(b"FOCUS:1\n" if focused else b"FOCUS:0\n"):
                fail("Lost connection to the Wayland input worker.")
            ctx.exited.wait(0.05)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            x11_disp.close()
        except Exception:
            pass
        send(b"FOCUS:0\n")
        try:
            worker.stdin.close()
        except OSError:
            pass
        try:
            worker.wait(timeout=12)
        except subprocess.TimeoutExpired:
            try:
                worker.terminate()
                worker.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                warn("worker did not exit promptly; its input lease expires without heartbeats.")
        finally:
            worker.stdout.close()


# --- Command line ---


def positive_float(upper: float):
    def parse(text: str) -> float:
        try:
            value = float(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
        if not math.isfinite(value) or value <= 0 or value > upper:
            raise argparse.ArgumentTypeError(f"must be greater than 0 and at most {upper:g}")
        return value

    return parse


HELP_DESCRIPTION = """\
Companion for .hack//Re-Fragment on Linux: sets up and starts the game under Wine,
Proton or Proton-GE, and adds mouse look and mouse buttons. Uses X11 directly, or
an installed input worker on Wayland (wayland-worker.sh). On a Steam Deck
(SteamOS, Desktop or Gaming Mode) it always uses X11 through XWayland: no root.

With no options it finds your runner and prefix (asking if there are several),
offers to save them, checks the installation, starts the launcher, and runs the
input helper until the game's prefix closes.

Settings are remembered: the controls, runner and prefix options you give
(--sensitivity, --block-real-keys, --wine-prefix, ...) are saved to config.json
when the helper exits, and used on later runs until you give a new value. Launch
options (--no-launch, --check-only, --no-auto-exit, --non-interactive) are never
saved. --clear-defaults forgets the saved settings; --cleanup removes everything.

In game (defaults; see --show-bindings and --bind to change them):
  F8                  mouse look on/off (mouse moves the camera through I/J/K/L)
  F9                  scroll zoom on/off (scroll wheel moves I/K)
  Shift+F9 / Ctrl+F9  scroll faster / slower (saved)
  left / right / middle mouse button   Circle (X) / Cross (Z) / Square (F)
  Tab / Space         Triangle (M) / Cross (Z)
"""

HELP_EPILOG = """\
examples:
  %(prog)s                                        first run: detect, offer to save, launch
  %(prog)s --runner proton --save-defaults        use (and remember) a Proton build
  %(prog)s --wine-prefix ~/.proton-refragmented --check-only
  %(prog)s --sensitivity 1.5 --scroll-zoom --scroll-step 1.25
  %(prog)s --block-real-keys mouselook            remembered for the next runs too
  %(prog)s --bind triangle=q,mouse_back           Triangle on Q and the back side button
  %(prog)s --reset-bindings                       all controls back to the defaults
  %(prog)s --create-shortcuts --desktop-icon      menu entry, desktop icon, Steam shortcut
  %(prog)s --no-launch --backend x11              helper only, game started some other way
  %(prog)s --install-xlib                         Steam Deck / no root: python-xlib for your user

files:
  ~/.config/refragmented-linux/config.json        saved defaults and key bindings
  ~/.local/share/refragmented-linux/              launcher wrapper used by shortcuts,
                                                  last-run.log (output when started without a
                                                  terminal) and python-libs (--install-xlib)

exit status: 0 on success, 1 if the installation check fails, 2 on errors,
130 when cancelled with Ctrl+C. The README's Troubleshooting section explains
the messages you may see from the helper, Wine, and Proton.
"""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=HELP_DESCRIPTION, epilog=HELP_EPILOG,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    controls = p.add_argument_group(
        "controls", "How the mouse and keys behave in game. Each one is remembered for later runs.")
    controls.add_argument("--sensitivity", type=positive_float(MAX_SENSITIVITY), default=None, metavar="FLOAT",
                          help=f"Mouse-look sensitivity, above 0 and at most {MAX_SENSITIVITY:g} "
                               f"(default {DEFAULT_SENSITIVITY:g})")
    controls.add_argument("--invert-y", action=argparse.BooleanOptionalAction, default=None,
                          help="Invert vertical camera movement and the scroll wheel direction")
    controls.add_argument("--scroll-zoom", action=argparse.BooleanOptionalAction, default=None,
                          help="Start with I/K on the scroll wheel instead of vertical mouse movement "
                               "(F9 switches in game)")
    controls.add_argument("--scroll-step", type=positive_float(MAX_SCROLL_STEP), default=None, metavar="FLOAT",
                          help="Scroll speed relative to the mouse: 1.0 matches it, 2.0 is twice as fast, "
                               f"at most {MAX_SCROLL_STEP:g} (default {DEFAULT_SCROLL_STEP:g}). "
                               "Shift+F9 / Ctrl+F9 change it in game")
    controls.add_argument("--block-real-keys", choices=BLOCK_MODES, default=None,
                          help="Stop your real I/J/K/L/X/Z/F/M presses from reaching the game; the helper's "
                               "own presses still work. mouselook: only while mouse look is on (chat still "
                               "works with it off); always: whenever the game has focus (default off)")
    controls.add_argument("--title", default=None, metavar="TEXT",
                          help=f"Also treat windows whose title contains TEXT as the game. Normally not "
                               f"needed: the window is found from {' or '.join(GAME_EXES)}")
    controls.add_argument("--backend", choices=("auto", "x11", "evdev"), default=None,
                          help="Input backend: auto follows your session (default), x11 uses X11/XTEST, "
                               "evdev uses the Wayland input worker. auto is x11 on SteamOS and in gamescope")

    game = p.add_argument_group(
        "runner and prefix",
        "Which Wine or Proton build runs the game, and where it is installed. Each one is remembered for later runs.")
    game.add_argument("--runner", default=None, metavar="SPEC",
                      help="auto, wine, proton, a name from --list-runners (e.g. GE-Proton9-27), or a path "
                           "to a wine binary, proton script or runner folder. wine/proton prefer your saved "
                           "build of that kind")
    game.add_argument("--proton-path", type=Path, default=None, metavar="PATH",
                      help="A Proton or Proton-GE build folder or its proton script (not with --runner)")
    game.add_argument("--steam-path", type=Path, default=None, metavar="PATH",
                      help="Steam client folder, if Steam isn't in a standard location")
    game.add_argument("--wine-prefix", type=Path, default=None, metavar="PATH",
                      help="Wine prefix, or Proton compatdata folder (or its pfx folder)")
    game.add_argument("--install-dir", type=Path, default=None, metavar="PATH",
                      help="Game folder inside the prefix's drive_c (default drive_c/Games/Re-Fragmented)")
    game.add_argument("--list-runners", action="store_true",
                      help="List every detected Wine, Proton, Lutris, Bottles and Heroic runner, then exit")

    defaults = p.add_argument_group(
        "saved defaults", f"Stored in {CONFIG_PATH}.")
    defaults.add_argument("--save-defaults", "--save-config", dest="save_defaults", action="store_true",
                          help="Save everything now, including detected values you didn't type "
                               "(runner, prefix, backend, controls), then continue")
    defaults.add_argument("--show-defaults", action="store_true", help="Print the saved defaults and exit")
    defaults.add_argument("--clear-defaults", action="store_true",
                          help="Forget the saved defaults (key bindings are kept) and exit")

    keys_group = p.add_argument_group(
        "key bindings",
        "Move the helper's controls to other keys or mouse buttons. Actions: capture (mouse look), "
        "scroll_mode, circle, cross, square, triangle. Keys the game uses can't be bound.")
    keys_group.add_argument("--bind", action="append", metavar="ACTION=INPUT[,INPUT...]",
                            help="Set the inputs for one action, save, and exit. Repeatable; 'none' unbinds "
                                 "a face button. Example: --bind triangle=q,mouse_back")
    keys_group.add_argument("--reset-bindings", nargs="*", metavar="ACTION", default=None,
                            help="Put the named actions, or all of them, back to the defaults, then exit")
    keys_group.add_argument("--show-bindings", action="store_true",
                            help="Show the bindings, blocked keys and every available input, then exit")

    run = p.add_argument_group("launch", "What happens on this run only; these are never saved.")
    run.add_argument("--non-interactive", action="store_true",
                     help="Never prompt: pick the first detected runner/prefix and skip the save prompt")
    run.add_argument("--no-launch", action="store_true",
                     help="Don't start the launcher; only run the input helper (skips the installation check)")
    run.add_argument("--check-only", action="store_true",
                     help="Check the installation and runner, print setup commands if needed, then exit")
    run.add_argument("--no-auto-exit", action="store_true",
                     help="Keep the helper running after the game's Wine/Proton prefix closes")

    tools = p.add_argument_group("shortcuts and maintenance", "Each of these does its job and exits.")
    tools.add_argument("--create-shortcuts", action="store_true",
                       help="Create an application menu entry, a launcher wrapper and a Steam non-Steam game "
                            "shortcut. Launch options given with it are built into the wrapper")
    tools.add_argument("--desktop-icon", action="store_true",
                       help="With --create-shortcuts, also put an icon in ~/Desktop")
    tools.add_argument("--remove-shortcuts", action="store_true",
                       help="Remove the menu entries, launcher wrapper and Steam shortcut")
    tools.add_argument("--reinstall-worker", action="store_true",
                       help=f"Reinstall the Wayland input worker (runs 'sudo sh {WORKER_SCRIPT_NAME} --reinstall')")
    tools.add_argument("--install-xlib", action="store_true",
                       help="Install python-xlib for your user only, without root (for SteamOS or systems "
                            "without the package); downloads it from PyPI")
    tools.add_argument("--cleanup", action="store_true",
                       help="After confirmation, uninstall the worker and remove config.json and all shortcuts. "
                            "Your prefix and game files are kept")
    return p


def select_prefix(
    args: argparse.Namespace, saved: dict, settings: Settings, interactive: bool
) -> tuple[Path, str | None]:
    """The prefix to use and its guessed kind (wine, proton, or None)."""
    if args.wine_prefix is not None:
        path = args.wine_prefix.expanduser().absolute()
        return path, prefix_kind(path)
    if saved.get("wine_prefix"):
        path = Path(saved["wine_prefix"])
        return path, prefix_kind(path)
    found = discover_prefixes(settings.steam_path)
    wanted = "proton" if args.proton_path is not None else (args.runner or "").lower()
    if wanted in ("wine", "proton"):
        found = [c for c in found if c.kind in (wanted, None)]
    if found:
        chosen = found[choose("Multiple game prefixes detected:", [c.label() for c in found], interactive)]
        return chosen.path, chosen.kind
    default = ".proton-refragmented" if wanted == "proton" else ".wine-refragmented"
    return Path.home() / default, None


def saved_runner_of_kind(saved: dict, kind: str) -> Path | None:
    """The saved runner executable or Proton build if it is of this kind and still exists."""
    candidates: list[Path] = []
    runner = saved.get("runner")
    if runner and runner.lower() not in ("auto", "wine", "proton"):
        candidates.append(Path(runner))
    if kind == "proton" and saved.get("proton_path"):
        candidates.append(Path(saved["proton_path"]))
    for path in candidates:
        resolved = path / "proton" if is_dir(path) else path
        if is_file(resolved) and ("proton" if resolved.name == "proton" else "wine") == kind:
            return resolved
    return None


def select_runner(
    args: argparse.Namespace,
    saved: dict,
    settings: Settings,
    prefix_kind_hint: str | None,
    interactive: bool,
) -> Runner | None:
    def from_proton_path(path: Path) -> Runner:
        runner = runner_from_path(path, settings.steam_path)
        if runner.kind != "proton":
            fail(f"--proton-path must point at a Proton build or its proton script: {path}")
        return runner

    if args.proton_path is not None:
        return from_proton_path(args.proton_path)
    discovered = discover_runners(settings.steam_path)
    if args.runner is not None:
        kind = args.runner.strip().lower()
        if kind in ("wine", "proton"):
            # Prefer the saved build of that kind (for example your chosen Proton-GE) over a menu.
            saved_build = saved_runner_of_kind(saved, kind)
            if saved_build is not None:
                return runner_from_path(saved_build, settings.steam_path)
        return resolve_runner(args.runner, discovered, interactive, settings.steam_path)

    saved_runner = saved.get("runner")
    if saved_runner and saved_runner.lower() in ("auto", "wine", "proton"):
        # Saved by the earlier scroll-zoom release: a runner kind plus an optional proton_path.
        if saved_runner.lower() == "proton" and saved.get("proton_path"):
            if is_dir(Path(saved["proton_path"])) or is_file(Path(saved["proton_path"])):
                return from_proton_path(Path(saved["proton_path"]))
            warn(f"saved Proton build {saved['proton_path']} no longer exists; detecting runners again.")
        return resolve_runner(saved_runner, discovered, interactive, settings.steam_path)
    if saved_runner:
        if is_file(Path(saved_runner)):
            return resolve_runner(saved_runner, discovered, interactive, settings.steam_path)
        warn(f"saved runner {saved.get('runner_name', saved_runner)} ({saved_runner}) no longer exists; "
             "detecting runners again. Use --save-defaults to update your defaults.")

    if prefix_kind_hint and any(r.kind == prefix_kind_hint for r in discovered):
        return resolve_runner(prefix_kind_hint, discovered, interactive, settings.steam_path)
    return resolve_runner("auto", discovered, interactive, settings.steam_path)


def with_steam_root(runner: Runner | None, steam_path: Path | None) -> Runner | None:
    if runner and runner.kind == "proton" and steam_path:
        return dataclasses.replace(runner, steam_root=steam_path)
    return runner


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    exclusive = [f for f in ("cleanup", "remove_shortcuts", "create_shortcuts", "reinstall_worker",
                             "show_defaults", "clear_defaults", "list_runners", "bind", "install_xlib",
                             "reset_bindings", "show_bindings") if getattr(args, f) not in (None, False)]
    if len(exclusive) > 1:
        parser.error("choose only one of: " + ", ".join("--" + f.replace("_", "-") for f in exclusive))
    if args.runner is not None and args.proton_path is not None:
        parser.error("--runner and --proton-path cannot be combined")

    if args.cleanup:
        handle_cleanup(args.non_interactive, args.steam_path)
        return 0
    if args.remove_shortcuts:
        handle_remove_shortcuts(args.steam_path)
        return 0
    if args.create_shortcuts:
        handle_create_shortcuts(args)
        return 0
    if args.reinstall_worker:
        handle_reinstall_worker()
        return 0
    if args.install_xlib:
        handle_install_xlib()
        return 0
    if args.show_defaults:
        handle_show_defaults()
        return 0
    if args.bind:
        handle_bind(args.bind)
        return 0
    if args.reset_bindings is not None:
        handle_reset_bindings(args.reset_bindings)
        return 0
    if args.show_bindings:
        handle_show_bindings()
        return 0
    if args.clear_defaults:
        handle_clear_defaults()
        return 0

    saved = load_saved_config()
    # Saved key bindings alone don't count: the first-run save prompt is about runner and prefix.
    config_existed = "wine_prefix" in saved
    settings = merge_settings(args, saved)

    if args.list_runners:
        runners = discover_runners(settings.steam_path)
        if not runners:
            print("No Wine or Proton runners detected.")
        else:
            print("Detected runners:")
            for r in runners:
                print(f"  - {r.name} [{r.kind}]: {r.executable}")
        return 0

    interactive = sys.stdin.isatty() and sys.stdout.isatty() and not args.non_interactive
    if config_existed and not args.save_defaults:
        print(f"Using saved configuration from {CONFIG_PATH} (pass --clear-defaults to reset).", flush=True)
    raw_prefix, kind_hint = select_prefix(args, saved, settings, interactive)
    runner = with_steam_root(select_runner(args, saved, settings, kind_hint, interactive), settings.steam_path)
    prefix, compat_data_dir = normalize_prefix(raw_prefix, runner)
    install = settings.install_dir or (prefix / GAME_SUBDIR)

    if args.save_defaults:
        save_config(config_payload(settings, runner, prefix))
        print(f"Saved default configuration to {CONFIG_PATH}", flush=True)
    elif not config_existed and interactive:
        print("\nResolved configuration:", flush=True)
        print(f"  Runner: {runner.name if runner else 'None'} ({runner.executable if runner else 'N/A'})")
        print(f"  Prefix: {prefix}")
        print(f"  Backend: {settings.backend}, sensitivity {settings.sensitivity:g}, "
              f"scroll zoom {'on' if settings.scroll_zoom else 'off'}")
        if ask_yes_no("Save this configuration as your default for future launches? [Y/n]: ", default=True):
            save_config(config_payload(settings, runner, prefix))
            print(f"Saved default configuration to {CONFIG_PATH}", flush=True)

    if not args.no_launch or args.check_only:
        print(f"Checking installation: {install}", flush=True)
        problems = check_installation(prefix, install)
        if problems:
            for problem in problems[:15]:
                print(f"  ERROR: {problem}", file=sys.stderr)
            if len(problems) > 15:
                print(f"  ... plus {len(problems) - 15} more.", file=sys.stderr)
            setup_help(runner, prefix, compat_data_dir, install)
            return 1
        print("Installation check passed.", flush=True)
        if runner is None or not is_file(runner.executable):
            fail("No Wine or Proton runner found. Install Wine or Proton, or pass --runner.")
        print(f"Using runner: {runner.name} ({runner.executable})", flush=True)
        for hint in runner_hints(runner) + renderer_hints(install, runner.kind):
            print(f"Hint: {hint}", flush=True)
        if args.check_only:
            return 0

    ctx = GameContext(
        runner=runner,
        prefix=prefix,
        compat_data_dir=compat_data_dir,
        install=install,
        launch=not args.no_launch,
        auto_exit=not args.no_auto_exit,
        matcher=PrefixMatcher.for_prefix(prefix, compat_data_dir, install),
    )
    session_type = detect_session()
    remembered = remembered_settings(args, settings, runner, prefix)

    def stop_like_ctrl_c(*_args) -> None:
        raise KeyboardInterrupt

    # Closing the terminal or 'kill' stops the helper like Ctrl+C: input is released and the
    # settings are remembered.
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop_like_ctrl_c)
    try:
        if resolve_backend(settings.backend) == "evdev":
            run_evdev(ctx, settings, interactive)
        else:
            run_x11(ctx, settings, session_type)
    except ToolError:
        if remembered:
            print("Command-line settings were not remembered because of the error below.", file=sys.stderr)
        raise
    remember_settings(remembered)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ToolError as exc:
        print(f"error: {exc}", file=sys.stderr, flush=True)
        sys.exit(2)
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr, flush=True)
        sys.exit(130)
