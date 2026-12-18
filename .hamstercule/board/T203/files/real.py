import sys, glob
from hamstercule import drive
for f in glob.glob(".hamstercule/board/T203/files/in/*.json"):
    raw = open(f).read()
    print(f, drive.usage_limit(drive.events(raw), "", 1, now=1797560000), drive.usage_limit(raw, "", 1))
