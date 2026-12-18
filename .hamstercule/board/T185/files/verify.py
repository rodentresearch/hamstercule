"""1) both tests on the changed code; 2) the lock-order test on the old node.py (must fail);
3) the slot test with a node whose freed slot is never given back (must fail)."""
import subprocess, sys, shutil, os
T = "test_board.StandingAgent.test_"
SLOT, LOCK = T + "a_slot_that_frees_up_is_filled_while_the_other_agent_still_works", T + "the_nodes_locks_are_taken_in_one_order_by_every_thread"
def run(*names, env=None):
    p = subprocess.run([sys.executable, "-m", "unittest", *names], cwd="tests", capture_output=True, text=True, env=env)
    print(f"rc={p.returncode}", p.stderr.strip().splitlines()[-3:], flush=True)
print("== changed code: both tests"); run(SLOT, LOCK)
open("tests/nogive.py", "w").write("from hamstercule import node\nnode.Pool.give = lambda self: None\n"
    "import test_board\nfrom test_board import *\n")
print("== slot never given back: slot test must fail"); run("nogive.StandingAgent." + SLOT.split(".")[-1])
os.remove("tests/nogive.py")
shutil.copy("hamstercule/node.py", "/tmp/new_node.py"); subprocess.run("git show b1fdcfd6:hamstercule/node.py > hamstercule/node.py", shell=True)  # the old node.py (was a copy in files/ when run)
print("== old node.py: lock test must fail"); run(LOCK)
shutil.copy("/tmp/new_node.py", "hamstercule/node.py")
