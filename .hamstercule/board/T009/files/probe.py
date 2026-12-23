import sys, time, json, random
sys.path.insert(0, ".")
from hamstercule.novelty import *
from hamstercule import novelty as N
def s(a,b): return similarity(a,b)
print("py", sys.version.split()[0])
cases = {
 "async/with/for rename": ("async def f(a):\n async with a as b:\n  async for c in b: yield c","async def f(x):\n async with x as y:\n  async for z in y: yield z"),
 "nested comp rename": ("def f(m): return [[x+1 for x in r] for r in m]","def f(q): return [[u+1 for u in v] for v in q]"),
 "type params rename value": ("def f[T](a: T) -> T: return a","def f[T](b: T) -> T: return b"),
 "local import kept": ("def f():\n import a as b\n return b","def f():\n import a as c\n return c"),
 "annassign rename": ("def f():\n x: int = 1\n return x","def f():\n y: int = 1\n return y"),
 "del/augassign rename": ("def f(a):\n b=a\n b+=1\n del b","def f(z):\n q=z\n q+=1\n del q"),
 "shadow builtin": ("def f(list): return list","def f(xs): return xs"),
 "swap vars differs": ("def f(a,b):\n c=a\n d=b\n return c","def f(a,b):\n c=a\n d=b\n return d"),
 "star assign": ("def f(v):\n a,*b=v\n return b","def f(w):\n c,*d=w\n return d"),
 "class method rename": ("class A:\n def m(self,x):\n  y=x\n  return self.k+y","class A:\n def m(this,u):\n  w=u\n  return this.k+w"),
 "lambda default": ("def f(n): return lambda x, k=n: x+k","def f(m): return lambda a, b=m: a+b"),
 "same-named arg shadow": ("def f(x): return g(lambda x: x, x)","def f(y): return g(lambda z: z, y)"),
}
for k,(a,b) in cases.items(): print(k, s(a,b), "sym", s(a,b)==s(b,a))
# whole repo: self-similarity, bounds, symmetry, determinism, time
from pathlib import Path
fs=sorted(Path("hamstercule").glob("*.py")); t=time.time(); ps={f.name:profile(f.read_text()) for f in fs}
print("profiled", len(ps), "files in %.1fs"%(time.time()-t)); t=time.time(); hi=[]
for a in ps:
  assert s(ps[a],ps[a])[0]==1.0,a
  for b in ps:
    x,y=s(ps[a],ps[b])[0],s(ps[b],ps[a])[0]; assert x==y and 0<=x<=1
    if a<b: hi.append((round(x,3),a,b))
print("pairs %.1fs top"%(time.time()-t), sorted(hi)[-2:])
r=random.Random(0); src=Path("hamstercule/gate.py").read_text(); bad=0
for i in range(300):
  c=list(src[:4000]); 
  for _ in range(5): c[r.randrange(len(c))]=r.choice("()[]{}'\"#\\\n\t :=@-+\0é")
  v=check_novelty("".join(c),{"g":src}); json.dumps(v.to_dict(),allow_nan=False); assert 0<=v.similarity<=1
print("fuzz ok")
import subprocess
