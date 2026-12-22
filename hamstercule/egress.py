"""The one way out of a sandbox whose network is closed, in two halves that meet at a unix socket.

`Proxy` runs in the node process: an HTTP proxy that decides by host and port, before any name is resolved, what an
agent may reach. `relay` runs inside the sandbox, as a bare script in front of the agent's command: it listens on the
sandbox's own loopback, where the agent's programs are told their proxy is, and carries the bytes to the socket.

    python3 -I hamstercule/egress.py relay SOCKET [--forward PORT=HOST:PORT ...] [--mode closed|log] -- COMMAND...

The sandbox sees only the relay, and an agent may end it or go round it: then it has no network at all. What an agent
may reach is decided in the node, which it cannot touch. A program that ignores proxy settings cannot connect.
Standard library only, and no relative import at the top: the relay is started with `-I`, outside the package."""
import argparse
import contextlib
import fcntl
import ipaddress
import json
import os
import re
import select
import signal
import socket
import socketserver
import sys
import threading
import time
from urllib.parse import urlsplit

HEAD_MAX = 64 * 1024        # bytes of one request's head
LIVE_MAX = 256              # connections one proxy carries at once
SEEN_MAX = 500              # distinct keys of Proxy.seen: an agent chooses the names it asks for
OTHERS = ("(others)", 0, "not listed one by one")       # the key that counts the rest; no request can name it
HEAD_WAIT = 30              # seconds a client may be silent before its request is whole
DIAL_WAIT = 20              # seconds to connect to one address
IDLE = 900                  # seconds of silence after which a connection whose other direction has ended is over
PORT = 443                  # what a rule without a port means
MODES = ("off", "log", "closed")
# What a member may name in one word (`--allow pypi`). The first two only serve downloads; npm and GitHub also take
# uploads, from anybody with an account there.
SETS = {"pypi": ("pypi.org", "files.pythonhosted.org"),
        "crates": ("index.crates.io", "static.crates.io"),
        "npm": ("registry.npmjs.org",),
        "github": ("github.com", "api.github.com", "codeload.github.com", "raw.githubusercontent.com")}
BASE_URLS = ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "GOOGLE_GEMINI_BASE_URL")    # where a program's model is instead
PROXIES = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY")
SAYS = "sandbox egress: "   # how the proxy's own answers begin
UNLISTED = "this sandbox's list of allowed hosts does not have "        # both are read back by `refusal`
PRIVATE = " is at a private address"
TOLD_MAX = 20               # hosts an agent is told by name
LOG_MAX = 5_000_000         # bytes of the log of what agents asked for, before it is put aside and begun anew
LOG_WAIT = 5                # seconds to wait for another process that writes to it
# Hosts that take uploads from anybody with an account there: allowed, they are a way out for what an agent can read.
# So are the hosts of the model providers (drive.Harness.hosts), which `ham egress` marks as well.
UPLOADS = ("github.com", "api.github.com", "registry.npmjs.org")
# Log intakes, open to anybody with an account (Datadog's: https://docs.datadoghq.com/api/latest/logs/). No work needs
# them, so `ham egress` does not suggest them.
INTAKES = ("*.datadoghq.com", "*.datadoghq.eu", "*.ddog-gov.com")


class Refused(Exception):
    """This sandbox's list does not let the request through."""


# ---- names: the filter and the resolver must see one and the same string

def host_port(text, default=None) -> tuple:
    """(host, port) of `name:port` or `[ipv6]:port`, the host as it is compared, resolved and dialled: lower case, no
    dot at the end, an IPv6 address in its usual short form. ValueError for anything that is not plainly that."""
    if text.startswith("["):
        host, end, port = text[1:].partition("]")
        if not end or port and not port.startswith(":"):
            raise ValueError("not a host and port")
        host, port = plain_host(host), port[1:]
        if ":" not in host:
            raise ValueError("not an IPv6 address")
    else:
        host, _, port = text.partition(":")
        host = plain_host(host)
    if port and not (port.isascii() and port.isdigit() and len(port) <= 5):
        raise ValueError("not a port number")
    port = int(port) if port else default
    if not port or port > 65535:
        raise ValueError("no port, or not a port number")
    return host, port


def plain_host(host) -> str:
    host = host.lower()
    if not re.fullmatch(r"[a-z0-9_.:-]{1,254}", host):      # ASCII only; no null byte, no `%zone`, no `user@`
        raise ValueError("not a host name")
    host = host.removesuffix(".")
    if ":" in host:
        host = str(ipaddress.IPv6Address(host))
    if not host:
        raise ValueError("not a host name")
    return host


def joined(host, port) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def loopback(host) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost" or host.endswith(".localhost")


def parse_rule(text) -> tuple:
    """(under, host, port) of one entry of the allowlist: `name`, `*.name` (any name under it, not itself) or either
    with `:port`; no port means 443. Anything else is an error, a bare `*` too: a list that is not understood must
    neither open the sandbox nor quietly close it."""
    from .ws import HamError
    under = isinstance(text, str) and text.startswith("*.")
    try:
        return (under, *host_port(text[2:] if under else text, PORT))
    except (ValueError, AttributeError):
        raise HamError(f"not a host that a sandbox's list can hold: {text!r} (give `name`, `*.name` or "
                       "`name:port`)") from None


def matches(rule, host, port) -> bool:
    under, name, p = rule
    return port == p and (host.endswith("." + name) if under else host == name)


def takes_logs(entry) -> bool:
    """Is this host under one of INTAKES, or does this wildcard entry overlap one? The port does not matter."""
    under, name, _ = parse_rule(entry)
    name = "." + name if under else name            # so `*.x` is under `*.x` itself, and the name `x` is not
    return any(name.endswith(x[1:]) or under and x.endswith(name) for x in INTAKES)


def public(address) -> bool:
    """May a listed name lead to this address? Not to this machine, the local network or a cloud's metadata."""
    ip = ipaddress.ip_address(address.split("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast


# ---- the member's list

def url_pair(url) -> tuple:
    """(host, port) that an http(s) address leads to. ValueError, which does not quote it (it may hold a password),
    for anything else."""
    at = urlsplit(url.strip())
    if at.scheme not in ("http", "https") or not at.hostname:
        raise ValueError("not an http:// or https:// address")
    return host_port(joined(at.hostname, at.port or (80 if at.scheme == "http" else 443)))


def member_word(word) -> tuple:
    """(rules, exact pairs) of one word a member allows: a set of SETS, an address with its port (exact: the member
    named that very address, a private one too), or a rule. HamError for any other, and for a name that could never be
    reached as a rule, because it leads to this machine or the local network."""
    from .ws import HamError
    if isinstance(word, str) and word.lower() in SETS:
        return list(SETS[word.lower()]), []
    under, host, port = parse_rule(word)
    try:
        ip = None if under else ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if re.search(r":\d+$", word if ip.version == 4 else word.rpartition("]")[2]):
            return [], [(host, port)]
        if not public(host):
            raise HamError(f"{word!r} is a private address: allow it with its port ({joined(host, port)}, say)")
    elif loopback(host) or "." not in host and not under:
        raise HamError(f"not a host that can be allowed: {word!r}. Give a full name (`name.example`), one of the sets "
                       f"{', '.join(SETS)}, or for a server on this machine or the local network its address and port "
                       "(127.0.0.1:8080)")
    return [word], []


def allowlist(hosts=(), words=(), env=None) -> tuple:
    """(allow, exact) as `Proxy` takes them, from the three places a node's list comes from: the agent program's own
    `hosts` (drive.Harness.hosts), the base URLs in the node's environment `env`, and the member's `words`. Never
    from a hub, a task or a run's config.toml. HamError names what it does not understand."""
    from .ws import HamError
    allow, exact = list(hosts), []
    for name in BASE_URLS:
        url = (env or {}).get(name, "").strip()
        if url:
            try:
                exact.append(url_pair(url))
            except ValueError as e:
                raise HamError(f"{name} in this node's environment is not an address its agents could be let through "
                               f"to: {e}") from None
    for word in words:
        rules, pairs = member_word(word)
        allow += rules
        exact += pairs
    return list(dict.fromkeys(allow)), list(dict.fromkeys(exact))


def entries(way) -> set:
    """The different hosts, each with its port, that `box["egress"]` lets through."""
    return set(listed(way))


def listed(way) -> list:
    """`entries`, in the order of the list."""
    rules = [("*." if under else "") + joined(host, port)
             for under, host, port in map(parse_rule, way.get("allow") or ())]
    return list(dict.fromkeys(rules + [joined(*exact_pair(p)) for p in way.get("exact") or ()]))


def allows(way, host, port) -> bool:
    """Is this host on the list of `way`, by name? (A listed name that leads to a private address is still refused;
    that is not looked up here: a query would carry a name that an agent chose out of this machine.)"""
    return (host, port) in {exact_pair(p) for p in way.get("exact") or ()} or any(
        matches(parse_rule(r), host, port) for r in way.get("allow") or ())


def word_for(host, port) -> str | None:
    """What a member gives to `--allow` for exactly this host, or None where no word lets a closed sandbox reach it:
    a name with no dot or of this machine, one no program takes as a name, a port here that cannot be forwarded."""
    from .ws import HamError
    try:
        ipaddress.ip_address(host)
        word = joined(host, port)               # with its port, always: a private address needs it
        if loopback(host) and port < 1024:
            return None
    except ValueError:
        if "." not in host or host.startswith(("-", ".")):
            return None
        word = host if port == PORT else joined(host, port)
    try:
        member_word(word)
    except HamError:
        return None
    return word


def same_word(word) -> frozenset:
    """What a member's word lets through; two words that let the same through are one."""
    rules, exact = member_word(word)
    return frozenset(listed({"allow": rules, "exact": exact}))


# ---- the log: what each run's agent asked for

_logging = threading.Lock()


def record(path, entry):
    """Append `entry` to the log at `path` as one line, whole however many runs end at once, in this process or
    another. A log that would pass LOG_MAX is first renamed to `NAME.1.jsonl`, in place of the one before. OSError
    where it cannot be written."""
    path = str(path)
    line = json.dumps(entry, separators=(",", ":")).encode() + b"\n"
    with _logging:
        lock = os.open(path + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            # An agent may read the node's directory, and so could hold this lock: after LOG_WAIT it is not waited for.
            end = time.monotonic() + LOG_WAIT
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > end:
                        break
                    time.sleep(0.02)
            with contextlib.suppress(FileNotFoundError):
                size = os.stat(path, follow_symlinks=False).st_size
                if size and size + len(line) > LOG_MAX:
                    os.replace(path, set_aside(path))
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            try:
                wrote = os.write(fd, line)
                if wrote != len(line):          # a full disk: no half line, which would spoil the next one too
                    os.ftruncate(fd, os.fstat(fd).st_size - wrote)
                    raise OSError("the disk is full")
            finally:
                os.close(fd)
        finally:
            os.close(lock)


def set_aside(path) -> str:
    return str(path).removesuffix(".jsonl") + ".1.jsonl"


def records(path, since=0) -> list:
    """The log's entries from the time `since` on, the oldest first, with only what is plainly one: `hosts` are
    (host, port, verdict, count) with a plain host, and `more` counts the requests that were not listed one by one."""
    out = []
    for p in (set_aside(path), str(path)):
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except FileNotFoundError:
            continue
        for line in lines:
            try:
                e = json.loads(line)
                hosts, more = [], 0
                for host, port, verdict, n in e["hosts"]:
                    if [host, port] == list(OTHERS[:2]):
                        more += int(n)
                    elif host_port(joined(host, int(port))) == (host, port):
                        hosts.append((host, port, str(verdict), int(n)))
                if e["at"] >= since:
                    out.append({"at": int(e["at"]), "task": str(e["task"]), "attempt": e.get("attempt"),
                                "program": str(e["program"]), "mode": str(e["mode"]), "hosts": hosts, "more": more})
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                continue                        # not a line of ours, or half of one
    return out


# ---- what an agent in a closed sandbox is told

def passage(way) -> str:
    """What limits the agent, for the end of its first message. One line with no quote, backtick or other sign that a
    shell acts on, but for the `*` of a rule: a member's own command may put the prompt in a shell line."""
    hosts = [h.removesuffix(f":{PORT}") for h in listed(way)]
    more = len(hosts) - TOLD_MAX
    names = ", ".join(hosts[:TOLD_MAX]) + (f" and {more} more" if more > 0 else "")
    return ("The network of this sandbox is closed"
            + (f" except for these hosts: {names}. Any other host is refused with a 403" if hosts else
               ": every host is refused with a 403")
            + ", by a list that only the member who runs this node can change. Do not look for a way round it. If the "
            "task needs another host, name that host with ham work ask or in your report, and go on with what can be "
            "done without it.")


def get(url, *a, **kw) -> tuple:
    """web._get for `ham fetch` and `ham search` in a closed sandbox, where no name resolves: with no guard of its
    own, since the proxy checks the address after the list. HamError where the proxy refuses the host."""
    from . import web
    from .ws import HamError
    try:
        got = web._get(url, *a, **kw)
    except HamError as e:
        if "Tunnel connection failed: 403" in str(e):
            raise HamError(refusal(str(e), url)) from None
        raise
    # web._get keeps no headers, so the proxy's 403 is known by how its body begins, not by X-Ham-Egress.
    said = got[2][:1000].decode(errors="replace") if got[0] == 403 else ""
    if said.startswith(SAYS):
        raise HamError(refusal(said, url))
    return got


def refusal(said, url) -> str:
    """One line for an agent whose request the proxy refused, from what the proxy `said`: that names the host, which
    after a redirect is not the one in `url`."""
    m = re.search(r"(\S+)" + re.escape(PRIVATE), said)
    if m:
        return (f"this node does not let its sandboxes reach {m[1]}: the name is allowed, but it leads to a private "
                "address. The member who runs this node can allow that very address with its port (`--allow "
                "ADDRESS:PORT`)")
    m = re.search(re.escape(UNLISTED) + r"(\S+)", said)
    try:
        host = m[1] if m else joined(*url_pair(url))
    except ValueError:
        host = urlsplit(url).hostname or url
    host = host.removesuffix(f":{PORT}")
    return (f"this node's list of allowed hosts refuses {host}. The member who runs this node can allow it "
            f"(`--allow {host}`)")


# ---- bytes

def hang_up(s):
    """End a connection in both directions, waking whoever waits on it; its owner closes it."""
    with contextlib.suppress(OSError):
        s.shutdown(socket.SHUT_RDWR)


def copy(src, dst, other_ended, first=b""):
    """One direction, to its end, which is passed on. When `dst` takes no more (a server that answers before it has
    read all of a request), the rest is read and dropped, so that its answer still gets back. When `src` breaks, both
    connections end."""
    ready = select.poll()                       # not select.select, which fails at file descriptor 1024
    ready.register(src, select.POLLIN)
    data, lost = first, False
    try:
        while True:
            if data and not lost:
                try:
                    dst.sendall(data)
                except OSError:
                    lost = True
            if not ready.poll(2000 if lost else IDLE * 1000):
                if other_ended.is_set():
                    raise TimeoutError
                data = b""
                continue
            data = src.recv(65536)
            if not data:
                break
    except OSError:
        hang_up(src)
        hang_up(dst)
    else:
        with contextlib.suppress(OSError):
            dst.shutdown(socket.SHUT_WR)


def pump(a, b, first=b""):
    """Carry bytes both ways until both directions have ended, each in its own thread: with one thread for both, two
    full buffers would wait for each other. `first` is what was already read from `a`."""
    a.settimeout(None)
    b.settimeout(None)
    ended = threading.Event(), threading.Event()

    def back():
        copy(b, a, ended[0])
        ended[1].set()
    t = threading.Thread(target=back, daemon=True)
    t.start()
    copy(a, b, ended[1], first)
    ended[0].set()
    t.join()


def no_delay(s):
    with contextlib.suppress(OSError):
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


def read_head(s) -> tuple:
    """(the lines of a request's or an answer's head, the bytes that came after it)."""
    s.settimeout(HEAD_WAIT)
    buf, at = bytearray(), -1
    while at < 0:
        try:
            data = s.recv(65536)
        except TimeoutError:
            raise ValueError("no whole request came") from None
        if not data:
            raise ValueError("the connection ended before a whole request")
        start = max(0, len(buf) - 3)
        buf += data
        at = buf.find(b"\r\n\r\n", start)
        if at > HEAD_MAX or at < 0 and len(buf) > HEAD_MAX:
            raise ValueError("the request's head is too long")
    return bytes(buf[:at]).split(b"\r\n"), bytes(buf[at + 4:])


# ---- the node's half

class Proxy:
    """A proxy on the unix socket `path`, for one run of one agent. It takes `CONNECT host:port` and plain `http://`
    requests, one to a connection. `allow` are rules (see `parse_rule`) for hosts at public addresses; `exact` are the
    very (host, port) pairs that may be dialled at a private address too (the run's hub). With both empty it refuses
    everything.

    `seen` counts what was asked for, by (host, port, verdict), the verdict one of
        allowed           on the list, and connected
        refused           not on the list, or on it but at a private address
        unreachable       on the list, but the name did not resolve or nothing answered
        would refuse      `log_only`: let through, or tried, where a closed sandbox refuses.
    With `log_only` nothing well-formed is refused, a private address neither: the sandbox's network is open then,
    and the proxy is there to note what a closed one would have done."""

    def __init__(self, path, allow=(), exact=(), log_only=False):
        self.allow = [parse_rule(r) for r in allow or ()]
        self.exact = {exact_pair(p) for p in exact or ()}
        self.log_only, self.seen = log_only, {}
        self.lock, self.live, self.closed = threading.Lock(), set(), False
        self.slots = threading.BoundedSemaphore(LIVE_MAX)
        proxy = self

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True
            block_on_close = False
            request_queue_size = 128

            def get_request(self):
                try:
                    return super().get_request()
                except OSError:                 # out of file descriptors: do not spin until there are some
                    time.sleep(0.05)
                    raise

            def process_request(self, request, client_address):
                if not proxy.slots.acquire(blocking=False):
                    request.settimeout(0)
                    say(request, 503, f"more than {LIVE_MAX} connections at once")
                    self.shutdown_request(request)
                    return
                try:
                    super().process_request(request, client_address)
                except BaseException:           # no thread could be started
                    proxy.slots.release()
                    raise

            def process_request_thread(self, request, client_address):
                try:
                    super().process_request_thread(request, client_address)
                finally:
                    proxy.slots.release()

            def finish_request(self, request, client_address):
                with proxy.tracked(request):
                    proxy.serve(request)

            def handle_error(self, request, client_address):
                pass                            # an agent's broken request is not the node's news

        self.server = Server(str(path), None)
        os.chmod(path, 0o600)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        """Take no more connections and end the live ones."""
        with self.lock:
            if self.closed:
                return
            self.closed = True
        self.server.shutdown()
        self.server.server_close()
        with self.lock:
            for s in self.live:
                hang_up(s)

    @contextlib.contextmanager
    def tracked(self, s):
        """`s` is ended by close() for as long as this lasts; after close() there is no new one."""
        with self.lock:
            if self.closed:
                raise OSError("the proxy is closed")
            self.live.add(s)
        try:
            yield s
        finally:
            with self.lock:
                self.live.discard(s)

    def note(self, host, port, verdict):
        with self.lock:
            key = (host, port, verdict)
            if key not in self.seen and len(self.seen) >= SEEN_MAX - 1:
                key = OTHERS
            self.seen[key] = self.seen.get(key, 0) + 1

    def addresses(self, host, port) -> tuple:
        """(the socket addresses to dial, the verdict if one answers, the verdict if none does). The order is the
        security: the list first, and only then a DNS query, which would itself carry the name out."""
        exact = (host, port) in self.exact
        listed = exact or any(matches(r, host, port) for r in self.allow)
        if not listed and not self.log_only:
            self.note(host, port, "refused")
            raise Refused(UNLISTED + joined(host, port))
        try:
            found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as e:
            self.note(host, port, "unreachable" if listed else "would refuse")
            raise OSError(f"{host} could not be resolved: {e}") from e
        good = found if exact else [a for a in found if public(a[4][0])] if listed else []
        if self.log_only:
            return found, *(("allowed", "unreachable") if good else ("would refuse", "would refuse"))
        if not good:
            self.note(host, port, "refused")
            raise Refused(f"{joined(host, port)}{PRIVATE}, and this sandbox's list does not have it as a host that "
                          "may be")
        return good, "allowed", "unreachable"

    @contextlib.contextmanager
    def dialled(self, host, port):
        """A connection to one of the very addresses that were checked: the name is not resolved again."""
        found, reached, missed = self.addresses(host, port)
        error = None
        for family, kind, proto, _, address in found:
            try:
                s = socket.socket(family, kind, proto)
            except OSError as e:                # no IPv6 here
                error = e
                continue
            with s, self.tracked(s):
                s.settimeout(DIAL_WAIT)
                try:
                    s.connect(address)
                except OSError as e:
                    error = e
                    continue
                if self.closed:                 # close() came before there was a connection to end
                    raise OSError("the proxy is closed")
                no_delay(s)
                self.note(host, port, reached)
                yield s
                return
        self.note(host, port, missed)
        raise OSError(f"{joined(host, port)} could not be reached: {error or 'it has no address'}")

    def serve(self, c):
        """One connection of a client: one request, then bytes both ways until both ends are done."""
        begun = False
        try:
            lines, rest = read_head(c)
            method, host, port, head = request(lines)
            with self.dialled(host, port) as up:
                begun = True
                if method == "CONNECT":
                    c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                pump(c, up, head + rest)
        except Refused as e:
            answer(c, 403, str(e))
        except ValueError as e:                 # UnicodeError is one: a name no resolver takes
            answer(c, 400, f"{e}; this proxy takes CONNECT host:port and http:// requests")
        except OSError as e:
            if not begun:
                answer(c, 502, str(e))


def exact_pair(pair) -> tuple:
    """(host, port) of one of `exact`'s pairs, in the form `host_port` gives a request's."""
    from .ws import HamError
    try:
        host, port = pair
        return host_port(joined(host.strip("[]"), int(port)))
    except (ValueError, TypeError, AttributeError):
        raise HamError(f"not a host and port: {pair!r}") from None


def request(lines) -> tuple:
    """(method, host, port, the head to send on) of a request's head; ValueError for any that is not whole and plain.
    What is sent on names the host that was checked, whatever `Host` the client gave: at an address that serves many
    names, another one there would get round the list."""
    if any(c in line for line in lines for c in (b"\r", b"\n", b"\0")):
        raise ValueError("a control character in the request")
    m = re.fullmatch(rb"([A-Za-z-]+) ([\x21-\x7e]+) (HTTP/1\.[01])", lines[0])
    if not m:
        raise ValueError("not an HTTP/1 request")
    method, target, version = (x.decode() for x in m.groups())
    names = [re.fullmatch(rb"([!#$%&'*+.^_`|~0-9A-Za-z-]+):.*", h, re.S) for h in lines[1:]]
    if not all(names):                          # a folded line, or `Host :`, which some servers read as `Host:`
        raise ValueError("not an HTTP header")
    if method == "CONNECT":
        return method, *host_port(target), b""
    m = re.fullmatch(r"(?i:http)://([^/?#]*)([^#]*)(?:#.*)?", target)
    if not m:
        raise ValueError("not a request to a proxy")
    host, port = host_port(m[1], 80)
    path = m[2] if m[2].startswith("/") else "/" + m[2]
    keep = [h for h, n in zip(lines[1:], names)
            if n[1].lower() not in (b"host", b"connection", b"keep-alive", b"upgrade")
            and not n[1].lower().startswith(b"proxy-")]
    named = joined(host, port).removesuffix(":80")
    return method, host, port, b"\r\n".join([f"{method} {path} {version}".encode(), f"Host: {named}".encode(),
                                             b"Connection: close", *keep, b"", b""])


def say(c, code, why):
    """An answer of the proxy's own. A refusal (403) is marked as one, to be told from a site's own 403, and gives its
    reason in the status line too: of the answer to a CONNECT, that is all most clients show."""
    body = f"{SAYS}{why}\n".encode()
    what = {400: "Bad Request", 403: "Forbidden", 502: "Bad Gateway", 503: "Service Unavailable"}[code]
    what, mark = (f"{what}: {why}", "X-Ham-Egress: refused\r\n") if code == 403 else (what, "")
    with contextlib.suppress(OSError):
        c.sendall(f"HTTP/1.1 {code} {what}\r\n{mark}Content-Type: text/plain; charset=utf-8\r\n"
                  f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)


def answer(c, code, why):
    """Say why not, and let what the client is still sending run out for a moment: a connection closed on unread
    bytes is reset, and the client might never see the answer."""
    c.settimeout(2)
    say(c, code, why)
    until = time.monotonic() + 2
    with contextlib.suppress(OSError):
        c.shutdown(socket.SHUT_WR)
        while time.monotonic() < until and c.recv(65536):
            pass


# ---- the sandbox's half

def relay(path, forwards, mode, command):
    """Listen on loopback, then fork: the child carries bytes, and this process becomes the agent's command, so that
    pid, stdin, signals and exit code are the agent's own. A forward (port, target) makes a port in here lead to one
    host: a hub on localhost keeps its address, which clients never send to a proxy."""
    import ctypes
    libc = ctypes.CDLL(None)
    listeners = []

    def listen(port, target, host="127.0.0.1"):
        s = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, port))
        s.listen(128)
        listeners.append((s, target))
        return s.getsockname()[1]
    try:
        for port, target in forwards:           # first, so that the free port below is none of these
            listen(port, target)
            with contextlib.suppress(OSError):  # `localhost` is both, where there is IPv6
                listen(port, target, "::1")
        port = listen(0, None)
    except OSError as e:
        sys.exit(f"sandbox egress: cannot listen in the sandbox: {e}")

    def carry(c, target):
        with contextlib.suppress(OSError, ValueError), c, socket.socket(socket.AF_UNIX) as up:
            no_delay(c)
            up.connect(path)
            rest = b""
            if target:
                up.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
                lines, rest = read_head(up)
                if lines[0].split(b" ")[1:2] != [b"200"]:
                    return
            pump(up, c, rest)

    def accept(s, target):
        while True:
            c = None
            try:
                c, _ = s.accept()
                threading.Thread(target=carry, args=(c, target), daemon=True).start()
            except (OSError, RuntimeError):     # out of file descriptors or threads, for now
                if c is not None:
                    with contextlib.suppress(OSError):
                        c.close()
                time.sleep(0.05)

    me = os.getpid()
    if os.fork() == 0:
        try:
            # Where the sandbox has no process numbers of its own, nothing else would end this with the agent.
            libc.prctl(1, signal.SIGKILL, 0, 0, 0)                  # PR_SET_PDEATHSIG
            if os.getppid() != me:                                  # it had gone before that was set
                return
            null = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2):                # the agent's output ends when the agent does
                os.dup2(null, fd)
            if null > 2:
                os.close(null)
            os.setsid()                         # a signal to the agent's process group is not for this
            for one in listeners[1:]:
                threading.Thread(target=accept, args=one, daemon=True).start()
            accept(*listeners[0])
        finally:
            os._exit(1)

    url = f"http://127.0.0.1:{port}"
    for name, value in (("HTTP_PROXY", url), ("HTTPS_PROXY", url), ("ALL_PROXY", url),
                        ("NO_PROXY", "localhost,127.0.0.1,::1")):
        os.environ[name] = os.environ[name.lower()] = value
    os.environ["NODE_USE_ENV_PROXY"] = "1"
    os.environ["HAM_EGRESS"] = mode
    for sig in (signal.SIGPIPE, signal.SIGXFSZ):        # Python ignores these, and what is ignored stays so in the
        signal.signal(sig, signal.SIG_DFL)              # program: the agent's `yes | head` would not end
    try:
        os.execvp(command[0], command)
    except OSError as e:
        print(f"sandbox egress: cannot start {command[0]}: {e.strerror}", file=sys.stderr, flush=True)
        os._exit(127)


def forward(text) -> tuple:
    port, _, target = text.partition("=")
    host_port(target)
    return int(port), target


def main(argv):
    ap = argparse.ArgumentParser(prog="egress.py", usage="%(prog)s relay SOCKET [--forward PORT=HOST:PORT ...] "
                                 "[--mode closed|log] -- COMMAND...")
    ap.add_argument("what", choices=["relay"])
    ap.add_argument("socket")
    ap.add_argument("--forward", type=forward, nargs="+", action="extend", default=[], metavar="PORT=HOST:PORT")
    ap.add_argument("--mode", choices=["closed", "log"], default="closed")
    at = argv.index("--") if "--" in argv else len(argv)
    a, command = ap.parse_args(argv[:at]), argv[at + 1:]
    if not command:
        ap.error("no command after `--`")
    relay(a.socket, a.forward, a.mode, command)


if __name__ == "__main__":
    main(sys.argv[1:])
