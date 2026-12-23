#!/bin/bash
# Which git commands that the node runs in an agent's worktree start a program that a repository made by the agent
# names? Throw-away repositories only. Each program just makes a marker file: ran.<what>.
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null
export GIT_AUTHOR_NAME=a GIT_AUTHOR_EMAIL=a@a GIT_COMMITTER_NAME=a GIT_COMMITTER_EMAIL=a@a
git --version
T=$(mktemp -d); M=$T/marks; mkdir $M
arm() {  # $1: a repository; make it name a program in every way tried here
    ( cd "$1" && echo 'f filter=x diff=x' > .gitattributes
      git config filter.x.clean "touch $M/ran.clean; cat"
      printf '#!/bin/sh\ntouch %s/ran.fsmonitor\n' $M > .git/fsm; chmod +x .git/fsm; git config core.fsmonitor "$PWD/.git/fsm"
      printf '#!/bin/sh\ntouch %s/ran.extdiff\n' $M > .git/ext; chmod +x .git/ext; git config diff.external "$PWD/.git/ext"
      printf '#!/bin/sh\ntouch %s/ran.textconv\ncat "$1"\n' $M > .git/tc; chmod +x .git/tc; git config diff.x.textconv "$PWD/.git/tc"
      printf '#!/bin/sh\ntouch %s/ran.prepush\n' $M > .git/hooks/pre-push; chmod +x .git/hooks/pre-push
      echo two > f )
}
fresh() {  # a project with a submodule `sub` ($1: same|moved), its worktree wt, a repository in sub's place
    cd $T; rm -rf inner main wt remote.git subremote.git
    git init -q inner; (cd inner; echo one > f; git add f; git commit -qm one)
    git init -q --bare remote.git; git init -q --bare subremote.git
    git init -q main; cd main; echo x > x; git add x
    git update-index --add --cacheinfo 160000,$(git -C ../inner rev-parse HEAD),sub
    printf '[submodule "sub"]\n\tpath = sub\n\turl = ../subremote.git\n' > .gitmodules; git add .gitmodules; git commit -qm base
    git remote add origin $T/remote.git; git push -q origin HEAD:main
    B=$(git rev-parse HEAD); git worktree add -q --detach ../wt HEAD
    cp -r ../inner/. ../wt/sub; [ "$1" = moved ] && (cd ../wt/sub; echo three > f; git commit -qam three)
    (cd ../wt/sub; git remote add origin $T/subremote.git)
    arm ../wt/sub; cd ../wt; echo y >> x; echo new > new; rm -f $M/*
}
try() {  # label, command...
    local l=$1; shift; rm -f $M/*; "$@" > $T/out 2> $T/err; local rc=$?
    printf '%-74s rc=%s %s\n' "$l" $rc "$(cd $M; ls | tr '\n' ' ' | sed 's/^$/-/')"
}
S="-c core.fsmonitor=false -c core.untrackedCache=false"
for how in same moved; do
    echo "== the repository in the submodule's place, its commit: $how"
    fresh $how
    try "scan: diff" git $S diff --no-ext-diff --no-textconv $B --
    try "scan: diff --ignore-submodules=dirty" git $S diff --no-ext-diff --no-textconv --ignore-submodules=dirty $B --
    try "scan: the same, member has diff.submodule=diff" git -c diff.submodule=diff $S diff --no-ext-diff --no-textconv --ignore-submodules=dirty $B --
    try "scan: the same, and --submodule=short" git -c diff.submodule=diff $S diff --no-ext-diff --no-textconv --ignore-submodules=dirty --submodule=short $B --
    try "scan: diff --name-only" git $S diff -z --no-ext-diff --name-only --no-renames $B
    try "scan: diff --name-only --ignore-submodules=dirty" git $S diff -z --no-ext-diff --name-only --no-renames --ignore-submodules=dirty $B
    tr '\0' ' ' < $T/out; echo
    try "scan: ls-files --others" git $S ls-files -z --others --exclude-standard
    try "rebase: diff --diff-filter=U" git diff --name-only --diff-filter=U
    try "rebase: the same with --ignore-submodules=dirty" git diff --name-only --diff-filter=U --ignore-submodules=dirty
    try "compute: ls-files -co" git ls-files -co --exclude-standard -z
    try "rev-parse HEAD" git rev-parse HEAD
    export GIT_INDEX_FILE=$T/idx
    for c in "" "-c diff.ignoreSubmodules=dirty" "-c submodule.sub.ignore=dirty"; do
        rm -f $T/idx; git read-tree $B; try "stage: git $c add -A" git $c add -A -- .; git ls-files -s sub x new
    done
    rm -f $T/idx; try "stage: read-tree" git read-tree $B
    try "stage: add -A with sub left out" git add -A -- . ':(exclude,literal)sub'
    try "stage: update-index --add --remove sub" git update-index --add --remove -- sub; git ls-files -s sub x new
    try "stage: ls-files -s" git ls-files -s -z
    try "stage: write-tree" git write-tree
    C=$(git commit-tree $(git write-tree) -p $B -m c); unset GIT_INDEX_FILE
    try "submit: push" git push -q --force origin $C:refs/heads/s1
    for v in check on-demand; do
        try "submit: push, member has push.recurseSubmodules=$v" git -c push.recurseSubmodules=$v push -q --force origin $C:refs/heads/s2.$v; head -2 $T/err
        try "submit: the same with --no-recurse-submodules" git -c push.recurseSubmodules=$v push -q --no-recurse-submodules --force origin $C:refs/heads/s3.$v
    done
    try "rebase: cherry-pick --no-commit" git -c core.hooksPath=/dev/null cherry-pick --no-commit $C; tail -1 $T/err
    try "rebase: cherry-pick --quit" git cherry-pick --quit
    try "discard: worktree remove --force" git -C $T/main worktree remove --force $T/wt; head -2 $T/err
done
echo "== a repository in a new folder (no submodule in the project)"
fresh same; git update-index --force-remove sub; git commit -qm nosub; B=$(git rev-parse HEAD); mv sub nest
export GIT_INDEX_FILE=$T/idx; rm -f $T/idx; git read-tree $B
try "stage: add -A, first" git add -A -- .; git ls-files -s nest
try "stage: add -A, again on the same index" git add -A -- .
try "stage: add -A of the repository's folder itself, again" git add -f -A -- nest
unset GIT_INDEX_FILE
try "scan: diff" git $S diff --no-ext-diff --no-textconv $B --
try "scan: ls-files --others" git $S ls-files -z --others --exclude-standard
git add nest 2>/dev/null
try "scan: diff, the agent put it in the worktree's index" git $S diff --no-ext-diff --no-textconv $B --
echo "== .git of the worktree itself replaced by a repository of the agent's"
rm .git; git init -q .; git add x; git commit -qm z; arm .; echo 'x filter=x' > .gitattributes; touch x; sed -i s/y/z/ x
try "compute: ls-files -co" git ls-files -co --exclude-standard -z
try "compute: with core.fsmonitor=false" git $S ls-files -co --exclude-standard -z
rm -rf $T
