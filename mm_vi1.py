import asyncio,base64,random,subprocess,time
from pathlib import Path
IDLE_S=14.0
J={}
T=set()
def b36(n):
    s=""
    while True:
        n,r=divmod(n,36); s="0123456789abcdefghijklmnopqrstuvwxyz"[r]+s
        if not n: return s
def parse_announce(t):
    w=t.split()
    if not w: return None
    tag=w[0][:4].upper()
    if tag not in ("VI1:","VE3:"): return None
    p=w[0][4:].split(":")
    try: sid,mode,n,meta=(int(x,36) for x in p[:4])
    except ValueError: return None
    if not 0<n<256 or sid>0xFFFFFFFF: return None
    if tag=="VI1:" and mode!=40: return None
    kind="voice" if tag=="VE3:" else "photo"
    bps={1:1200,2:1600,3:3200,4:1200}.get(mode,1200)
    return p[0],sid,n,kind,bps
def log(f,m):
    with open(f,"a") as h: h.write(f"{int(time.time())} VI1 {m}\n")
def decode_photo(b):
    o=b[2+b[1]:] if b[0]==2 else b[1:]
    c="ffmpeg -v error -f obu -i pipe:0 -frames:v 1 -q:v 2 -f mjpeg pipe:1"
    return subprocess.run(c.split(),input=b"\x12\x00"+o,capture_output=True,check=True,timeout=30).stdout
def decode_voice(b,bps=1200):
    pcm=subprocess.run(["c2dec",str(bps),"-","-"],input=b,capture_output=True,check=True,timeout=30).stdout
    c="ffmpeg -v error -f s16le -ar 8000 -ac 1 -i pipe:0 -c:a libopus -b:a 16k -f ogg pipe:1"
    return subprocess.run(c.split(),input=pcm,capture_output=True,check=True,timeout=30).stdout
def progress(name):
    try:
        j=J.get(int(name,36))
        if j: return {"got":len(j[1]),"total":j[0]}
    except Exception: pass
    return None
async def pull(mc,name,sid,n,d,f,sender="",kind="photo",bps=1200):
    got,seen=J[sid][1],J[sid][2]
    try:
        pk_hex=mc.self_info.get("public_key",""); key=bytes.fromhex(pk_hex)[:6]; s=random.randrange(256)
        for a in range(10):
            miss=[i for i in range(n) if i not in got]
            if not miss: break
            idx=miss[:124] if got else []
            if idx: idx+=[idx[(s>>4)%len(idx)]]*((s&15)+1)
            s=(s+1)&255
            q=b"\x72"+sid.to_bytes(4,"big")+bytes([7 if idx else 6])+key+bytes([len(idx)]+idx+[0])
            r=await mc.commands.send_raw_data(q)
            if sender and a in (1,3,5,7):
                try:
                    spec="a" if not got else ("r"+".".join(b36(x) for x in miss[:24]))
                    await mc.commands.send_msg(sender,f"VR3:{name}:{spec}:{pk_hex[:12]}")
                except Exception: pass
            log(f,f"{name} request {a+1}: {len(miss)}/{n} wanted, radio said {r.type}")
            seen[0]=time.monotonic()
            while len(got)<n and time.monotonic()-seen[0]<IDLE_S: await asyncio.sleep(0.25)
        if len(got)<n: return log(f,f"{name} gave up with {len(got)}/{n}")
        raw=b"".join(got[i] for i in range(n))
        if kind=="voice":
            (Path(d)/f"{name}.txt").write_text("data:audio/ogg;base64,"+base64.b64encode(decode_voice(raw,bps)).decode())
        else:
            (Path(d)/f"{name}.txt").write_text("data:image/jpeg;base64,"+base64.b64encode(decode_photo(raw)).decode())
        log(f,f"{name} SAVED ({kind})")
    except Exception as e: log(f,f"{name} ERROR {e!r}")
    finally: J.pop(sid,None)
def start_manual(mc,name,n,d,f,sender="",kind="photo",bps=1200):
    try: sid=int(name,36)
    except ValueError: return False
    if mc is None or sid in J or (Path(d)/f"{name}.txt").exists(): return False
    J[sid]=(n,{},[0]); t=asyncio.get_running_loop().create_task(pull(mc,name,sid,n,d,f,sender,kind,bps)); T.add(t); t.add_done_callback(T.discard); return True
def on_event(ev,mc,d,f):
    kind,pl=str(ev.type),ev.payload if isinstance(ev.payload,dict) else {}
    if "RAW_DATA" in kind:
        r=bytes.fromhex(pl.get("payload","")); log(f,f"raw rx {len(r)}B {r[:6].hex()}")
        if len(r)<8 or r[0] not in (0x56,0x57,0x58): return False
        j=J.get(int.from_bytes(r[1:5],"big"))
        if j and r[5]<j[0]: j[1][r[5]]=r[6:] if r[0]==0x56 else r[6:-1]; j[2][0]=time.monotonic()
        return True
    if "CONTACT_MSG_RECV" in kind:
        a=parse_announce(str(pl.get("text") or ""))
        if not a: return False
        name,sid,n,mkind,bps=a; sender=str(pl.get("pubkey_prefix") or pl.get("sender") or "")
        if mc and sid not in J and not (Path(d)/f"{name}.txt").exists():
            J[sid]=(n,{},[0]); log(f,f"{name} announced ({mkind}), {n} packets")
            t=asyncio.get_running_loop().create_task(pull(mc,name,sid,n,d,f,sender,mkind,bps)); T.add(t); t.add_done_callback(T.discard)
        return True
    return False
