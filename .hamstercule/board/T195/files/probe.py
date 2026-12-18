"""Run StandingAgent's slot-refill scenario with a timeline: starts, node output, the hub's want replies.
usage: probe.py RUNS LOADPROCS [trace]   (LOADPROCS busy python processes keep the CPU loaded meanwhile)"""
import multiprocessing, os, sys, tempfile, threading, time, unittest
sys.path.insert(0, "tests"); sys.path.insert(0, ".")


def burn():
    while True:
        pass


def main():
    runs, load = int(sys.argv[1]), int(sys.argv[2])
    trace = len(sys.argv) > 3
    procs = [multiprocessing.Process(target=burn, daemon=True) for _ in range(load)]
    for p in procs:
        p.start()
    print("cpus", os.cpu_count(), "load procs", load, flush=True)
    import test_board, traceback
    from hamstercule import gitio
    real_run = gitio.subprocess.run

    class Slow:
        def run(self, args, *a, **kw):
            s = time.time()
            try:
                return real_run(args, *a, **kw)
            finally:
                if time.time() - s > 2:
                    print(f"  SLOW {time.time() - s:.1f}s: {args[:6]} cwd={kw.get('cwd')}", flush=True)
        def __getattr__(self, k):
            return getattr(gitio.subprocess, k)
    import hamstercule.node as nodemod
    gitio.subprocess = Slow()
    ok = 0
    for i in range(runs):
        t0 = time.time()
        log = []
        if trace:
            real_serve = test_board.StandingAgent.serve

            def serve(self, t, parallel, agent, release):
                alice = t.nodes["alice"]
                http = alice.http

                def logged(method, path, body=None, *a, **kw):
                    s = time.time()
                    try:
                        r = http(method, path, body, *a, **kw)
                    except Exception as e:
                        log.append((s - t0, f"{path} {(body or {}).get('type')} raised after {time.time() - s:.2f}s", repr(e)[:200]))
                        raise
                    tasks = [l["task"] for l in (r.get("leases") or [])] if isinstance(r, dict) else None
                    log.append((s - t0, f"{path} {(body or {}).get('type')} took {time.time() - s:.2f}s",
                                tasks if tasks is not None else str(r)[:120]))
                    return r
                alice.http = logged
                def ag(task, agent=agent):
                    log.append((time.time() - t0, "START", task["id"]))
                    return agent(task)
                return real_serve(self, t, parallel, ag, release)
            test_board.StandingAgent.serve = serve
        done = threading.Event()

        def watch():
            if not done.wait(12):
                print("  STALL: stacks at 12s", flush=True)
                for tid, fr in sys._current_frames().items():
                    st = "".join(traceback.format_stack(fr)[-8:])
                    if "hamstercule" in st:
                        print(f"  -- thread {tid}\n{st}", flush=True)
        threading.Thread(target=watch, daemon=True).start()
        suite = unittest.TestSuite([test_board.StandingAgent(
            "test_a_slot_that_frees_up_is_filled_while_the_other_agent_still_works")])
        res = unittest.TextTestRunner(verbosity=0, stream=open(os.devnull, "w")).run(suite)
        done.set()
        good = res.wasSuccessful()
        ok += good
        print(f"run {i + 1}: {'pass' if good else 'FAIL'} in {time.time() - t0:.1f}s", flush=True)
        if not good:
            for _, tb in res.failures + res.errors:
                print(tb.strip().splitlines()[-1])
        for row in log:
            print(f"  {row[0]:7.2f} {row[1]} {row[2]}")
        if trace:
            test_board.StandingAgent.serve = real_serve
    print(f"PASSED {ok}/{runs} with {load} busy processes", flush=True)


if __name__ == "__main__":
    main()
