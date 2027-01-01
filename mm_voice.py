import asyncio,base64,io,random,subprocess,time,wave
from pathlib import Path
import mm_vi1
RATES={0:"700C",1:"1200",2:"2400",3:"1300",4:"1400",5:"1600",6:"3200"}
T=set()
def parse(t):
    w=t.split()
    if not w or w[0][:4] not in ("VE3:","VM1:"): return None
    p=w[0][4:].split(":")
    try: sid,mode,n,sec=(int(x,36) for x in p)
    except ValueError: return None
    if w[0][:4]=="VM1:":
        sec=max(1,sec); sid^=0xC2C20000|sec; mode=1; n=(sec*150+155)//156
    if mode not in RATES or not 0<n<256 or not 0<=sid<=0xFFFFFFFF: return None
    return p[0],sid,n,RATES[mode]
def wav(data,rate):
    pcm=subprocess.run(["c2dec",rate,"-","-"],input=data,capture_output=True,check=True,timeout=60).stdout
    out=io.BytesIO()
    with wave.open(out,"wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000); w.writeframes(pcm)
    return out.getvalue()
async def pull(mc,name,sid,n,rate,d,f):
    got,seen=mm_vi1.J[sid][1],mm_vi1.J[sid][2]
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
            mm_vi1.log(f,f"VOICE {name} request {a+1}: {len(miss)}/{n} wanted, radio said {r.type}")
            seen[0]=time.monotonic()
            while len(got)<n and time.monotonic()-seen[0]<mm_vi1.IDLE_S: await asyncio.sleep(0.25)
        if len(got)<n: return mm_vi1.log(f,f"VOICE {name} gave up with {len(got)}/{n}")
        clip=wav(b"".join(got[i] for i in range(n)),rate)
        (Path(d)/f"{name}.txt").write_text("data:audio/wav;base64,"+base64.b64encode(clip).decode())
        mm_vi1.log(f,f"VOICE {name} SAVED")
    except Exception as e: mm_vi1.log(f,f"VOICE {name} ERROR {e!r}")
    finally: mm_vi1.J.pop(sid,None)
def on_event(ev,mc,d,f):
    if "CONTACT_MSG_RECV" not in str(ev.type): return False
    a=parse(str(ev.payload.get("text") or ""))
    if not a: return False
    name,sid,n,rate=a
    if mc and sid not in mm_vi1.J and not (Path(d)/f"{name}.txt").exists():
        mm_vi1.J[sid]=(n,{},[0])
        t=asyncio.get_running_loop().create_task(pull(mc,name,sid,n,rate,d,f))
        T.add(t); t.add_done_callback(T.discard)
    return True
def install():
    p=Path("tak_mediamesh.py"); s=p.read_text()
    if "mm_voice" in s: return print("Already installed.")
    L=s.splitlines(True)
    at=[i for i,l in enumerate(L) if "mc_vi1=getattr(" in l]
    if len(at)!=1: raise SystemExit("Photo receiver hook not found; nothing changed")
    i=at[0]; x=L[i][:L[i].index("mc_vi1")]
    L.insert(i+1,f"{x}import mm_voice\n{x}if mm_voice.on_event(ev,mc_vi1,media_dir,log_f): return\n")
    new="".join(L); compile(new,str(p),"exec")
    Path("tak_mediamesh.py.before-voice").write_text(s); p.write_text(new)
    print("Installed.")
