# Staged releases, moved by hand

`stage-release.sh` keeps approved commits of Hamstercule side by side, apart from the clone in `~/hamstercule`, and
points `stable` at the one you choose. It is optional: nothing else uses it, and installs that follow a clone work as
before. It never fetches or pushes, never moves a clone, and never touches systemd.

```
~/ham-releases/versions/<full commit>/    a read-only copy, with no .git
~/ham-releases/stable                     a link to one of them
~/.config/hamstercule/approved-commits    yours: the full commits you approve, one per line
```

## Use

Read the commit first, in a clone you fetched yourself. Approving it is what lets its code run, as your user.

```sh
sha=$(git -C ~/src/hamstercule rev-parse --verify '<what you reviewed>^{commit}')
git -C ~/src/hamstercule show "$sha"
mkdir -p ~/.config/hamstercule
echo "$sha" >> ~/.config/hamstercule/approved-commits && chmod 600 ~/.config/hamstercule/approved-commits

release() { c=$1; shift; sh ~/src/hamstercule/deploy/stage-release.sh "$c" --root ~/ham-releases "$@"; }
ok=~/.config/hamstercule/approved-commits
release stage --allow "$ok" --repo ~/src/hamstercule "$sha"
release promote --allow "$ok" "$sha"
release list
```

- `stage` copies the commit with `git archive`, compiles it, and runs `bin/ham --help` with an empty home and none of
  your environment variables. If that fails, nothing is left behind. It does not move `stable`.
- `promote` checks the approval and `ham --help` again, then replaces the link in one step.
- **To go back**, `promote` an earlier commit that is still staged and still approved. Taking a commit out of the file
  stops later promotions of it; it does not move `stable` or stop anything running.

Keep the approvals file out of any project clone, where an agent could write it. The script refuses one that your
group or others can write. The clean environment is not a sandbox: approved code can read what your user can. The
copies are read-only against accidents, not against their owner.

## Services

Give each **new** service its own pinned version, in its env file (`~/ham-hub/<run>.env`, `~/ham-node/<run>.env`):

```
HAM_BIN=/home/you/ham-releases/versions/<full commit>/bin/ham
```

A pinned service changes version only when you edit that line and restart it. With `HAM_BIN=…/stable/bin/ham` it
takes the promoted version at its next restart, whatever the reason for the restart. A process already running keeps
the version it started with either way. Going back does not undo changes a newer version made to a run's state.

Turn self-update off separately, as the script does not:

- hub: `self_update = false` under `[team]` in the run's `.hamstercule/config.toml`
- worker node: `HAM_AGENT_FLAGS=--no-self-update` in its env file (add it to the flags already there)

A copy with no `.git` cannot be moved by self-update anyway; the settings say so on purpose, and still hold if
`HAM_BIN` is later pointed at a clone.

Do not point `--root` at a live clone, or check out, pull or reset a clone that running services share to try a
version: every service started from it would get that code. Leave those services on their clone until you choose to
move each one.

## If it stops

- `.lock`: another run is under way, or one was killed. If none is running, `rmdir ~/ham-releases/.lock`.
- To delete a version nothing uses: `chmod -R u+w <its folder> && rm -rf <its folder>`. Check `release list` and every
  `HAM_BIN` first.
