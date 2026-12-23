#!/bin/bash
# What probe.sh left open: a push where the planted repository has a remote of its own, a clean cherry-pick, and what
# `git update-index` does in place of `git add -A` for a submodule whose place holds something else.
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null
export GIT_AUTHOR_NAME=a GIT_AUTHOR_EMAIL=a@a GIT_COMMITTER_NAME=a GIT_COMMITTER_EMAIL=a@a
T=$(mktemp -d); M=$T/marks; mkdir $M; cd $T
try() { local l=$1; shift; rm -f $M/*; "$@" > $T/out 2> $T/err; local rc=$?
    printf '%-66s rc=%s ran: %s\n' "$l" $rc "$(ls $M | tr '\n' ' ')"; head -3 $T/err; }
git init -q inner; (cd inner; echo one > f; git add f; git commit -qm one); git clone -q --bare inner subremote.git
git init -q --bare remote.git; git init -q main; cd main; echo x > x; git add x
git update-index --add --cacheinfo 160000,$(git -C ../inner rev-parse HEAD),d/sub
printf '[submodule "sub"]\n\tpath = d/sub\n\turl = ../subremote.git\n' > .gitmodules; git add .gitmodules; git commit -qm base
git remote add origin $T/remote.git; git push -q origin HEAD:refs/heads/main; B=$(git rev-parse HEAD)
git worktree add -q --detach ../wt; cd ../wt; echo y >> x
export GIT_INDEX_FILE=$T/idx; git read-tree $B; git add x; C=$(git commit-tree $(git write-tree) -p $B -m c); unset GIT_INDEX_FILE; git checkout -q -- x
git clone -q ../subremote.git d/sub; cd d/sub
printf '#!/bin/sh\ntouch %s/ran.prepush\n' $M > .git/hooks/pre-push; chmod +x .git/hooks/pre-push
echo 'f filter=x' > .git/info/attributes; git config filter.x.clean "touch $M/ran.clean; cat"; echo two > f; cd ../..
try "rebase: cherry-pick --no-commit, tree otherwise clean" git -c core.hooksPath=/dev/null cherry-pick --no-commit $C
try "rebase: cherry-pick --quit" git cherry-pick --quit
(cd d/sub; git commit -qam moved)
export GIT_INDEX_FILE=$T/idx; rm $T/idx; git read-tree $B; git update-index --add -- d/sub; D=$(git commit-tree $(git write-tree) -p $B -m d); unset GIT_INDEX_FILE
for v in check on-demand; do
    try "submit: push of a moved submodule, recurseSubmodules=$v" git -c push.recurseSubmodules=$v push -q --force origin $D:refs/heads/a.$v
    try "submit: the same with --no-recurse-submodules" git -c push.recurseSubmodules=$v push -q --no-recurse-submodules --force origin $D:refs/heads/b.$v
done
echo "== a member whose core.hooksPath is relative: hooks come from the worktree"
git config core.hooksPath .hk; mkdir .hk
for h in pre-push post-index-change; do printf '#!/bin/sh\ntouch %s/ran.%s\n' $M $h > .hk/$h; chmod +x .hk/$h; done
try "submit: push in the worktree" git push -q --force origin $C:refs/heads/h1
export GIT_INDEX_FILE=$T/idx; rm $T/idx; try "stage: read-tree" git read-tree $B; try "stage: add" git add -A -- x; unset GIT_INDEX_FILE
touch x; try "scan: diff" git diff $B --
git config --unset core.hooksPath; rm -rf .hk
echo "== the submodule's place holds something else: add -A | add without it, then update-index"
put() { rm -rf d; case $1 in
    file) mkdir d; echo z > d/sub;; link) mkdir d; ln -s ../x d/sub;; gone) mkdir d; echo k > d/k;; parentgone) ;; empty) mkdir -p d/sub;;
    plain) mkdir -p d/sub; echo z > d/sub/z;; parentlink) mkdir $T/o.$$ 2>/dev/null; mkdir -p $T/o.$$/sub; ln -s $T/o.$$ d;; parentfile) echo z > d;;
    unborn) mkdir -p d/sub; git init -q d/sub;; esac; }
export GIT_INDEX_FILE=$T/idx
for k in file link gone parentgone empty plain parentlink parentfile unborn; do
    put $k; rm -f $T/idx; git read-tree $B; git add -A -- . 2>$T/e1; r1=$?; git ls-files -s d > $T/l1
    rm -f $T/idx; git read-tree $B; git add -A -- . ':(exclude,literal)d/sub' 2>$T/e2; r2=$?
    git update-index --add --remove -- d/sub 2>>$T/e2; r3=$?; git ls-files -s d > $T/l2
    cmp -s $T/l1 $T/l2 && s=same || s=DIFFERENT; echo "$k: add rc=$r1, instead rc=$r2,$r3: $s"; [ $s = same ] || { cat $T/l1; echo ---; cat $T/l2; }; cat $T/e1 $T/e2 | sort -u | head -4
done
rm -rf $T
