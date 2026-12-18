#!/bin/sh
# T205 (K083): the new selector tests against ham/main's context.py must fail there.
set -u
rm -rf /tmp/t205old; mkdir -p /tmp/t205old; cp -r hamstercule tests /tmp/t205old/
cp .hamstercule/board/T205/files/context_before.py /tmp/t205old/hamstercule/context.py
cd /tmp/t205old && python3 -m unittest -v tests.test_context.Select 2>&1 | grep -E "^test_|Error|FAIL|OK|Ran" | head -40
