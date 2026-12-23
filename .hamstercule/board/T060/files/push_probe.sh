#!/bin/bash
# A member with push.recurseSubmodules set: does the node's push start a planted repository's pre-push hook?
export GIT_CONFIG_GLOBAL=/dev/null GIT_AUTHOR_NAME=a GIT_AUTHOR_EMAIL=a@a GIT_COMMITTER_NAME=a GIT_COMMITTER_EMAIL=a@a
for to in origin url; do for v in check on-demand; do for extra in "" --no-recurse-submodules; do
T=$(mktemp -d); cd $T; git init -q inner; (cd inner; echo 1 > f; git add f; git commit -qm 1); git clone -q --bare inner sr.git
git init -q --bare r.git; git init -q main; cd main; echo x > x; git add x
git update-index --add --cacheinfo 160000,$(git -C ../inner rev-parse HEAD),sub
printf '[submodule "sub"]\n\tpath = sub\n\turl = ../sr.git\n' > .gitmodules; git add .gitmodules; git commit -qm base
git remote add origin $T/r.git; git push -q origin HEAD:refs/heads/main; git config submodule.sub.url ../sr.git
B=$(git rev-parse HEAD); git worktree add -q --detach ../wt; cd ../wt; git clone -q ../sr.git sub
printf '#!/bin/sh\ntouch %s/ran\n' $T > sub/.git/hooks/pre-push; chmod +x sub/.git/hooks/pre-push
(cd sub; git commit -q --allow-empty -m moved); git update-index --add -- sub; D=$(git commit-tree $(git write-tree) -p $B -m d)
git -c push.recurseSubmodules=$v push -q $extra --force $([ $to = url ] && echo $T/r.git || echo origin) $D:refs/heads/s 2>err; echo "to $to, $v $extra: rc=$? hook $([ -e $T/ran ] && echo RAN || echo 'did not run'); $(grep -v "^$" err | head -2 | tr "\n" " ")"
done; done; done
