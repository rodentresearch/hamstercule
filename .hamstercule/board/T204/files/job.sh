#!/bin/sh
# T204: the context selector's replay over this node's do-task logs (landed ones kept), base = T184's defaults.
F=.hamstercule/board/T204/files
I=$F/in
python3 -m hamstercule.context replay $I/streams/*.json --root $I/ws --base 6000,3,0,add > $F/replay.txt; echo "replay exit $?"
python3 -m hamstercule.context replay $I/streams/*.json --root $I/ws --base 6000,3,0,add --json > $F/replay.jsonl; echo "json exit $?"
cat $F/replay.txt
