set -e
R=$(mktemp -d); cd "$R"; git init -q
H="$OLDPWD"
PYTHONPATH="$H" python3 - "$R" <<'PY'
import sys; from pathlib import Path
from hamstercule import engine, library
ws = engine.init(Path(sys.argv[1]), "p", "none", "")
old = library.share(ws, "finding", "gear ratio estimate", text="the gear ratio is 3.1", summary="gear ratio", by="sam", now=1)["id"]
library.share(ws, "finding", "revised drive numbers", text="bench run", summary="corrected", by="sam", now=2, supersedes=[old])
for i in range(8):
    library.share(ws, "note", f"gear note {i}", text="gear", summary="gear", by="sam", now=3 + i)
PY
cd "$H"
for a in "recall gear ratio" "recall --all gear ratio" "recall gear" "recall gear -n 2 --json"; do
  echo "== ham $a"; env -u HAM_ROOT PYTHONPATH="$H" python3 -m hamstercule -C "$R" $a
done
