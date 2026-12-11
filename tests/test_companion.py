#!/usr/bin/env python3
"""Unit and command-line tests for refragmented-linux.py.

Covers argument parsing, saved defaults (config.json), scroll speed, camera key taps, runner
and prefix discovery, worker version checks, installation checks, process matching, the
Steam shortcuts.vdf reader/writer, the launcher wrapper and .desktop entry, key bindings,
--block-real-keys settings, and end-to-end runs of the CLI (create/remove shortcuts,
--bind, --clear-defaults, ...). Nothing here needs a display, Wine, Steam or root.

Everything runs inside a throwaway home folder: if HOME is not already a temporary folder,
the script makes one and restarts itself there, so your real configuration, shortcuts and
Steam files are never touched. Fake Steam, Proton and Wine folders are created inside it.
"""
import argparse, dataclasses, importlib.util, io, json, os, shutil, subprocess, sys, tempfile, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                             epilog="Output: one PASS/FAIL line per check, then the failure count. "
                                    "Exit status 0 when everything passes, 1 otherwise.\n\n"
                                    "example:\n  python3 tests/test_companion.py")
ap.add_argument("script", nargs="?", default=str(HERE.parent / "refragmented-linux.py"),
                help="path to refragmented-linux.py (default: the one next to the tests folder)")
ARGS = ap.parse_args()

# Never touch the real user's files: everything lives under a throwaway HOME.
if not str(Path.home()).startswith(tempfile.gettempdir()):
    env = dict(os.environ, HOME=tempfile.mkdtemp(prefix="rf-test-home-"))
    os.execve(sys.executable, [sys.executable, "-I", str(Path(__file__).resolve()), ARGS.script], env)
os.environ["XDG_CONFIG_HOME"] = str(Path.home() / ".config")
os.environ["XDG_DATA_HOME"] = str(Path.home() / ".local/share")

SCRIPT = Path(ARGS.script).resolve()
spec = importlib.util.spec_from_file_location("rf", SCRIPT)
rf = importlib.util.module_from_spec(spec)
sys.modules["rf"] = rf
spec.loader.exec_module(rf)
HOME = Path.home()
failures = 0

def check(name, cond, detail=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures += 1

def raises(fn, exc=rf.ToolError):
    try:
        fn()
    except exc:
        return True
    except SystemExit:
        return exc is SystemExit
    return False

P = rf.build_parser()
# --- argument parsing ---
a = P.parse_args(["--sensitivity", "1.5", "--no-invert-y", "--scroll-zoom", "--scroll-step", "2", "--save-config"])
check("args: save-config alias", a.save_defaults and a.sensitivity == 1.5 and a.invert_y is False and a.scroll_zoom)
for bad in (["--sensitivity", "nan"], ["--sensitivity", "inf"], ["--sensitivity", "0"], ["--scroll-step", "-1"], ["--scroll-step", "11"]):
    check(f"args: rejects {bad}", raises(lambda: P.parse_args(bad), SystemExit))
check("args: runner+proton-path conflict", raises(lambda: rf.main(["--runner", "wine", "--proton-path", "/x"]), SystemExit))
check("args: exclusive actions", raises(lambda: rf.main(["--show-defaults", "--clear-defaults"]), SystemExit))

# --- config ---
cfgp = HOME / "cfg.json"
cfgp.write_text(json.dumps({"runner": "/x/wine", "sensitivity": "fast", "scroll_step": 99, "invert_y": 1, "backend": "evil", "wine_prefix": "/p"}))
c = rf.load_saved_config(cfgp)
check("config: drops bad types", c == {"runner": "/x/wine", "wine_prefix": "/p"}, c)
cfgp.write_text("{not json")
check("config: invalid json -> {}", rf.load_saved_config(cfgp) == {})
s = rf.merge_settings(P.parse_args([]), {"sensitivity": 2.0, "scroll_zoom": True, "backend": "x11"})
check("config: saved values used", s.sensitivity == 2.0 and s.scroll_zoom and s.backend == "x11" and s.scroll_step == 1.0)
s = rf.merge_settings(P.parse_args(["--no-scroll-zoom", "--sensitivity", "3"]), {"sensitivity": 2.0, "scroll_zoom": True})
check("config: flags override saved", s.sensitivity == 3 and not s.scroll_zoom)
rf.save_config({"a": 1, "b": None}, cfgp)
check("config: saved 0600, None dropped", oct(cfgp.stat().st_mode & 0o777) == "0o600" and json.loads(cfgp.read_text()) == {"version": 2, "a": 1})

# --- scroll speed ---
check("scroll: faster/slower steps", rf.adjust_scroll_step(1.0, True) == 1.25 and rf.adjust_scroll_step(1.0, False) == 0.8)
check("scroll: clamped", rf.adjust_scroll_step(9.5, True) == 10.0 and rf.adjust_scroll_step(0.11, False) == 0.1)
check("scroll: notch matches a quick mouse flick at default settings", abs(rf.scroll_notch_hold(1.0, 1.0) - 0.10) < 1e-9)
check("scroll: scales with sensitivity", rf.scroll_notch_hold(2.0, 1.5) == rf.scroll_notch_hold(1.0, 1.0) * 3)
cfgp.write_text(json.dumps({"wine_prefix": "/p", "custom_key": 7, "scroll_step": 1.0}))
check("scroll: saved into existing config", rf.update_saved_setting("scroll_step", 1.25, cfgp)
      and json.loads(cfgp.read_text()) == {"wine_prefix": "/p", "custom_key": 7, "scroll_step": 1.25, "version": 2})
newcfg = HOME / "new" / "config.json"
check("scroll: creates config when missing", rf.update_saved_setting("scroll_step", 2.0, newcfg)
      and json.loads(newcfg.read_text()) == {"version": 2, "scroll_step": 2.0}
      and oct(newcfg.stat().st_mode & 0o777) == "0o600")

# --- camera taps ---
t = rf.CameraTapper(); now = 0.0; trace = []
pending = 0.001 + 1e-6  # a tiny nudge right
for _ in range(20):
    pending, key_, down_ = t.step(pending, "j", "l", now)
    trace.append((round(now, 3), key_, down_)); pending = max(0.0, pending - 0.01); now += 0.01
downs = [x for x in trace if x[2]]
check("taps: tiny nudge still taps", downs and downs[0][1] == "l", trace)
# each down phase lasts the full CAMERA_TAP_HALF, even when movement stops mid-press
t = rf.CameraTapper(); _, k1, d1 = t.step(0.06, "j", "l", 0.0)
_, k2, d2 = t.step(0.0, "j", "l", 0.01)
_, k3, d3 = t.step(0.0, "j", "l", 0.031)
check("taps: press finishes before stopping", (k1, d1, k2, d2) == ("l", True, "l", True) and not d3)
t = rf.CameraTapper(); t.step(0.06, "j", "l", 0.0)
_, k4, d4 = t.step(-0.06, "j", "l", 0.01)
_, k5, d5 = t.step(-0.06, "j", "l", 0.031)
check("taps: reversal waits for the press, then switches", (k4, d4) == ("l", True) and (k5, d5) == ("j", True), [(k4,d4),(k5,d5)])
t = rf.CameraTapper(); pattern = []
p_ = 1.0
for i in range(12):
    p_, k_, d_ = t.step(p_, "j", "l", i * 0.01); pattern.append(d_)
check("taps: steady movement alternates 30 ms down / 30 ms up", pattern[:9] == [True]*3 + [False]*3 + [True]*3, pattern)

# --- runners ---
def mkexe(path, body="#!/bin/sh\nexit 0\n"):
    path.parent.mkdir(parents=True, exist_ok=True); path.write_text(body); path.chmod(0o755); return path
steam = HOME / ".local/share/Steam"
mkexe(steam / "steamapps/common/Proton 9.0/proton")
mkexe(steam / "compatibilitytools.d/GE-Proton9-27/proton")
mkexe(steam / "compatibilitytools.d/GE-Proton10-3/proton")
mkexe(HOME / ".local/share/lutris/runners/wine/wine-ge-8/bin/wine")
mkexe(HOME / ".local/share/bottles/runners/soda-7/bin/wine")
(HOME / ".local/share/lutris/runners/wine/unreadable").mkdir()
runners = rf.discover_runners()
names = [r.name for r in runners]
check("runners: discovered all", {"Proton 9.0", "GE-Proton9-27", "GE-Proton10-3", "Lutris (wine-ge-8)", "Bottles (soda-7)"} <= set(names), names)
r = rf.resolve_runner("proton", runners, interactive=False)
check("runners: proton picks newest GE first", r.name == "GE-Proton10-3", r.name)
check("runners: exact name", rf.resolve_runner("Proton 9.0", runners, False).name == "Proton 9.0")
check("runners: ambiguous partial errors", raises(lambda: rf.resolve_runner("ge-proton", runners, False)))
check("runners: unique partial ok", rf.resolve_runner("soda", runners, False).name == "Bottles (soda-7)")
check("saved proton preferred for --runner proton",
      rf.saved_runner_of_kind({"runner": "proton", "proton_path": str(steam / "compatibilitytools.d/GE-Proton9-27")}, "proton")
      == steam / "compatibilitytools.d/GE-Proton9-27/proton")
check("saved wine not used for --runner proton", rf.saved_runner_of_kind({"runner": str(steam / "compatibilitytools.d/GE-Proton9-27/proton")}, "wine") is None)
wv = HOME / "worker.py"; wv.write_text((SCRIPT.parent / "wayland-worker.sh").read_text())
orig_wp = rf.WORKER_PATH; rf.WORKER_PATH = wv
check("worker version matches wayland-worker.sh", rf.installed_worker_version() == rf.WORKER_VERSION, rf.installed_worker_version())
wv.write_text("no version here\n"); check("old worker has no version", rf.installed_worker_version() is None)
rf.WORKER_PATH = orig_wp
r = rf.resolve_runner(str(steam / "compatibilitytools.d/GE-Proton9-27"), runners, False)
check("runners: folder path -> proton", r.kind == "proton" and r.executable.name == "proton")
sysbin = HOME / "sysbin"; sysbin.mkdir(exist_ok=True)
real_wine = mkexe(sysbin / "wine-stable"); (sysbin / "wine").unlink(missing_ok=True); (sysbin / "wine").symlink_to(real_wine)
saved_path = os.environ["PATH"]; os.environ["PATH"] = f"{sysbin}:{saved_path}"
check("runners: saved system wine path keeps its name", rf.runner_from_path(real_wine, None).name == "System Wine",
      rf.runner_from_path(real_wine, None).name)
os.environ["PATH"] = saved_path
check("runners: missing path errors", raises(lambda: rf.resolve_runner("/nope/wine", runners, False)))

# --- prefixes ---
game_files = lambda pf: [mkexe(pf / "drive_c/Games/Re-Fragmented" / rf.LAUNCHER_EXE), mkexe(pf / "drive_c/Games/Re-Fragmented/Data" / rf.GAME_EXE)]
wpf = HOME / ".wine-refragmented"; game_files(wpf)
ppf = steam / "steamapps/compatdata/12345"; game_files(ppf / "pfx"); (ppf / "version").write_text("x")
found = rf.discover_prefixes()
kinds = {c.path.name: (c.kind, c.has_game) for c in found}
check("prefixes: wine + proton found with kinds", kinds.get(".wine-refragmented") == ("wine", True) and kinds.get("12345") == ("proton", True), kinds)
check("prefixes: normalize compatdata", rf.normalize_prefix(ppf, None) == (ppf / "pfx", ppf))
check("prefixes: normalize pfx", rf.normalize_prefix(ppf / "pfx", None) == (ppf / "pfx", ppf))

# --- install check with a symlink above drive_c (Fedora Atomic style /home link) ---
link_home = Path(tempfile.mkdtemp()) / "linkhome"
link_home.symlink_to(HOME)
lpf = link_home / ".wine-refragmented"
probs = rf.check_installation(lpf, lpf / rf.GAME_SUBDIR)
check("install: symlink above drive_c accepted", probs == [], probs)
(wpf / "drive_c/Games/linked").symlink_to(wpf / "drive_c/Games/Re-Fragmented")
probs = rf.check_installation(wpf, wpf / "drive_c/Games/linked")
check("install: symlink inside drive_c rejected", any("Linked directory" in p for p in probs), probs)
probs = rf.check_installation(wpf, HOME / "elsewhere")
check("install: outside drive_c rejected", any("inside the selected prefix" in p for p in probs), probs)

# --- process matching ---
def spawn(env_extra):
    env = {k: v for k, v in os.environ.items() if k not in ("WINEPREFIX", "STEAM_COMPAT_DATA_PATH")}
    env.update(env_extra)
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "C:\\Games\\Re-Fragmented\\Data\\Re-Fragment.exe"], env=env, cwd="/")
m = rf.PrefixMatcher.for_prefix(wpf, wpf, wpf / rf.GAME_SUBDIR)
wrong = spawn({"WINEPREFIX": str(HOME / ".wine")})
(HOME / ".wine").mkdir(exist_ok=True)
time.sleep(0.3)
check("proc: ~/.wine does not match ~/.wine-refragmented", rf.find_game_pids(m) == set() and not rf.prefix_has_running_processes(m))
right = spawn({"WINEPREFIX": str(wpf)})
time.sleep(0.3)
check("proc: game pid found in prefix", rf.find_game_pids(m) == {right.pid}, rf.find_game_pids(m))
check("proc: prefix busy", rf.prefix_has_running_processes(m))
mp = rf.PrefixMatcher.for_prefix(ppf / "pfx", ppf, ppf / "pfx" / rf.GAME_SUBDIR)
proton_proc = spawn({"STEAM_COMPAT_DATA_PATH": str(ppf)})
time.sleep(0.3)
check("proc: proton compatdata match", rf.find_game_pids(mp) == {proton_proc.pid})
for pr in (wrong, right, proton_proc):
    pr.kill(); pr.wait()
check("proc: prefix idle after exit", not rf.prefix_has_running_processes(m))

# --- Steam shortcuts ---
ud = steam / "userdata/111/config"; ud.mkdir(parents=True)
user_entry = {"appid": 123, "AppName": "ReFragmented", "Exe": '"/usr/bin/my-own-script"', "StartDir": '"/"', "tags": {}}
other = {"appid": 77, "AppName": "Other", "Exe": '"/bin/other"', "LastPlayTime": 5}
(ud / "shortcuts.vdf").write_bytes(rf._encode_vdf_map({"shortcuts": {"0": user_entry, "1": other}}))
orig_bytes = (ud / "shortcuts.vdf").read_bytes()
companion = SCRIPT
rf.upsert_steam_shortcut(ud.parent, rf.WRAPPER_SCRIPT, companion)
d1 = rf.load_shortcuts_vdf(ud / "shortcuts.vdf")["shortcuts"]
check("vdf: user's same-name shortcut untouched", d1["0"] == user_entry and len(d1) == 3, d1)
ours = d1["2"]
check("vdf: new appid computed", ours["appid"] == rf.steam_shortcut_appid(f'"{rf.WRAPPER_SCRIPT}"', "ReFragmented") and ours["appid"] & 0x80000000)
ours_mod = dict(ours); ours_mod["LastPlayTime"] = 999; d1["2"] = ours_mod
rf.save_shortcuts_vdf(ud / "shortcuts.vdf", {"shortcuts": d1})
rf.upsert_steam_shortcut(ud.parent, rf.WRAPPER_SCRIPT, companion)
d2 = rf.load_shortcuts_vdf(ud / "shortcuts.vdf")["shortcuts"]
check("vdf: update keeps appid and play time", len(d2) == 3 and d2["2"]["LastPlayTime"] == 999 and d2["2"]["appid"] == ours["appid"])
check("vdf: original backup preserved", (ud / "shortcuts.vdf.refragmented-orig.bak").read_bytes() == orig_bytes)
rf.remove_shortcuts_items()
d3 = rf.load_shortcuts_vdf(ud / "shortcuts.vdf")["shortcuts"]
check("vdf: remove only ours", list(d3.values()) == [user_entry, other], d3)
check("vdf: truncated file raises", raises(lambda: rf._parse_vdf_map(b"\x00shortcuts\x00\x01a\x00b", 0), rf.VDFParseError))

# --- wrapper + desktop entry ---
ns = P.parse_args(["--sensitivity", "1.5", "--scroll-zoom", "--runner", "GE-Proton9-27", "--title", "it's $HOME", "--backend", "evdev"])
fwd = rf.forward_shortcut_args(ns)
wrapper_text = rf.build_wrapper_script(Path("/opt/my dir/refragmented-linux.py"), fwd, rf.CONFIG_PATH)
wp = HOME / "wrapper.sh"; wp.write_text(wrapper_text)
check("wrapper: bash -n", subprocess.run(["bash", "-n", str(wp)]).returncode == 0)
if shutil.which("shellcheck"):
    sc = subprocess.run(["shellcheck", "-s", "bash", "-S", "warning", str(wp)], capture_output=True, text=True)
    check("wrapper: shellcheck clean", sc.returncode == 0, sc.stdout[:500])
else:
    print("SKIP wrapper: shellcheck not installed")
out = subprocess.run(["bash", "-c", f'source <(sed -n "/^EXTRA_ARGS=/p" {wp}); printf "%s\\n" "${{EXTRA_ARGS[@]}}"'], capture_output=True, text=True).stdout.splitlines()
check("wrapper: args survive quoting", out == fwd, out)
check("desktop: exec quoting", rf.desktop_exec_quote("/a b/c$d") == '"/a b/c\\\\$d"', rf.desktop_exec_quote("/a b/c$d"))

# --- end-to-end CLI (subprocess, non-interactive) ---
def cli(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args, "--non-interactive"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
fake_wine = mkexe(HOME / "bin/wine")
r1 = cli("--runner", str(fake_wine), "--wine-prefix", str(wpf), "--check-only", "--save-defaults", "--scroll-zoom")
check("cli: check-only passes + saves", r1.returncode == 0 and "Installation check passed" in r1.stdout, r1.stdout + r1.stderr)
r2 = cli("--show-defaults")
check("cli: show-defaults", "scroll_zoom: True" in r2.stdout and str(wpf) in r2.stdout, r2.stdout)
fake_wine.unlink()
r3 = cli("--check-only")
check("cli: missing saved runner falls back with warning", "no longer exists" in r3.stderr, r3.stderr)
r4 = cli("--clear-defaults")
check("cli: clear-defaults", "Removed saved defaults" in r4.stdout and not rf.CONFIG_PATH.exists(), r4.stdout)
legacy = {"runner": "proton", "proton_path": str(steam / "compatibilitytools.d/GE-Proton9-27"), "wine_prefix": str(ppf), "scroll_step": 1.0}
rf.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True); rf.CONFIG_PATH.write_text(json.dumps(legacy))
r5 = cli("--check-only")
check("cli: earlier-release config works", r5.returncode == 0 and "GE-Proton9-27" in r5.stdout, r5.stdout + r5.stderr)
r5b = cli("--runner", "proton", "--check-only")
check("cli: --runner proton keeps the saved build", "GE-Proton9-27" in r5b.stdout and "GE-Proton10-3" not in r5b.stdout, r5b.stdout + r5b.stderr)
rf.CONFIG_PATH.unlink()
r6 = cli("--list-runners")
check("cli: list-runners", "GE-Proton10-3 [proton]" in r6.stdout, r6.stdout)
r7 = cli("--cleanup")
check("cli: cleanup refuses non-interactive", r7.returncode == 2 and "requires interactive" in r7.stderr, r7.stderr)
r8 = cli("--runner", "proton", "--wine-prefix", str(HOME / "empty"), "--check-only")
check("cli: failed check prints proton setup help", r8.returncode == 1 and "STEAM_COMPAT_DATA_PATH" in r8.stdout, r8.stdout + r8.stderr)

r9 = cli("--create-shortcuts", "--sensitivity", "2")
desktop = HOME / ".local/share/applications/refragmented-linux.desktop"
d4 = rf.load_shortcuts_vdf(ud / "shortcuts.vdf")["shortcuts"]
check("cli: create-shortcuts", r9.returncode == 0 and desktop.is_file() and rf.WRAPPER_SCRIPT.is_file()
      and len(d4) == 3 and "--sensitivity 2.0" in rf.WRAPPER_SCRIPT.read_text().replace("'", ""), r9.stdout + r9.stderr)
r10 = cli("--remove-shortcuts")
d5 = rf.load_shortcuts_vdf(ud / "shortcuts.vdf")["shortcuts"]
check("cli: remove-shortcuts", r10.returncode == 0 and not desktop.exists() and not rf.WRAPPER_SCRIPT.exists() and len(d5) == 2, r10.stdout + r10.stderr)

# --- key bindings ---
B = rf.DEFAULT_BINDINGS
check("bindings: defaults unchanged", B == {"capture": ("f8",), "scroll_mode": ("f9",), "circle": ("mouse_left",),
      "cross": ("mouse_right", "space"), "square": ("mouse_middle",), "triangle": ("tab",)}, B)
check("bindings: parse list", rf.parse_binding_inputs("triangle", "Q, mouse_back") == ("q", "mouse_back"))
for act, txt in [("triangle", "m"), ("triangle", "f2"), ("circle", "f12"), ("cross", "enter"), ("circle", "w"), ("cross", "shift"), ("capture", "mouse_back"), ("capture", "none"),
                 ("bogus", "q"), ("square", "nosuchkey"), ("square", "")]:
    check(f"bindings: rejects {act}={txt}", raises(lambda: rf.parse_binding_inputs(act, txt), rf.BindingError))
check("bindings: none unbinds a face button", rf.parse_binding_inputs("square", "none") == ())
check("bindings: reserved keys not offered", not (rf.RESERVED_KEYS & {n for n in rf.INPUTS if n not in rf.RESERVED_KEYS}))
check("bindings: duplicate across actions", raises(lambda: rf.check_binding_conflicts({**B, "triangle": ("space",)}), rf.BindingError))
check("bindings: bad saved entry ignored", rf.load_bindings({"triangle": ["m"], "square": ["q"]}) == {**B, "square": ("q",)})
check("bindings: conflicting saved -> defaults", rf.load_bindings({"triangle": ["f8"]}) == B)
st = rf.Settings(install_dir=None, scroll_zoom=False, title=None, bindings={**B, "triangle": ("q", "mouse_back"), "square": ()},
                 steam_path=None, invert_y=False, scroll_step=1.0, backend="evdev", sensitivity=1.0)
wa = rf.worker_args(st)
check("bindings: worker args carry only changed actions",
      wa[wa.index("--bind"):] == ["--bind", "square=none", "--bind", "triangle=KEY_Q,BTN_SIDE"], wa)
check("bindings: default worker args have no --bind", "--bind" not in rf.worker_args(dataclasses.replace(st, bindings=dict(B))))
check("bindings: every input has an X11 and evdev name", all(isinstance(x, (str, tuple)) and c.startswith(("KEY_", "BTN_"))
      for x, c in rf.INPUTS.values()))

# --- settings given on the command line are remembered at exit ---
ra = P.parse_args(["--sensitivity", "2.5", "--block-real-keys", "mouselook", "--no-invert-y", "--no-launch", "--check-only"])
rs = rf.merge_settings(ra, {})
rem = rf.remembered_settings(ra, rs, None, HOME / ".wine-refragmented")
check("remember: only options given on the command line", rem == {"sensitivity": 2.5, "block_real_keys": "mouselook", "invert_y": False}, rem)
rf.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
rf.CONFIG_PATH.write_text(json.dumps({"version": 2, "wine_prefix": "/p", "sensitivity": 1.0, "bindings": {"triangle": ["q"]}}))
rf.remember_settings(dict(rem))
after = json.loads(rf.CONFIG_PATH.read_text())
check("remember: overwrites changed values, keeps the rest", after == {"version": 2, "wine_prefix": "/p", "sensitivity": 2.5,
      "bindings": {"triangle": ["q"]}, "block_real_keys": "mouselook", "invert_y": False}, after)
rf.scroll_step_changed_in_game = True
rf.remember_settings({"scroll_step": 3.0})
check("remember: in-game scroll speed wins over --scroll-step", "scroll_step" not in json.loads(rf.CONFIG_PATH.read_text()))
rf.scroll_step_changed_in_game = False
rr = P.parse_args(["--runner", "proton"])
runner = rf.Runner("GE-Proton10-3", "proton", steam / "compatibilitytools.d/GE-Proton10-3/proton")
remr = rf.remembered_settings(rr, rf.merge_settings(rr, {}), runner, HOME / "pp")
check("remember: runner saved as the resolved build", remr.get("runner_name") == "GE-Proton10-3" and "wine_prefix" not in remr, remr)
check("remember: nothing given, nothing saved", rf.remembered_settings(P.parse_args([]), rs, None, HOME) == {})
rf.CONFIG_PATH.unlink()

# --- runner hints ---
wr = rf.Runner("System Wine", "wine", Path("/usr/bin/wine"))
h = rf.runner_hints(wr, which=lambda name: None)
check("hint: missing ntlm_auth suggests winbind", len(h) == 1 and "sudo apt install winbind" in h[0], h)
check("hint: none when ntlm_auth is installed", rf.runner_hints(wr, which=lambda name: "/usr/bin/" + name) == [])
check("hint: not shown for Proton", rf.runner_hints(rf.Runner("Proton", "proton", Path("/x/proton")), which=lambda n: None) == [])

# --- block real keys ---
bc = HOME / "block.json"
bc.write_text(json.dumps({"block_real_keys": "mouselook"})); check("block: saved mode loads", rf.load_saved_config(bc).get("block_real_keys") == "mouselook")
bc.write_text(json.dumps({"block_real_keys": "sometimes"})); check("block: invalid mode dropped", "block_real_keys" not in rf.load_saved_config(bc))
check("block: default off, no worker flag", st.block_real_keys == "off" and "--block-real-keys" not in rf.worker_args(st))
wa2 = rf.worker_args(dataclasses.replace(st, block_real_keys="always"))
check("block: worker flag passed", wa2[wa2.index("--block-real-keys") + 1] == "always", wa2)
check("block: kept in shortcuts", rf.forward_shortcut_args(P.parse_args(["--block-real-keys", "always"]))[-2:] == ["--block-real-keys", "always"])
check("block: CLI rejects bad mode", raises(lambda: P.parse_args(["--block-real-keys", "maybe"]), SystemExit))
check("block: CLI overrides saved", rf.merge_settings(P.parse_args(["--block-real-keys", "off"]), {"block_real_keys": "always"}).block_real_keys == "off")

rb1 = cli("--bind", "triangle=q,mouse_back", "--bind", "square=none")
saved_b = json.loads(rf.CONFIG_PATH.read_text()).get("bindings") if rf.CONFIG_PATH.exists() else None
check("cli: --bind saves only changes", rb1.returncode == 0 and saved_b == {"triangle": ["q", "mouse_back"], "square": []}, rb1.stdout + rb1.stderr)
check("cli: bindings-only config still counts as first run", "wine_prefix" not in rf.load_saved_config())
rb2 = cli("--bind", "circle=j")
check("cli: --bind reserved refused, nothing changed", rb2.returncode == 2 and "reserved" in rb2.stderr
      and json.loads(rf.CONFIG_PATH.read_text())["bindings"] == saved_b, rb2.stderr)
rb3 = cli("--bind", "circle=q")
check("cli: --bind duplicate refused", rb3.returncode == 2 and "bound to both" in rb3.stderr, rb3.stderr)
rb4 = cli("--show-bindings")
check("cli: --show-bindings marks changes", "[default: tab]" in rb4.stdout and "Reserved" in rb4.stdout, rb4.stdout)
rb5 = cli("--reset-bindings", "square")
check("cli: reset one action", json.loads(rf.CONFIG_PATH.read_text())["bindings"] == {"triangle": ["q", "mouse_back"]}, rb5.stdout + rb5.stderr)
rf.CONFIG_PATH.write_text(json.dumps({"version": 2, "wine_prefix": "/p", "sensitivity": 2.0,
                                      "bindings": {"triangle": ["q"]}}))
rc1 = cli("--clear-defaults")
kept = json.loads(rf.CONFIG_PATH.read_text())
check("cli: clear-defaults keeps key bindings", rc1.returncode == 0 and "wine_prefix" not in kept
      and kept.get("bindings") == {"triangle": ["q"]}, rc1.stdout + rc1.stderr + str(kept))
rc2 = cli("--show-defaults")
check("cli: show-defaults points to --show-bindings", "see --show-bindings" in rc2.stdout, rc2.stdout)
rb6 = cli("--reset-bindings")
check("cli: reset all removes bindings", rb6.returncode == 0 and "bindings" not in json.loads(rf.CONFIG_PATH.read_text()), rb6.stdout + rb6.stderr)
rf.CONFIG_PATH.unlink()

# --- Steam Deck / SteamOS ---
osr = HOME / "os-release"
osr.write_text('NAME="SteamOS"\nID=steamos\nID_LIKE=arch\n')
check("steamos: os-release ID read", rf.os_release_id(osr) == "steamos")
check("steamos: missing os-release -> ''", rf.os_release_id(HOME / "nope") == "")
saved_osr, saved_env = rf.OS_RELEASE, {k: os.environ.pop(k, None) for k in ("XDG_CURRENT_DESKTOP", "GAMESCOPE_WAYLAND_DISPLAY", "WAYLAND_DISPLAY", "XDG_SESSION_TYPE")}
rf.OS_RELEASE = osr
check("steamos: detected", rf.is_steamos())
os.environ["XDG_SESSION_TYPE"] = "wayland"; os.environ["WAYLAND_DISPLAY"] = "wayland-0"
check("steamos: auto backend is x11 even on Wayland (Desktop Mode)", rf.resolve_backend("auto") == "x11")
check("steamos: explicit backend kept", rf.resolve_backend("evdev") == "evdev")
check("steamos: evdev worker refused with a hint", raises(lambda: rf.run_evdev(None, None, False)))
osr.write_text("ID=ubuntu\n")
check("steamos: other distro not SteamOS", not rf.is_steamos())
check("steamos: plain Wayland still picks evdev", rf.resolve_backend("auto") == "evdev")
os.environ["XDG_CURRENT_DESKTOP"] = "gamescope"
check("gamescope: detected from XDG_CURRENT_DESKTOP", rf.in_gamescope_session())
check("gamescope: auto backend is x11", rf.resolve_backend("auto") == "x11")
del os.environ["XDG_CURRENT_DESKTOP"]; os.environ["GAMESCOPE_WAYLAND_DISPLAY"] = "gamescope-0"
check("gamescope: detected from GAMESCOPE_WAYLAND_DISPLAY", rf.in_gamescope_session())
rf.OS_RELEASE = saved_osr
for k, v in saved_env.items():
    os.environ.pop(k, None)
    if v is not None:
        os.environ[k] = v
check("gamescope: not detected on a normal desktop", not rf.in_gamescope_session())

# The wrapper runs without a terminal in Gaming Mode and logs its output.
rws = cli("--create-shortcuts")
rf.CONFIG_PATH.unlink(missing_ok=True)  # behave like a first run
wtxt = rf.WRAPPER_SCRIPT.read_text() if rf.WRAPPER_SCRIPT.exists() else ""
check("wrapper: gamescope check and log file", rws.returncode == 0 and "in_gamescope" in wtxt and str(rf.WRAPPER_LOG) in wtxt, wtxt[-400:])
fakebin = HOME / "fakebin"; fakebin.mkdir(exist_ok=True)
mkexe(fakebin / "python3", "#!/bin/sh\necho \"ran $*\"\n[ -t 1 ] && echo tty || echo notty\n")
mkexe(fakebin / "x-terminal-emulator", "#!/bin/sh\necho TERMINAL-OPENED\n")
rf.WRAPPER_LOG.unlink(missing_ok=True)
gw = subprocess.run(["bash", str(rf.WRAPPER_SCRIPT), "--sensitivity", "2"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                    env=dict(os.environ, PATH=f"{fakebin}:{os.environ['PATH']}", XDG_CURRENT_DESKTOP="gamescope"))
logtxt = rf.WRAPPER_LOG.read_text() if rf.WRAPPER_LOG.exists() else ""
check("wrapper: Gaming Mode first run skips the terminal, output in last-run.log",
      gw.stdout == "" and "--sensitivity 2" in logtxt and "TERMINAL-OPENED" not in logtxt, gw.stdout + logtxt)
gw2 = subprocess.run(["bash", str(rf.WRAPPER_SCRIPT)], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                     env=dict(os.environ, PATH=f"{fakebin}:{os.environ['PATH']}", XDG_CURRENT_DESKTOP="KDE"))
check("wrapper: desktop first run still opens a terminal", "TERMINAL-OPENED" in gw2.stdout, gw2.stdout + gw2.stderr)

# python-xlib installed with --install-xlib is found and removed by --cleanup.
fake_xlib = rf.USER_LIBS / "Xlib"
(fake_xlib / "ext").mkdir(parents=True, exist_ok=True)
(fake_xlib / "__init__.py").write_text("X = XK = display = 'user-libs'\n")
(fake_xlib / "ext" / "__init__.py").write_text("xtest = 'user-libs'\n")
probe = subprocess.run([sys.executable, "-I", "-S", "-c",
                        "import importlib.util,sys; s=importlib.util.spec_from_file_location('rf', sys.argv[1]); m=importlib.util.module_from_spec(s); "
                        "sys.modules['rf']=m; s.loader.exec_module(m); print(m.import_xlib()[0])", str(SCRIPT)], capture_output=True, text=True)
check("install-xlib: import_xlib uses the user copy", probe.stdout.strip() == "user-libs", probe.stdout + probe.stderr)
check("install-xlib: listed in --help", "--install-xlib" in cli("--help").stdout)
class FakeTTY(io.StringIO):
    def isatty(self):
        return True
real_in, real_out = sys.stdin, sys.stdout
sys.stdin, sys.stdout = FakeTTY("y\n"), FakeTTY()
try:
    rf.handle_cleanup(False, HOME / "no-steam")
finally:
    out_cl, sys.stdin, sys.stdout = sys.stdout.getvalue(), real_in, real_out
check("cleanup: removes the user python-xlib and last-run.log", not rf.USER_LIBS.exists() and not rf.WRAPPER_LOG.exists()
      and not rf.WRAPPER_SCRIPT.exists(), out_cl)

# --- Patch 4.9: renamed game files, runner order, Steam account, renderer hint ---
def runner_named(n):
    return rf.Runner(**{**{f: None for f in rf.Runner.__dataclass_fields__}, "name": n, "kind": "proton", "executable": HOME / "x"})
order = [r.name for r in sorted(map(runner_named, ["Proton Hotfix", "Proton - Experimental", "Proton 9.0", "GE-Proton9-27",
                                                  "Proton 10.0", "GE-Proton10-3", "System Wine", "GE-Proton10-25"]), key=rf.runner_preference)]
check("runners: ranked System Wine, GE/stable newest, Experimental, then Hotfix", order == [
      "System Wine", "GE-Proton10-25", "GE-Proton10-3", "Proton 10.0", "GE-Proton9-27", "Proton 9.0", "Proton - Experimental", "Proton Hotfix"], order)
sc = HOME / "steam-client"; (sc / "config").mkdir(parents=True, exist_ok=True)
(sc / "config/loginusers.vdf").write_text('"users"\n{\n "76561197960265729"\n {\n  "MostRecent" "0"\n  "Timestamp" "200"\n }\n'
                                         ' "76561197960265730"\n {\n  "MostRecent" "1"\n  "Timestamp" "100"\n }\n}\n')
check("steam: most recent sign-in wins over a later timestamp", rf.most_recent_steam_account(sc) == "2")
(sc / "config/loginusers.vdf").write_text('"users"\n{\n}\n')
check("steam: no sign-ins -> None", rf.most_recent_steam_account(sc) is None)
check("steam: missing loginusers.vdf -> None", rf.most_recent_steam_account(HOME / "nope") is None)
newi = HOME / "new-install"; (newi / "Data").mkdir(parents=True, exist_ok=True)
check("install: new names missing reported with both names", any("Epitaph Launcher.exe (or the older Re-Fragment Launcher.exe)" in p
      for p in rf.check_installation(HOME / "no-prefix", newi)))
(newi / "Epitaph Launcher.exe").write_text(""); (newi / "Data/Epitaph.exe").write_text("")
check("install: renamed launcher found", rf.launcher_name(newi) == "Epitaph Launcher.exe")
check("install: renamed files accepted", not any("Missing required file" in p for p in rf.check_installation(HOME / "no-prefix", newi)))
oldi = HOME / "old-install"; oldi.mkdir(exist_ok=True); (oldi / "Re-Fragment Launcher.exe").write_text("")
check("install: old launcher name still found", rf.launcher_name(oldi) == "Re-Fragment Launcher.exe")
check("install: default launcher name is the new one", rf.launcher_name(HOME / "empty") == "Epitaph Launcher.exe")
(newi / "Settings/Public").mkdir(parents=True, exist_ok=True)
for backend, hinted in (("DX12", True), ("auto", True), ("vulkan", False)):
    (newi / "Settings/Public/settings.xml").write_text(f"<settings><backend> {backend} </backend></settings>")
    check(f"renderer: {backend} {'hinted' if hinted else 'quiet'}", bool(rf.renderer_hints(newi)) == hinted)
check("renderer: no settings file -> quiet", rf.renderer_hints(oldi) == [])
(newi / "Settings/Public/settings.xml").write_text("<settings><backend>auto</backend></settings>")
check("renderer: auto quiet for Wine", rf.renderer_hints(newi, "wine") == [])
(newi / "Settings/Public/settings.xml").write_text("<settings><backend>dx12</backend></settings>")
check("renderer: dx12 hinted for Wine too", bool(rf.renderer_hints(newi, "wine")))
osr2 = HOME / "os-release-quoted"; osr2.write_text('NAME="SteamOS"\nID="steamos"\n')
wt = rf.build_wrapper_script(HOME / "c.py", [], rf.CONFIG_PATH)
fn = wt[wt.index("is_steamos() {"):]; fn = fn[:fn.index("\n}") + 2].replace("/etc/os-release", str(osr2))
check("wrapper: SteamOS check accepts quoted ID", subprocess.run(["bash", "-c", fn + "\nis_steamos"]).returncode == 0, fn)
osr2.write_text("ID=steamos-like\n")
check("wrapper: SteamOS check rejects other IDs", subprocess.run(["bash", "-c", fn + "\nis_steamos"]).returncode == 1)
osr2.write_text('ID="steamos"\n')
saved_osr = rf.OS_RELEASE; rf.OS_RELEASE = osr2
check("steamos: quoted ID detected in Python too", rf.is_steamos())
rf.OS_RELEASE = saved_osr

print(f"\n{failures} failure(s)")
sys.exit(1 if failures else 0)
