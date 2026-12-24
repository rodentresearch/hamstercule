"""Headless agents: one task, one agent process (Claude Code, Codex, Antigravity, Gemini CLI, OpenCode or a
command of the member's own), run with no permission prompts: inside a sandbox (bubblewrap, or macOS's Seatbelt) that
can write only the task's worktree and what `sandbox` names (the default for a node's agents), or, when its member says
`--no-sandbox`, as the member's own user.

Every task is one prompt file. A known agent program is given the file's text itself, which opens with the same
words for every task so that a provider's prompt cache can reuse them; a command of the member's own is given
"Read <file> and follow it exactly." So an agent program needs only three
things to take part: a way to be given that prompt and run to the end without a person, a way to run commands
(the evaluator, `ham check`), and nothing else. What differs between programs is how to ask for that: the flags,
where each keeps its login, and what it reports when it is done. That is all this module knows about them."""
from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import shlex
import signal
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import egress, stream
from .ws import HamError


@dataclass(frozen=True)
class Harness:
    """One agent program. `args` are its default flags; `bypass` are the flags that make it ask nobody, which
    every agent runs with: the flags of `strip` (each with its value), `drop` (alone) and `-c` settings starting
    with one of `unset` are taken out of a member's own flags first, because they would fight the bypass.
    `run` is the command line after the program: `{prompt}` is the task's prompt and `{args}` stands for its flags,
    then `model` and `effort` (each a flag with `{}` for the value).
    In the sandbox (see `sandbox`), `state` are the directories under the home directory where it keeps its login
    and records (writable there), except `guarded`: what a later session of it outside the sandbox would load or
    run. `copies` are files under the home directory it rewrites as it runs, given a private copy for each agent."""
    name: str
    exe: str
    family: str                     # whose models it runs: a check by another family sees more
    run: tuple = ("{args}", "{prompt}")
    model: tuple = ()
    effort: tuple = ()
    args: tuple = ()
    bypass: tuple = ()
    strip: tuple = ()
    drop: tuple = ()                # flags without a value that clash with `bypass`
    unset: tuple = ()               # `-c key=value` settings of its own sandbox, which the bypass turns off
    efforts: dict = field(default_factory=dict)     # the task's effort -> the program's word for it; empty: none
    env: dict = field(default_factory=dict)         # set for every agent it runs
    offline: tuple = ()             # flags that keep out its account's connectors (see `connectors_off`)
    custom: bool = False            # a command of the member's own (--agent-cmd), whatever it is named
    state: tuple = ()
    read: tuple = ()                # directories under the home directory it reads and must not change
    guarded: tuple = ()
    # A directory in its state with a folder for each directory it was started in (transcripts, and memory a later
    # session there loads): read-only but for the folder of the one it runs in, whose memory stays read-only.
    projects: str = ""
    copies: tuple = ()
    # Directories under the home directory where it writes a helper program of its own and then runs it, before every
    # command (Antigravity's ~/.gemini/antigravity-cli/bin/agentapi): in the sandbox each agent has a private copy,
    # writable, so its commands run, and nothing an agent leaves there reaches a session outside the sandbox.
    scratch: tuple = ()
    # macOS can give no private copy (`seatbelt`): there `copies` and `scratch` are read-only where they lie, but for
    # these files, without which the program does not run, and names that start with theirs (a lock, the next version).
    # An agent writes the member's own, and a later session outside the sandbox does as they say (~/.claude.json names
    # MCP servers to start).
    shared: tuple = ()
    passes: tuple = ()              # host variables it needs inside the sandbox besides the shared ones (ENV_*)
    # The hosts it cannot work without, for a sandbox whose network is closed (egress.allowlist): only what its vendor
    # documents or a run of it here showed. Empty: not known, and then its member has to name them. `connected` are
    # those its account's connectors need, when the member lets them in (`connectors_on`).
    hosts: tuple = ()
    connected: tuple = ()
    # Streaming (`[drive] stream`): `stream` names the format of the JSON lines it writes as it works (see
    # stream.py), `streamed` is its command line for that when `run` is not it already, and `resume` the one that
    # carries on a session (`{session}`) cut off by a crash. With `stdin`, the prompt goes to the program as its
    # first stream-json user message instead of on the command line, and a note can follow while it works.
    stream: str = ""
    streamed: tuple = ()
    resume: tuple = ()
    stdin: bool = False


CLAUDE_EFFORTS = {e: e for e in ("low", "medium", "high", "xhigh", "max")}
TO_HIGH = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}
TO_XHIGH = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "xhigh"}

HARNESSES = {h.name: h for h in (
    # Streaming, Claude Code reads its prompt, and any note sent while it works, as user messages on stdin; it
    # echoes each one back once read (--replay-user-messages), which is how the node knows a note arrived. The
    # session's id is chosen here (--session-id), so it is known before the program has said anything.
    Harness("claude", "claude", "claude",
            run=("-p", "{prompt}", "--output-format", "json", "{args}"), model=("--model", "{}"), effort=("--effort", "{}"),
            stream="claude", stdin=True,
            streamed=("-p", "--output-format", "stream-json", "--verbose", "--input-format", "stream-json",
                      "--replay-user-messages", "--session-id", "{session}", "{args}"),
            resume=("-p", "--output-format", "stream-json", "--verbose", "--input-format", "stream-json",
                    "--replay-user-messages", "--resume", "{session}", "{args}"),
            bypass=("--dangerously-skip-permissions",), strip=("--permission-mode",),
            state=("$CLAUDE_CONFIG_DIR|~/.claude",),
            guarded=("settings.json", "settings.local.json", "CLAUDE.md", "hooks", "plugins", "skills", "agents",
                     "commands", "rules", "keybindings.json", "local"),  # local/: the program, when installed there
            projects="projects", copies=("~/.claude.json",), efforts=CLAUDE_EFFORTS,
            # It hangs as it starts when it cannot write the first. The others are the login keychain and its lock: its
            # login is there on macOS, and a refreshed one it cannot save leaves a revoked one, for its member too.
            shared=("~/.claude.json", "~/Library/Keychains/login.keychain-db", "~/Library/Keychains/.fl"),
            hosts=("api.anthropic.com", "platform.claude.com"),     # the second refreshes its login
            connected=("mcp-proxy.anthropic.com",)),
    # Codex's own sandbox goes with the bypass flag; a `-c sandbox_mode=…` of the member's is taken out with it.
    # `codex exec --json` streams already; a session is resumed with `exec … resume <id>`, the flags before `resume`.
    Harness("codex", "codex", "gpt",
            run=("exec", "--json", "--skip-git-repo-check", "{args}", "--", "{prompt}"),
            stream="codex",
            resume=("exec", "--json", "--skip-git-repo-check", "{args}", "resume", "{session}", "--", "{prompt}"),
            model=("-m", "{}"), effort=("-c", 'model_reasoning_effort="{}"'),
            args=("-c", 'web_search="live"'),     # headless, it does not search the web unless told to
            # The ChatGPT account's apps (connectors): on by default (its configuration reference, 2026-12).
            # `--disable` holds over `--enable apps` and `-c features.apps=true` (tried with 0.179.0).
            offline=("--disable", "apps"),
            bypass=("--dangerously-bypass-approvals-and-sandbox",), strip=("--sandbox", "-s"), unset=("sandbox_",),
            drop=("--approve-for-me", "--not-so-yolo"),     # refused together with the bypass flag
            state=("$CODEX_HOME|~/.codex",),
            guarded=("config.toml", "hooks.json", "AGENTS.md", "AGENTS.override.md", "rules", "skills", "prompts",
                     "plugins", "agents"),
            efforts=TO_XHIGH,
            # The last is where a ChatGPT login is made (its documentation) and refreshed (its source, 2026-12).
            hosts=("api.openai.com", "chatgpt.com", "auth.openai.com")),
    # Antigravity's CLI replaced Gemini CLI in 2026. Its print mode waits without limit unless told otherwise
    # (`--print-timeout`, 0s by default): streaming, it is given the task's own limit, a minute early, so that it
    # ends its turn and reports before the node ends it.
    Harness("agy", "agy", "gemini",
            run=("-p", "{prompt}", "--output-format", "json", "{args}"), model=("--model", "{}"), effort=("--effort", "{}"),
            stream="agy",
            streamed=("-p", "{prompt}", "--output-format", "stream-json", "--print-timeout", "{timeout}", "{args}"),
            resume=("-p", "{prompt}", "--output-format", "stream-json", "--print-timeout", "{timeout}",
                    "--conversation", "{session}", "{args}"),
            bypass=("--dangerously-skip-permissions",), strip=("--mode",),
            state=("~/.gemini",),
            read=("~/.config/antigravity",),    # its login on Linux (credential-user-scope), never written
            guarded=("config", "AGENTS.md", "GEMINI.md", "skills", "antigravity-cli/settings.json",
                     "antigravity-cli/skills", "antigravity-cli/keybindings.json", "settings.json", "extensions",
                     "commands", "trustedFolders.json",
                     "antigravity"),    # the Antigravity editor's own: its MCP servers, rules and memories
            # It writes bin/agentapi before each command it runs: read-only (an executable in its state, see
            # `scripts_in`), not one command could run (T163).
            scratch=("~/.gemini/antigravity-cli/bin",),
            shared=("~/.gemini/antigravity-cli/bin/agentapi",),     # written anew before each command, so what an
            efforts=TO_XHIGH),                                      # agent leaves in it is never run later
    Harness("gemini", "gemini", "gemini",
            run=("-p", "{prompt}", "--output-format", "json", "{args}"), model=("--model", "{}"),
            bypass=("--approval-mode", "yolo"), strip=("--approval-mode",),
            # Headless, it stops at once in a folder it has not been told to trust, and every task's worktree is new.
            env={"GEMINI_CLI_TRUST_WORKSPACE": "true"},
            state=("~/.gemini",),
            guarded=("settings.json", "GEMINI.md", "AGENTS.md", "commands", "extensions", "skills", "config",
                     "trustedFolders.json", "antigravity-cli/settings.json", "antigravity"),
            # The first with an API key; the others with a Google login, which goes by Gemini Code Assist (its set-up
            # page names both for firewalls, 2026-12).
            hosts=("generativelanguage.googleapis.com", "oauth2.googleapis.com", "cloudcode-pa.googleapis.com")),
    # OpenCode talks to a background service unless told otherwise, and that service would run the agent's
    # commands outside the sandbox: so every agent gets a private one.
    Harness("opencode", "opencode", "opencode",
            run=("run", "--format", "json", "{args}", "{prompt}"), model=("--model", "{}"),
            bypass=("--standalone", "--auto"),
            state=("~/.local/share/opencode", "~/.local/state/opencode", "~/.cache/opencode"),
            read=("~/.config/opencode",)),
    # The programs below were set up from their published documentation (2026-11) and have not been run here.
    # pi asks nothing as shipped: it has no bypass flag.
    Harness("pi", "pi", "pi",
            run=("-p", "{prompt}", "--mode", "json", "{args}"), model=("--model", "{}"), effort=("--thinking", "{}"),
            state=("$PI_CODING_AGENT_DIR|~/.pi/agent",),
            guarded=("settings.json", "models.json", "mcp.json", "keybindings.json", "trust.json", "AGENTS.md",
                     "AGENTS.override.md", "CLAUDE.md", "SYSTEM.md", "APPEND_SYSTEM.md", "extensions", "skills",
                     "prompts", "themes"),
            efforts=CLAUDE_EFFORTS),
    # oh-my-pi, pi's fork: it approves calls by default, but for what the member's own deny rules and restricted
    # folders refuse, which --yolo lets through.
    Harness("omp", "omp", "pi",
            run=("-p", "{prompt}", "--mode", "json", "{args}"), model=("--model", "{}"), effort=("--thinking", "{}"),
            bypass=("--yolo",), state=("~/.omp/agent",),
            guarded=("config.yml", "models.yml", "mcp.json", "extensions", "skills", "rules", "AGENTS.md", "CLAUDE.md"),
            efforts=CLAUDE_EFFORTS),
    # Hermes, given one query (`-q`), refuses at once the commands its dangerous-command patterns match; `--yolo`
    # lets those run too, but never its "hardline" ones or the member's `approvals.deny` rules. Its program lives in
    # its own directory (hermes-agent/), which an agent must not rewrite.
    Harness("hermes", "hermes", "hermes",
            run=("chat", "-q", "{prompt}", "--oneshot", "--format", "stream-json", "{args}"), model=("-m", "{}"),
            bypass=("--yolo",), state=("$HERMES_HOME|~/.hermes",),
            guarded=("config.yaml", ".env", "SOUL.md", "memories", "skills", "plugins", "hooks", "cron",
                     "hermes-agent")),
    Harness("cursor", "cursor-agent", "cursor",
            run=("-p", "{prompt}", "--output-format", "json", "--trust", "{args}"), model=("--model", "{}"),
            bypass=("--force", "--sandbox", "disabled"), strip=("--sandbox",),
            state=("$CURSOR_CONFIG_DIR|~/.cursor", "~/.config/cursor"), read=("~/.agents",),
            guarded=("cli-config.json", "mcp.json", "hooks.json", "sandbox.json", "skills", "rules", "extensions",
                     "cli.json")),
    Harness("copilot", "copilot", "copilot",
            run=("-p", "{prompt}", "--output-format", "json", "--no-ask-user", "{args}"), model=("--model", "{}"),
            effort=("--effort", "{}"), efforts=CLAUDE_EFFORTS,
            bypass=("--allow-all", "--no-sandbox"), drop=("--sandbox",),     # a flag with no value
            # Its servers that use the account it is signed in with (its command reference, 2026-12): GitHub's, on by
            # default, and Microsoft 365's, on once the member enabled it.
            offline=("--disable-mcp-server", "github-mcp-server", "--disable-mcp-server", "WorkIQ"),
            state=("$COPILOT_HOME|~/.copilot",), read=("~/.agents",),
            passes=("GH_TOKEN", "GITHUB_TOKEN", "GH_HOST", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"),
            guarded=("settings.json", "mcp-config.json", "lsp-config.json", "permissions-config.json", "providers.json",
                     "copilot-instructions.md", "instructions", "agents", "skills", "hooks", "extensions",
                     "installed-plugins")),
    Harness("qwen", "qwen", "qwen",
            run=("-p", "{prompt}", "--output-format", "json", "{args}"), model=("-m", "{}"),
            bypass=("--approval-mode", "yolo"), strip=("--approval-mode",), state=("$QWEN_HOME|~/.qwen",),
            guarded=("settings.json", ".env", "QWEN.md", "AGENTS.md", "extensions", "skills", "agents", "commands",
                     "hooks")),
    Harness("droid", "droid", "factory",
            run=("exec", "-o", "json", "{args}", "{prompt}"), model=("-m", "{}"), effort=("-r", "{}"),
            efforts=CLAUDE_EFFORTS, bypass=("--skip-permissions-unsafe",), strip=("--auto",), state=("~/.factory",),
            guarded=("settings.json", "settings.local.json", "mcp.json", "hooks.json", "AGENTS.md", "specs", "skills",
                     "droids", "commands"),
            hosts=("api.factory.ai", "api.workos.com")),
    # Kimi Code asks nothing in prompt mode, and refuses `-p` together with `--yolo` or `--auto`: no bypass.
    Harness("kimi", "kimi", "kimi",
            run=("-p", "{prompt}", "--output-format", "stream-json", "{args}"), model=("-m", "{}"),
            state=("$KIMI_CODE_HOME|~/.kimi-code",), read=("~/.agents",),
            guarded=("config.toml", "tui.toml", "mcp.json", "AGENTS.md", "skills", "plugins", "bin")),
    Harness("goose", "goose", "goose", env={"GOOSE_MODE": "auto"},
            run=("run", "--no-session", "--output-format", "json", "{args}", "-t", "{prompt}"), model=("--model", "{}"),
            state=("~/.local/share/goose", "~/.local/state/goose"), read=("~/.config/goose", "~/.agents")),
    Harness("amp", "amp", "amp",
            run=("-x", "{prompt}", "--stream-json", "{args}"), model=("--model", "{}"),
            state=("~/.local/share/amp", "~/.cache/amp"), read=("~/.config/amp", "~/.config/agents", "~/.agents")),
    # Crush keeps its state and pasted API keys in one file, and runs any `$(...)` in it when it starts: each
    # agent gets a private copy of it.
    Harness("crush", "crush", "crush",
            run=("run", "-q", "{args}", "{prompt}"), model=("-m", "{}"), effort=("--reasoning-effort", "{}"),
            efforts=TO_HIGH, state=("~/.local/share/crush",), read=("~/.config/crush", "~/.agents"),
            copies=("~/.local/share/crush/crush.json",)),
)}

ALIASES = {"claude-code": "claude", "claude_code": "claude", "antigravity": "agy", "antigravity-cli": "agy",
           "gemini-cli": "gemini", "oh-my-pi": "omp", "hermes-agent": "hermes", "cursor-agent": "cursor",
           "cursor-cli": "cursor", "copilot-cli": "copilot", "github-copilot": "copilot", "qwen-code": "qwen",
           "factory": "droid", "kimi-code": "kimi", "kimi-cli": "kimi"}

def installed_default() -> str:
    """The agent program a clone uses when its member names none: $HAM_HARNESS, else the first one installed here
    (Claude Code first, then the others in the order of the table), else Claude Code."""
    env = os.environ.get("HAM_HARNESS", "").strip()
    if env:
        return env
    return next((n for n, h in HARNESSES.items() if shutil.which(h.exe)), "claude")


def harness_name(name) -> str:
    """The name an agent program goes by here: in small letters, an alias (`antigravity`) made what it stands for."""
    name = str(name).strip().lower()
    return ALIASES.get(name, name)


def harness(name=None, cmd=None) -> Harness:
    """The agent program named, or a command of the member's own: `cmd` with `{prompt}` where the prompt goes
    (and optionally `{model}`)."""
    if cmd:
        words = shlex.split(cmd) if isinstance(cmd, str) else list(cmd)
        if not any("{prompt}" in w for w in words):
            raise HamError("an agent command needs {prompt} where the task's prompt goes, e.g. "
                           "--agent-cmd 'my-agent --yes --prompt {prompt}'")
        return Harness(name or "custom", words[0], os.environ.get("HAM_FAMILY") or Path(words[0]).name,
                       args=tuple(words[1:]), custom=True)
    name = (name or "claude").lower()
    name = ALIASES.get(name, name)
    if name == "aider":
        raise HamError("aider cannot run shell commands unattended (with --yes-always it declines every one), so it "
                       "cannot run the evaluator or `ham check` that every task ends with")
    if name not in HARNESSES:
        raise HamError(f"unknown agent program {name!r}: one of {', '.join(HARNESSES)}, or --agent-cmd '<command "
                       "with {prompt}>'")
    return HARNESSES[name]


def flags(ws, h: Harness) -> tuple[list, list]:
    """The program to start and the member's flags for it (the bypass is added when it runs: see `trusted`). A
    run's config.toml may set them: `[drive] claude` and `args` for Claude Code, as before, and `[drive.<program>]
    exe` and `args` for the others."""
    cfg = ws.cfg["drive"]
    if h.custom:                                # a command of the member's own: exactly as they gave it, whatever
        return [h.exe], list(h.args)            # it is named (`--harness codex --agent-cmd ...` too)
    if h.name == "claude":
        exe, args = cfg.get("claude", h.exe), cfg.get("args", list(h.args))
    else:
        mine = cfg.get(h.name) if isinstance(cfg.get(h.name), dict) else {}
        exe, args = mine.get("exe", h.exe), mine.get("args", list(h.args))
    base = exe if isinstance(exe, list) else shlex.split(exe)
    return base, list(args)


SCRIPTS = (".sh", ".bash", ".zsh", ".py", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl")
# Programs and runtimes people install under their home directory, readable to a sandboxed agent so that it can
# do what its program does outside: run node and npx, uv tools, MCP servers, a browser for Playwright. Only the
# programs: none of these holds a login (Cargo's and uv's credentials stay out).
TOOLCHAINS = ("~/.local/bin", "~/.local/lib", "~/.local/share/uv/tools", "~/.local/share/uv/python", "~/.nvm",
              "~/.bun", "~/.deno", "~/.cargo/bin", "~/.rustup", "~/.pyenv", "~/go/bin", "~/.npm-global", "~/.volta",
              "~/.local/share/pnpm", "~/.local/share/fnm", "~/.cache/ms-playwright", "~/.cache/puppeteer")
CACHES = ("~/.cache", "~/.npm")       # writable, but the task's own (task_cache): nothing one task leaves there
CACHE_DAYS = 3                        # reaches another; its later attempts reuse it, and it goes once unused this long
# macOS cannot mount those over the member's own: these variables lead there instead. They are for what lies in
# ~/Library/Caches on a Mac, and for what programs make in a home directory, which bubblewrap leaves empty and writable:
# the packages of Go, Cargo, Gradle, pnpm and Yarn, and git's settings (a member's own may have it sign with a key).
CACHE_ENV = {"XDG_CACHE_HOME": "cache", "npm_config_cache": "npm", "GOCACHE": "cache/go-build",
             "GOMODCACHE": "cache/go-mod", "CARGO_HOME": "cache/cargo", "GRADLE_USER_HOME": "cache/gradle",
             "PNPM_HOME": "cache/pnpm", "YARN_GLOBAL_FOLDER": "cache/yarn", "PIP_CACHE_DIR": "cache/pip",
             "POETRY_CACHE_DIR": "cache/pypoetry", "DENO_DIR": "cache/deno", "COPILOT_CACHE_HOME": "cache/copilot",
             "CLANG_MODULE_CACHE_PATH": "cache/clang", "GIT_CONFIG_GLOBAL": "gitconfig"}



def expand(spec) -> list:
    """`$VAR|~/path`: the directory the variable names, or else the path."""
    out = []
    for alt in spec.split("|"):
        if alt.startswith("$"):
            v = os.environ.get(alt[1:])
            if v:
                return [Path(v)]
            continue
        out.append(Path(os.path.expanduser(alt)))
    return out[:1]


def hidden(home=None) -> list:
    """The directories a sandbox shows empty: every home directory on the machine (other people's and root's
    too, wherever /home really is) and this user's own, when it lies elsewhere."""
    home = Path(home or Path.home())
    out = [Path(os.path.realpath(d)) for d in ("/home", "/root") if os.path.isdir(d)]
    return [*dict.fromkeys(out), *([] if any(home == d or d in home.parents for d in out) else [home])]


def too_wide(p, home=None) -> bool:
    """Would mounting `p` show more of a home directory than a program needs: a home directory itself, what holds
    one, or a directory that holds everyone's logins and settings side by side (~/.local, ~/.config, ~/.cache)?"""
    home, p = Path(home or Path.home()), Path(p)
    roots = hidden(home)
    return (p in roots or p in home.parents or p == home or any(p.parent == r for r in roots if r != home)
            or p in {home / ".local", home / ".local" / "share", home / ".local" / "state", home / ".config",
                     home / ".cache"})


def installed(exe) -> list:
    """What a sandboxed agent must be able to read to start a program installed under a home directory: the
    directory it is found in, the package it belongs to, and the interpreter a script of it starts with (an
    npm-installed CLI under nvm, a uv tool, a native install under ~/.local/share). Never a whole home directory
    or ~/.local: only what the program and its interpreter are in."""
    home = Path.home()
    found = shutil.which(exe) if exe else None
    if not found:
        return []
    out = set()
    first, real = Path(found), Path(found).resolve()
    roots = hidden(home)

    def keep(p):
        p = Path(p)
        if p.is_absolute() and any(r in p.parents for r in roots) and not too_wide(p, home):
            out.add(p)

    keep(first.parent)
    keep(real.parent)
    for d in real.parents:                      # the package or environment the program belongs to
        if not any(r in d.parents for r in roots):
            break
        if (d / "package.json").exists() or (d / "pyvenv.cfg").exists() or (d / "Cargo.toml").exists():
            keep(d)
            cfg = d / "pyvenv.cfg"
            if cfg.exists():                    # a virtual environment's interpreter lives elsewhere
                for line in cfg.read_text(errors="replace").splitlines():
                    if line.split("=")[0].strip() == "home":
                        keep(Path(line.split("=", 1)[1].strip()).parent)
            if (d / "package.json").exists():
                break
    try:
        with real.open("rb") as f:
            head = f.readline(200).decode(errors="replace")
    except OSError:
        head = ""
    if head.startswith("#!"):                   # a script: the interpreter it names, wherever that is
        words = head[2:].split()
        if words and Path(words[0]).name == "env":      # `env node`, `env -S deno run`, `env FOO=1 python3`
            words = [w for w in words[1:] if not w.startswith("-") and "=" not in w]
        interp = words[0] if words else ""
        path = shutil.which(interp) if interp else None     # never a name looked up in the current directory
        if path and Path(path).is_absolute():
            keep(Path(path).parent)
            where = Path(path).resolve()
            keep(where.parent)
            if where.parent.name == "bin":      # an interpreter's installation: its bin/ and the lib/ beside it
                keep(where.parent.parent)
    return sorted(out)


# /run holds the sockets of the machine's daemons (the session bus, systemd, an SSH agent, docker), and a read-only
# mount does not stop a program connecting to one: a sandbox shows it empty, except what name resolution and a
# NixOS system need to work at all.
RUN_KEEP = ("/run/systemd/resolve", "/run/current-system", "/run/booted-system", "/run/wrappers",
            "/run/opengl-driver", "/run/opengl-driver-32")
SHARED = ("/home/linuxbrew/.linuxbrew",)        # programs installed for everyone under /home


# What a machine's bubblewrap can do, best first: (name, what it leaves out of `confine`). An unprivileged container
# (an LXC guest whose /proc has LXCFS files mounted over it) may not mount a /proc of the sandbox's own, and some
# do not give it process numbers of its own either: then it sees the machine's processes, and through /proc what
# they can reach (see guard_self).
LEVELS = (("full", ()), ("no own /proc", ("--proc",)), ("no own /proc or process numbers", ("--proc", "--unshare-pid")))

# macOS has a sandbox of its own, Seatbelt: `sandbox-exec -p <rules> <command>`. These are the rules every agent gets,
# before those `seatbelt` makes for it. The last one that matches decides, but a later rule for a whole family of
# operations (file-write*) does not undo one for a single operation. A name that some macOS does not know would make it
# refuse them all, hence `defined?`.
SEATBELT = "/usr/bin/sandbox-exec"
SEATBELT_TEMP = "^/private/var/folders/[^/]+/[^/]+/T/"          # where macOS gives each user a temporary directory
# What listens under these names in a temporary directory runs what it is told, or signs with a key, outside the
# sandbox: an SSH agent (macOS's own is launchd's), tmux, an editor. None can be reached, or moved to where it could be.
SEATBELT_LISTENERS = [
    f'#"{top}(com\\.apple\\.launchd\\.|ssh-|tmux-|zellij-|emacs[0-9]|nvim\\.|vscode-git-|vscode-ipc-)"'
    for top in ("^/private/tmp/", SEATBELT_TEMP)]
# What programs find in the user's temporary directory and run, its member's and the node's too: the tool that Apple's
# git, make, clang and python3 stand for, packages that bunx installed, and code that Node (for tsc), tsx, Jest, jiti,
# Metro, Playwright and Yarn compiled before. An agent's own programs keep theirs in /tmp, its $TMPDIR.
SEATBELT_RUN = ("xcrun_db", "bunx-", "node-compile-cache", "v8-compile-cache", "tsx-", "jest_", "jiti", "metro-cache",
                "playwright-transform-cache")


def any_case(name) -> str:
    """A pattern for `name` in capitals and in small letters: a Mac's disk takes CONFIG for config."""
    return "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in name)


SEATBELT_RULES = (
    "(version 1)", "(allow default)", "(deny file-write*)",
    "(allow file-write* " + " ".join(f'(literal "/dev/{d}")' for d in (
        "null", "zero", "tty", "ptmx", "stdout", "stderr", "dtracehelper")) + ' (subpath "/dev/fd"))',
    # A terminal it opened itself, and none of its member's: reading one takes what is typed there.
    '(deny file-read-data (regex #"^/dev/ttys"))',
    '(allow file-read-data file-write* (require-all (regex #"^/dev/ttys[0-9]+$") (extension "com.apple.sandbox.pty")))',
    # The user's own one too: `mktemp` and macOS's libraries take that whatever $TMPDIR says.
    f'(allow file-write* (subpath "/private/tmp") (regex #"{SEATBELT_TEMP}"))',
    "(deny file-write* " + " ".join(f"(regex {names})" for names in (
        *SEATBELT_LISTENERS, *(f'#"{SEATBELT_TEMP}{any_case(name)}"' for name in SEATBELT_RUN))) + ")",
    # Without this lock macOS opens no keychain, and Claude Code finds no login. The files next to it stay closed: they
    # name plug-ins that other programs load.
    '(allow file-write-data (regex #"^/private/var/folders/[^/]+/[^/]+/C/mds/mds\\.lock$"))',
    '(deny network-outbound (remote unix-socket (subpath "/private/var/run")) '
    '(remote unix-socket (subpath "/private/var/folders")) (remote unix-socket (subpath "/private/var/tmp")) '
    + " ".join(f"(remote unix-socket (path-regex {names}))" for names in SEATBELT_LISTENERS) + ")",
    f'(allow network-outbound (remote unix-socket (path-regex #"{SEATBELT_TEMP}tmp\\.")))',     # of a `mktemp -d`
    '(allow network-outbound (literal "/private/var/run/mDNSResponder"))',      # host names are looked up there
    # It sees the machine's other processes, and can neither end, debug nor read (Apple's `heap` does) one not its own.
    "(deny signal)", "(allow signal (target same-sandbox))",
    "(if (defined? 'signal-number) (allow signal (signal-number 0)))",          # "is it still running?"
    "(deny mach-priv-task-port)", "(allow mach-priv-task-port (target same-sandbox))",
    "(if (defined? 'mach-task-read) (deny mach-task-read))",
    "(if (defined? 'mach-task-read) (allow mach-task-read (target same-sandbox)))",
    # Nor read the words and variables one was started with, which hold its member's keys (the node's do): macOS tells
    # them where either of these two operations is open.
    '(deny sysctl-read (sysctl-name-prefix "kern.procargs"))',
    "(deny process-info-pidinfo)", "(allow process-info-pidinfo (target same-sandbox))",
    # Ways to have something done outside: Apple events (osascript), a job for launchd, `open`, typing into another
    # program, `defaults write`, a disk image mounted over a directory; and a hard link, a second name by which a file
    # could be read or written that is closed under its own.
    *(f"(if (defined? '{op}) (deny {op}))" for op in (
        "appleevent-send", "job-creation", "lsopen", "hid-control", "user-preference-write", "file-mount",
        "file-link")),
    # Who registers a login item; and the clipboard, which its member copies passwords to and pastes commands from.
    '(deny mach-lookup (global-name "com.apple.xpc.smd") (global-name "com.apple.pasteboard.1"))',
    # Apple events (on macOS 27), and requests to start a job that launchd has already (on 26), were seen to get through
    # all that: so the programs that send them do not run. Nor do those that take git's logins out of the keychain: an
    # agent could push with its member's. What a program of the agent's own does the same way is not stopped; and
    # `security`, which Claude Code reads its login with, also gives out the token `gh` keeps there.
    "(deny process-exec " + " ".join(f'(literal "{p}")' for p in (
        "/bin/launchctl", "/usr/bin/open", "/usr/bin/osascript", "/usr/bin/osacompile", "/usr/bin/automator",
        "/usr/bin/shortcuts")) + ' (regex #"/git-credential-[a-z]+$"))',
)
# Where people keep the keys and logins to other machines and accounts. bubblewrap shows no home directory at all.
# Seatbelt could only refuse one, and programs that are refused a file they find there stop (git, at ~/.gitconfig).
KEY_DIRS = ("~/.ssh", "~/.aws", "~/.gnupg", "~/.kube", "~/.config/gh", "~/.config/hamstercule", "$HAM_CONFIG_DIR")


@dataclass(frozen=True)
class Probe:
    level: str = ""         # one of LEVELS' names, or "Seatbelt" on macOS; "" when no sandbox can be had here
    drop: tuple = ()
    error: str = ""         # why not, when not


_probed: list = []


def probe_sandbox(fresh=False) -> Probe:
    """Which of LEVELS this machine's bubblewrap runs, tried once per process: each is started with `true` until
    one works. On macOS, whether Seatbelt runs `true` under the kinds of rules an agent gets. Another system, or no
    bwrap: none, and why."""
    if _probed and not fresh:
        return _probed[0]
    if sys.platform == "darwin":
        try:                            # with no program's directories, which `seatbelt` would get ready
            p = subprocess.run([*seatbelt("/private/tmp", h=Harness("probe", "true", "")), "/usr/bin/true"],
                               capture_output=True, text=True, timeout=20)
            why = "" if p.returncode == 0 else (p.stderr.strip().splitlines() or [f"exit {p.returncode}"])[-1][:300]
        except subprocess.TimeoutExpired:       # its own words name the whole command, rules and all
            why = "it did not finish in 20 s"
        except OSError as e:
            why = str(e)
        got = Probe(error=f"{SEATBELT} cannot make a sandbox here: {why}") if why else Probe("Seatbelt")
    elif not sys.platform.startswith("linux"):
        got = Probe(error=f"no sandbox is known here for this system ({sys.platform})")
    elif not shutil.which("bwrap"):
        got = Probe(error="bubblewrap (the `bwrap` command) is not installed here")
    else:
        got, first = None, ""
        for name, drop in LEVELS:
            try:
                p = subprocess.run([*confine(drop=drop), "true"], capture_output=True, text=True, timeout=20)
            except (OSError, subprocess.TimeoutExpired) as e:
                first = first or str(e)
                continue
            if p.returncode == 0:
                got = Probe(name, drop)
                break
            first = first or (p.stderr.strip().splitlines() or [f"exit {p.returncode}"])[-1][:300]
        if not got and "uid map" in first and Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns") \
                .exists() and Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns").read_text().strip() == "1":
            first += (" (AppArmor allows no user namespaces here, as on Ubuntu 24.04: an AppArmor profile for "
                      "/usr/bin/bwrap with `userns,` in it lets bubblewrap make them; see deploy/README.md)")
        got = got or Probe(error=f"bubblewrap is installed but cannot make a sandbox here: {first}")
    _probed[:] = [got]
    return got


def how_to_sandbox() -> str:
    """How to get a sandbox on this system, or to run the agents without one."""
    if sys.platform == "darwin":
        how = (f"Nothing is to be installed: {SEATBELT} is a part of macOS. It cannot start inside another sandbox, so "
               "run `ham` in a terminal of your own, not from an agent or an app that sandboxes what it runs")
    elif sys.platform.startswith("linux"):
        how = ("Install bubblewrap (`sudo apt install bubblewrap`, `sudo dnf install bubblewrap` or `sudo pacman -S "
               "bubblewrap`) and let it make user namespaces (`sudo sysctl kernel.unprivileged_userns_clone=1`; "
               "on Ubuntu 24.04 and later, an AppArmor profile for /usr/bin/bwrap with `userns,` in it)")
    else:
        how = "Sandboxed agents need Linux, with bubblewrap, or macOS"
    return (f"{how}. Or run the agents with no sandbox on purpose: `--no-sandbox` on `ham agent` or `ham up`, or on "
            "`ham join`, which keeps it for the clone (`\"sandbox\": false` in .ham-node/node.json)")


HOW_TO_SANDBOX = how_to_sandbox()


def need_sandbox() -> Probe:
    """The sandbox this machine can make, or a refusal that says how to get one: an agent that is meant to be in a
    sandbox never runs without one."""
    probe = probe_sandbox()
    if not probe.level:
        kind = "a bubblewrap sandbox" if sys.platform.startswith("linux") else "a sandbox"
        raise HamError(f"headless agents run inside {kind} by default, and none can be made here: "
                       f"{probe.error}. {how_to_sandbox()}")
    return probe


_netns: list = []


def no_netns() -> str:
    """Why this machine, which can make a sandbox, can make none with an empty network namespace; "" when it can.
    Tried once per process, apart from LEVELS: a machine that cannot can still make the ordinary sandbox."""
    if sys.platform == "darwin":
        return "macOS has no network namespaces"
    if not _netns:
        try:
            p = subprocess.run([*confine(), "--unshare-net", "true"], capture_output=True, text=True, timeout=20)
            why = "" if p.returncode == 0 else (p.stderr.strip().splitlines() or [f"exit {p.returncode}"])[-1][:300]
        except (OSError, subprocess.TimeoutExpired) as e:
            why = str(e)
        _netns[:] = [why]
    return _netns[0]


def need_netns():
    """An empty network namespace, which a sandbox with a closed network is made of, or a refusal with bubblewrap's
    reason: an agent whose network is meant to be closed never runs with an open one."""
    need_sandbox()
    why = no_netns()
    if why:
        tool = "Seatbelt" if sys.platform == "darwin" else "bubblewrap"
        raise HamError(f"this agent's network is to be closed (egress mode `closed`), and {tool} cannot make a "
                       f"network namespace here: {why}. It is not run with an open network instead")


def guard_self():
    """Keep this process out of reach of a sandbox that has no /proc of its own: there, a program in it could
    read files through /proc/<this process>/root as this process sees them, outside the sandbox. A process that
    is not dumpable can be looked into only by root. It applies to this process only; programs it starts are
    ordinary again (each sandbox is started anew from it)."""
    if sys.platform.startswith("linux"):
        with contextlib.suppress(Exception):
            import ctypes
            ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0)     # PR_SET_DUMPABLE, 0


GPU_DEVICES = ("/dev/nvidia*", "/dev/nvidia-caps", "/dev/dri", "/dev/kfd")    # NVIDIA, and AMD's ROCm


def gpu_devices() -> list:
    """bubblewrap words that put this machine's GPU devices in a sandbox, which otherwise has none (`--dev`)."""
    import glob
    return [w for pat in GPU_DEVICES for p in sorted(glob.glob(pat)) for w in ("--dev-bind", p, p)]


def confine(home=None, drop=None, gpu=False) -> list:
    """The start of every bubblewrap command here, the agents' sandbox and the hub's checks' alike: the system
    read-only; /tmp, /run and every home directory empty; its own process numbers (it sees and can signal none of
    the machine's other processes), shared memory, host name and terminal session; and it ends with its parent.
    `drop` are the parts this machine cannot give (see LEVELS); by default, what probe_sandbox() found. With
    `gpu`, the machine's GPU devices are there too (a task or job tagged `compute = "gpu"`); without, none is."""
    drop = probe_sandbox().drop if drop is None else drop
    out = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
           "--new-session", "--die-with-parent", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run"]
    if "--unshare-pid" in drop:
        out.remove("--unshare-pid")
    if "--proc" in drop:
        i = out.index("--proc")
        del out[i:i + 2]
    if gpu:
        out += gpu_devices()
    if os.path.isdir("/var/run") and not os.path.islink("/var/run"):    # mostly a link to /run, emptied with it
        out += ["--tmpfs", "/var/run"]
    resolv = os.path.realpath("/etc/resolv.conf")       # systemd-resolved: /etc/resolv.conf is a link into /run
    for path in dict.fromkeys([*RUN_KEEP, *([os.path.dirname(resolv)] if resolv.startswith("/run/") else [])]):
        if os.path.exists(path):
            out += ["--ro-bind", path, path]
    for d in hidden(home):
        out += ["--tmpfs", str(d)]
    for path in SHARED:
        if os.path.isdir(path):
            out += ["--ro-bind", path, path]
    return out


def scripts_in(state, skip=(), depth=4, budget=5000, most=300) -> list:
    """What a later session of the program may run from its own directory: scripts and executables, at any depth
    up to `depth`, looking at no more than `budget` entries (a directory of transcripts is not walked to its end)
    and naming at most `most`. Guarded names (`skip`) are read-only already; node_modules is not walked."""
    out, todo, seen = [], [(Path(state), 0)], 0
    while todo and seen < budget and len(out) < most:
        d, level = todo.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            seen += 1
            if level == 0 and e.name in skip or e.is_symlink():
                continue
            if e.is_dir(follow_symlinks=False):
                if level + 1 < depth and e.name not in ("node_modules", ".git"):
                    todo.append((Path(e.path), level + 1))
            elif e.is_file(follow_symlinks=False) and (Path(e.name).suffix in SCRIPTS or os.access(e.path, os.X_OK)):
                out.append(Path(e.path))
    return out[:most]


def listening(tops, depth=3, budget=5000, most=300) -> list:
    """The Unix sockets in the directories `tops` and those in them, `depth` deep: all of `tops`, then no more than
    about `budget` entries, and at most `most` (as `scripts_in`)."""
    out, todo = [], [(top, 1) for top in tops]
    for d, level in todo:                   # grows as it goes
        if level > 1 and budget < 0:
            break
        with contextlib.suppress(OSError):
            for e in os.scandir(d):
                budget -= 1
                if e.is_dir(follow_symlinks=False):
                    if level < depth:
                        todo.append((e.path, level + 1))
                elif not (e.is_symlink() or e.is_file(follow_symlinks=False)):
                    out.append(e.path)
    return out[:most]


def seatbelt(cwd, read=(), write=(), pins=(), h: Harness | None = None, cache=None) -> list:
    """The command prefix that runs an agent inside Seatbelt, macOS's own sandbox: what `sandbox` says of its
    arguments, in the same order, as rules on paths where bubblewrap has mounts.
    Seatbelt only refuses. It hides nothing and gives no private copy, so on macOS an agent also reads whatever its
    member can but for KEY_DIRS (where only what `read` names is open), shares /tmp and its member's own temporary
    directory with the machine's other programs, sees which of them run, and writes its program's `shared` files
    themselves. Rules match a file's real path: a link is followed here where no agent can have made it, and what an
    agent may write is a directory that is there and that it cannot put a link in the place of."""
    h = h or HARNESSES["claude"]
    rules, roots, shut = list(SEATBELT_RULES), [], []
    within = lambda p, tops: any(p == t or t in p.parents for t in tops)
    real = lambda paths: list(dict.fromkeys(Path(p).resolve() for p in paths))
    # the name itself, and what a link by that name leads to
    both = lambda paths: list(dict.fromkeys(q for p in map(Path, paths) for q in (p.parent.resolve() / p.name,
                                                                                  p.resolve())))
    temps = real([tempfile.gettempdir(), "/private/tmp", *Path("/private/var/folders").glob("*/*/T")])

    def rule(what, paths, form="(subpath {})", known=""):       # `known`: an operation that some macOS does not know
        # One that is too long, and Seatbelt refuses them all: Nix splits its own at 16 KB. macOS opens no path of 1024.
        words = [form.format(w) for w in dict.fromkeys(json.dumps(str(p), ensure_ascii=False) for p in paths)
                 if len(os.fsencode(w)) < 1024]
        for i in range(0, len(words), 16):
            text = f"({what} {' '.join(words[i:i + 16])})"
            rules.append(f"(if (defined? '{known}) {text})" if known else text)

    def allow(*paths):
        roots.extend(real(paths))
        rule("allow file-write*", real(paths))

    def deny(*paths):
        shut.extend(both(paths))
        rule("deny file-write*", both(paths))

    seen = real([*read, *(p for spec in h.read for p in expand(spec))])
    rule("deny file-write*", [temps[0] / "ham-"], "(prefix {})")    # the node's own, such as an update it is unpacking
    # A clone or a worktree in /tmp: of the directory it is in there, only what is allowed below can be written.
    deny(*(t / p.relative_to(t).parts[0] for t in temps for p in [*seen, *real([cwd])] if t in p.parents))
    for state in (p for spec in h.state for p in expand(spec)):
        with contextlib.suppress(OSError):
            state.mkdir(parents=True, exist_ok=True)
        allow(state)
        rule("allow file-write*", [f"{state.resolve()}.lock"])      # Claude Code's while it renews its login
        kept = [*(state / name for name in h.guarded),
                *(p for spec in h.copies + h.scratch for p in expand(spec) if state in p.parents)]
        for p in kept:                  # there, it has one name on a disk that takes COMMANDS for commands
            hold(p)
        mine = own_folders(state / h.projects, cwd) if h.projects else []
        deny(*kept, *scripts_in(state, (*h.guarded, h.projects) if mine else h.guarded))
        for p in kept:
            # Still missing: closed in any letters. A Mac's disk takes one letter for the `fi` of config, too.
            if not os.path.lexists(p):
                top = re.sub(r"[^A-Za-z0-9/_-]+", "[^/]+", str(p.parent.resolve()))
                name = any_case(p.name).replace("[fF][iI]", "[^/]+")
                rules.append(f'(deny file-write* (regex #"^{top}/{name}(/|$)"))')
        if mine:
            deny(state / h.projects)
            allow(*mine)
            deny(*(d / "memory" for d in mine))
        elif h.projects:
            deny(*(state / h.projects).glob("*/memory"))
    # A link there is not followed: an agent can have made it.
    rule("allow file-write*", [p.parent.resolve() / p.name for spec in h.shared for p in expand(spec)], "(prefix {})")
    allow(*([cache] if cache else ()), cwd, *write)
    deny(*pins)
    # Whatever listens in a temporary directory by now is another program.
    there = [p for p in listening(temps) if not within(Path(p), roots)]
    deny(*there)
    rule("deny network-outbound", there, "(remote unix-socket (subpath {}))")
    keys = both(p for spec in KEY_DIRS for p in expand(spec))
    shut.extend(keys)
    rule("deny file-read* file-write*", keys)
    # A clone (`cp -c`) copies a file without opening it, and a directory with all it holds.
    rule("deny file-clone", keys, known="file-clone")
    rule("deny file-clone", (d for p in keys for d in p.parents if d.name), "(literal {})", known="file-clone")
    opened = [p for p in seen if within(p, keys)]
    rule("allow file-read*", opened)
    rule("allow file-read-metadata", (d for p in opened for d in p.parents if within(d, keys)), "(literal {})")
    # Its own sockets, and those it is given; no other under the home directory (docker's, an SSH agent's, an editor's).
    rule("deny network-outbound", real([Path.home()]), "(remote unix-socket (subpath {}))")
    rule("allow network-outbound", [*roots, *both(pins)], "(remote unix-socket (subpath {}))")
    # A directory that holds something closed is not moved, or that would be open under its new name; nor is a place
    # the agent may write, or it could leave a link there for the next one to follow.
    rule("deny file-write-create file-write-unlink",
         [*roots, *(d for p in shut for d in p.parents if within(d, [*roots, *temps]))], "(literal {})")
    out = [SEATBELT, "-p", "\n".join(rules)]
    if cache:                       # Go leaves its modules read-only unless told: `task_cache` could not remove them
        top = Path(cache).resolve()
        out += ["/usr/bin/env", "GOFLAGS=-modcacherw", *(f"{k}={top / v}" for k, v in CACHE_ENV.items())]
    return out


def sandbox(cwd, read=(), write=(), pins=(), config=None, h: Harness | None = None, cache=None, gpu=False,
            scratch=None, closed=False) -> list:
    """The command prefix that runs an agent inside bubblewrap (see `confine`: the system read-only, /tmp, /run and
    the home directories empty, no other process in sight), or on macOS inside Seatbelt, which keeps less from it (see
    `seatbelt`). The network is the machine's own, unless `closed`: then it is an empty one, with a loopback of its
    own and nothing else (see `WayOut`). Readable besides: `read`.
    Writable: `cwd` (the task's worktree) and `write`. `pins` stay read-only inside what is writable. The agent
    program's own directories are writable, because it keeps its login and its transcripts there, except for
    the parts a later session would load or run (and any script in them), which are made empty first where they
    are missing; a file it rewrites as it runs is a private copy at `config`, and a directory where it writes the
    helpers it runs (`Harness.scratch`) a private copy in the directory `scratch`.
    What this does not keep in: whatever the agent can read (the clone, the node's token, its own login) can
    leave over the network, when `closed` only to the hosts its proxy lets it reach; and it can still write
    transcripts and new files into its program's directory."""
    probe = need_sandbox()
    if sys.platform == "darwin":
        if closed:
            need_netns()                # a refusal: none can be made there
        return seatbelt(cwd, read, write, pins, h, cache)
    if probe.drop:
        guard_self()
    h = h or HARNESSES["claude"]
    home = Path.home()
    ro = lambda path: ["--ro-bind", str(path), str(path)] if Path(path).exists() else []
    rw = lambda path: ["--bind", str(path), str(path)] if Path(path).exists() else []
    out = [*confine(home, gpu=gpu), *(["--unshare-net"] if closed else [])]
    if cache:                           # caches first: the toolchains under ~/.cache are mounted inside them
        for spec in CACHES:
            mine = Path(cache) / Path(spec).name.lstrip(".")
            for p in (Path(cache), mine):   # where an earlier agent may have written: a link left there would
                if p.is_symlink() or p.exists() and not p.is_dir():     # mount what it points at, writable
                    p.unlink()
            mine.mkdir(parents=True, exist_ok=True)
            out += ["--bind", str(mine), os.path.expanduser(spec)]
    for spec in TOOLCHAINS:
        out += ro(os.path.expanduser(spec))
    for path in read:
        out += ro(path)
    for spec in h.read:
        for path in expand(spec):
            out += ro(path)
    states = [state for spec in h.state for state in expand(spec)]
    own = [p for spec in (h.scratch if scratch else ()) for p in expand(spec)]
    for state in states:
        out += rw(state)
        for name in h.guarded:
            if state.is_dir():
                hold(state / name)
            out += ro(state / name)
        if state.is_dir():                      # a script there is something a hook of a later session may run
            for f in scripts_in(state, h.guarded):
                if not any(f == p or p in f.parents for p in own):      # a private copy covers those
                    out += ro(f)
        if h.projects and state.is_dir():
            out += own_project(state / h.projects, cwd)
    if config and h.copies:
        top = Path(os.path.expanduser(h.copies[0]))
        # Always a private copy, the program's own file or none: without one, an agent could create the file in
        # the program's writable directory, and a later session outside the sandbox would load it.
        data = top.read_bytes() if top.is_file() else b"{}" if top.suffix == ".json" else b""
        if not os.path.lexists(top) and any(top.parent == s or s in top.parents for s in states if s.is_dir()):
            hold(top)                   # the place to mount on, in a directory of the host's: an empty one
        Path(config).unlink(missing_ok=True)    # where an agent could have left a link by its name
        with os.fdopen(os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as f:
            f.write(data)
        out += ["--bind", str(config), str(top)]
    for i, path in enumerate(own):
        mine = Path(scratch) / f"{i}.{path.name}"
        private_copy(path, mine)
        out += ["--bind", str(mine), str(path)]
    for path in [cwd, *write]:
        out += rw(path)
    for path in pins:
        out += ro(path)
    return [*out, "--chdir", str(cwd)]


def egress_mode(box) -> str | None:
    """What `box["egress"]` says of the agent's network: None (absent: as it is), "log" or "closed". A refusal for
    anything else, which must not pass for an open network, and for `closed` where this machine cannot close it."""
    way = (box or {}).get("egress")
    if way is None:
        return None
    mode = way.get("mode") if isinstance(way, dict) else None
    if mode not in ("log", "closed"):
        raise HamError(f"not a setting for an agent's network: {way!r} (its mode is `log` or `closed`)")
    if mode == "closed":
        need_netns()
    elif sys.platform == "darwin":      # egress.relay ends with the agent by Linux's prctl
        raise HamError("the proxy that notes the hosts an agent asks for (egress mode `log`) does not run on macOS: "
                       "use `--egress off`")
    return mode


class WayOut:
    """What one run of one agent needs for `box["egress"]` = {"mode": "log" or "closed", "allow": [rule, ...],
    "exact": [[host, port], ...], "log": path or None}: a proxy of its own in this process (egress.Proxy), its socket
    in a private directory, and `words`, the relay that goes between the sandbox's command prefix and the agent's
    command. The sandbox gets `read`, `pins` (the socket's directory, read-only, mounted last: the agent can connect
    and cannot put another socket there) and `closed`. With no `box["egress"]` all of it is empty, and nothing is
    opened. Whoever makes one closes it, however the run ends: then what the agent asked for goes to the log as one
    line, with `who` ran (its task, attempt and program), also when it asked for nothing."""

    def __init__(self, box, **who):
        mode = self.mode = egress_mode(box)
        self.who, self.log = who, None
        self.closed, self.read, self.pins, self.words = mode == "closed", [], [], []
        self.directory = self.proxy = None
        if not mode:
            return
        way = box["egress"]
        self.log = way.get("log")
        self.directory = tempfile.TemporaryDirectory(prefix="ham-egress-", ignore_cleanup_errors=True)
        try:
            path = Path(self.directory.name) / "socket"
            self.proxy = egress.Proxy(path, way.get("allow"), way.get("exact"), log_only=not self.closed)
        except BaseException:
            self.directory.cleanup()
            raise
        # A server on this machine's localhost keeps its address inside: clients never send that to a proxy. Not in
        # `log` mode, where the port is there already.
        ports = {}
        for host, port in sorted(self.proxy.exact) if self.closed else ():
            if egress.loopback(host):
                ports.setdefault(port, egress.joined(host, port))       # one port, one listener
        script = Path(egress.__file__).resolve()
        self.read = [script.parent, *installed(sys.executable)]
        self.pins = [self.directory.name]
        self.words = [sys.executable, "-I", str(script), "relay", str(path),
                      *(w for port, to in ports.items() for w in ("--forward", f"{port}={to}")), "--mode", mode, "--"]

    def close(self):
        if self.proxy:
            self.proxy.close()
        if self.directory:
            self.directory.cleanup()
        log, self.log = self.log, None              # once
        if log:
            try:
                egress.record(log, {"at": int(time.time()), **self.who, "mode": self.mode,
                                    "hosts": [[*key, n] for key, n in self.seen().items()]})
            except Exception as e:                  # noqa: BLE001  a record never costs the run
                print(f"  {self.who.get('task')}: could not note the hosts its agent asked for in {log}: {e}",
                      flush=True)

    def seen(self) -> dict:
        if not self.proxy:
            return {}
        with self.proxy.lock:
            return dict(self.proxy.seen)

    def shut_out(self) -> list:
        """The hosts that a closed network refused this run's agent, as `--allow` would name them."""
        return [egress.joined(host, port).removesuffix(f":{egress.PORT}")
                for host, port, verdict in self.seen() if self.closed and verdict == "refused"]


def private_copy(src, dest):
    """A fresh copy of the directory `src` at `dest`, links copied as links; an empty directory when there is none
    (or `src` is a link: what it leads to is not copied)."""
    dest = Path(dest)
    if dest.is_symlink() or dest.exists() and not dest.is_dir():
        dest.unlink()
    elif dest.exists():
        shutil.rmtree(dest)
    src = Path(src)
    if src.is_dir() and not src.is_symlink():
        shutil.copytree(src, dest, symlinks=True)
    else:
        dest.mkdir(parents=True)


def task_cache(keep, tid) -> Path:
    """The directory for one task's caches, under the node's `keep` (no agent can write there): its own, so that
    a package one task's agent leaves in a cache is never installed by another's. A later attempt of the same task
    finds what the first downloaded; the caches of tasks not run for CACHE_DAYS days are removed here."""
    root = Path(keep) / "caches"
    if root.is_symlink() or root.exists() and not root.is_dir():
        root.unlink()
    root.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for d in os.scandir(root):
        with contextlib.suppress(OSError):
            if d.is_dir(follow_symlinks=False) and now - d.stat(follow_symlinks=False).st_mtime > CACHE_DAYS * 86400:
                shutil.rmtree(d.path, ignore_errors=True)
    mine = root / (re.sub(r"[^A-Za-z0-9._-]", "_", str(tid))[:80].lstrip(".") or "task")
    if mine.is_symlink():
        mine.unlink()
    mine.mkdir(exist_ok=True)
    os.utime(mine)
    return mine


def own_folders(base, cwd) -> list:
    """The folders of the directory `cwd` in a program's `Harness.projects`, each made with its memory/ where it is
    missing: named as Claude Code names them, every character but a letter or digit made `-`. None when the name is too
    long to be that plain: the program hashes it."""
    names = [re.sub(r"[^A-Za-z0-9]", "-", p) for p in dict.fromkeys([str(cwd), os.path.realpath(cwd)])]
    mine = [] if any(len(n) > 200 for n in names) else [Path(base) / n for n in names]
    for d in mine:
        if d.is_symlink():                      # left by an agent: mounted, it would take the mount elsewhere
            d.unlink()
        (d / "memory").mkdir(parents=True, exist_ok=True)
    return mine


def own_project(base, cwd) -> list:
    """Mounts that leave a program's per-directory folders (`Harness.projects`) read-only but for the one of the
    directory it runs in (`own_folders`); and in that one, its memory/ read-only too. Where that one is not known,
    nothing is made read-only but every memory/ there is (the program writes its transcripts where it cannot be
    told)."""
    base = Path(base)
    mine = own_folders(base, cwd)
    if not mine:
        mems = [d / "memory" for d in base.iterdir() if d.is_dir() and not d.is_symlink()] if base.is_dir() else []
        return [w for m in mems if m.is_dir() for w in ("--ro-bind", str(m), str(m))]
    out = ["--ro-bind", str(base), str(base)]
    for d in mine:
        out += ["--bind", str(d), str(d), "--ro-bind", str(d / "memory"), str(d / "memory")]
    return out


DIRS = {"hooks", "plugins", "skills", "agents", "rules", "prompts", "commands", "extensions", "memories", "cron",
        "specs", "bin", "themes", "modes", "instructions", "installed-plugins", "droids", "hermes-agent"}
# guarded names that are directories in every program that has them; `config` (Antigravity, Gemini CLI) is not
# among them: which kind of thing it is there is not known here, so a missing one is left missing


def hold(path):
    """Make a guarded path that is not there yet, so that it can be mounted read-only: otherwise an agent could
    create it (a CLAUDE.md, a hooks directory) and a later session outside the sandbox would load what it wrote.
    bubblewrap would leave an empty file there anyway, as the place to mount on. A name with a suffix is a file,
    empty (`{}` for JSON: no settings); a name without one is an empty directory."""
    path = Path(path)
    if os.path.lexists(path):
        return
    if not (path.suffix or path.name.startswith(".") or path.name in DIRS):
        return                          # a name that could be either (`config`): making the wrong kind of thing
    try:                                # would break the program outside the sandbox too, so it is left alone
        if path.suffix or path.name.startswith("."):
            path.parent.mkdir(parents=True, exist_ok=True)
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "w") as f:
                f.write("{}" if path.suffix == ".json" else "")
        else:
            path.mkdir(parents=True)
    except FileExistsError:             # another agent starting at the same moment made it
        pass


# What of the node's environment a sandboxed agent is given: what any program needs to run (its path, its home,
# its language, a proxy and the certificates to reach the network), the node's own HAM_* settings, and what the
# agent programs read their provider logins and settings from. Nothing else: not the session bus, the SSH agent,
# the runtime directory or whatever other secrets the member's shell holds.
ENV_NAMES = {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TERM", "COLORTERM", "NO_COLOR",
             "FORCE_COLOR", "TZ", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "http_proxy", "https_proxy",
             "no_proxy", "all_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
             "NODE_EXTRA_CA_CERTS", "GIT_SSL_CAINFO", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
             "XDG_STATE_HOME", "XDG_CONFIG_DIRS", "XDG_DATA_DIRS", "NVM_DIR", "NVM_BIN", "NVM_INC", "PYENV_ROOT",
             "PYENV_VERSION", "BUN_INSTALL", "DENO_DIR", "DENO_INSTALL", "CARGO_HOME", "RUSTUP_HOME", "GOPATH",
             "GOROOT", "VOLTA_HOME", "PNPM_HOME", "PLAYWRIGHT_BROWSERS_PATH", "API_TIMEOUT_MS", "MAX_THINKING_TOKENS",
             "MAX_MCP_OUTPUT_TOKENS", "USE_BUILTIN_RIPGREP", "RUST_LOG", "CLOUD_ML_REGION",
             # a model provider's key and project, as Gemini CLI, Antigravity and Codex on Azure read them
             "GOOGLE_API_KEY", "GOOGLE_GEMINI_BASE_URL", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT",
             "GOOGLE_CLOUD_LOCATION"}
ENV_PREFIXES = ("LC_", "HAM_", "ANTHROPIC_", "CLAUDE_", "OPENAI_", "CODEX_", "AZURE_OPENAI_", "GEMINI_",
                "OPENROUTER_", "GROQ_", "MISTRAL_", "DEEPSEEK_", "XAI_", "TOGETHER_",
                "FIREWORKS_", "CEREBRAS_", "OLLAMA_", "LITELLM_", "DASHSCOPE_", "MOONSHOT_", "NOUS_", "OPENCODE_",
                "PI_", "OMP_", "HERMES_", "CURSOR_", "COPILOT_", "QWEN_", "FACTORY_", "DROID_", "KIMI_", "GOOSE_",
                "AMP_", "CRUSH_", "DISABLE_", "MCP_", "BASH_DEFAULT_", "BASH_MAX_")
# A cloud account's credentials reach the agent only when its program is told to reach its model through that
# cloud (Claude Code on Bedrock or Vertex, Gemini on Vertex): otherwise they are the member's keys to everything
# else in that account. The switch, the prefixes it lets through.
CLOUDS = {"CLAUDE_CODE_USE_BEDROCK": ("AWS_",), "CLAUDE_CODE_USE_VERTEX": ("GOOGLE_", "CLOUDSDK_", "VERTEX_"),
          "GOOGLE_GENAI_USE_VERTEXAI": ("GOOGLE_", "CLOUDSDK_", "VERTEX_")}
# What lets a person into the run, or acts for one: for `ham join` and `ham login` on the member's own machine,
# never for an agent (one that is talked into it could join the run as somebody else).
ENV_SECRETS = {"HAM_PASSWORD", "HAM_INVITE", "HAM_KEY", "HAM_TAILSCALE_API"}


def agent_env(h: Harness, root, sandboxed=False) -> dict:
    """The environment an agent runs in. Outside the sandbox it is the node's own, as it always was: the agent can
    read everything this user can anyway (the SSH agent's socket, the session bus), so taking variables away would
    hide nothing, and would break what a member's own setup gives it. Inside, only what `ENV_*` name, what the
    program itself needs (`passes`, the variables its directories are named by), and what $HAM_AGENT_ENV names
    (`NAME` or `PREFIX_*`, separated by spaces or commas) for a program or a tool not known here."""
    env = dict(os.environ)
    env.pop("HAM_EGRESS", None)         # what the relay tells an agent of its own network, not of the node's
    if sandboxed:
        extra = [w for w in re.split(r"[\s,]+", os.environ.get("HAM_AGENT_ENV", "")) if w]
        names = ENV_NAMES | set(h.passes) | {a[1:] for spec in h.state + h.read for a in spec.split("|")
                                            if a.startswith("$")} | {w for w in extra if not w.endswith("*")}
        clouds = tuple(x for switch, px in CLOUDS.items() if env.get(switch, "").strip().lower() not in ("", "0", "false")
                       for x in px)
        prefixes = ENV_PREFIXES + clouds + tuple(w[:-1] for w in extra if w.endswith("*") and len(w) > 1)
        env = {k: v for k, v in env.items() if k in names or k.startswith(prefixes) and k not in ENV_SECRETS}
        env["TMPDIR"] = "/tmp"          # the sandbox's own; the node's may be a directory it cannot see
    # For every program, not only Claude Code: a command of the member's own may start it too.
    env["ENABLE_CLAUDEAI_MCP_SERVERS"] = "true" if connectors_on(root) else "false"
    return {**env, **h.env, "HAM_ROOT": str(root)}      # `ham` finds the task from anywhere


def connectors_on(root) -> bool:
    """Did the member of the node that `root` belongs to (a task's worktree, or the start-up check's directory, both
    in its .ham-node/) let its agents use the connectors of the account their program is signed in with? Only
    `"connectors": true` in its node.json says so: nothing a hub, a run or a task sends is written there, and a
    sandboxed agent cannot write it. Outside a node, or when it cannot be read: no."""
    d = next((p for p in Path(root).resolve().parents if p.name == ".ham-node"), None)
    try:
        who = json.loads((d / "node.json").read_text()) if d else None
    except (OSError, ValueError):
        return False
    return isinstance(who, dict) and who.get("connectors") is True


def connectors_off(h: Harness, base, args, root) -> tuple[list, list]:
    """The program and flags to run with, its account's connectors kept out unless the member let them in
    (`connectors_on`). Claude Code has its variable for that (`agent_env`), but the `env` of a `--settings` replaces it,
    and so do the project's own settings files, for what the session starts, and a program line that starts with
    `env`. Its setting `disableClaudeAiConnectors` holds from any scope once true: where one of those is there, it
    is given too. Only the last `--settings` counts, so one given already is put into it. MCP servers the member
    configured stay."""
    base, args = list(base), list(args)
    if h.custom or connectors_on(root):
        return base, args
    if h.name != "claude":
        return base, args + list(h.offline)
    given = None
    for words in (base, args):
        i = 0
        while i < len(words):
            w = str(words[i])
            if w == "--settings" and i + 1 < len(words):
                given = str(words[i + 1])
                del words[i:i + 2]
            elif w.startswith("--settings="):
                given = w.split("=", 1)[1]
                del words[i]
            else:
                i += 1
    env = Path(base[0]).name == "env" or any("ENABLE_CLAUDEAI_MCP_SERVERS" in str(w) for w in base)
    if given is None and not env and not any(
            os.path.lexists(Path(root) / ".claude" / f) for f in ("settings.json", "settings.local.json")):
        return base, args               # nothing here can replace the variable
    try:
        text = given if given is None or given.lstrip().startswith("{") else \
            (Path(root) / os.path.expanduser(given)).read_text()
        mine = json.loads(text) if text is not None else {}
        if not isinstance(mine, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as e:
        raise HamError(f"cannot read the settings given to Claude Code with --settings ({given[:200]}): {e}") from e
    if isinstance(mine.get("env"), dict):
        mine["env"] = {k: v for k, v in mine["env"].items() if k != "ENABLE_CLAUDEAI_MCP_SERVERS"}
    return base, [*args, "--settings", json.dumps({**mine, "disableClaudeAiConnectors": True})]


def mcp_commands(h: Harness) -> list:
    """The programs a Claude Code session starts as MCP servers: a sandboxed agent must be able to start them."""
    if h.name != "claude":
        return []
    try:
        d = json.loads(Path(os.path.expanduser("~/.claude.json")).read_text())
    except (OSError, ValueError):
        return []
    servers = list((d.get("mcpServers") or {}).values())
    for proj in (d.get("projects") or {}).values():
        servers += list(((proj or {}).get("mcpServers") or {}).values())
    return [str(x["command"]) for x in servers if isinstance(x, dict) and x.get("command")]


def command(h: Harness, base, args, prompt, model=None, effort=None, line=None, values=None) -> list:
    """The whole command line that runs one task headless. `line` is the program's command line to use (`run`
    unless said), and `values` fills its other places (`{session}`, `{timeout}`)."""
    if h.custom:                    # a command of the member's own: the words as given, with the prompt put in, in
        put = {"{prompt}": prompt, "{model}": model or ""}      # one pass: a prompt that says `{model}` stays as it is
        words = [re.sub(r"\{prompt\}|\{model\}", lambda m: put[m.group()], w) for w in args]
        return [*base, *(w for w in words if w)]
    fill = lambda spec, value: [w.replace("{}", str(value)) for w in spec] if spec and value else []
    flags = [*args, *fill(h.model, model), *fill(h.effort, effort)]
    values = values or {}
    out = list(base)
    for w in line or h.run:
        out += flags if w == "{args}" else [prompt] if w == "{prompt}" else \
            [str(values[w[1:-1]])] if w[:1] == "{" and w[1:-1] in values else [w]
    return out


def task_model(h: Harness, task) -> tuple[str | None, str | None]:
    """The model and effort a task asks for, in this program's terms. A run's [models] names Claude models
    (`model`); `<program>_model` names one for another program. A model meant for another program is not
    passed on: the program's own default is used instead."""
    hint_model = task.get(f"{h.name}_model") if h.name != "claude" else None
    model = hint_model or (task.get("model") if h.name == "claude" else None)
    effort = task.get("effort")
    effort = h.efforts.get(str(effort)) if effort and h.efforts else None
    return model, effort


def strip(args, h: Harness) -> list:
    """The member's flags without those the bypass replaces: each of `h.strip` with its value (`--flag value` or
    `--flag=value`), each of `h.drop` alone, and each `-c key=value` of the program's own sandbox."""
    args, out, i = list(args), [], 0
    while i < len(args):
        w = str(args[i])
        if w in h.strip:
            i += 2
        elif w in h.drop:
            i += 1
        elif any(w.startswith(f + "=") for f in h.strip if f.startswith("--")):
            i += 1
        elif w == "-c" and i + 1 < len(args) and any(str(args[i + 1]).startswith(u) for u in h.unset):
            i += 2
        else:
            out.append(args[i])
            i += 1
    return out


def units(words) -> list:
    """Flags as they go together: a flag with the values after it (`--sandbox disabled`) is one."""
    out = []
    for w in map(str, words):
        if w.startswith("-") or not out:
            out.append([w])
        else:
            out[-1].append(w)
    return out


def bypassing(args, h: Harness) -> list:
    """The bypass flags still to add to `args`: each flag with its value, unless that same pair is there already
    (a value that happens to be among the member's words is no reason to leave its flag out)."""
    have = units(args)
    return [w for u in units(h.bypass) if u not in have for w in u]


def trusted(args, h: Harness) -> list:
    """The flags every agent runs with: the member's own, less what would fight the bypass, then the bypass. A
    command of the member's own runs exactly as given."""
    if h.custom:
        return list(args)
    args = strip(args, h)
    return args + bypassing(args, h)


def refuse_root(h: Harness, args):
    """Claude Code will not skip its permission prompts for root, so an agent started as root with them skipped
    ends at once with nothing done, task after task: say so before any task is taken."""
    if h.name == "claude" and not h.custom and hasattr(os, "geteuid") and os.geteuid() == 0 and (
            "bypassPermissions" in map(str, args) or "--dangerously-skip-permissions" in map(str, args)):
        raise HamError("Claude Code refuses to run without permission prompts as root, which is how agents run: "
                       "run `ham` as an ordinary user (on a server, make one: `useradd -m ham`)")


def boxed(ws, h: Harness, base, box, copy=None, cache=None, task=None, write=(), scratch=None,
          way: WayOut | None = None) -> list:
    """The sandbox command that one agent runs inside (see `sandbox`): its worktree and the node's `box`, the
    programs it starts (its own, `ham`, and the tools and MCP servers it may call) readable, and what tells git
    where the worktree's repository and hooks are pinned read-only, since the node runs git there afterwards,
    outside the sandbox. `write` are more places it may write (a worker's copy socket); `way`, its way out to the
    network when that is watched or closed: the relay it starts with ends the prefix."""
    way = way or WayOut(None)
    seen = [p for exe in (base[0], "rsrc", "yt-dlp", "deno", "ham", *mcp_commands(h)) for p in installed(exe)]
    pins = [g for g in [ws.root / ".git", *ws.p("trees").glob("*/.git")] if g.exists()]
    return [*sandbox(ws.root, [*box.get("read", []), *seen, *way.read], [*box.get("write", []), *write],
                     [*pins, *way.pins], copy, h, cache, gpu=(task or {}).get("compute") == "gpu", scratch=scratch,
                     closed=way.closed), *way.words]


PROBE = ("This is a check that you can run shell commands here, not a task: nothing else is wanted. Run this one "
         "shell command with your tool for running commands, exactly as it is written, then stop:\n\n{cmd}\n")
PROBE_TIMEOUT = 300         # seconds: a program that has not run one command by then could do no task


def probe_commands(h: Harness, base, args, box=None, where=None, timeout=PROBE_TIMEOUT) -> tuple:
    """Can this agent program run a shell command where its agents run: in the sandbox `box` (as Node.ready makes
    it), or with none? It is asked, as a task's agent is (`command`, `args` with the bypass in them), to run one
    command that writes a word only it is told into a file of a directory made for it under `where`. (True, "")
    when the file says that word; (False, why) when it does not, with the end of what the program said; (None,
    why) when it cannot be told (its account is out of usage). Antigravity in a sandbox it could not write its
    helper in ran no command at all, and wrote answers that said so (T163)."""
    egress_mode(box)                    # a refusal, before anything is made
    word = uuid.uuid4().hex
    base, args = connectors_off(h, base, args, where or tempfile.gettempdir())
    d = Path(tempfile.mkdtemp(prefix="ham-probe-", dir=where))
    target = d / "probe.txt"
    cmd = command(h, base, args, PROBE.format(cmd=f"printf %s {word} > {shlex.quote(str(target))}"))
    copy = scratch = way = None
    timed, out, err, rc = False, b"", b"", None
    try:
        if box is not None:
            keep = box.get("host") or (box["write"][0] if box.get("write") else None)
            if keep and h.copies:
                copy = Path(keep) / f"{h.name}.probe.{word}.json"
            if keep and h.scratch:
                scratch = Path(keep) / f"{h.name}.probe.{word}.scratch"
            seen = [p for exe in (base[0], *mcp_commands(h)) for p in installed(exe)]
            try:
                way = WayOut(box, task="probe", attempt=None, program=h.name)
            except OSError as e:
                return False, f"could not open its way out to the network: {e}"
            cmd = [*sandbox(d, [*box.get("read", []), *seen, *way.read], list(box.get("write", [])), way.pins, copy, h,
                            task_cache(keep, "probe") if keep else None, scratch=scratch, closed=way.closed),
                   *way.words, *cmd]
        env = agent_env(h, d, box is not None)
        env.pop("HAM_COPY_SOCKET", None)
        try:
            p = subprocess.Popen(cmd, cwd=d, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 stdin=subprocess.DEVNULL, env=env, start_new_session=True)
        except OSError as e:
            return False, f"could not start it: {e}"
        try:
            out, err = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed = True
            if box is not None:
                end_tree(p.pid)
            with contextlib.suppress(OSError):
                os.killpg(p.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):    # on macOS a process can get away with its output
                out, err = p.communicate(timeout=10)
        except BaseException:
            if box is not None:
                end_tree(p.pid)
            with contextlib.suppress(OSError):
                os.killpg(p.pid, signal.SIGKILL)
            with contextlib.suppress(OSError):
                p.wait(timeout=5)
            raise
        finally:
            if p.poll() is None:
                with contextlib.suppress(OSError):      # whatever it left running
                    os.killpg(p.pid, signal.SIGKILL)
        rc = p.returncode
        try:
            got = target.read_text().strip()
        except OSError:
            got = ""
    finally:
        if way:
            way.close()
        if copy:
            copy.unlink(missing_ok=True)
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)
        shutil.rmtree(d, ignore_errors=True)
    if got == word:
        return True, ""
    o, e = out.decode(errors="replace"), err.decode(errors="replace")
    if usage_limit(o, e, rc):
        return None, "its account is out of usage, so it could not be asked"
    login = login_needed(o, e, rc)
    if login:
        return False, f"it is not logged in ({login})"
    said = " ".join((e.strip() or o.strip()).split())
    said = ("…" + said[-600:]) if len(said) > 600 else said
    how = f"it did not finish in {timeout} s" if timed else "it ran no command" if rc == 0 else f"it ended with exit {rc}"
    shut = way.shut_out() if way else []
    nested = (". macOS starts no sandbox inside another: turn off the one this program has of its own, in its settings"
              if "sandbox_apply" in o + e else "")
    return False, how + (f"; it said: {said}" if said else ", and said nothing") + nested + (
        f". Its closed network refused {', '.join(shut[:5])}{f' and {len(shut) - 5} more' if len(shut) > 5 else ''}: if "
        "its model is at one of them, allow that one (`ham egress closed --allow HOST`)" if shut else "")


STEER_MAX = 5           # notes given to one running agent; any more reach it the ordinary way, after a tool call
REFOCUS_TRIGGERS = ("off_task", "output", "calls")     # why a refocus note was given, first named first
REFOCUS_GAP = 10        # tool calls at least between two refocus notes
REFOCUS_NOTE_MAX = 600  # characters of one refocus note
REFOCUS_TAIL = ("Re-read .hamstercule/progress.md. If what you are doing now does not serve one of these, stop it "
                "and go back to the task.")


def refocus_note(tid, title, behaviours=(), scope=(), why="") -> str:
    """The short note that reminds a running agent of its task (T212): built from the task, never by a model, at most
    REFOCUS_NOTE_MAX characters. The behaviours are cut short before the title, the scope or the closing words."""
    clip = lambda s, n: s if len(s) <= n else s[:n - 1].rstrip() + "…"         # noqa: E731
    head = f"Refocus ({why}; from the node, not a person). Your task: {tid} \"{clip(str(title), 120)}\"."
    sc = f"Scope: {clip(', '.join(map(str, scope)), 140)}" if scope else ""
    sc += "" if not sc or sc.endswith("…") else "."
    beh = "; ".join(" ".join(str(b).split()) for b in behaviours or () if str(b).strip())
    room = REFOCUS_NOTE_MAX - len(head) - len(sc) - len(REFOCUS_TAIL) - 3 - len("It must show: .")
    beh = f"It must show: {clip(beh, max(room, 1))}" if beh and room > 20 else ""
    beh += "" if not beh or beh.endswith("…") else "."
    return "\n".join(x for x in (head, beh, sc, REFOCUS_TAIL) if x)[:REFOCUS_NOTE_MAX]


def _chars(content) -> int:
    """Characters of what a tool call gave back (a tool_result's content: text, or a list of blocks)."""
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(_chars(x.get("text") if isinstance(x, dict) else x) for x in content)
    return 0


class Refocus:
    """The refocus arm (T212): a running agent that has gone a long way, taken in a lot of output or wandered off its
    task is given one short note (refocus_note) through the channel urgent notes take (run_task's stdin feed), only
    where its program reads messages while it works. Checked after each tool call ends, from the program's stream:
    every `[drive] refocus_every` calls (40; trigger `calls`), after one result over `refocus_chars` characters
    (20000; `output`), after `refocus_off_task` placed calls in a row off the task's footprint (8; `off_task`), by
    `census focus`'s rule (census.on_footprint: the footprint is scope, seed files, context item paths and the files
    the run has edited so far; a call that names no path neither breaks nor extends the run). At most `refocus_max`
    notes an attempt (4; `given` counts those of earlier runs of the attempt, `said(n)` keeps the count), counted
    apart from urgent notes, at least REFOCUS_GAP calls apart. `take()` gives the notes given since, as
    [{trigger, call}], for the hub's `refocus` events."""

    def __init__(self, tid, title, behaviours=(), scope=(), footprint=(), root=None, cfg=None, given=0,
                 said=None):
        cfg = cfg or {}
        num = lambda k, d: max(0, int(cfg.get(k, d) or 0))     # noqa: E731
        self.every, self.chars = num("refocus_every", 40), num("refocus_chars", 20000)
        self.off_max, self.max = num("refocus_off_task", 8), num("refocus_max", 4)
        self.tid, self.title = tid, title or tid
        self.behaviours, self.scope = list(behaviours or ()), list(scope or ())
        from . import census                # census reads logs; it imports stream only
        self.census = census
        self.footprint = list(dict.fromkeys(census._norm(p) for p in footprint or () if p))
        self.root = str(root) if root is not None else None
        self.given, self.said = int(given or 0), said
        self.calls, self.run, self.last = 0, 0, None
        self.open, self.buf, self.ready, self.log = {}, b"", [], []
        self.lock = threading.Lock()

    def feed(self, data: bytes):
        """What the program wrote since, as stream.Stream is fed it (Claude Code's stream-json)."""
        self.buf += data
        *lines, self.buf = self.buf.split(b"\n")
        if len(self.buf) > stream.Stream.MAX_LINE:
            self.buf = b""
        for raw in lines:
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            if isinstance(e, dict):
                with contextlib.suppress(TypeError, ValueError, AttributeError, KeyError):
                    self.event(e)

    def event(self, e):
        msg = e.get("message") if isinstance(e.get("message"), dict) else {}
        blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
        for b in blocks:
            if not isinstance(b, dict):
                continue
            if e.get("type") == "assistant" and b.get("type") == "tool_use" and isinstance(b.get("id"), str) \
                    and b["id"] not in self.open:
                self.calls += 1
                self.placed(str(b.get("name") or "tool"), b.get("input") or {})
                self.open[b["id"]] = self.calls
                if len(self.open) > stream.Stream.MAX_OPEN:
                    del self.open[next(iter(self.open))]
            elif e.get("type") == "user" and b.get("type") == "tool_result" and b.get("tool_use_id") in self.open:
                self.ended(self.open.pop(b["tool_use_id"]), _chars(b.get("content")))

    def placed(self, name, args):
        """One call started: the files it edits join the footprint; one that names paths, all off it, extends the
        run of off-task calls, one that names a path on it ends the run."""
        if self.root is None or not self.off_max:
            return
        seen, edits, _ = self.census._call_targets({"name": name, "args": args}, self.root)
        self.footprint += [p for p in map(self.census._norm, edits) if p not in self.footprint
                           and not p.startswith("..")]
        targets = seen + edits
        if targets:
            on = any(self.census.on_footprint(p, self.footprint) for p in targets)
            self.run = 0 if on else self.run + 1

    def ended(self, call, size):
        """Call number `call` ended with `size` characters of output: give a note if one is due."""
        fired = {"off_task": bool(self.off_max) and self.run >= self.off_max,
                 "output": bool(self.chars) and size > self.chars,
                 "calls": bool(self.every) and call % self.every == 0}
        trigger = next((k for k in REFOCUS_TRIGGERS if fired[k]), None)
        if trigger is None or self.given >= self.max or (self.last is not None and call - self.last < REFOCUS_GAP):
            return
        why = {"off_task": f"after {self.run} calls in a row outside the task's files",
               "output": f"after a tool result of {size:,} characters",
               "calls": f"after {call} tool calls"}[trigger]
        if trigger == "off_task":
            self.run = 0
        self.given, self.last = self.given + 1, call
        self.ready.append((refocus_note(self.tid, self.title, self.behaviours, self.scope, why), trigger, call))
        if self.said is not None:
            with contextlib.suppress(Exception):    # a count that cannot be kept costs a note, never the run
                self.said(self.given)

    def due(self) -> list:
        """The notes to give the agent now, as text; each is logged for take() as it is handed over."""
        out, self.ready = self.ready, []
        with self.lock:
            self.log += [{"trigger": t, "call": c} for _, t, c in out]
        return [text for text, _, _ in out]

    def take(self) -> list:
        """The notes given since the last take, as [{trigger, call}]."""
        with self.lock:
            out, self.log = self.log, []
        return out


STOP_NOTE_MAX = 400     # characters of one stop note
STOP_NOTES = 2          # stop notes one attempt is given at most
_REDIRECT = {">", ">>", ">&", "&>", "&>>", ">|", "<", "<&", "<<<"}
_SEP = {";", "&&", "||", "&", "(", ")", ";;"}


def stop_note(name, behaviours=()) -> str:
    """The note that tells an agent its task's check passed after its last edit (T214): built from the task, never by
    a model, at most STOP_NOTE_MAX characters; the behaviours are cut short, never the words before them."""
    head = (f"Your task's check `{str(name)[:40]}` passed after your last edit. If every behaviour below is met, "
            "write the report and stop now; do not polish or widen the change.")
    beh = "".join("\n- " + " ".join(str(b).split()) for b in behaviours or () if str(b).strip())
    room = STOP_NOTE_MAX - len(head)
    if len(beh) > room:
        beh = beh[:max(0, room - 1)].rstrip() + "…" if room > 4 else ""
    return head + beh


def _words(cmd):
    """A shell command as words and operators, or None when it cannot be read as such."""
    try:
        lex = shlex.shlex(str(cmd), posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        return list(lex)
    except ValueError:
        return None


def runs_check(command, check) -> bool:
    """Does the shell `command` run the check command `check` whole, so that the call's exit is the check's? Its
    words in a row, as a command of its own (first, after `;`, `&&`, `||`, `(`, environment assignments, or after
    `ham compute run [options] --`), with nothing after them but redirections, not piped into another command and
    followed by nothing but `&&` (after `;`, `||` or `&` the exit would be another command's)."""
    want, got = _words(check), _words(command)
    if not want or not got:
        return False
    for i in range(len(got) - 1, 0, -1):    # `ham compute run -- "python3 tests/run.py"`: the quoted command's words
        if got[i - 1] == "--" and any(c.isspace() for c in got[i]):
            got[i:i + 1] = _words(got[i]) or [got[i]]
    n = len(want)
    for i in range(len(got) - n + 1):
        if got[i:i + n] != want or not _starts(got[:i]):
            continue
        rest, j = got[i + n:], 0
        while j < len(rest):
            w = rest[j]
            if w in _REDIRECT:
                j += 2
            elif w.isdigit() and j + 1 < len(rest) and rest[j + 1] in _REDIRECT:
                j += 3
            elif w == "&&":
                return True
            else:
                break       # an argument more, a pipe, or `;`/`||`/`&` after it
        else:
            return True
    return False


def _starts(before) -> bool:
    """The words before a match leave it a command of its own: nothing, a separator, `--`, or environment
    assignments (`X=1`) after one of those."""
    k = len(before)
    while k and "=" in before[k - 1] and before[k - 1].split("=", 1)[0].isidentifier():
        k -= 1
    return k == 0 or before[k - 1] in _SEP or before[k - 1] == "--"


class CheckWatch:
    """Termination lag (T214): watches one agent run's tool calls, from its program's stream (Claude Code, Codex or
    Antigravity), for the task's own check (`board.check_cmd`, run directly or through `ham compute run -- ...`)
    ending with success after the agent's last edit of the project (a run that edited nothing has no pass that
    counts: a check that passes on the code as it was given says nothing of the change). The first such pass after an edit queues one
    stop note (stop_note) when `notes` is on; another needs a project edit and a pass after it, and an attempt gets
    STOP_NOTES at most (`given` counts those of earlier runs of the attempt; `said(n)` keeps the count). Whether
    notes go or not, `result()` says when the run ended (after end()) the first call that passed after the last
    edit and how many calls and seconds came after it: the hub logs it as `check_passed_in_run`."""

    def __init__(self, tid, name, cmd, behaviours=(), root=None, notes=True, program="", given=0, said=None,
                 clock=time.monotonic):
        self.tid, self.name, self.cmd = tid, str(name or "check"), str(cmd or "")
        self.behaviours, self.notes, self.program = list(behaviours or ()), bool(notes), str(program or "")
        self.given, self.said, self.clock = int(given or 0), said, clock
        self.act = stream.Activity(str(root) if root is not None else None)     # project_edit's rule, only that
        self.calls, self.edit, self.passes, self.armed = 0, 0, [], True
        self.open, self.seen, self.buf, self.ready, self.log = {}, set(), b"", [], []
        self.t0, self.t_end, self.taken, self.run = clock(), None, False, uuid.uuid4().hex[:12]
        self.lock = threading.Lock()

    # -- reading the stream --
    def feed(self, data: bytes):
        self.buf += data
        *lines, self.buf = self.buf.split(b"\n")
        if len(self.buf) > stream.Stream.MAX_LINE:
            self.buf = b""
        for raw in lines:
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            if isinstance(e, dict):
                with contextlib.suppress(TypeError, ValueError, AttributeError, KeyError):
                    self.event(e)

    def event(self, e):
        e = stream.flat(e)
        if e.get("type") in ("assistant", "user"):                                      # Claude Code
            msg = e.get("message") if isinstance(e.get("message"), dict) else {}
            for b in msg.get("content") if isinstance(msg.get("content"), list) else []:
                if not isinstance(b, dict):
                    continue
                if e["type"] == "assistant" and b.get("type") == "tool_use" and isinstance(b.get("id"), str):
                    self.placed(("c", b["id"]), str(b.get("name") or "tool"), b.get("input") or {})
                elif e["type"] == "user" and b.get("type") == "tool_result":
                    self.ended(("c", b.get("tool_use_id")), not b.get("is_error"))
        elif str(e.get("type") or "").startswith("item.") and isinstance(e.get("item"), dict):     # Codex
            item, t = e["item"], e["type"]
            kind = item.get("type")
            has_id = isinstance(item.get("id"), (str, int))
            key = ("x", item["id"] if has_id else stream.digest(kind, item.get("command") or item.get("changes")))
            if kind == "command_execution":
                c = item.get("command")
                if isinstance(c, list):
                    if len(c) >= 3 and str(c[0]).rsplit("/", 1)[-1] in ("bash", "sh", "zsh") and c[1] in ("-c", "-lc"):
                        args = str(c[2])
                    else:
                        args = shlex.join(map(str, c))
                else:
                    args = c
                name = "command_execution"
            elif kind == "file_change":
                name, args = "file_change", item
            elif kind in ("mcp_tool_call", "web_search"):
                name, args = "codex." + kind, {}
            else:
                return
            self.placed(key, name, args)
            if t == "item.completed":
                ok = str(item.get("status") or "completed").lower() == "completed" and not item.get("error") \
                    and item.get("exit_code") in (0, None)
                self.ended(key, ok)
                if not has_id:
                    self.seen.discard(key)
        elif (e.get("type") or e.get("event")) == "step_update" and e.get("step_type") == "tool":     # Antigravity
            info = e.get("tool_info") if isinstance(e.get("tool_info"), dict) else {}
            idx = e.get("step_index")
            if idx is None or isinstance(idx, (dict, list)):
                idx = str(info.get("id") or stream.digest(info.get("name") or e.get("tool_name"), info.get("parameters")))
            key = ("a", idx)
            state = str(e.get("state")).upper()
            if info.get("parameters") or state in stream.Stream.AGY_ENDED:
                self.placed(key, str(info.get("name") or e.get("tool_name") or "tool"), info.get("parameters") or {})
            if state in stream.Stream.AGY_ENDED:
                self.ended(key, state == "DONE" and not info.get("error"))

    def placed(self, key, name, args):
        """A call started (counted once, however often it is said): what it is, kept until it ends."""
        if key in self.seen:
            return
        self.seen.add(key)
        self.calls += 1
        a = args
        if isinstance(a, str) and a[:1] == "{":
            with contextlib.suppress(ValueError):
                a = json.loads(a)
        keys = stream.SHELL_TOOLS.get(name)
        cmd = (next((a[k] for k in keys if isinstance(a, dict) and a.get(k)), None) if isinstance(a, dict) else a) \
            if keys else None
        kind = stream.classify(name, args)
        check = isinstance(cmd, str) and runs_check(cmd, self.cmd)
        self.open[key] = (self.calls, kind, check)
        if len(self.open) > stream.Stream.MAX_OPEN:
            del self.open[next(iter(self.open))]

    def ended(self, key, ok):
        got = self.open.pop(key, None)
        if got is None or not ok:
            return
        call, kind, check = got
        if self.act.project_edit(kind):
            self.edit, self.armed = max(self.edit, call), True
        elif check and self.edit and call > self.edit:
            with self.lock:
                self.passes.append((call, self.clock()))
            if self.armed and self.given < STOP_NOTES:
                self.armed = False
                if self.notes:
                    self.given += 1
                    self.ready.append(stop_note(self.name, self.behaviours))
                    with self.lock:
                        self.log.append(call)
                    if self.said is not None:
                        with contextlib.suppress(Exception):    # a count that cannot be kept costs a note, not the run
                            self.said(self.given)

    def due(self) -> list:
        """The stop notes to give the agent now, as text."""
        out, self.ready = self.ready, []
        return out

    def end(self):
        """The run is over: its calls and its time stop here."""
        with self.lock:
            if self.t_end is None:
                self.t_end = self.clock()

    def again(self):
        """The run that ended had not begun its work, and is started once more (run_task): it goes on."""
        with self.lock:
            self.t_end = None

    def result(self) -> dict | None:
        """Once the run ended: the first call whose check passed after the run's last project edit, with the calls
        and seconds that came after it, and the notes given ({run, program, call, calls_total_at_end,
        seconds_after, notes, note_on}); None while it runs and when no check passed after the last edit."""
        with self.lock:
            if self.t_end is None:
                return None
            first = next(((c, t) for c, t in self.passes if c > self.edit), None) if self.edit else None
            if first is None:
                return None
            return {"run": self.run, "program": self.program, "call": first[0], "calls_total_at_end": self.calls,
                    "seconds_after": round(max(0.0, self.t_end - first[1]), 1), "notes": len(self.log),
                    "note_on": self.notes}

    def take(self) -> dict | None:
        """result(), once: for the beat that carries it to the hub."""
        r = self.result()
        with self.lock:
            if r is None or self.taken:
                return None
            self.taken = True
        return r


def run_task(ws, task, logs=None, stop=None, h: Harness | None = None, activity=None, steer=None,
             resume=None, started=None, deadline=None, copies=True, box=None, refocus=None, watch=None,
             copy_limit=None, crew=None, lowered=None) -> str:
    """Run one task as a headless agent, with no permission prompts (`trusted`). Its log (what the agent said,
    turns, usage, refused calls) goes to `logs`, or to the workspace's own logs/. `stop` is an event: once it is
    set the agent is ended, because nobody is waiting for its work any more.
    With `box` ({"read": [...], "write": [...], "host": dir}, as Node.ready makes it; a node's agents have one
    unless it was started with --no-sandbox) the agent runs inside the sandbox (`sandbox`), still with no permission
    prompts: the sandbox is the limit. It can write its task's worktree and `write`, and read `read`; `host` is a
    directory of the node's that no agent can write, for the caches and config copies it mounts. With no sandbox
    to be had here, the task is refused (`need_sandbox`), never run outside one. Copies a worker starts (`ham copy`)
    run in the same sandbox.
    The agent has this machine's network as it is, unless `box["egress"]` says otherwise (`WayOut`). With the mode
    "closed" its sandbox has none: it reaches the hosts listed there and nothing else, through a proxy in this
    process that lives as long as the run, and where that cannot be made the task is refused before anything starts.
    With "log" the network stays open, and the agent is only told to use such a proxy, which notes the hosts.
    A program that streams what it does (`[drive] stream`, on as shipped) is read while it works. `activity` (a
    stream.Activity) collects a summary of its calls for the hub. A run whose last `loop_window` tool calls hold
    one call with one result `loop_repeats` times is ended as stuck. `started` is told the process (`pid`,
    `start`) and the session's id as soon as each is known, so that a run cut off by a crash can be carried on:
    `resume` is such a session's id. It is also told the exact `model` a program that streams names as it starts
    (Opening), with the `effort` it was given. `steer`, for a program that reads messages while it works, has `due()`, the
    urgent notes to give it now as [(ids, text)], and `delivered(ids)`, called once the program has read them.
    `refocus` (a Refocus, for a task in the refocus arm) is fed the same stream and its notes go in the same way,
    apart from the urgent notes and their STEER_MAX; a program that reads nothing while it works gets none.
    `watch` (a CheckWatch) is fed the stream of any program that streams, and told when the run ends; its stop
    notes go in as the refocus notes do, to a program that reads messages while it works, and to no other.
    `copy_limit` is how many copies a worker may have running at once, when this node's member set it (own_copies);
    None: as the run's board.copies says. `copies` False: this run is itself a copy, and starts none.
    `crew` (node.Crew) is for a node with several agent programs or one that scales itself: the programs a copy may
    run with, each in a sandbox of its own, and how many at once as things stand when one is asked for (see
    WorkerCopies). None, as for every other node: a copy runs with the worker's own program, `copy_limit` at once.
    A run that quits as it starts because its model has no such effort (unsupported_effort) is run once more, in what
    is left of the same time, with the highest effort below it that the program named, or with no effort flag when the
    model takes no effort at all (NO_EFFORT). `lowered` is that effort, in the program's own word (or NO_EFFORT), and
    marks the second run: there is no third."""
    egress_mode(box)                    # a refusal, before anything is made
    h = h or HARNESSES["claude"]
    cfg = ws.cfg["drive"]
    streaming = bool(h.stream) and not h.custom and cfg.get("stream", True) is not False
    base, args = flags(ws, h)
    args = trusted(args, h)
    refuse_root(h, args)
    base, args = connectors_off(h, base, args, ws.root)
    copy = cache = scratch = None
    if box is not None:
        keep = box.get("host") or (box["write"][0] if box.get("write") else None)
        if keep and h.copies:
            copy = Path(keep) / f"{h.name}.{task['id']}.{task['attempt']}.json"
        if keep and h.scratch:
            scratch = Path(keep) / f"{h.name}.{task['id']}.{task['attempt']}.scratch"
        cache = task_cache(keep, task["id"]) if keep else None
    model, effort = task_model(h, task)
    effort = None if lowered == NO_EFFORT else (lowered or effort)
    resumed = bool(streaming and resume and h.resume)
    line = h.resume if resumed else (h.streamed or h.run) if streaming else h.run
    session = resume if resumed else str(uuid.uuid4()) if "{session}" in line else None
    limit = ws.cfg["drive"]["task_timeout"]
    if deadline is not None:
        limit = min(limit, max(0, deadline - time.time()))
    prompt = carry_on(task) if resumed else first_words(h, task)
    if box is not None and egress_mode(box) == "closed":        # on the same line for a member's own command
        prompt = prompt.rstrip() + (" " if h.custom else "\n\n") + egress.passage(box["egress"])
    helped = copies and task.get("role") == "worker"
    if helped and copy_limit is None:
        copy_limit = board_copies(ws)
    others = crew.others(harness_name(h.name)) if helped and crew is not None else []
    if helped and (copy_limit > COPIES_SAID or others and copy_limit) and task.get("difficulty") in ("medium", "hard"):
        prompt = prompt.rstrip() + (" " if h.custom else "\n\n") + copies_passage(copy_limit, others)
    piped = streaming and h.stdin               # the prompt, and any note after it, go on stdin
    refocus = refocus if piped else None
    if watch is not None and not piped:         # it reads nothing while it works: measured, never told
        watch.notes = False
    cmd = command(h, base, args, prompt, model, effort, line,
                  {"session": session, "timeout": f"{max(60, int(limit) - 60)}s"})
    log = new_log(Path(logs) if logs else ws.p("logs"), f"{task['id']}.{task['attempt']}")
    errs = log.with_suffix(".err")
    t0, limited, denied, feed, login, reported = time.time(), None, [], None, None, None
    ran_model = lower = None
    grace = float(cfg.get("result_grace", 300) or 0)
    quiet, idle, rest = None, None, b""     # since when it has shown no progress after its result; how long it did
    pool = way = None
    env = agent_env(h, ws.root, box is not None)
    env.pop("HAM_COPY_SOCKET", None)
    reader = Opening(h, activity, int(cfg.get("loop_repeats", 3) or 0),
                     int(cfg.get("loop_window", 5) or 5), root=ws.root) if streaming else None
    said = None                             # the model `started` was told of
    try:
        if helped:
            pool = WorkerCopies(ws, task, h, logs, t0 + limit, box, copy_limit, crew)
            env["HAM_COPY_SOCKET"] = pool.path
        if box is not None:
            way = WayOut(box, task=task["id"], attempt=task["attempt"], program=h.name)
            cmd = [*boxed(ws, h, base, box, copy, cache, task, [pool.directory.name] if pool else [], scratch, way),
                   *cmd]
        keep_handed(log, ws.root, prompt)
        # The agent's report goes to files, not pipes: a process it leaves running (`server &`) would hold a pipe
        # open long after the agent is done, and a long report would sit in memory as it came. A streaming one is
        # read back from its file as it grows.
        with open(log, "x+b") as fo, open(errs, "x+b") as fe, open(log, "rb") as tail:
            p = subprocess.Popen(cmd, cwd=ws.root, stdout=fo, stderr=fe, env=env,
                                 stdin=subprocess.PIPE if piped else subprocess.DEVNULL,  # otherwise nothing to read:
                                                                                # do not make the agent wait for it
                                 start_new_session=True)        # its own group: ending it ends what it started
            try:
                if started:
                    started(pid=p.pid, start=proc_start(p.pid), session=session)
                if piped:
                    feed = Feed(p.stdin)
                    feed.put(stream.user_message(prompt))
                note, sent, given = None, {}, 0
                while note is None:
                    if reader is not None:
                        data = tail.read()
                        reader.feed(data)
                        if refocus is not None:
                            refocus.feed(data)
                        if watch is not None:
                            watch.feed(data)
                        if quiet is not None:
                            *lines, rest = (rest + data).split(b"\n")
                            if any(map(progress, lines)) or len(rest) > 1 << 20:     # no keep_alive is that long
                                quiet, rest = time.time(), b"" if len(rest) > 1 << 20 else rest
                        if reader.session and reader.session != session:
                            session = reader.session
                            if started:
                                started(session=session)
                        if started and reader.model and reader.model != said:
                            said = reader.model
                            started(model=said, effort=effort)
                        for u in [u for u in sent if u in reader.acked]:
                            steer.delivered(sent.pop(u))
                        if feed and reader.results:
                            # A turn has ended. With its input closed, the program finishes what it still has (another
                            # turn that a background task starts, a note it has read) and exits: the first result is not
                            # always the last, so the run is over when the process is, not before. Unless all it
                            # still has is something of its own left running (Claude Code stays up while a background
                            # task does, saying only `keep_alive`): with no progress for `result_grace` seconds the run
                            # is over, with its result, and its group is ended below.
                            feed.close()
                            if quiet is None and grace > 0:
                                quiet = time.time()
                        elif feed and steer and given < STEER_MAX:
                            for ids, text in steer.due()[:STEER_MAX - given]:
                                u = str(uuid.uuid4())
                                feed.put(stream.user_message(text, u))
                                sent[u], given = ids, given + 1
                        if feed and refocus is not None and not reader.results:
                            for text in refocus.due():
                                feed.put(stream.user_message(text))
                        if feed and watch is not None and not reader.results:
                            for text in watch.due():
                                feed.put(stream.user_message(text))
                    if ended(p):
                        note = ""
                    elif reader is not None and reader.loop:
                        note = f"stopped: {reader.loop}"
                    elif quiet is not None and time.time() - quiet > grace:
                        note, idle = "", time.time() - quiet
                        left = left_running(p.pid)
                        print(f"  {task['id']}: ended {idle:.0f} s after its result; it had left running: "
                              + ("; ".join(left[:5]) + (" …" if len(left) > 5 else "") if left else "nothing"),
                              flush=True)
                    elif time.time() - t0 > limit:
                        note = "timed out"
                    elif stop is not None and stop.is_set():
                        note = "stopped before it finished"
                    else:
                        (stop.wait if stop is not None else time.sleep)(0.5)
            finally:          # however the watching ends, the agent and whatever it left running end too
                if box is not None:
                    end_tree(p.pid)
                with contextlib.suppress(OSError):
                    os.killpg(p.pid, signal.SIGKILL)
                p.wait()
            if feed:
                feed.close()
            if reader is not None:
                rest_out = tail.read()
                reader.feed(rest_out)
                reader.close()
                if watch is not None:
                    watch.feed(rest_out + b"\n")
                    watch.end()
                for u in [u for u in sent if u in reader.acked]:
                    steer.delivered(sent.pop(u))
            if not note:
                fo.seek(0)
                fe.seek(0)
                out, err = fo.read().decode(errors="replace"), fe.read().decode(errors="replace")
                evs = events(out)               # read once: the checks below all look at the same report
                reported, ran_model = reported_model(h, evs), session_model(h, evs)
                # Ended here after its result (`result_grace`): it finished as its result says, not as killed.
                rc = p.returncode if idle is None else 0 if str(reader.status or "success").lower() == "success" else 1
                limited = usage_limit(evs if evs else out, err, rc)
                login = None if limited else login_needed(out, err, rc, evs=evs)
                denied = list(dict.fromkeys(denials(evs) + soft_denials(err)))
                # Antigravity exits 0 when its turn did not succeed too (cancelled, interrupted, a call refused
                # headless): its result's status says how the turn ended.
                status = str(reader.status or "") if reader is not None and h.stream == "agy" else ""
                ok = rc == 0 and not limited and not login and (not status or status.upper() == "SUCCESS")
                if (effort and h.effort and lowered is None and not limited and not login and (not ok or _failed(evs, rc))
                        and time.time() - t0 < QUICK and not (stop is not None and stop.is_set())
                        and not (reader is not None and reader.activity.total) and not called_tools(evs)):
                    lower = unsupported_effort(out, err, effort)
                note = ("ok" if ok else f"exit {rc}" if rc else f"ended {status or 'error'}") + usage(evs)
                if denied:
                    note += "; refused: " + "; ".join(denied[:5]) + (" …" if len(denied) > 5 else "")
    except OSError as e:
        note = f"could not start: {e}"
    finally:
        if way is not None:
            way.close()
        if pool is not None:
            pool.close()
        if feed:
            feed.close()
        if copy:
            copy.unlink(missing_ok=True)
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)
        with contextlib.suppress(OSError):
            if errs.stat().st_size == 0:
                errs.unlink()
    if limited:
        note += f"; usage limit reached, {limited['say']}"
    if login:
        note += f"; not logged in: {login}"
    line = f"{task['id']} {note} ({time.time() - t0:.0f}s)"
    done = Done(line, limited, denied, loop=reader.loop if reader is not None else None, session=session,
                login=login)
    done.log, done.model, done.program = log, reported, h
    done.ran_model, done.effort = ran_model, effort
    done.shut_out = list(dict.fromkeys((way.shut_out() if way else []) + (pool.shut_out if pool else [])))
    if lower is not None:
        if lower == NO_EFFORT:
            print(f"  {task['id']}: its model takes no effort setting; trying once more with no effort flag",
                  flush=True)
        else:
            print(f"  {task['id']}: its model has no effort {effort!r}; trying once more with {lower!r}", flush=True)
        if watch is not None:
            watch.again()
        first, done = done, run_task(ws, task, logs, stop, h, activity, steer, resume, started, t0 + limit, copies, box,
                                     refocus, watch, copy_limit, crew, lowered=lower)
        done.shut_out = list(dict.fromkeys([*first.shut_out, *done.shut_out]))
    return done


COPIES_MAX = 32         # the most copies of one worker a member can allow at once
COPIES_SAID = 2         # with more than these (what a run allows as shipped), the worker is told its number


def copies_count(value, where) -> int:
    """`value` as a number of copies, 0 to COPIES_MAX; `where` names the setting it came from in the refusal."""
    text = value.strip() if isinstance(value, str) else str(value) if type(value) is int else ""
    if not re.fullmatch(r"[0-9]{1,9}", text) or int(text) > COPIES_MAX:
        raise HamError(f"{where} must be a whole number from 0 to {COPIES_MAX} (0 turns `ham copy` off), not {value!r}")
    return int(text)


def own_copies(cfg, flag=None, env=None) -> int | None:
    """How many copies at once each worker of this node may run, as its member says: `flag` (`--copies`), else
    $HAM_COPIES, else "copies" in node.json (`cfg`). None: they say nothing, and the run's board.copies holds."""
    said = (os.environ if env is None else env).get("HAM_COPIES", "").strip()
    if flag is not None:
        return copies_count(flag, "--copies")
    if said:
        return copies_count(said, "HAM_COPIES")
    if cfg.get("copies") is not None:
        return copies_count(cfg["copies"], '"copies" in node.json')
    return None


def board_copies(ws) -> int:
    """What the run allows a worker whose node's member set no number of their own."""
    return min(COPIES_MAX, max(0, int(ws.cfg.get("board", {}).get("copies", 2))))


def copies_passage(limit, others=()) -> str:
    """What a worker is told of its copies: how many at once, and the node's other agent programs (`others`) that one
    can run with."""
    return (f"Copies on this machine: up to {limit} `ham copy` subagents of this task may run at once here. If the task "
            "is large and has independent parts, start one for each part, in parallel, and check and combine their "
            "work yourself."
            + (f" This node also runs {', '.join(others)}: `ham copy --harness {others[0]} --prompt \"...\"` has one "
               "done by that program instead of yours, for a part it is better at or a second look by another model."
               if others else ""))


class WorkerCopies:
    """One worker's local copy service. The node owns every copy and waits for their cleanup before returning
    the task. The count of those running is shared by all callers; no task or lease is created on the hub. Each copy
    runs with the worker's own `box`: in a sandbox like it, or in none when the worker runs in none. `limit`: how many
    run at once (0: none); None: the run's board.copies.
    With a `crew` (node.Crew: a node with several agent programs, or one that scales itself) a request may name another
    of the node's programs, which runs in its own sandbox with the model the node's routing gives it, and `limit` is
    only what the worker was told: the crew says how many may run, by program, each time one is asked for."""

    def __init__(self, ws, task, h, logs, deadline, box=None, limit=None, crew=None):
        self.stop = threading.Event()
        self.limit = board_copies(ws) if limit is None else limit
        self.h, self.box, self.crew = h, box, crew
        self.running, self.guard = {}, threading.Lock()     # program -> how many of its copies run now
        self.directory = tempfile.TemporaryDirectory(prefix="ham-copy-")
        self.path = str(Path(self.directory.name) / "socket")
        self.shut_out = []      # the hosts its copies were refused (WayOut.shut_out)
        pool = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.connection.settimeout(10)    # an unfinished request must not delay task cleanup
                try:
                    request = json.loads(self.rfile.readline(INLINE_MAX + 1))
                    prompt = request["prompt"]
                    if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode()) > INLINE_MAX:
                        raise ValueError("give a nonempty part of the task, at most 100000 bytes")
                    if pool.stop.is_set() or time.time() >= deadline:
                        raise ValueError("the worker task has ended")
                    name, program, its_box = pool.program(request.get("harness"))
                    pool.take(name)
                    done = None
                    try:
                        sub = {**task, "id": task["id"] + ".copy-" + uuid.uuid4().hex,
                               "prompt": ("You are a copy helping the worker that holds this task. Work only on "
                                          "the part below in this shared worktree; other agents may edit it too. "
                                          "Do not hand in the task, write its report, or commit. Return your findings "
                                          "to the worker. Read the original task instructions at "
                                          f"{task.get('prompt_file', '(ask the worker for task context)')}.\n\n"
                                          + prompt)}
                        sub.pop("prompt_file", None)
                        done = run_task(ws, sub, logs=logs, stop=pool.stop, h=program, deadline=deadline, copies=False,
                                        box=its_box)    # the sandbox of its program; none, when the worker has none
                        pool.shut_out += done.shut_out
                        reply = {"summary": str(done),
                                 "output": done.log.read_text(errors="replace") if done.log.exists() else ""}
                    finally:
                        pool.give(name, done)
                except (HamError, OSError, ValueError, KeyError, TypeError) as e:
                    reply = {"error": str(e)}
                with contextlib.suppress(OSError):
                    self.wfile.write(json.dumps(reply).encode() + b"\n")

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = False          # server_close waits until each run_task has killed its process group

        try:
            self.server = Server(self.path, Handler)
        except BaseException:
            self.directory.cleanup()
            raise
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def program(self, name=None) -> tuple:
        """(its name, the program, its sandbox) for a copy that is to run with the agent program called `name` (None:
        the worker's own). Refused when this node does not run that one."""
        own = harness_name(self.h.name) if self.h is not None else ""
        if name is None:
            name = own
        elif not isinstance(name, str) or not name.strip():
            raise ValueError("harness: give the name of an agent program")
        name = harness_name(name)
        if self.crew is not None:
            return name, *self.crew.program(name)
        if name != own:
            raise ValueError(f"{name} is not set up on this node, which runs only {own}: leave --harness out, or do "
                             "this part yourself (its member adds programs with `ham agent --harnesses`)")
        return name, self.h, self.box

    def take(self, name):
        """Count a copy that starts with the program `name`, or refuse it: none may run, or no more now."""
        most, total = (self.limit, self.limit) if self.crew is None else (self.crew.limit(name), self.crew.most())
        if not most:
            raise ValueError("worker copies are turned off here (the limit is 0); do this part yourself"
                             if self.crew is None else f"this node allows this task no copy by {name} now (the "
                                                       f"limit is 0): {self.crew.instead(name)}")
        with self.guard:
            here, all_ = self.running.get(name, 0), sum(self.running.values())
            if here >= most or all_ >= total:
                raise ValueError("worker copy cap reached; wait for a running copy to finish"
                                 + (f" (at most {most} by {name}, {total} in all)" if self.crew is not None else ""))
            if self.crew is not None:
                self.crew.started(name)             # refused where the machine has no room for one more
            self.running[name] = here + 1

    def give(self, name, done=None):
        """A copy with the program `name` ended (`done`: its Done, None when it never ran)."""
        with self.guard:
            self.running[name] -= 1
        if self.crew is not None:
            self.crew.ended(name, done)

    def close(self):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.directory.cleanup()


def worker_copy(prompt, harness=None):
    """Ask the node running this worker for a copy and return its report. `harness`: the agent program it is to run
    with, one of the node's (None: the worker's own). The environment points only at this task's socket, inside a
    private temporary directory; copies cannot start further copies."""
    path = os.environ.get("HAM_COPY_SOCKET")
    if not path:
        raise HamError("ham copy is available only inside a worker started by a node")
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.connect(path)
            sock.sendall(json.dumps({"prompt": prompt, **({"harness": harness} if harness else {})}).encode() + b"\n")
            with sock.makefile("rb") as response:
                reply = json.loads(response.readline())
    except (OSError, ValueError) as e:
        raise HamError(f"worker copy unavailable: {e}") from e
    if "error" in reply:
        raise HamError(reply["error"])
    return reply


class Feed:
    """What the node writes to an agent program's stdin, written by a thread of its own: a program slow to read
    (or one that never does) must not hold up the loop that watches it and ends it."""

    def __init__(self, pipe):
        self.pipe, self.q, self.closed = pipe, queue.Queue(), False
        threading.Thread(target=self.run, daemon=True).start()

    def put(self, data):
        if not self.closed:
            self.q.put(data)

    def close(self):
        if not self.closed:
            self.closed = True
            self.q.put(None)

    def run(self):
        try:
            while (data := self.q.get()) is not None:
                self.pipe.write(data)
                self.pipe.flush()
        except (OSError, ValueError):       # the program has gone
            pass
        finally:
            with contextlib.suppress(OSError, ValueError):
                self.pipe.close()


def proc_start(pid):
    """When a process started, in the kernel's clock ticks since boot (Linux), or None: with its number, this tells
    the process apart from a later one given the same number."""
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def carry_on(task) -> str:
    """What an agent whose session is resumed after a crash is told."""
    where = f"`{task['prompt_file']}`" if task.get("prompt_file") else "the prompt that started this session"
    return (f"This session was cut off before it finished: the machine running it stopped, and it has been started "
            f"again. Carry on with the same task, {task['id']}, from where you were. Its instructions are in {where}; "
            "read them again if you need them. Check what you already changed (`git status`, `git diff`) before you go "
            "on, and finish the task as those instructions say.")


INLINE_MAX = 100_000    # bytes: one command-line argument may be at most 128 KiB on Linux


def first_words(h, task) -> str:
    """What the agent is told first. A known program gets the prompt file's own text: every task's prompt opens
    with the same rules, and a provider reuses what it has cached of an opening it has seen, so the task's own
    details come last, the file's path among them. A command of the member's own (its words may be a shell line)
    and a very long prompt get the one-line pointer to the file."""
    path = task.get("prompt_file")
    if h.custom or not path:
        return task["prompt"]
    try:
        text = Path(path).read_text()
    except OSError:
        return task["prompt"]
    if len(text.encode()) > INLINE_MAX:
        return task["prompt"]
    return (text.rstrip() + f"\n\n(These instructions are also in `{path}`. If your work is sent back, read that "
            "file again: it will say why.)\n")


def new_log(d, stem) -> Path:
    """A name in `d` for one run's report (stdout; stderr goes beside it as .err) that nothing has yet: a second
    run of the same attempt keeps the first one's."""
    d.mkdir(parents=True, exist_ok=True)
    k = 1
    while True:
        log = d / (f"{stem}.json" if k == 1 else f"{stem}.{k}.json")
        if not (os.path.lexists(log) or os.path.lexists(log.with_suffix(".err"))):
            return log
        k += 1


def keep_handed(log, root, prompt) -> None:
    """Beside `log` (<task>.<attempt>.json), what its agent is handed as it starts: the worktree's AGENTS.md as it
    is now (<task>.<attempt>.AGENTS.md) and the prompt (<task>.<attempt>.prompt.md), for `census context --agents`
    to measure. Not keeping them never stops the run."""
    stem = log.name[:-len(".json")] if log.name.endswith(".json") else log.name
    with contextlib.suppress(OSError):
        src = Path(root) / "AGENTS.md"
        if src.is_file():
            shutil.copyfile(src, log.with_name(stem + ".AGENTS.md"))
    with contextlib.suppress(OSError):
        log.with_name(stem + ".prompt.md").write_text(prompt or "")


HOUSEKEEPING = {"keep_alive", "system", "rate_limit_event"}


def progress(line: bytes) -> bool:
    """Is this line of a streaming program real progress (a message, a tool call or its result, another result),
    not housekeeping (`keep_alive`, a system notice) nor a stray line?"""
    try:
        e = json.loads(line)
    except ValueError:
        return False
    return isinstance(e, dict) and isinstance(e.get("type"), str) and e["type"] not in HOUSEKEEPING


def left_running(group) -> list:
    """The command lines of what is still in process group `group` other than its leader, shortened, each once: a
    command that another one listed holds (`tail` of `sh -c 'tail -F x | grep y'`) is not said again."""
    cmds = []
    with contextlib.suppress(OSError):
        for d in sorted((d for d in Path("/proc").iterdir() if d.name.isdigit()), key=lambda d: int(d.name)):
            if int(d.name) == group:
                continue
            try:
                if int((d / "stat").read_bytes().rsplit(b")", 1)[1].split()[2]) != group:
                    continue
                words = [w.decode(errors="replace") for w in (d / "cmdline").read_bytes().split(b"\0") if w]
            except (OSError, ValueError, IndexError):
                continue
            if words:
                cmds.append(" ".join(words))
    cmds = [c for c in dict.fromkeys(cmds) if not any(c != o and c in o for o in cmds)]
    return [c if len(c) <= 100 else c[:99] + "…" for c in cmds]


def end_tree(top):
    """Kill the process `top` (a sandbox's bwrap, not reaped yet) and everything under it. Ending its group is not
    enough where a sandbox has no process numbers of its own: the agent is in another session, and what should end it
    with bwrap (--die-with-parent, a signal the kernel sends) is lost when AppArmor changes its profile as it starts,
    as Ubuntu's does, or when the agent turns it off. All are stopped first, so that none can start another, or
    leave the tree, between the look and the kill. On macOS nothing but this ends one that started a session of its own,
    and one whose parent ended before it is under `top` no more: that one goes on, in its sandbox."""
    found = set()
    for _ in range(50):
        under = {}
        if sys.platform == "darwin":        # there is no /proc there
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                for line in subprocess.run(["/bin/ps", "-A", "-o", "pid=", "-o", "ppid="], capture_output=True,
                                           text=True, timeout=10).stdout.splitlines():
                    with contextlib.suppress(ValueError):
                        pid, parent = map(int, line.split())
                        under.setdefault(parent, []).append(pid)
        with contextlib.suppress(OSError):
            for d in Path("/proc").iterdir():
                if d.name.isdigit():
                    with contextlib.suppress(OSError, ValueError, IndexError):
                        under.setdefault(int((d / "stat").read_bytes().rsplit(b")", 1)[1].split()[1]), []).append(
                            int(d.name))
        tree = [top]
        for pid in tree:
            tree += under.get(pid, [])
        new = [pid for pid in tree if pid not in found]
        if not new:
            break
        for pid in new:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGSTOP)
        found.update(new)
    for pid in found:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def ended(p) -> bool:
    """Has the agent's process ended? It is left unreaped, so its number still names its process group and
    nothing else, for the group to be ended after it."""
    if not hasattr(os, "waitid"):       # a system without it: reaped, and its number free a moment early
        return p.poll() is not None
    try:
        return os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True


class Done(str):
    """The one-line summary of a run, which also says whether the agent program hit its account's usage limit
    (`limited`: when to try again, and what to say), which calls it was refused for lack of permission
    (`denied`, as the program named them; empty when it names none), why it was stopped as stuck (`loop`), and
    its session's id (`session`) when its program said one. `shut_out`: the hosts its closed network refused, its
    copies' too. `model`: the one model its program's report names (reported_model), or None. `program`: the Harness
    it ran with. `ran_model`: the model for the status page (session_model), or None. `effort`: the effort the
    program was given, or None."""
    shut_out = ()
    model = None
    program = None
    ran_model = None
    effort = None

    def __new__(cls, line, limited=None, denied=(), loop=None, session=None, login=None):
        s = super().__new__(cls, line)
        s.limited, s.login = limited, login
        s.denied = list(denied)
        s.loop, s.session = loop, session
        return s


LIMIT = re.compile(r"usage[ _]limit|hit your ([\w-]+ ){0,2}limit|out of (usage|credits)|quota (exceeded|exhausted)|"
                   r"RESOURCE_EXHAUSTED|rate[- ]limit(ed)? (reached|exceeded)|exceeded your current quota", re.I)


LOGIN = re.compile(
    r"authentication required|please visit the url to log ?in|not logged in|please (run|use) /?login|"
    r"login required|not authenticated|please log ?in|invalid[_ ]api[_ ]key|invalid x-api-key|"
    r"no credentials found|waiting for authentication|failed to authenticate|authentication[_ ](failed|error)|"
    r"oauth (session|token) (has )?expired|(access|refresh|auth|session) token (has )?expired|"
    r"session expired|credentials (have )?expired|invalid( authentication)? credentials|"
    r"re-?authenticate|could not authenticate|unable to authenticate|unauthenticated",
    re.I,
)

AUTH_ERRORS = {"authentication_failed", "authentication_error", "unauthenticated", "invalid_api_key"}


def _has_auth_error(e) -> bool:
    err = e.get("error")
    if isinstance(err, str) and err.lower() in AUTH_ERRORS:
        return True
    if isinstance(err, dict) and str(err.get("type") or err.get("code") or "").lower() in AUTH_ERRORS:
        return True
    return False


def _is_api_error(e) -> bool:
    return bool(e.get("is_api_error_message") or e.get("isApiErrorMessage"))


def _failed(evs, code) -> bool:
    if code != 0:
        return True
    for e in evs[-1:]:                  # the last report of the run says how it ended
        if (e.get("is_error") or str(e.get("status", "")).lower() in ("error", "failed")
                or str(e.get("subtype", "")).lower().startswith("error")
                or e.get("stopReason") == "error" or e.get("type") in ("turn.failed", "error")
                or _is_api_error(e) or _has_auth_error(e)
                or isinstance(e.get("metadata"), dict) and e["metadata"].get("status") == "error"):
            return True
    assistants = [e for e in evs if e.get("type") == "assistant"]
    if assistants and (_has_auth_error(assistants[-1]) or _is_api_error(assistants[-1])):
        return True
    return False


def _event_texts(e) -> list[str]:
    """Human-readable text from a harness's error or result event, without JSON syntax around it."""
    out = []
    for k in ("result", "message", "error", "errorMessage", "error_message", "detail"):
        v = e.get(k)
        if isinstance(v, str) and v.strip():
            out.append(v.strip())
        elif isinstance(v, dict):
            content = v.get("content")
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"].strip():
                        out.append(b["text"].strip())
            elif isinstance(content, str) and content.strip():
                out.append(content.strip())
            for sub in ("message", "error", "detail", "type", "code"):
                sv = v.get(sub)
                if isinstance(sv, str) and sv.strip():
                    out.append(sv.strip())
    if isinstance(e.get("errors"), list):
        for item in e["errors"]:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
            elif isinstance(item, dict):
                for sub in ("message", "error", "detail"):
                    sv = item.get(sub)
                    if isinstance(sv, str) and sv.strip():
                        out.append(sv.strip())
    return out


def _error_events(evs) -> list:
    """The events in which a program says how its run ended or what went wrong, never what a tool gave back."""
    return [e for e in evs if e.get("type") not in ("tool_result", "tool_execution_end", "user")
            and e.get("role") != "tool"
            and (e.get("type") in ("result", "error", "turn.failed") or e.get("is_error")
                 or _is_api_error(e) or _has_auth_error(e) or bool(e.get("error"))
                 or str(e.get("status", "")).lower() in ("error", "failed")
                 or e.get("stopReason") == "error"
                 or isinstance(e.get("metadata"), dict) and e["metadata"].get("status") == "error")]


def login_needed(out, err, code, evs=None) -> str | None:
    """Did the agent program stop because it is not logged in where it ran (expired OAuth, invalid key, or a
    login prompt nobody is there to answer)? Only a failed run is asked, and only its stderr, its error/result
    events (including structured auth errors such as Claude Code's `authentication_failed` / `is_api_error_message`),
    and any non-JSON tail of stdout: never tool output or a successful run's transcript."""
    evs = events(out) if evs is None else evs
    if not _failed(evs, code):
        return None
    for line in (err or "").splitlines():
        if LOGIN.search(line):
            return stream.redact(line.strip())[:160]
    for e in _error_events(evs)[-5:]:
        texts = _event_texts(e)
        if _has_auth_error(e):
            picked = next((t for t in texts if LOGIN.search(t)), None) or (texts[0] if texts else "authentication_failed")
            return stream.redact(picked)[:160]
        api_err = _is_api_error(e)
        for text in texts:
            if LOGIN.search(text) or (api_err and re.search(r"\b401\b", text)):
                return stream.redact(text)[:160]
    if isinstance(out, str):
        for line in out[-2000:].splitlines():
            s = line.strip()
            if evs and s[:1] in ("{", "["):
                continue
            if LOGIN.search(s):
                return stream.redact(s)[:160]
    return None


EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
NO_EFFORT = "none"  # returned by unsupported_effort when the model takes no effort flag at all
QUICK = 30          # seconds: a run that ended sooner, with no tool call, may have been refused its effort as it started
EFFORT_REFUSED = re.compile(r"\bhas no\b|\bno such\b|\binvalid\b|\bunsupported\b|\bunknown\b|\bunrecogni[sz]ed\b|"
                            r"\bnot (a )?(supported|available|valid|allowed|recogni[sz]ed)\b|"
                            r"\b(does not|doesn't) support\b|\bmust be\b", re.I)
EFFORT_LIST = re.compile(r"\b(?:available|supported|supports|valid|allowed|possible|accepted|expected|choose from|one of|"
                         r"must be)\b[\s:=(\[{]*((?:[^()\[\]{};.\n]|\.(?=\w))+)", re.I)
EFFORT_NONE = re.compile(
    r"(?:(?<!\w)--?(?:effort|thinking)\b|\b(?:effort|thinking)(?:\s+(?:level|flag|setting|param(?:eter)?|mode))?)\s+"
    r"(?:is\s+)?(?:not\s+(?:supported|allowed|available|applicable)|unsupported)\b"
    r"|\b(?:does\s+not|doesn't)\s+support\s+(?:(?<!\w)--?(?:effort|thinking)\b|(?:reasoning\s+)?(?:effort|thinking)\b)",
    re.I,
)


def _efforts_named(text) -> set:
    """The effort levels that an error about an effort lists as the ones there are; empty for any other text."""
    if not re.search(r"effort|thinking", text, re.I) or not EFFORT_REFUSED.search(text):
        return set()
    for m in EFFORT_LIST.finditer(re.sub(r"\s*\(default\)", "", text, flags=re.I)):
        items = [i.strip(" \t\r\"'`\\").lower()
                 for i in re.split(r",|\||/|\band\b|\bor\b", m.group(1).rsplit(":", 1)[-1])]
        items[0] = (items[0].split() or [""])[-1].strip("\"'`\\")     # "values are 'low'"
        found = set(items) & set(EFFORT_ORDER)
        if found:
            return found
    return set()


def unsupported_effort(out, err, requested) -> str | None:
    """The effort to try instead when a program refused `requested` as it started: if it named the efforts its model
    has (Antigravity: `has no "max" effort (available: low, medium, high, xhigh)`), the highest of them below
    `requested`, or None when there is none; if it said the model takes no effort at all (Antigravity: `--effort is not
    supported for model "flash"`), NO_EFFORT; otherwise None. Read from the same places as login_needed: stderr, the
    error and result events, and what stdout holds beside JSON."""
    if requested not in EFFORT_ORDER:
        return None
    evs = events(out)
    texts = [t for e in _error_events(evs)[-5:] for t in _event_texts(e)]
    plain = [ln for ln in (out[-4000:] if isinstance(out, str) else "").splitlines()
             if not (evs and ln.strip()[:1] in ("{", "["))]
    for lines in ((err or "")[-4000:].splitlines(), plain):     # some name the values a line or two below the error
        texts += lines + ["\n".join(lines[i:i + 3]) for i in range(len(lines))]
    named = next(filter(None, map(_efforts_named, texts)), set())
    if named:
        return next((e for e in reversed(EFFORT_ORDER[:EFFORT_ORDER.index(requested)]) if e in named), None)
    return NO_EFFORT if any(EFFORT_NONE.search(t) for t in texts) else None


def called_tools(evs) -> bool:
    """Does a program's report show a tool call? For one that is not read as it streams."""
    for e in evs:
        msg, item = e.get("message"), e.get("item")
        blocks = msg.get("content") if isinstance(msg, dict) else None
        kinds = [e.get("type"), e.get("step_type"), e.get("role"), item.get("type") if isinstance(item, dict) else None,
                 *(b.get("type") for b in (blocks if isinstance(blocks, list) else []) if isinstance(b, dict))]
        if any(isinstance(k, str) and (k in ("command_execution", "file_change", "web_search")
                                       or k.lower().startswith("tool") or "tool_call" in k) for k in kinds):
            return True
    return False


def usage_limit(out, err, code, now=None) -> dict | None:
    """Did the agent stop because its account ran out of usage? Only a run that failed is asked, so a task that
    is about rate limits is not mistaken for one, and only where a program says how it ended: its stderr and its
    final, result and error reports, never the transcript of its work (code that mentions "quota exceeded").
    Claude Code also says so in structured fields of any event (see _limit_marked).
    Returns when to try again: the reset time the program gave (Claude Code's `rate_limit_info.resetsAt`, else
    `usage limit reached|<unix time>`, in seconds or milliseconds), or half an hour from now; never more than
    LIMIT_WAIT away."""
    now = now or time.time()
    evs = events(out)
    if not _failed(evs, code):
        return None
    said = [e for e in evs if e.get("type") in ("result", "error", "turn.failed") or e.get("is_error")
            or "error" in e or e is evs[-1]]
    tail = "" if evs or not isinstance(out, str) else out[-2000:]     # a program that writes no JSON: its last words
    text = "\n".join([err or "", tail, *(json.dumps(e)[-4000:] for e in said[-5:])])
    marked = [e for e in evs if _limit_marked(e)]
    if not marked and not LIMIT.search(text):
        return None
    resets = [_num(i.get("resetsAt")) for e in evs for i in _rate_limit_infos(e) if _num(i.get("resetsAt")) > 0]
    m = re.search(r"limit[^|\n]{0,40}\|(\d{13}|\d{10})\b", text, re.I)
    until = resets[-1] if resets else int(m.group(1)) if m else 0
    until = until / 1000 if until > 1e12 else until
    until = int(min(until, now + LIMIT_WAIT)) if until > now else int(now + 1800)
    return {"until": until, "say": "taking no task until " + time.strftime("%H:%M", time.localtime(until))}


def _rate_limit_infos(e) -> list:
    """The `rate_limit_info` objects an event carries: at its top (Claude Code's `rate_limit_event`) or under
    `api_error_params` (its assistant event for a refused request)."""
    params = e.get("api_error_params")
    found = [e.get("rate_limit_info"), params.get("rate_limit_info") if isinstance(params, dict) else None]
    return [i for i in found if isinstance(i, dict)]


def _limit_marked(e) -> bool:
    """Does the event say in structured fields that the account is out of usage? Claude Code (2.x) sets
    `api_error: "usage_limit_reached"`, `error: "rate_limit"` with `api_error_status: 429`, or a
    `rate_limit_info` whose `status` is "rejected"."""
    return (e.get("api_error") == "usage_limit_reached"
            or e.get("error") == "rate_limit" and str(e.get("api_error_status")) == "429"
            or any(i.get("status") == "rejected" for i in _rate_limit_infos(e)))


LIMIT_WAIT = 6 * 3600       # seconds: the longest a reset time a program reports is believed


def events(stdout) -> list:
    """An agent's report as a list of JSON objects: one object, an array of them (Qwen Code), or one per line.
    A list is taken as read already."""
    if isinstance(stdout, list):
        return stdout
    try:
        d = json.loads(stdout)
        return [stream.flat(d)] if isinstance(d, dict) else \
            [stream.flat(e) for e in d if isinstance(e, dict)] if isinstance(d, list) else []
    except (ValueError, TypeError):
        out = []
        for line in (stdout or "").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict):
                out.append(stream.flat(e))
        return out


def reported_model(h: Harness, evs) -> str | None:
    """The model a run used, as its program's own JSON report names it: the only one in its results' usage by model
    (Claude Code's `modelUsage`, Gemini CLI's `stats.models`), else, with no such usage, the only one its session's
    opening events name. None when it names none or several: never a guess, and never from what an agent wrote (a
    program that prints no JSON, or a command of the member's own, reports nothing here)."""
    used, opened = models_named(h, evs)
    return only(used or opened)


def session_model(h: Harness, evs) -> str | None:
    """The exact model of a run for the status page: reported_model's, or, when its results name several (Claude Code
    counts the small model it uses beside its own), the one the session opened with, if that is among them."""
    used, opened = models_named(h, evs)
    return only(used or opened) or (only(opened) if opened <= used else None)


def only(names) -> str | None:
    """The one name in `names`, when there is just one and it can be shown."""
    name = next(iter(names)).strip() if len(names) == 1 else ""
    return name if name.isprintable() and 0 < len(name) <= 100 else None


def models_named(h: Harness, evs) -> tuple[set, set]:
    """The models a program's own JSON report names: in its results' usage by model, and in its opening events."""
    used, opened = set(), set()
    if h.custom or not any("json" in w for w in h.run):
        return used, opened
    for e in evs:
        t, stats = e.get("type") or e.get("event"), e.get("stats")
        for by in (e.get("modelUsage") if t == "result" else None,
                   stats.get("models") if h.name == "gemini" and isinstance(stats, dict) else None):
            if isinstance(by, dict):
                used.update(by)
        if (t in ("init", "thread.started") or t == "system" and e.get("subtype") == "init") \
                and isinstance(e.get("model"), str):
            opened.add(e["model"])
    return used, opened


class Opening(stream.Stream):
    """A run's stream (stream.Stream) that also notes the model its program names as it starts: `model`, by
    reported_model's rule, so None while it names none and once it has named several."""

    def __init__(self, h, *a, **kw):
        super().__init__(h.stream, *a, **kw)
        self.harness, self.names, self.model = h, set(), None

    def line(self, raw):
        super().line(raw)
        if b'"model"' not in raw or not (b'init"' in raw or b"thread.started" in raw) or len(self.names) > 1:
            return
        try:
            self.names |= models_named(self.harness, events(raw.decode(errors="replace")))[1]
        except RecursionError:
            return
        self.model = only(self.names)


def _num(x) -> float:
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else 0


def usage(stdout) -> str:
    """What the agent's own report says it used, for the one-line summary. Nothing when it reports none. Each
    program says it differently: Claude Code a cost, Codex tokens per turn, pi usage per message, Goose a
    `metadata` total, Hermes a `tokens` total on its result."""
    evs = events(stdout)
    if not evs:
        return ""
    turns = max((_num(e.get("num_turns")) for e in evs), default=0)
    # Claude Code's `total_cost_usd` is the session's running total, on each turn's result.
    cost = max((_num(e.get("total_cost_usd")) for e in evs), default=0)
    # A streamed report counts usage on each step and again, in total, on its results: only the results count then.
    totals = [e for e in evs if "result" in (e.get("type"), e.get("event"))
              and (isinstance(e.get("usage"), dict) or "total_cost_usd" in e)]
    evs = totals if len(totals) < len(evs) and totals else evs
    tokens = 0
    for e in evs:
        holders = [e, e.get("message"), e.get("part"), e.get("metadata")]
        for h in [x for x in holders if isinstance(x, dict)]:
            for u in (h.get("usage"), h.get("tokens"), h if h is e.get("metadata") else None):
                if not isinstance(u, dict):
                    continue
                cost += _num(u.get("cost_usd")) + (_num((u.get("cost") or {}).get("total")) if isinstance(u.get("cost"), dict) else 0)
                tokens += _num(u.get("total_tokens")) or _num(u.get("totalTokens")) or _num(u.get("total")) or sum(
                    _num(u.get(k)) for k in ("input_tokens", "output_tokens", "input", "output"))
    refused = len(denials(stdout, unique=False))
    parts = ([f"{int(turns)} turns"] if turns else []) + ([f"${cost:.2f}"] if cost else []) \
        + ([f"{int(tokens)} tokens"] if tokens and not cost else []) \
        + ([f"{refused} call(s) refused for lack of permission"] if refused else [])
    return ", " + ", ".join(parts) if parts else ""


REJECTED = re.compile(r"rejected by user|declined by (the )?user|approval (was )?(denied|declined)", re.I)
# What programs that keep no list of refusals put in the result of a call they refused headless (oh-my-pi, Hermes,
# Kimi Code, Goose), from their own source (2026-11). Looked for only in a tool's result, never in what it printed.
TOOL_REFUSED = re.compile(r"requires approval but no interactive UI available|is blocked by user policy"
                          r"|BLOCKED: Command flagged as dangerous|was denied by permission rule"
                          r"|Tool approval required in non-interactive mode")


def tool_refusal(e) -> str:
    """A refused call as a short line, when this event is a tool's result that says it was refused; else ""."""
    if not (e.get("type") in ("tool_result", "tool_execution_end") or e.get("role") == "tool"):
        return ""
    said = []
    for k in ("output", "content", "result", "error"):
        v = e.get(k)
        said.append(v if isinstance(v, str) else json.dumps(v)[:4000] if v is not None else "")
    m = TOOL_REFUSED.search(" ".join(said))
    if not m:
        return ""
    name = next((str(e[k]) for k in ("name", "tool_name", "toolName", "tool") if isinstance(e.get(k), str)), "tool")
    return called({"tool": name, **({"args": e["args"]} if isinstance(e.get("args"), dict) else {})}) + f" ({m.group(0)})"


def denials(stdout, unique=True) -> list:
    """The calls an agent program says it refused its agent for lack of permission, each as a short line (the
    command, or the tool and what it was given), without repeats. Each program says it its own way, when at all:
    Claude Code (and Qwen Code) list `permission_denials` on the result; Antigravity's result has a
    `denied_actions` field (found in its program, not yet seen in a run); Codex reports a command it declined, or
    one that failed with output saying the approval settings rejected it; Gemini CLI counts rejected calls per tool
    in `stats`, and streaming marks a refused call's result `policy_violation`; Copilot CLI ends a refused request
    `denied-…`; and some say it only in the refused call's result (TOOL_REFUSED). A program
    that says none of these gives an empty list, which is not a claim that nothing was refused. `unique=False`
    keeps every one, for counting."""
    out, ids = [], set()
    for e in events(stdout):
        for key in ("permission_denials", "denied_actions"):
            if isinstance(e.get(key), list):
                for d in e[key]:            # each turn's result may list the session's refusals so far
                    if isinstance(d, dict) and d.get("tool_use_id"):
                        if d["tool_use_id"] in ids:
                            continue
                        ids.add(d["tool_use_id"])
                    out.append(called(d))
        item = e.get("item") if isinstance(e.get("item"), dict) else {}
        if item.get("type") == "command_execution" and (
                str(item.get("status")).lower() in ("declined", "rejected", "denied")
                or item.get("status") == "failed" and REJECTED.search(str(item.get("aggregated_output") or "")[-2000:])):
            out.append(called(item))
        err = e.get("error") if isinstance(e.get("error"), dict) else {}
        if e.get("type") == "tool_result" and err.get("type") == "policy_violation":      # Gemini CLI, streaming
            out.append(called({"tool": e.get("tool_name") or e.get("tool_id") or "tool"}))
        data = e.get("data") if isinstance(e.get("data"), dict) else e
        kind = (data.get("result") or {}).get("kind") if isinstance(data.get("result"), dict) else None
        if e.get("type") == "permission.completed" and str(kind).startswith("denied"):     # Copilot CLI
            out.append(called(data.get("request") if isinstance(data.get("request"), dict) else data))
        out.append(tool_refusal(e))
        tools = e["stats"].get("tools") if isinstance(e.get("stats"), dict) else None
        by = tools.get("byName") if isinstance(tools, dict) else None
        for name, tool in (by.items() if isinstance(by, dict) else ()):
            n = _num(((tool or {}).get("decisions") or {}).get("reject")) if isinstance(tool, dict) else 0
            if n:
                out.append(f"{name} ({int(n)} time(s))")
    out = [x for x in out if x]
    return list(dict.fromkeys(out))[:50] if unique else out


SOFT_DENIED = re.compile(r"headless mode cannot prompt for|^! permission requested: .*auto-rejecting")


def soft_denials(stderr) -> list:
    """Calls Antigravity or OpenCode refused headless without asking. Each goes on, and says so only on stderr,
    one line each (agy: "... required approval that headless mode cannot prompt for, so ... auto-denied ...", from
    agy 1.5's own program text; OpenCode: "! permission requested: <action> (<what>); auto-rejecting")."""
    return [stream.redact(line)[:200] for line in (stderr or "").splitlines() if SOFT_DENIED.search(line)][:50]


def called(d) -> str:
    """One refused call as a short line: the tool and the command, path or address it was given, with what looks
    like a credential taken out (the line goes to the hub, on the task's thread)."""
    return stream.redact(_called(d))[:200]


def _called(d) -> str:
    if not isinstance(d, dict):
        return str(d)[:1000]
    name = next((str(d[k]) for k in ("tool_name", "tool", "name", "action", "step_type") if d.get(k)), "")
    for holder in (d, d.get("tool_input"), d.get("input"), d.get("tool_info"), d.get("args"), d.get("arguments"),
                   d.get("parameters")):
        if isinstance(holder, str):
            try:
                holder = json.loads(holder)
            except ValueError:
                continue
        if not isinstance(holder, dict):
            continue
        for k in ("command", "cmd", "file_path", "path", "url", "pattern"):
            v = holder.get(k)
            if v:
                v = " ".join(map(str, v)) if isinstance(v, list) else str(v)
                v = " ".join(v.split())
                return (f"{name}: {v}" if name and name != v else v)[:1000]
    return name[:1000] or json.dumps(d, sort_keys=True)[:1000]
