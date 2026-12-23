LITTER = ("__pycache__/**", "*.pyc", ".pytest_cache/**", ".DS_Store",       # never part of a change
          ".crush/**")                  # an agent program's own records, kept in the worktree

def left_out(*paths) -> list:
    """Pathspecs that leave these paths, and all under them, out of a `git add`. Git makes it an error to name a path
    that is ignored, even to leave it out (`:(exclude)node_modules`), but not to match one with a pattern: so each
    is a pattern of itself, its first character escaped, which matches the same path and nothing else."""
    out = []
    for p in paths:
        p = posixpath.normpath(str(p))
        if p != ".":
            pattern = "\\" + p[0] + re.sub(r"([*?\[\\])", r"\\\1", p[1:])
            out += [f":(exclude,glob){pattern}", f":(exclude,glob){pattern}/**"]
    return out


class Node:
    def genuine(self, wt) -> bool:
        """Is this still the worktree git made? An agent can write inside it, and the node runs git
        there afterwards: git must be reading this clone's repository, not one the agent pointed it at."""
        dot = Path(wt) / ".git"
        try:
            if dot.is_symlink() or not dot.is_file():
                return False
            admin = Path(dot.read_text().strip().removeprefix("gitdir: ")).resolve()
            return (self.proj / ".git" / "worktrees").resolve() in admin.parents \
                and (admin / "gitdir").read_text().strip() == str(dot)
        except OSError:
            return False

    def rebase(self, wt, reb) -> str | None:
        """Apply a task's earlier change (`reb`: the commit the hub kept of it, and the files it conflicted in) to
        a fresh worktree of the new base, uncommitted: what merges is applied, and the conflicting files hold git's
        markers. None when it was applied, else why it could not be: the worktree is then to be made again."""
        commit = str(reb.get("commit") or "")
        if not HEX40.fullmatch(commit):
            return "the hub kept no commit of it"
        if rev(self.proj, f"{commit}^{{commit}}") is None:
            return f"its commit {commit[:12]} could not be fetched from the remote"
        rc, out, err = git_rc(wt, "-c", "core.hooksPath=/dev/null", "-c", "merge.conflictStyle=merge",
                              "cherry-pick", "--no-commit", commit, env=IDENT)
        unmerged = git(wt, "diff", "--name-only", "--diff-filter=U", "--ignore-submodules=dirty", check=False).split()
        if rc and not unmerged:
            return "git cherry-pick: " + ((err or out).splitlines() or ["failed"])[-1][:300]
        git_rc(wt, "cherry-pick", "--quit")     # no operation in progress: an agent's `--abort` cannot undo it
        return None

    @staticmethod
    def add(wt, spec, env, *flags):
        """`git add -A` of the pathspecs `spec` into the index `env` names, without a look inside a submodule. For one
        the index holds, `git add` runs `git status` in its folder, whatever the settings say, and that starts the
        programs (a clean filter, core.fsmonitor) of a repository an agent left there: so those are left out of it,
        and `update-index`, which only reads the commit checked out there, records them as `git add` would."""
        held = git(wt, "ls-files", "-s", "-z", "--", *spec, env=env, binary=True).split(b"\0")
        subs = [os.fsdecode(x.partition(b"\t")[2]) for x in held if x.startswith(b"160000 ")]
        git(wt, "add", *flags, "-A", "--", *spec, *left_out(*subs), env=env)
        for path in subs:           # one behind a link is gone from here, and git refuses to look there
            behind = any((Path(wt) / p).is_symlink() for p in list(Path(path).parents)[:-1])
            git(wt, "update-index", *(["--force-remove"] if behind else ["--add", "--remove"]), "--", path, env=env)

    def stage(self, ws, wt, task, rec, lease, idx) -> str:
        """The tree a submission commits, built in its own index file: exactly what the task may write."""
        env = {"GIT_INDEX_FILE": str(idx), **IDENT}
        idx.unlink(missing_ok=True)
        git(wt, "read-tree", lease["base"], env=env)
        if rec.get("code"):         # the change, without what running it left behind
            self.add(wt, [".", *left_out(WS, OUT, *ws.cfg["round"]["link"]),
                          *[f":(exclude,glob)**/{x}" for x in LITTER]], env)
        keep = [p for p in rec.get("files", []) if (wt / p).exists()] \
            + [p.rstrip("/") for p in rec.get("prefixes", []) if (wt / p).exists()]
        scratch, also = [], None                    # a prover's bulky scratch stays here, except the candidate itself
        if task.role == "prover":
            slot = task.ctx["slot"]
            art = ((ws.read_json(task.outputs["claim"]) or {}).get("candidate") or {}).get("artifact")
            art = posixpath.normpath(art) if isinstance(art, str) and art else ""      # `slot/../../x` is not in it
            scratch = [slot["work"]]
            also = art if art.startswith(posixpath.normpath(slot["dir"]) + "/") else None
        if keep:                    # its outputs, without scratch and without the hub's own files beside them
            mine = [f":(exclude,glob){d}{tail}" for d in rec.get("deny", []) for tail in ("*", "*/**")]
            self.add(wt, [*keep, *[f":(exclude){x}" for x in scratch], *mine], env, "-f")
        if also and (wt / also).exists():
            self.add(wt, [also], env, "-f")
        # A link an agent left in its own folders (a scratch folder linking the run's data to try something) is
        # working material, not output: the hub takes no link, so it would refuse the whole hand-in for it.
        prefixes = tuple(p for p in rec.get("prefixes", []))
        for line in git(wt, "ls-files", "-s", "-z", env=env).split("\0"):
            meta, _, path = line.partition("\t")
            if meta.startswith("120000 ") and prefixes and path.startswith(prefixes):
                git(wt, "update-index", "--force-remove", "--", path, env=env)
        instructions.keep_out(wt, lease["base"], env)      # the harness's section never lands
        return git(wt, "write-tree", env=env)

    def scan(self, tid, lease) -> tuple[list, str | None]:
        """What the agent has done in its worktree so far, from one look at it: the repository files it changed
        (`touched`) and a digest of its work (`worked`). Nothing when there is no worktree git made to look at:
        git runs there only if it is still the one this node made, reading this clone's repository."""
        wt = self.dir / "wt" / tid
        if not lease.get("base") or not self.genuine(wt):
            return [], None
        safe = ("-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false")    # nothing the worktree configures
        # Nor what a repository in a submodule's place configures: only which commit it is at is looked at there.
        subs = ("--ignore-submodules=dirty", "--submodule=short")
        diff = git(wt, *safe, "diff", "--no-ext-diff", "--no-textconv", *subs, lease["base"], "--", check=False,
                   binary=True, timeout=60)     # runs, and no diff or text-conversion program of its own either
        named = git(wt, *safe, "diff", "-z", "--no-ext-diff", *subs, "--name-only", "--no-renames", lease["base"],
                    check=False, timeout=30, raw=True)
        new = [n for n in git(wt, *safe, "ls-files", "-z", "--others", "--exclude-standard", check=False, timeout=30,
                              raw=True).split("\0") if n]
        h = hashlib.sha256(diff)
        for name in sorted(new)[:20000]:
            try:
                size = os.lstat(wt / name).st_size
            except OSError:
                size = -1
            h.update(f"\0{name}\0{size}".encode())
        h.update(b"\0progress\0" + self.progress_file(tid))
        ours = instructions.unchanged(wt, lease["base"])        # nothing in them but the harness's section
        files = sorted({n for n in [*named.split("\0"), *new] if n and n != WS and not n.startswith(WS + "/")
                        and n not in ours})[:200]
        return files, h.hexdigest()

