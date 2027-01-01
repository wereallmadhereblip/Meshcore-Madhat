import asyncio,base64,random,subprocess,time
from pathlib import Path
IDLE_S=7.0
J={}
T=set()
def parse_announce(t):
    w=t.split()
    if not w or not w[0].startswith("VI1:"): return None
    p=w[0][4:].split(":")
    try: sid,mode,n,_=(int(x,36) for x in p)
    except ValueError: return None
    if mode!=40 or not 0<n<256 or sid>0xFFFFFFFF: return None
    return p[0],sid,n
def log(f,m):
    with open(f,"a") as h: h.write(f"{int(time.time())} VI1 {m}\n")
def jpeg(b):
    o=b[2+b[1]:] if b[0]==2 else b[1:]
    c="ffmpeg -v error -f obu -i pipe:0 -frames:v 1 -q:v 2 -f mjpeg pipe:1"
    return subprocess.run(c.split(),input=b"\x12\x00"+o,capture_output=True,check=True,timeout=30).stdout
async def pull(mc,name,sid,n,d,f):
    got,seen=J[sid][1],J[sid][2]
    try:
        key=bytes.fromhex(mc.self_info["public_key"])[:6]
        s=random.randrange(256)
        for a in range(6):
            miss=[i for i in range(n) if i not in got]
            if not miss: break
            idx=miss[:124] if got else []
            if idx: idx+=[idx[(s>>4)%len(idx)]]*((s&15)+1)
            s=(s+1)&255
            q=b"\x72"+sid.to_bytes(4,"big")+bytes([7 if idx else 6])+key+bytes([len(idx)]+idx+[0])
            r=await mc.commands.send_raw_data(q)
            log(f,f"{name} request {a+1}: {len(miss)}/{n} wanted, radio said {r.type}")
            seen[0]=time.monotonic()
            while len(got)<n and time.monotonic()-seen[0]<IDLE_S: await asyncio.sleep(0.25)
        if len(got)<n: return log(f,f"{name} gave up with {len(got)}/{n}")
        img=jpeg(b"".join(got[i] for i in range(n)))
        (Path(d)/f"{name}.txt").write_text("data:image/jpeg;base64,"+base64.b64encode(img).decode())
        log(f,f"{name} SAVED")
    except Exception as e: log(f,f"{name} ERROR {e!r}")
    finally: J.pop(sid,None)
def on_event(ev,mc,d,f):
    kind,pl=str(ev.type),ev.payload if isinstance(ev.payload,dict) else {}
    if "RAW_DATA" in kind:
        r=bytes.fromhex(pl.get("payload",""))
        log(f,f"raw rx {len(r)}B {r[:6].hex()}")
        if len(r)<8 or r[0] not in (0x56,0x57,0x58): return False
        j=J.get(int.from_bytes(r[1:5],"big"))
        if j and r[5]<j[0]:
            j[1][r[5]]=r[6:] if r[0]==0x56 else r[6:-1]
            j[2][0]=time.monotonic()
        return True
    if "CONTACT_MSG_RECV" in kind:
        a=parse_announce(str(pl.get("text") or ""))
        if not a: return False
        name,sid,n=a
        if mc and sid not in J and not (Path(d)/f"{name}.txt").exists():
            J[sid]=(n,{},[0])
            log(f,f"{name} announced, {n} packets")
            t=asyncio.get_running_loop().create_task(pull(mc,name,sid,n,d,f))
            T.add(t); t.add_done_callback(T.discard)
        return True
    return False
def install():
    p=Path("tak_mediamesh.py"); s=p.read_text()
    if "mm_vi1" in s: return print("Already installed.")
    L=s.splitlines(True)
    at=[i for i,l in enumerate(L) if l.strip()=="def on_pkt(ev):"]
    if len(at)!=1: raise SystemExit("on_pkt not found; nothing changed")
    i=at[0]; x=L[i][:L[i].index("def")]+"    "
    L.insert(i+1,f"{x}import mm_vi1\n{x}mc_vi1=getattr(sys.modules.get('__main__'),'meshcore_instance',None)\n{x}if mm_vi1.on_event(ev,mc_vi1,media_dir,log_f): return\n")
    new="".join(L); compile(new,str(p),"exec")
    Path("tak_mediamesh.py.before-vi1").write_text(s); p.write_text(new)
    print("Installed.")
