class Node:
    def submit(self, tid, used=None, scored=None, model=None) -> dict:
        """Validate locally, commit exactly what the task may write, push it, and tell the hub. `used` is what
        `context_used` found its agent used, sent along when there is one; `scored` is `context_scored`'s summary.
        `model`: the model a prover's own program reported (drive.reported_model), told as `model_source`
        "reported"; without it the member's HAM_RESEARCH_MODEL, when set, as "label"."""
        lease = self.cfg["leases"].get(tid)
        if not lease:
            raise HamError(f"this node holds no lease on {tid}")
        wt = self.dir / "wt" / tid
        if not self.genuine(wt):
            raise HamError(f"{wt} is not the worktree this node made for {tid}; `ham work release {tid}`")
        ws = Workspace(wt)
        task, st, rec = board.find(ws, tid)
        if task is None or rec is None:
            raise HamError(f"{tid} is no longer a current task; release it")
        problems = task.problems(ws, st) + self.markers(wt, rec, lease["base"])
        if problems:        # the next agent to read the prompt file sees what was wrong
            self.reprompt(ws, st, task, rec, problems)
            return {"ok": False, "error": "output is not valid yet", "problems": problems}
        idx = self.dir / f"index.{tid}"
        try:
            tree = self.stage(ws, wt, task, rec, lease, idx)
        finally:
            idx.unlink(missing_ok=True)
        msg = f"{tid} by {self.cfg['name']}" + (f"\n\nHam-Agent: {self.cfg['uuid']}\nHam-Owner: {self.cfg.get('owner', '')}"
                                                 if self.cfg.get("uuid") else "")      # every change says whose agent made it
        commit = git(wt, "commit-tree", tree, "-p", lease["base"], "-m", msg,       # the agent is its author
                     env={**IDENT, "GIT_AUTHOR_NAME": self.cfg["name"],
                          "GIT_AUTHOR_EMAIL": f"{self.cfg['name']}@agents.hamstercule.invalid"})
        ref = f"refs/heads/ham/sub/{self.cfg['name']}/{tid}.{lease['attempt']}"
        git(wt, "push", "-q", "--no-recurse-submodules", "--force", self.push_remote(), f"{commit}:{ref}", timeout=NET,
            env=self.net())
        named = (model or os.environ.get("HAM_RESEARCH_MODEL")) if task.role == "prover" else None
        reply = self.send("submit", {"task": tid, "lease": lease["lease"], "sha": commit,
                                     "attempt": lease["attempt"], **(used or {}),
                                     **({"model": named, "model_source": "reported" if model else "label"}
                                        if named else {}),
                                     **({"scored": scored} if scored else {}),
                                     **({"ran": self.ran_with[tid]} if self.ran_with.get(tid) else {})})
        kept = ""
        if reply.get("ok") or "not leased" in reply.get("error", ""):
            if not reply.get("ok"):             # its lease ended first: the work is done all the same
                kept = self.unsent(tid)
            self.drop(tid)
        elif reply.get("problems"):     # the hub's own checks refused it, and the lease stands: an agent that
            self.reprompt(ws, st, task, rec, reply["problems"])       # tries again is told why
        if reply.get("ok"):         # the hub has the commit: its ref on the remote has done its job
            git(wt if wt.exists() else self.proj, "push", "-q", self.push_remote(), f":{ref}", check=False, timeout=NET,
                env=self.net())
        return {**reply, "sha": commit, **({"kept": kept} if kept else {})}

    def compute_run(self, tid, cmd, opts, out=print, poll=2.0) -> int:
        """Run one command on the hub's cluster (`ham compute run`): the task's worktree, or the selected
        folder without a task (tracked and untracked files, not git-ignored files or the workspace), goes up as a tar, the
        job's output streams back here as it runs, and the files it named come back into `opts["out"]`. Returns
        the job's exit code (124 when it ran out of time, 1 when it never ran)."""
        from . import compute
        lease = self.cfg["leases"].get(tid)
        if tid and not lease:
            raise HamError(f"this node holds no lease on {tid}: a job runs for a task it holds")
        wt = self.dir / "wt" / tid if tid else Path(opts.get("folder") or self.proj).resolve()
        if not tid and not wt.is_relative_to(self.proj.resolve()):
            raise HamError("the job's folder must be inside this joined clone")
        # no program that a repository put in the worktree's place names as its file watcher
        names = git(wt, "-c", "core.fsmonitor=false", "ls-files", "-co", "--exclude-standard", "-z")
        files = [f for f in names.split("\0")
                 if f and not f.startswith((WS + "/", DIR + "/"))] + list(opts.get("include") or [])
        own = wt / WS / "board" / tid.split(".")[0] / "files" if tid else None
        files += [x.relative_to(wt).as_posix() for x in sorted(own.rglob("*"))      # they go with every job
                  if x.is_file() and not x.is_symlink()] if own and own.is_dir() else []
        tar = compute.tar_files(wt, files)
        cap = 20 << 20
        if len(tar) > cap:
            raise HamError(f"the job's files come to {len(tar) >> 20} MB packed, more than a job takes: keep large "
                           "data out of the worktree (git-ignored, or linked: round.link) and let the job read it on "
                           "the executor")
        body = {**({"task": tid, "lease": lease["lease"]} if tid else {}), "tar": self.put_blob(tar), "cmd": cmd,
                **{k: opts[k] for k in ("gpu", "vram_gb", "heavy", "host", "arch", "timeout", "outputs", "ram_gb")
                   if opts.get(k) not in (None, False, [])}}
        jid = self.http("POST", "/v1/compute/jobs", body)["job"]
        return self.follow_job(jid, wt, opts, out, poll)

