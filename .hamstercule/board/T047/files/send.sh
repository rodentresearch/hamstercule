#!/bin/sh
# Sends one job once the hub has room for its files. A refused upload starts no job, so trying again sends nothing twice.
#   sh .hamstercule/board/T047/files/send.sh LOG <ham compute run options> -- <command ...>
F=.hamstercule/board/T047/files; LOG=$1; shift
for i in $(seq 1 ${TRIES:-80}); do
  git diff > $F/change.patch
  ham compute run "$@" > $LOG 2>&1; rc=$?
  if grep -q "did not take the upload" $LOG; then echo "$(date +%H:%M) refused: $(tail -c 200 $LOG)" >> $LOG.refused; sleep ${EVERY:-240}; continue; fi
  echo "$(date +%H:%M) done, exit $rc, after $i tries"; exit $rc
done
echo "no room in ${TRIES:-80} tries"; exit 9
