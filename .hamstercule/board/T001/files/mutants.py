"""Do the tests of macOS's sandbox notice a fault? Each line of FAULTS is one change to drive.py that opens something or
breaks something; with each, tests/test_macos_sandbox.py has to fail. Run in a copy of the repository, from its root."""
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

FAULTS = (
    ("writes are not closed", '"(deny file-write*)",', ""),
    ("/tmp cannot be written", '(subpath "/private/tmp") ', ""),
    ("the credential directories are open", 'rule("deny file-read* file-write*", keys)', "pass"),
    ("only what a link to one leads to is closed", "(p.parent.resolve() / p.name,", "(p.resolve(),"),
    ("a grant of the home directory opens them", "opened = [p for p in seen if within(p, keys)]", "opened = seen"),
    ("a grant inside one opens nothing", 'rule("allow file-read*", opened)', "pass"),
    ("pins are writable", "    deny(*pins)\n    # Whatever", "    # Whatever"),
    ("pins come before the worktree is opened", "allow(*([cache] if cache else ()), cwd, *write)\n    deny(*pins)",
     "deny(*pins)\n    allow(*([cache] if cache else ()), cwd, *write)"),
    ("a clone of the home directory has the keys in it",
     'rule("deny file-clone", (d for p in keys for d in p.parents if d.name), "(literal {})", known="file-clone")', "pass"),
    ("a key file can be cloned", 'rule("deny file-clone", keys, known="file-clone")', "pass"),
    ("the program Apple's git runs can be changed", '"xcrun_db", ', ""),
    ("the code that tsc runs can be changed", '"node-compile-cache", ', ""),
    ("no keychain opens", """    '(allow file-write-data (regex #"^/private/var/folders/[^/]+/[^/]+/C/mds/mds\\\\.lock$"))',\n""", ""),
    ("the plug-ins that programs load can be changed", "/C/mds/mds\\\\.lock$", "/C/mds/"),
    ("the keychain's lock can be replaced", "(allow file-write-data (regex #\"^/private/var/folders/", "(allow file-write* (regex #\"^/private/var/folders/"),
    ("/var/tmp can be written", '(allow file-write* (subpath "/private/tmp") ', '(allow file-write* (subpath "/private/tmp") (subpath "/private/var/tmp") '),
    ("what listens in /var/tmp is open", ' (remote unix-socket (subpath "/private/var/tmp"))', ""),
    ("either, in capitals", 'f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in name', "c for c in name"),
    ("an editor's socket can be moved to where it is open", "*SEATBELT_LISTENERS, *(f", "*(), *(f"),
    ("what listens in /tmp already is open", "there = [p for p in listening(temps) if not within(Path(p), roots)]", "there = []"),
    ("what listens in the worktree is closed", "for p in listening(temps) if not within(Path(p), roots)]", "for p in listening(temps)]"),
    ("sockets are looked for at the top only", "if level < depth:\n                        todo.append((e.path, level + 1))", "if False:\n                        pass"),
    ("a socket of a mktemp directory is closed", 'tmp\\\\.")))\'', 'none")))\''),
    ("a login item can be registered", '(global-name "com.apple.xpc.smd") ', ""),
    ("the clipboard is open", ' (global-name "com.apple.pasteboard.1")', ""),
    ("git takes its member's login out of the keychain", ' (regex #"/git-credential-[a-z]+$")', ""),
    ("other processes' variables can be read, one way", """'(deny sysctl-read (sysctl-name-prefix "kern.procargs"))',""", ""),
    ("the same, the other way", '"(deny process-info-pidinfo)", ', ""),
    ("another process's memory can be read", "\"(if (defined? 'mach-task-read) (deny mach-task-read))\",", ""),
    ("another process can be debugged", '"(deny mach-priv-task-port)", ', ""),
    ("osascript and launchctl run", '"(deny process-exec "', '"(allow process-exec "'),
    ("a missing guarded name can be made in capitals", "            if not os.path.lexists(p):\n                top", "            if False:\n                top"),
    ("the same, with a ligature", 'any_case(p.name).replace("[fF][iI]", "[^/]+")', "any_case(p.name)"),
    ("names that only start like it are closed", "{name}(/|$)", "{name}"),
    ("a root can be made anew, as a link", '"deny file-write-create file-write-unlink"', '"deny file-write-unlink"'),
    ("Claude cannot renew its login", 'rule("allow file-write*", [f"{state.resolve()}.lock"])', "pass"),
    ("a rule can be too long", "words[i:i + 16]", "words[i:i + 1000]"),
    ("a path can be too long", "\n                 if len(os.fsencode(w)) < 1024]", "]"),
    ("what started its own session goes on", 'if sys.platform == "darwin":        # there is no /proc there', "if False:"),
    ("the start-up check waits for ever", "with contextlib.suppress(subprocess.TimeoutExpired):    # on macOS a process can", "if True:    # on macOS a process can"),
    ("a sandbox in the sandbox is not named", 'if "sandbox_apply" in o + e else ""', 'if False else ""'),
    ("guarded names are writable", "deny(*kept, *scripts_in", "deny(*scripts_in"),
    ("scripts are writable", "deny(*kept, *scripts_in(state, (*h.guarded, h.projects) if mine else h.guarded))",
     "deny(*kept)"),
    ("missing guarded names are not made", "            hold(p)\n        mine", "            pass\n        mine"),
    ("other projects are writable", "            deny(state / h.projects)\n", ""),
    ("the project's memory is writable", '            deny(*(d / "memory" for d in mine))\n', ""),
    ("roots can be moved", "[*roots, *(d for p in shut", "[*(d for p in shut"),
    ("what holds a closed name can be moved", "for d in p.parents if within(d, [*roots, *temps])", "for d in ()"),
    ("the program's shared files are read-only", 'rule("allow file-write*", [p.parent.resolve() / p.name for spec in h.shared',
     'rule("allow file-write*", [p.parent.resolve() / p.name for spec in ()'),
    ("a clone in /tmp is writable", "for p in [*seen, *real([cwd])] if t in p.parents", "for p in ()"),
    ("the node's own temporary files are writable", 'rule("deny file-write*", [temps[0] / "ham-"], "(prefix {})")', "pass"),
    ("sockets under the home directory are open", 'rule("deny network-outbound", real([Path.home()])', 'rule("deny network-outbound", ()'),
    ("its own sockets are closed", 'rule("allow network-outbound", [*roots', 'rule("allow network-outbound", [*()'),
    ("tmux's and launchd's sockets are open", '+ " ".join(f"(remote unix-socket (path-regex {names}))" for names in SEATBELT_LISTENERS) + ")",',
     '+ ")",'),
    ("launchd and `open` are reachable", '"appleevent-send", "job-creation", "lsopen",', ""),
    ("signals reach other programs", '"(deny signal)", ', ""),
    ("the member's terminals can be read", """'(deny file-read-data (regex #"^/dev/ttys"))',""", ""),
    ("paths are not quoted", "json.dumps(str(p), ensure_ascii=False)", "'\"' + str(p) + '\"'"),
    ("caches stay the member's own", ', *(f"{k}={top / v}" for k, v in CACHE_ENV.items())]', "]"),
    ("the probe fails quietly", 'got = Probe(error=f"{SEATBELT} cannot make a sandbox here: {why}") if why else Probe("Seatbelt")',
     'got = Probe("Seatbelt")'),
    ("a closed network is opened", "            need_netns()                # a refusal", "            pass  #"),
    ("macOS is told of bubblewrap", 'if sys.platform == "darwin":\n        how', 'if False:\n        how'),
)


whole = Path("hamstercule/drive.py").read_text()
for what, old, new in FAULTS:                       # each is a fault, and not only a broken file or no change
    print(f"found {whole.count(old)} times | {what}" if whole.count(old) != 1 else "", end="\n" if whole.count(old) != 1 else "")
    compile(whole.replace(old, new), what, "exec")
assert all(whole.count(old) == 1 for _, old, _ in FAULTS)


def tried(fault) -> tuple:
    """The new tests in a copy of the package with this fault in it: (whether they failed, which did first)."""
    what, old, new = fault
    text = whole.replace(old, new)
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copytree("hamstercule", Path(tmp) / "hamstercule", ignore=shutil.ignore_patterns("__pycache__"))
        (Path(tmp) / "tests").mkdir()
        shutil.copy("tests/test_macos_sandbox.py", Path(tmp) / "tests")
        (Path(tmp) / "hamstercule/drive.py").write_text(text)
        p = subprocess.run([sys.executable, "-m", "unittest", "tests/test_macos_sandbox.py"], cwd=tmp,
                           capture_output=True, text=True)
    return p.returncode != 0, next((x for x in p.stderr.splitlines() if x.startswith(("FAIL:", "ERROR:"))), "")


assert not tried(("no fault", whole, whole))[0], "the tests fail with no fault"
with ThreadPoolExecutor(12) as pool:
    got = list(pool.map(tried, FAULTS))
for (what, *_), (failed, first) in zip(FAULTS, got):
    print(f"{'noticed' if failed else 'MISSED '} | {what} | {first[:110]}")
print(f"{sum(failed for failed, _ in got)} of {len(FAULTS)} noticed")
sys.exit(not all(failed for failed, _ in got))
