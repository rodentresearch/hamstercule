import glob,random,sys,time
sys.path.insert(0,".")
from hamstercule.ablation import *
r=random.Random(3);t0=time.time();n=worst=ok=0;sizes=[]
files=sorted(glob.glob("hamstercule/*.py")+glob.glob("tests/*.py"),key=len)
while time.time()-t0<25:
    old=open(r.choice(files)).read();L=old.splitlines(True)
    for _ in range(r.randrange(1,8)):
        i=r.randrange(len(L));k=r.randrange(1,40);op=r.randrange(4)
        if op==0: del L[i:i+k]
        elif op==1: L[i:i]=L[r.randrange(len(L)):][:k]
        elif op==2: L[i]=L[i].replace("e","a")
        else:
            seg=L[i:i+k];del L[i:i+k];j=r.randrange(len(L)+1);L[j:j]=seg
        if not L: L=["x=1\n"]
    new="".join(L);t=time.time()
    b=decompose_diff({"a.py":old},{"a.py":new},max_blocks=r.choice([3,8,64]))
    worst=max(worst,time.time()-t);ids=[x.id for x in b]
    assert reconstruct({"a.py":old},b,ids)["a.py"]==new; assert reconstruct({"a.py":old},b,[])["a.py"]==old
    for i in ids: reconstruct({"a.py":old},b,[j for j in ids if j!=i])
    n+=1;ok+=any(x.kind=="py_symbol" for x in b)
print("cases",n,"semantic",ok,"slowest decompose",round(worst,2))
# worst-case-ish big text
a=[f"{r.randrange(500)}\n" for _ in range(60000)];c=[x if r.random()>.1 else "z\n" for x in a]
t=time.time();b=decompose_diff({"a":"".join(a)},{"a":"".join(c)});print("60k repetitive lines",round(time.time()-t,2),"s blocks",len(b))

def T(name,o,c,p="a.py"):
    t=time.time();b=decompose_diff({p:o},{p:c});assert reconstruct({p:o},b,[x.id for x in b])[p]==c;print(name,round(time.time()-t,2),"s",len(b))
T("30k repeated","f()\n"*30000,"f()\n"*15000+"g()\n"+"f()\n"*15000)
T("5k all changed","".join(f"f({i})\n" for i in range(5000)),"".join(f"g({i})\n" for i in range(5000)))
T("labels","".join(r.choice("01")+"\n" for _ in range(20000)),"".join(r.choice("01")+"\n" for _ in range(1990)),"a.txt")
