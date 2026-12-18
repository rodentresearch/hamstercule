"""Refill delay: time from the first task's work thread ending (done_with) to the 4th agent start, in
StandingAgent's slot-refill scenario. usage: measure.py RUNS"""
import os, sys, time, threading, unittest
sys.path.insert(0, "tests"); sys.path.insert(0, ".")
import test_board
vals = []
real = test_board.StandingAgent.serve
def serve(self, t, parallel, agent, release):
    n = t.nodes["alice"]; ended = []
    dw = n.done_with
    n.done_with = lambda tid: (ended.append(time.monotonic()), dw(tid))[1]
    count = [0]
    def ag(task):
        count[0] += 1
        if count[0] == 4 and ended:
            vals.append(time.monotonic() - ended[0])
        return agent(task)
    return real(self, t, parallel, ag, release)
test_board.StandingAgent.serve = serve
runs = int(sys.argv[1])
for i in range(runs):
    s = unittest.TestSuite([test_board.StandingAgent("test_a_slot_that_frees_up_is_filled_while_the_other_agent_still_works")])
    r = unittest.TextTestRunner(verbosity=0, stream=open(os.devnull, "w")).run(s)
    print(f"run {i+1}: {'pass' if r.wasSuccessful() else 'FAIL'} delay {vals[-1] if vals else None}", flush=True)
vals.sort()
print(f"refill delay over {len(vals)} runs: min {vals[0]:.3f}s median {vals[len(vals)//2]:.3f}s max {vals[-1]:.3f}s")
