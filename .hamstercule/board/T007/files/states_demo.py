"""Batches side by side, cluster, GitHub, killed hub: what the board says."""
import sys, os, time, tempfile, types, threading, subprocess, signal
from pathlib import Path
R=os.getcwd(); sys.path[:0]=[R,R+"/tests"]
from test_board import board_project
from hamstercule import board
tmp=tempfile.TemporaryDirectory(); ws,_=board_project(Path(tmp.name))
with ws.lock():
    st=board.load(ws)
    ids=[board.post(ws,st,f"change number {w}","x","do","tests",(),"human",True,0) for w in ("one","two","three","four")]
    dep=board.post(ws,st,"dependent","x","do","tests",(ids[3],),"human",True,0)
    for i in ids: st["items"][i].update(state="checking",attempt=1,sub="0"*40,by="alice")
    board.save(ws,st)
hub=types.SimpleNamespace(ws=ws,root=ws.root)
def show(t): print("--",t); print(board.text(ws,board.load(ws)))
show("nothing running")
with board.under_way(hub,"tests",ids[:1]), board.under_way(hub,"tests",ids[:2]): show("two prefixes at once")
def patch(**k):
    with ws.lock():
        st=board.load(ws); next(iter(st["checks"].values())).update(k); board.save(ws,st)
now=int(time.time())
with board.under_way(hub,"tests",ids[:2]):
    patch(where="cluster",since=now-300); board.job_sent(hub,"Jx")
    hub.compute=types.SimpleNamespace(load=lambda:{"jobs":{"Jx":{}}})
    def follow():
        with ws.lock(): st=board.load(ws); board.follow_jobs(hub,st); board.save(ws,st)
    follow(); show("cluster, waiting")
    hub.compute.load=lambda:{"jobs":{"Jx":{"started":now-100}}}
    follow(); show("cluster, started")
    patch(where="github",since=now-1300,started=None); show("github")
    patch(where="hub",since=now-99999); show("overdue")
with board.under_way(hub,"tests",ids[:1],base=True): show("base")
with board.under_way(hub,"trial"): show("trial")
assert "checks" not in board.load(ws)
# a hub process killed in the middle
code=f"import sys,types,time,os,signal;sys.path.insert(0,{R!r})\nfrom hamstercule import board\nfrom hamstercule.ws import Workspace\nw=Workspace({str(ws.root)!r})\nwith board.under_way(types.SimpleNamespace(ws=w,root=w.root),'tests',['{ids[0]}']): os.kill(os.getpid(),signal.SIGKILL)"
subprocess.run([sys.executable,"-c",code]); show("hub killed, not restarted")
from hamstercule import hub as hm
if ws.team() is None:
    ws.write_json(ws.p("team.json"),{"members":{}})
h=hm.Hub(ws.root); h.serve_alone(); show("hub restarted")
