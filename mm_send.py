import asyncio,base64,random,subprocess,time
from pathlib import Path
J={}
def b36(n):
    s=""
    while True:
        n,r=divmod(n,36); s="0123456789abcdefghijklmnopqrstuvwxyz"[r]+s
        if not n: return s
def log(f,m):
    with open(f,"a") as h: h.write(f"{int(time.time())} VI1 SEND {m}\n")
def encode(img):
    for side,crf in ((384,40),(384,48),(320,48),(320,55),(256,55),(256,63),(192,63),(128,63)):
        vf=f"scale='min({side},iw)':'min({side},ih)':force_original_aspect_ratio=decrease:force_divisible_by=2:out_range=pc:out_color_matrix=bt601,format=yuv420p"
        o=subprocess.run(["ffmpeg","-v","error","-i","pipe:0","-vf",vf,"-frames:v","1","-c:v","libaom-av1","-still-picture","1","-cpu-used","6","-crf",str(crf),"-b:v","0","-color_range","pc","-colorspace","smpte170m","-f","obu","pipe:1"],input=img,capture_output=True,check=True,timeout=120).stdout
        if o[:2]==b"\x12\x00": o=o[2:]
        if len(o)<=2750: break
    p=subprocess.run(["ffmpeg","-v","error","-f","obu","-i","pipe:0","-frames:v","1","-f","image2pipe","-c:v","ppm","pipe:1"],input=b"\x12\x00"+o,capture_output=True,check=True,timeout=60).stdout
    w,h=(int(x) for x in p.split()[1:3])
    return b"\x02\x00"+o,min(600,max(1,round(w*100/h)))
def prepare(data_url,d):
    blob,aspect=encode(base64.b64decode(data_url.split(",",1)[1]))
    sid=random.getrandbits(32); mid=b36(sid); n=(len(blob)+155)//156
    (Path(d)/f"{mid}.vi1").write_bytes(blob)
    return mid,f"VI1:{mid}:14:{b36(n)}:{b36(aspect)} IMAGE"
async def serve(mc,sid,want,salted,route,d,f):
    name=b36(sid)
    try:
        blob=(Path(d)/f"{name}.vi1").read_bytes()
        parts=[blob[i:i+156] for i in range(0,len(blob),156)]
        idx=[i for i in (range(len(parts)) if want is None else want) if i<len(parts)]
        log(f,f"{name} sending {len(idx)}/{len(parts)} packets")
        for i in idx:
            pkt=(b"\x57" if salted else b"\x56")+sid.to_bytes(4,"big")+bytes([i])+parts[i]
            if salted: pkt+=bytes([random.randrange(256)])
            r=await mc.commands.send_raw_data(pkt,route)
            if "ERROR" in str(r.type):
                await asyncio.sleep(2); r=await mc.commands.send_raw_data(pkt,route)
            if "ERROR" in str(r.type): log(f,f"{name} packet {i} refused: {r.payload}")
            await asyncio.sleep(0.5)
        log(f,f"{name} done")
    except Exception as e: log(f,f"{name} ERROR {e!r}")
def start(mc,sid,want,salted,route,d,f):
    if mc is None or not (Path(d)/f"{b36(sid)}.vi1").exists(): return False
    old=J.get(sid)
    if old and not old[0].done():
        if old[1]==want: return True
        old[0].cancel()
    J[sid]=(asyncio.get_running_loop().create_task(serve(mc,sid,want,salted,route,d,f)),want)
    return True
def on_event(ev,mc,d,f):
    kind,pl=str(ev.type),ev.payload if isinstance(ev.payload,dict) else {}
    if "RAW_DATA" in kind:
        r=bytes.fromhex(pl.get("payload",""))
        if len(r)<13 or r[0]!=0x72: return False
        flags,n=r[5],r[12]
        want=sorted(set(r[13:13+n])) if flags&1 else None
        route=b""
        if flags&4 and len(r)>13+n and r[13+n]<64: route=r[14+n:14+n+r[13+n]][::-1]
        return start(mc,int.from_bytes(r[1:5],"big"),want,bool(flags&2),route,d,f)
    if "CONTACT_MSG_RECV" in kind:
        p=str(pl.get("text") or "").strip().split(":")
        if len(p)!=4 or p[0]!="VR3": return False
        try:
            sid=int(p[1],36); want=None
            if p[2]!="a":
                want=[]
                for t in p[2][1:].split("."):
                    e=[int(x,36) for x in t.split("-")]
                    want+=range(e[0],min(e[-1],255)+1)
        except (ValueError,IndexError): return False
        return start(mc,sid,want,False,b"",d,f)
    return False
def install():
    py,js=Path("tak_mediamesh.py"),Path("tak_mediamesh.js")
    s,j=py.read_text(),js.read_text()
    if "mm_send" in s: return print("Already installed.")
    L=s.splitlines(True)
    def find(lines,text):
        at=[i for i,l in enumerate(lines) if text in l]
        if len(at)!=1: raise SystemExit(f"Could not find '{text}'; nothing changed")
        return at[0],lines[at[0]][:len(lines[at[0]])-len(lines[at[0]].lstrip())]
    i,x=find(L,"mc_vi1=getattr(")
    L.insert(i+1,f"{x}import mm_send\n{x}if mm_send.on_event(ev,mc_vi1,media_dir,log_f): return\n")
    i,x=find(L,'(media_dir / f"{mid}.txt").write_text(data_url')
    L.insert(i,f'{x}text = None\n{x}if kind == "photo":\n{x}    import mm_send\n{x}    mid, text = await asyncio.to_thread(mm_send.prepare, data_url, media_dir)\n')
    i,x=find(L,'"ok": True, "id": mid, "kind": kind')
    L[i]=L[i].replace('"ok": True,','"ok": True, "text": text,')
    J_=j.splitlines(True)
    i,x=find(J_,"box.value = type === 'photo'")
    J_.insert(i+1,f"{x}if (res.text) box.value = res.text;\n")
    new="".join(L); compile(new,str(py),"exec")
    Path("tak_mediamesh.py.before-send").write_text(s)
    Path("tak_mediamesh.js.before-send").write_text(j)
    py.write_text(new); js.write_text("".join(J_))
    print("Installed.")
