import sys
import traceback

from .cli import main
from .messages import Terminal

# A traceback is printed after `main` has put the streams back: it goes through the same filter.
sys.excepthook = lambda *e: Terminal(sys.stderr).write("".join(traceback.format_exception(*e)))
raise SystemExit(main())
