import os
import shutil
import subprocess
import tempfile

print("git:", subprocess.check_output(["git", "--version"]).decode().strip())
print("git-lfs:", shutil.which("git-lfs"))

d = tempfile.mkdtemp()


def g(cwd, *a, env=None, check=True):
    e = {**os.environ, **(env or {})}
    return subprocess.run(["git", *a], cwd=cwd, env=e, text=True, capture_output=True, check=check)


try:
    rem = os.path.join(d, "rem.git")
    proj = os.path.join(d, "proj")
    wt = os.path.join(d, "wt")
    os.makedirs(rem)
    g(rem, "init", "--bare", "-q")
    g(d, "init", "-q", "-b", "main", proj)
    g(proj, "config", "user.name", "u")
    g(proj, "config", "user.email", "u@x")
    g(proj, "config", "core.hooksPath", ".husky")
    g(proj, "remote", "add", "origin", rem)
    with open(os.path.join(proj, "a.txt"), "w") as f:
        f.write("hello\n")
    with open(os.path.join(proj, "AGENTS.md"), "w") as f:
        f.write("base\n")
    g(proj, "add", ".")
    g(proj, "commit", "-qm", "init")
    g(proj, "push", "-q", "origin", "main")
    base = g(proj, "rev-parse", "HEAD").stdout.strip()
    g(proj, "worktree", "add", "-q", "--detach", wt, base)

    log_wt = os.path.join(d, "wt_log")
    log_proj = os.path.join(d, "proj_log")
    os.makedirs(os.path.join(wt, ".husky"))
    os.makedirs(os.path.join(proj, ".husky"))
    for h in ("post-index-change", "pre-push", "post-checkout", "post-merge"):
        p = os.path.join(wt, ".husky", h)
        with open(p, "w") as f:
            f.write(f"#!/bin/sh\necho wt:{h} >> {log_wt}\n")
        os.chmod(p, 0o755)
        p2 = os.path.join(proj, ".husky", h)
        with open(p2, "w") as f:
            f.write(f"#!/bin/sh\necho proj:{h} >> {log_proj}\n")
        os.chmod(p2, 0o755)

    def check(label, cwd, *a, env=None):
        for l in (log_wt, log_proj):
            if os.path.exists(l):
                os.unlink(l)
        g(cwd, *a, env=env, check=False)
        w = open(log_wt).read().strip().split() if os.path.exists(log_wt) else []
        p = open(log_proj).read().strip().split() if os.path.exists(log_proj) else []
        print(f"{label:40s} wt={w} proj={p}")

    idx = os.path.join(d, "idx")
    env = {
        "GIT_INDEX_FILE": idx,
        "GIT_AUTHOR_NAME": "a",
        "GIT_AUTHOR_EMAIL": "a@x",
        "GIT_COMMITTER_NAME": "a",
        "GIT_COMMITTER_EMAIL": "a@x",
    }
    with open(os.path.join(wt, "b.txt"), "w") as f:
        f.write("new\n")
    check("read-tree (bare)", wt, "read-tree", base, env=env)
    os.unlink(idx)
    check("read-tree (no hooks)", wt, "-c", "core.hooksPath=/dev/null", "read-tree", base, env=env)
    check("add -A (bare)", wt, "add", "-A", env=env)
    os.unlink(idx)
    g(wt, "-c", "core.hooksPath=/dev/null", "read-tree", base, env=env)
    check("add -A (no hooks)", wt, "-c", "core.hooksPath=/dev/null", "add", "-A", env=env)
    check("rm --cached (bare)", wt, "rm", "-q", "--cached", "--ignore-unmatch", "--", "AGENTS.md", env=env)
    os.unlink(idx)
    g(wt, "-c", "core.hooksPath=/dev/null", "read-tree", base, env=env)
    check("rm --cached (no hooks)", wt, "-c", "core.hooksPath=/dev/null", "rm", "-q", "--cached", "--ignore-unmatch", "--", "AGENTS.md", env=env)
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=wt, input="mod\n", text=True, capture_output=True, check=True).stdout.strip()
    check("update-index --cacheinfo (bare)", wt, "update-index", "--add", "--cacheinfo", f"100644,{blob},AGENTS.md", env=env)
    check("update-index --cacheinfo (no hooks)", wt, "-c", "core.hooksPath=/dev/null", "update-index", "--add", "--cacheinfo", f"100644,{blob},AGENTS.md", env=env)
    check("update-index --force-remove (bare)", wt, "update-index", "--force-remove", "--", "AGENTS.md", env=env)
    check("write-tree (bare)", wt, "write-tree", env=env)
    check("diff (bare)", wt, "diff", base, "--", env=env)
    check("ls-files -co (bare)", wt, "ls-files", "-co", "--exclude-standard", "-z")
    check("ls-files -s (bare)", wt, "ls-files", "-s", "-z", env=env)
    tree = g(wt, "-c", "core.hooksPath=/dev/null", "write-tree", env=env).stdout.strip()
    commit = g(wt, "-c", "core.hooksPath=/dev/null", "commit-tree", tree, "-p", base, "-m", "m", env=env).stdout.strip()
    check("push from wt (bare)", wt, "push", "-q", "--force", "origin", f"{commit}:refs/heads/t1")
    check("push from proj (bare)", proj, "push", "-q", "--force", "origin", f"{commit}:refs/heads/t2")
    check("delete push from wt", wt, "push", "-q", "origin", ":refs/heads/t1")
    check("delete push from proj", proj, "push", "-q", "origin", ":refs/heads/t2")
    no_hook_env = {**env, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": "/dev/null"}
    check("env GIT_CONFIG rm --cached", wt, "rm", "-q", "--cached", "--ignore-unmatch", "--", "a.txt", env=no_hook_env)
    check("env GIT_CONFIG update-index", wt, "update-index", "--add", "--cacheinfo", f"100644,{blob},a.txt", env=no_hook_env)

    # Test push with default .git/hooks/pre-push and absolute core.hooksPath
    g(proj, "config", "--unset", "core.hooksPath")
    hp = os.path.join(proj, ".git", "hooks", "pre-push")
    with open(hp, "w") as f:
        f.write(f"#!/bin/sh\necho git_hooks:pre-push \"$@\" >> {log_proj}\ncat >> {log_proj}\n")
    os.chmod(hp, 0o755)
    check("push from proj (.git/hooks)", proj, "push", "-q", "--force", "origin", f"{commit}:refs/heads/t3")
    if os.path.exists(log_proj):
        print("  .git/hooks output:", repr(open(log_proj).read()))

    abs_h = os.path.join(d, "abs_hooks")
    os.makedirs(abs_h)
    ap = os.path.join(abs_h, "pre-push")
    with open(ap, "w") as f:
        f.write(f"#!/bin/sh\necho abs:pre-push >> {log_proj}\n")
    os.chmod(ap, 0o755)
    g(proj, "config", "core.hooksPath", abs_h)
    check("push from proj (abs hooksPath)", proj, "push", "-q", "--force", "origin", f"{commit}:refs/heads/t4")

    # Test rev-parse and cherry-pick and diff -U
    g(wt, "config", "core.hooksPath", ".husky")
    check("rev-parse HEAD (bare)", wt, "rev-parse", "HEAD")
    check("cherry-pick --no-commit (bare)", wt, "cherry-pick", "--no-commit", base)
    check("cherry-pick --no-commit (no hooks)", wt, "-c", "core.hooksPath=/dev/null", "cherry-pick", "--no-commit", base)
finally:
    shutil.rmtree(d, True)
