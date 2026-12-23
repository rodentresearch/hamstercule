#!/bin/sh
# Does the node's `git diff` (node.py `scan`, run outside the sandbox) run a program that a repository in a submodule's
# place names? In a throw-away repository: `ran` is made only by that program.
export GIT_CONFIG_GLOBAL=/dev/null GIT_AUTHOR_NAME=a GIT_AUTHOR_EMAIL=a@a GIT_COMMITTER_NAME=a GIT_COMMITTER_EMAIL=a@a
mkdir /tmp/p && cd /tmp/p && git init -q inner && (cd inner && echo one > f && git add f && git commit -qm one) &&
    git init -q main && cd main && echo x > x && git add x &&
    git update-index --add --cacheinfo 160000,$(git -C ../inner rev-parse HEAD),sub && git commit -qm base &&
    git worktree add -q --detach ../wt HEAD || exit 9
# what an agent can leave in its worktree: a repository where the submodule's empty directory is
cp -r ../inner/. ../wt/sub && cd ../wt/sub && echo 'f filter=x' > .gitattributes &&
    git config filter.x.clean 'touch /tmp/p/ran; cat' && echo two > f && cd ..
for more in "" --ignore-submodules=dirty; do
    rm -f /tmp/p/ran
    git -c core.fsmonitor=false -c core.untrackedCache=false diff --no-ext-diff --no-textconv $more HEAD -- > /dev/null
    echo "git diff $more: the program of the submodule's repository $([ -e /tmp/p/ran ] && echo RAN || echo 'did not run')"
done
