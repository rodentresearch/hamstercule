# The probe's runs while the whole suite runs beside it (the load a `tests` check puts on an executor).
# usage: under_suite.sh RUNS LOADPROCS
python3 tests/run.py -j 16 > /tmp/suite.$$.log 2>&1 &
S=$!
sleep 20
python3 .hamstercule/board/T185/files/probe.py "$1" "$2" trace
kill $S 2>/dev/null; pkill -P $S 2>/dev/null
tail -3 /tmp/suite.$$.log
