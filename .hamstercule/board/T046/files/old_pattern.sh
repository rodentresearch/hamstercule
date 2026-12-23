# The extended test against the evidence check as library entry K033 had it, in a copy of the tree: it has to fail.
set -e
mkdir /tmp/old && cp -r hamstercule tests bin /tmp/old/ && chmod -R u+w /tmp/old && cd /tmp/old
cat > /tmp/old.py <<'PY'
import pathlib
f = pathlib.Path("hamstercule/meta_analyst.py")
new = 'cited = {i for i in meta_safety._ids(_words(p)) if i[0] != "K"}'
old = r'cited = set(re.findall(r"(?<![A-Za-z0-9])(?:T\d{3,}|R\d{3,}(?:/P\d+)?)(?![A-Za-z0-9])", _words(p)))'
text = f.read_text()
assert text.count(new) == 1
f.write_text(text.replace(new, old))
print("the old pattern is in")
PY
python3 /tmp/old.py
cd tests
python3 -m unittest test_meta_loop.Steps.test_what_cannot_be_shown_to_be_better_is_refused_and_never_run
