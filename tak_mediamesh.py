import asyncio, datetime, io, json, socket, struct, time, uuid, zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from aiohttp import web

BASE_DIR = Path("/root/Meshcore-Ollama-bot")
MEDIAMESH_FILE = BASE_DIR / "mediamesh_settings.json"
TAK_STATE_FILE = BASE_DIR / "opentak_state.json"
DEFAULT_MEDIAMESH = {"radio2_enabled": False, "sent_on_radio2": "photos_voice", "preset": "fast_250", "freq_mhz": 911.150, "bw_khz": 250.0, "sf": 7, "cr": 5, "tx_power": 22, "r2_prefix_auto": True, "voice_codec": "codec2_1200", "autoplay_voice_dm": True, "autodownload_media": True, "autodownload_channel": False, "photo_quality": "standard", "sharpen_text_faces": True, "temp_profile": None}
DEFAULT_TAK = {"team_enabled": False, "callsign": "MADHAT-1", "role": "Command / HQ", "color": "#38bdf8", "team_channel": "0", "status": "OK", "share_position": True, "lat": 41.7689, "lon": -72.9634, "local_atak_multicast": True, "multicast_group": "239.2.3.1", "multicast_port": 6969, "tak_server_enabled": False, "tak_server_host": "", "tak_server_port": 8087, "pins": [], "reports": [], "active_alert": None, "external_tak_peers": []}

def _load_json(path, default):
    data = json.loads(json.dumps(default))
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict): data.update(loaded)
        except Exception: pass
    return data

def _save_json(path, data):
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")

def build_cot_xml(uid, callsign, lat, lon, cot_type="a-f-G-U-C", remarks="", stale_sec=300):
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    stale = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=stale_sec)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    cs = (callsign or uid).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    rm = (remarks or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return f'<?xml version="1.0" encoding="UTF-8"?><event version="2.0" uid="{uid}" type="{cot_type}" time="{now}" start="{now}" stale="{stale}" how="m-g"><point lat="{lat:.6f}" lon="{lon:.6f}" hae="0.0" ce="15.0" le="15.0"/><detail><contact callsign="{cs}"/><remarks>{rm}</remarks></detail></event>'

def broadcast_tak_snapshot(app_state):
    tak = _load_json(TAK_STATE_FILE, DEFAULT_TAK)
    if not tak.get("local_atak_multicast") and not tak.get("tak_server_enabled"): return 0
    pkts = []
    if tak.get("team_enabled") and tak.get("share_position"):
        pkts.append(build_cot_xml("MESHCORE-SELF-" + tak.get("callsign", "MADHAT"), tak.get("callsign", "MADHAT-1"), float(tak.get("lat", 41.7689)), float(tak.get("lon", -72.9634)), "a-f-G-U-C", f"Role: {tak.get('role')} | Status: {tak.get('status')}"))
    for peer in (app_state.get("contacts") or []):
        try:
            lat, lon = float(peer.get("latitude") or peer.get("adv_lat") or 0), float(peer.get("longitude") or peer.get("adv_lon") or 0)
            if lat or lon: pkts.append(build_cot_xml("MESHCORE-NODE-" + str(peer.get("public_key") or peer.get("id") or peer.get("name")), str(peer.get("name") or "Node"), lat, lon, "a-f-G-E-S", "MeshCore Node"))
        except Exception: continue
    for p in tak.get("pins", []):
        try:
            ct = "a-h-G" if p.get("kind") == "Hazard" else ("a-f-G-U-C-V-M" if p.get("kind") == "Medical" else "b-m-p-s-p-i")
            pkts.append(build_cot_xml("MESHCORE-PIN-" + str(p.get("id")), str(p.get("label") or "Pin"), float(p.get("lat")), float(p.get("lon")), ct, f"[{p.get('kind')}] {p.get('note', '')}", 3600))
        except Exception: continue
    al = tak.get("active_alert")
    if al:
        pkts.append(build_cot_xml("MESHCORE-ALERT-" + str(al.get("id", "1")), f"ALERT: {al.get('type')} ({tak.get('callsign')})", float(al.get("lat", 41.7689)), float(al.get("lon", -72.9634)), "b-a-o-tbl", "Emergency Alert", 900))
    for pkt in pkts:
        if tak.get("local_atak_multicast"):
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
                s.sendto(pkt.encode("utf-8"), (tak.get("multicast_group", "239.2.3.1"), int(tak.get("multicast_port", 6969))))
                s.close()
            except Exception: pass
        if tak.get("tak_server_enabled") and tak.get("tak_server_host"):
            try:
                with socket.create_connection((tak.get("tak_server_host"), int(tak.get("tak_server_port", 8087))), timeout=2.5) as s: s.sendall(pkt.encode("utf-8"))
            except Exception: pass
    return len(pkts)

async def tak_background_loop(app: web.Application):
    app_state = app.get("app_state", {})
    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("", 6969))
        mreq = struct.pack("4sl", socket.inet_aton("239.2.3.1"), socket.INADDR_ANY)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        sock.setblocking(False)
    except Exception:
        if sock: sock.close()
        sock = None
    last_tx = 0.0
    while True:
        try:
            now = time.time()
            if now - last_tx >= 20.0:
                broadcast_tak_snapshot(app_state)
                last_tx = now
            if sock:
                try:
                    raw, addr = sock.recvfrom(8192)
                    txt = raw.decode("utf-8", errors="ignore")
                    if "<event" in txt and "MESHCORE-" not in txt:
                        root = ET.fromstring(txt)
                        uid = root.attrib.get("uid", addr[0])
                        pt, ct = root.find("point"), root.find("detail/contact")
                        if pt is not None:
                            tak = _load_json(TAK_STATE_FILE, DEFAULT_TAK)
                            peers = [p for p in tak.get("external_tak_peers", []) if p.get("uid") != uid and now - p.get("ts", 0) < 600]
                            peers.append({"uid": uid, "callsign": ct.attrib.get("callsign", uid) if ct is not None else uid, "lat": float(pt.attrib.get("lat", 0)), "lon": float(pt.attrib.get("lon", 0)), "ts": now})
                            tak["external_tak_peers"] = peers[-50:]
                            _save_json(TAK_STATE_FILE, tak)
                except Exception: pass
        except asyncio.CancelledError: break
        except Exception: pass
        await asyncio.sleep(1.0)
    if sock: sock.close()

def register_tak_mediamesh_routes(app: web.Application, app_state: dict):
    app["app_state"] = app_state
    async def get_mm(r):
        cfg = _load_json(MEDIAMESH_FILE, DEFAULT_MEDIAMESH)
        if cfg.get("temp_profile") and cfg["temp_profile"].get("expires_at", 0) <= time.time():
            cfg["temp_profile"] = None
            _save_json(MEDIAMESH_FILE, cfg)
        return web.json_response(cfg)
    async def post_mm(r):
        body = await r.json()
        cfg = _load_json(MEDIAMESH_FILE, DEFAULT_MEDIAMESH)
        for k in DEFAULT_MEDIAMESH:
            if k in body: cfg[k] = body[k]
        _save_json(MEDIAMESH_FILE, cfg)
        mc = _get_mc()
        if mc is not None and app_state.get("is_connected"):
            try:
                cmd = f"radio2 {cfg.get('freq_mhz', 911.150)},{cfg.get('bw_khz', 250.0)},{cfg.get('sf', 7)},{cfg.get('cr', 5)},rxtx,auto" if cfg.get("radio2_enabled") else "radio2 off"
                await asyncio.wait_for(mc.commands.run_cli_command(cmd), timeout=5.0)
            except Exception:
                pass
        return web.json_response({"ok": True, "config": cfg})
    async def post_mm_temp(r):
        body = await r.json()
        cfg = _load_json(MEDIAMESH_FILE, DEFAULT_MEDIAMESH)
        mins = int(body.get("minutes", 0))
        cfg["temp_profile"] = None if mins <= 0 else {"freq_mhz": float(body.get("freq_mhz", 911.150)), "bw_khz": float(body.get("bw_khz", 250.0)), "sf": int(body.get("sf", 7)), "cr": int(body.get("cr", 5)), "expires_at": time.time() + mins * 60}
        _save_json(MEDIAMESH_FILE, cfg)
        return web.json_response({"ok": True, "config": cfg})
    def _get_mc():
        import sys
        m = sys.modules.get("__main__")
        return getattr(m, "meshcore_instance", None)

    async def post_mm_cmd(r):
        cmd = str((await r.json()).get("cmd", "")).strip()
        if not cmd:
            return web.json_response({"output": "Empty command"})
        mc = _get_mc()
        if mc is None or not app_state.get("is_connected"):
            return web.json_response({"output": "Radio not connected"}, status=503)
        try:
            ev = await asyncio.wait_for(mc.commands.run_cli_command(cmd), timeout=6.0)
            pl = ev.payload if isinstance(ev.payload, dict) else {}
            txt = str(pl.get("text") or pl.get("error") or getattr(ev, "type", "OK"))
            return web.json_response({"ok": True, "output": txt})
        except Exception as e:
            return web.json_response({"ok": False, "output": f"CLI error: {e}"}, status=500)
    async def get_tak(r): return web.json_response(_load_json(TAK_STATE_FILE, DEFAULT_TAK))
    async def post_tak(r):
        body = await r.json()
        tak = _load_json(TAK_STATE_FILE, DEFAULT_TAK)
        for k in DEFAULT_TAK:
            if k in body: tak[k] = body[k]
        _save_json(TAK_STATE_FILE, tak)
        return web.json_response({"ok": True, "tak": tak, "cot_sent": broadcast_tak_snapshot(app_state)})
    async def post_pin(r):
        body = await r.json()
        tak = _load_json(TAK_STATE_FILE, DEFAULT_TAK)
        if body.get("action") == "delete": tak["pins"] = [p for p in tak.get("pins", []) if str(p.get("id")) != str(body.get("id", ""))]
        else: tak.setdefault("pins", []).insert(0, {"id": str(uuid.uuid4())[:8], "kind": body.get("kind", "Point"), "label": body.get("label", "Pin"), "note": body.get("note", ""), "lat": float(body.get("lat", tak.get("lat", 41.7689))), "lon": float(body.get("lon", tak.get("lon", -72.9634))), "author": tak.get("callsign", "MADHAT-1"), "ts": int(time.time())})
        _save_json(TAK_STATE_FILE, tak); broadcast_tak_snapshot(app_state)
        return web.json_response({"ok": True, "tak": tak})
    async def post_rep(r):
        body = await r.json()
        tak = _load_json(TAK_STATE_FILE, DEFAULT_TAK)
        tak.setdefault("reports", []).insert(0, {"id": str(uuid.uuid4())[:8], "form": body.get("form", "Report"), "level": body.get("level", "Observed"), "summary": body.get("summary", ""), "lat": float(body.get("lat", tak.get("lat", 41.7689))), "lon": float(body.get("lon", tak.get("lon", -72.9634))), "author": tak.get("callsign", "MADHAT-1"), "ts": int(time.time())})
        _save_json(TAK_STATE_FILE, tak); broadcast_tak_snapshot(app_state)
        return web.json_response({"ok": True, "tak": tak})
    async def post_al(r):
        body = await r.json()
        tak = _load_json(TAK_STATE_FILE, DEFAULT_TAK)
        tak["active_alert"] = None if body.get("cancel") else {"id": str(uuid.uuid4())[:8], "type": body.get("type", "SOS / 911"), "lat": float(body.get("lat", tak.get("lat", 41.7689))), "lon": float(body.get("lon", tak.get("lon", -72.9634))), "author": tak.get("callsign", "MADHAT-1"), "ts": int(time.time())}
        _save_json(TAK_STATE_FILE, tak); broadcast_tak_snapshot(app_state)
        return web.json_response({"ok": True, "tak": tak})
    async def exp_tak(r):
        tak = _load_json(TAK_STATE_FILE, DEFAULT_TAK)
        if r.query.get("format") == "gpx":
            wpts = [f'<wpt lat="{p["lat"]}" lon="{p["lon"]}"><name>{p["label"]}</name></wpt>' for p in tak.get("pins", [])]
            return web.Response(body=('<?xml version="1.0"?><gpx version="1.1">' + "".join(wpts) + "</gpx>").encode(), content_type="application/gpx+xml")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            items = []
            for p in tak.get("pins", []):
                uid = f"PIN-{p['id']}"
                zf.writestr(f"{uid}/{uid}.cot", build_cot_xml(uid, p["label"], float(p["lat"]), float(p["lon"]), "b-m-p-s-p-i", p.get("note", ""), 86400))
                items.append(f'<Content ignore="false" zipEntry="{uid}/{uid}.cot"/>')
            zf.writestr("MANIFEST/manifest.xml", f'<MissionPackageManifest version="2"><Contents>{"".join(items)}</Contents></MissionPackageManifest>')
        return web.Response(body=buf.getvalue(), content_type="application/zip")
    for p, fn in [("/api/mediamesh", get_mm), ("/api/opentak", get_tak), ("/api/opentak/export", exp_tak)]: app.router.add_get(p, fn)
    for p, fn in [("/api/mediamesh", post_mm), ("/api/mediamesh/temp", post_mm_temp), ("/api/mediamesh/cmd", post_mm_cmd)]: app.router.add_post(p, fn)
    for p, fn in [("/api/opentak", post_tak), ("/api/opentak/pin", post_pin), ("/api/opentak/report", post_rep), ("/api/opentak/alert", post_al)]: app.router.add_post(p, fn)
    async def _mm_rx_watcher(state):
        import base64, sys
        from meshcore.events import EventType
        attached = None
        bufs = {}
        log_f = BASE_DIR / "mediamesh_rx.log"
        media_dir = BASE_DIR / "mediamesh_cache"
        media_dir.mkdir(exist_ok=True)
        def on_pkt(ev):
            import mm_vi1
            mc_vi1=getattr(sys.modules.get('__main__'),'meshcore_instance',None)
            import mm_voice
            if mm_voice.on_event(ev,mc_vi1,media_dir,log_f): return
            import mm_send
            if mm_send.on_event(ev,mc_vi1,media_dir,log_f): return
            if mm_vi1.on_event(ev,mc_vi1,media_dir,log_f): return
            ev_name = str(getattr(ev, 'type', ''))
            if "RX_LOG_DATA" in ev_name:
                return
            pl = ev.payload if isinstance(ev.payload, dict) else {"raw": str(ev.payload)}
            try:
                with log_f.open("a", encoding="utf-8") as f:
                    f.write(f"{int(time.time())} {ev_name} {json.dumps(pl, default=str)}\n")
            except Exception:
                pass
            txt = str(pl.get("text") or "").strip()
            if txt.upper().startswith(("VI1:", "VE3:", "VM1:")):
                parts = txt.split(":")
                mid = parts[1].strip() if len(parts) > 1 else ""
                total_chunks = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
                kind_code = parts[3].strip().lower() if len(parts) > 3 else "i"
                if mid:
                    bufs["active_id"] = mid
                    bufs[f"meta_{mid}"] = {"total": total_chunks, "kind": kind_code, "chunks": {}}
                    cfg = _load_json(MEDIAMESH_FILE, DEFAULT_MEDIAMESH)
                    if cfg.get("autodownload_media", True) and cfg.get("radio2_enabled"):
                        mc_now = getattr(sys.modules.get("__main__"), "meshcore_instance", None)
                        if mc_now is not None:
                            async def _do_pull(_mc=mc_now, _m=mid):
                                try:
                                    mid_int = int(_m, 36) & 0xFFFFFFFF
                                    tot = max(1, min(32, int(bufs.get(f"meta_{_m}", {}).get("total") or 14)))
                                    mask = (1 << tot) - 1
                                    for m_val in (mask, 0):
                                        pkt = b"\x04" + mid_int.to_bytes(4, "big") + m_val.to_bytes(4, "big")
                                        res = await asyncio.wait_for(_mc.commands.send_control_data(0x82, pkt), timeout=4.0)
                                        with log_f.open("a", encoding="utf-8") as f:
                                            f.write(f"{int(time.time())} CTRL_PULL {_m} mask={hex(m_val)} {getattr(res,'type','')}\n")
                                        await asyncio.sleep(2.0)
                                        if len(bufs.get(f"meta_{_m}", {}).get("chunks", {})) >= tot:
                                            break
                                except Exception as _pe:
                                    with log_f.open("a", encoding="utf-8") as f:
                                        f.write(f"{int(time.time())} CTRL_PULL_ERR {_m} {_pe}\n")
                            asyncio.create_task(_do_pull())
                return
            if "CONTROL_DATA" in ev_name:
                raw_obj = pl.get("payload")
                try:
                    import ast
                    if isinstance(raw_obj, (bytes, bytearray)):
                        raw_b = bytes(raw_obj)
                    else:
                        raw_s = str(raw_obj or "")
                        raw_b = ast.literal_eval(raw_s) if raw_s.startswith(("b'", 'b"')) else bytes.fromhex(raw_s)
                    with log_f.open("a", encoding="utf-8") as f:
                        f.write(f"{int(time.time())} CTRL_HEX len={len(raw_b)} hex={raw_b.hex()}\n")
                    if len(raw_b) > 6 and raw_b[0] == 0x92:
                        c_idx = raw_b[1] & 0x3F
                        id_be = int.from_bytes(raw_b[2:6], "big")
                        id_le = int.from_bytes(raw_b[2:6], "little")
                        chunk_data = raw_b[6:]
                        target_mid = bufs.get("active_id")
                        for k_id, meta in list(bufs.items()):
                            if k_id.startswith("meta_"):
                                cand = k_id[5:]
                                if (int(cand, 36) & 0xFFFFFFFF) in (id_be, id_le):
                                    target_mid = cand
                                    break
                        if target_mid and f"meta_{target_mid}" in bufs:
                            meta = bufs[f"meta_{target_mid}"]
                            meta["chunks"][c_idx] = chunk_data
                            if meta["total"] > 0 and len(meta["chunks"]) >= meta["total"]:
                                blob = b"".join(meta["chunks"][i] for i in sorted(meta["chunks"]))
                                mime = "audio/ogg" if meta["kind"] == "v" else ("image/webp" if blob.startswith(b"RIFF") else "image/jpeg")
                                b64 = f"data:{mime};base64," + base64.b64encode(blob).decode("ascii")
                                (media_dir / f"{target_mid}.txt").write_text(b64, encoding="utf-8")
                                with log_f.open("a", encoding="utf-8") as f:
                                    f.write(f"{int(time.time())} ASSEMBLED {target_mid} {len(blob)} bytes ({mime})\n")
                except Exception as _ce:
                    with log_f.open("a", encoding="utf-8") as f:
                        f.write(f"{int(time.time())} CHUNK_ERR {_ce}\n")
                return
            hx = str(pl.get("payload") or pl.get("data") or pl.get("raw_hex") or "")
            if not hx: return
            try:
                raw = bytes.fromhex(hx)
                if b"\xff\xd8" in raw:
                    bufs["last_jpg"] = bytearray(raw[raw.index(b"\xff\xd8"):])
                elif "last_jpg" in bufs:
                    bufs["last_jpg"].extend(raw)
                if "last_jpg" in bufs and b"\xff\xd9" in bufs["last_jpg"]:
                    end = bufs["last_jpg"].index(b"\xff\xd9") + 2
                    jpg = bytes(bufs.pop("last_jpg")[:end])
                    b64 = "data:image/jpeg;base64," + base64.b64encode(jpg).decode("ascii")
                    mid = bufs.get("active_id") or str(uuid.uuid4())[:8]
                    (media_dir / f"{mid}.txt").write_text(b64, encoding="utf-8")
            except Exception:
                pass
        while True:
            mc = getattr(sys.modules.get("__main__"), "meshcore_instance", None)
            if mc is not None and mc is not attached and state.get("is_connected"):
                attached = mc
                if hasattr(mc, "reader") and hasattr(mc.reader, "handle_rx") and not getattr(mc.reader, "_mm_hooked", False):
                    _orig_rx = mc.reader.handle_rx
                    async def _hooked_rx(data, _o=_orig_rx):
                        try:
                            if data and data[0] not in (0x88,):  # skip noisy RX_LOG_DATA
                                known = {0,1,2,3,4,5,6,7,8,9,10,11,12,13,16,17,18,20,21,23,24,25,26,0x80,0x81,0x82,0x83,0x84,0x85,0x86,0x87,0x88,0x89,0x8a,0x8b,0x8c,0x8d,0x8e,0x8f,0x90,0x91}
                                if data[0] not in known:
                                    with log_f.open("a", encoding="utf-8") as f:
                                        f.write(f"{int(time.time())} RAW_SERIAL_UNK op={hex(data[0])} len={len(data)} hex={bytes(data).hex()}\n")
                        except Exception:
                            pass
                        return await _o(data)
                    mc.reader.handle_rx = _hooked_rx
                    mc.reader._mm_hooked = True
                for ev_name in ("CONTACT_MSG_RECV", "RAW_DATA", "CHANNEL_DATA_RECV", "BINARY_RESPONSE", "CONTROL_DATA", "LOG_DATA"):
                    if hasattr(EventType, ev_name):
                        mc.subscribe(getattr(EventType, ev_name), on_pkt)
            await asyncio.sleep(2.0)

    async def _bg(a):
        a["tak_bg_task"]=asyncio.create_task(tak_background_loop(a))
        asyncio.create_task(_mm_rx_watcher(app_state))
    app.on_startup.append(_bg)
    app.router.add_get("/tak-mediamesh.js", lambda r: web.FileResponse(BASE_DIR / "tak_mediamesh.js"))
    async def post_mm_media(r):
        body = await r.json()
        media_dir = BASE_DIR / "mediamesh_cache"
        media_dir.mkdir(exist_ok=True)
        import secrets; n = secrets.randbelow(36**6 - 36**5) + 36**5; chars = "0123456789abcdefghijklmnopqrstuvwxyz"; mid = ""; _x = n
        while _x: _x, _r = divmod(_x, 36); mid = chars[_r] + mid
        kind = body.get("kind", "photo")
        data_url = str(body.get("data_url", ""))
        text = None
        stats = {}
        if kind == "photo":
            import mm_send
            q = body.get("quality") or _load_json(MEDIAMESH_FILE, DEFAULT_MEDIAMESH).get("photo_quality", "standard")
            mid, text, stats = await asyncio.to_thread(mm_send.prepare, data_url, media_dir, q, bool(body.get("sharpen", True)), str(body.get("caption") or ""))
            if body.get("preview_only"):
                try: (media_dir / f"{mid}.vi1").unlink(missing_ok=True)
                except Exception: pass
                return web.json_response({"ok": True, "stats": stats})
        else:
            import mm_send
            _mcfg = _load_json(MEDIAMESH_FILE, DEFAULT_MEDIAMESH); mid, text = await asyncio.to_thread(mm_send.prepare_voice, data_url, media_dir, _mcfg.get('codec2_bps', 1200), _mcfg.get('voice_codec', 'codec2_1200'))
        (media_dir / f"{mid}.txt").write_text(data_url, encoding="utf-8")
        return web.json_response({"ok": True, "text": text, "id": mid, "kind": kind, "bytes": stats.get("bytes", len(data_url)), "stats": stats})
    async def get_mm_media(r):
        mid = r.match_info.get("mid", "")
        f = BASE_DIR / "mediamesh_cache" / f"{mid}.txt"
        if f.exists(): return web.json_response({"ok": True, "id": mid, "data_url": f.read_text(encoding="utf-8")})
        try:
            import mm_vi1
            prog = mm_vi1.progress(mid)
            if prog: return web.json_response({"ok": False, "id": mid, "progress": prog})
        except Exception: pass
        return web.json_response({"error": "Not found"}, status=404)
    async def pull_mm_media(r):
        mid = r.match_info.get("mid", ""); body = await r.json() if r.can_read_body else {}
        import mm_vi1
        started = mm_vi1.start_manual(_get_mc(), mid, int(body.get("total") or 17), BASE_DIR / "mediamesh_cache", BASE_DIR / "mediamesh_rx.log", "", str(body.get("kind") or "photo"), int(body.get("bps") or 1200))
        return web.json_response({"ok": True, "started": started, "progress": mm_vi1.progress(mid)})
    app.router.add_post("/api/mediamesh/pull/{mid}", pull_mm_media)
    app.router.add_post("/api/mediamesh/send", post_mm_media)
    async def probe_mm_media(r):
        mid = r.match_info.get("mid", "1qctbyf")
        mc_now = _get_mc()
        if mc_now is None:
            return web.json_response({"error": "Not connected"}, status=503)
        mid_int = int(mid, 36) & 0xFFFFFFFF
        log_f = BASE_DIR / "mediamesh_rx.log"
        for payload in (
            f"VP1:{mid}:0".encode(),
            f"VR1:{mid}:0".encode(),
            f"VQ1:{mid}:0".encode(),
            f"VG1:{mid}:0".encode(),
            f"PULL:{mid}".encode(),
            b"\x01" + mid_int.to_bytes(4, "big"),
        ):
            with log_f.open("a", encoding="utf-8") as f:
                f.write(f"{int(time.time())} RAW_PROBE_TX hex={payload.hex()} ascii={payload!r}\n")
            await mc_now.commands.send_raw_data(payload)
            await asyncio.sleep(1.2)
        return web.json_response({"ok": True, "probed": mid})
    app.router.add_post("/api/mediamesh/probe/{mid}", probe_mm_media)
    app.router.add_get("/api/mediamesh/media/{mid}", get_mm_media)
