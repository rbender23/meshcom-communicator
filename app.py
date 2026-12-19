import collections
import configparser
import datetime
import json
import math
import os
import re
import socket
import sqlite3
import sys
import threading
import time
import urllib.parse
import urllib.request
from flask import Flask, jsonify, render_template, request, make_response

# --- KONFIGURATION AUS INI LADEN ---
ini_path = os.path.splitext(os.path.abspath(__file__))[0] + '.ini'
config = configparser.ConfigParser()

if not os.path.exists(ini_path):
    print(f"[Warnung] Konfigurationsdatei '{ini_path}' nicht gefunden. Es werden Standardwerte verwendet.")
    config.read_dict({'Network': {}, 'Radio': {}, 'Pushover': {}, 'Weather': {}, 'Database': {}, 'APRS': {}})
else:
    try:
        config.read(ini_path)
    except Exception as e:
        print(f"[Fehler] Die Datei '{ini_path}' konnte nicht gelesen werden: {e}")
        sys.exit(1)

UDP_BIND_IP = config.get('Network', 'UDP_BIND_IP', fallback="0.0.0.0")
UDP_PORT = config.getint('Network', 'UDP_PORT', fallback=1799)
WEB_PORT = config.getint('Network', 'WEB_PORT', fallback=5000)
NODE_IP = config.get('Network', 'NODE_IP', fallback="192.168.1.100")

MY_CALL = config.get('Radio', 'MY_CALL', fallback="NOCALL")
LOCAL_NODE_CALL = config.get('Radio', 'LOCAL_NODE_CALL', fallback="NOCALL-1")
TARGET_TG = config.get('Radio', 'TARGET_TG', fallback="9999")

raw_ui_tgs = config.get('Radio', 'UI_TGS', fallback=TARGET_TG)
UI_TGS = [t.strip() for t in raw_ui_tgs.split(',') if t.strip()]

PUSHOVER_TOKEN = config.get('Pushover', 'TOKEN', fallback="")
PUSHOVER_USER = config.get('Pushover', 'USER', fallback="")

FOSHK_URL = config.get('Weather', 'FOSHK_URL', fallback="")

raw_db_path = config.get('Database', 'DB_FILE', fallback="~/meshcom-communicator/meshcom.db")
DB_FILE = os.path.expanduser(raw_db_path)

# APRS-IS Konfiguration
APRS_ENABLE = config.getboolean('APRS', 'ENABLE', fallback=False)
APRS_WX_ENABLE = config.getboolean('APRS', 'WX_ENABLE', fallback=False)
APRS_SERVER = config.get('APRS', 'SERVER', fallback="euro.aprs2.net")
APRS_PORT = config.getint('APRS', 'PORT', fallback=14580)
APRS_PASSCODE = config.get('APRS', 'PASSCODE', fallback="-1")
APRS_SYM_OWN = config.get('APRS', 'SYM_OWN', fallback="/I")
APRS_SYM_REMOTE = config.get('APRS', 'SYM_REMOTE', fallback="/#")

# --- ENDE KONFIGURATION ---

# Offizielle EXTUDP-Rangtabelle (PR #1386): Status -> Rang
# -2=Abgelehnt (QRT/QTA NOT SENT), -1=Übergeben (warte auf msgid), 0=Kein Status (eingehend),
# 1=Angenommen (msgid), 2=Relay(0), 3=Gateway/Server(1), 4=Store(4), 5=Aufgegeben(3), 6=Zugestellt(2)
RANK_BY_STATUS = {0: 2, 1: 3, 4: 4, 3: 5, 2: 6}

HW_ID_MAP = {
    1: "TLORA V2", 2: "TLORA V1", 3: "TLORA V2 1.6", 4: "T-BEAM 1.1",
    5: "T-BEAM-1268", 6: "T-BEAM-0.7", 7: "T-ECHO", 8: "T-DECK",
    9: "Wisblock RAK4631", 10: "HELTEC V2", 11: "HELTEC V1", 12: "TBEAM-AXP2101",
    39: "EBYTE E22", 40: "TBEAM SUPREME", 41: "Heltec Tracker",
    42: "Heltec Stick v3", 43: "HELTEC V3", 44: "Heltec E290", 45: "T-BEAM 1.2",
    46: "T-DECK-PLUS", 47: "TBEAM SUPREME L76K GPS", 48: "Ebyte Lora E22 ESP32-S3",
    49: "T-Lora Pager", 50: "T-Deck Pro", 51: "LilyGo T-Beam 1W", 52: "Heltec Wifi Lora 32 v4",
    53: "Lilygo T-ETH-ELite", 54: "Heltec T114", 55: "Lilygo T3 S3 V1.3",
    56: "Lilygo T-Connect Pro", 57: "Heltec Wireless Paper", 61: "T-WATCH S3"
}

app = Flask(__name__)
last_udp_packets = collections.deque(maxlen=30)
aprs_upload_cache = {}
aprs_wx_cache = {}
ref_lock = threading.Lock()
ref_counter = 0


def get_db_connection():
    conn = sqlite3.connect(DB_FILE, timeout=10.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db():
    try:
        os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)
        conn = get_db_connection()
        c = conn.cursor()
        
        c.execute("""CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            src TEXT,
            dst TEXT,
            text TEXT
        )""")
        try: c.execute("ALTER TABLE messages ADD COLUMN ack INTEGER DEFAULT 0")
        except sqlite3.OperationalError: pass
        try: c.execute("ALTER TABLE messages ADD COLUMN ack_id TEXT")
        except sqlite3.OperationalError: pass
        try: c.execute("ALTER TABLE messages ADD COLUMN msg_id TEXT")
        except sqlite3.OperationalError: pass
        try: c.execute("ALTER TABLE messages ADD COLUMN ref TEXT")
        except sqlite3.OperationalError: pass

        c.execute("""CREATE TABLE IF NOT EXISTS beacons (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            enabled INTEGER DEFAULT 1,
            days TEXT NOT NULL,
            send_time TEXT NOT NULL,
            dst TEXT NOT NULL,
            text TEXT NOT NULL,
            last_sent TEXT DEFAULT ''
        )""")

        c.execute("""CREATE TABLE IF NOT EXISTS mheard (
            callsign TEXT PRIMARY KEY,
            path TEXT,
            last_seen TEXT,
            hw TEXT,
            snr REAL,
            rssi REAL,
            distance REAL,
            lat REAL,
            lon REAL,
            alt REAL,
            fw TEXT DEFAULT '-'
        )""")
        
        c.execute("""CREATE TABLE IF NOT EXISTS direct_heard (
            callsign TEXT PRIMARY KEY,
            last_seen TEXT,
            hw TEXT,
            snr REAL,
            rssi REAL,
            distance REAL,
            neighbours INTEGER DEFAULT 0,
            fw TEXT DEFAULT '-'
        )""")

        try: c.execute("ALTER TABLE mheard ADD COLUMN fw TEXT DEFAULT '-'")
        except sqlite3.OperationalError: pass
        try: c.execute("ALTER TABLE direct_heard ADD COLUMN fw TEXT DEFAULT '-'")
        except sqlite3.OperationalError: pass

        c.execute("""CREATE TABLE IF NOT EXISTS links (
            node1 TEXT,
            node2 TEXT,
            last_seen TEXT,
            PRIMARY KEY (node1, node2)
        )""")
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[DB Init Error] {e}")


def generate_ref() -> str:
    global ref_counter
    with ref_lock:
        ref_counter = (ref_counter + 1) % 10000
        return f"mc-{int(time.time()) % 1000000:06d}-{ref_counter:04d}"


def dispatch_message(dst: str, text: str) -> str:
    """Sendet eine Nachricht mit eindeutiger ref per extUDP und legt sie als 'übergeben' (-1) in der DB an."""
    ref_val = generate_ref()
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    payload = {"type": "msg", "dst": dst, "msg": text, "ref": ref_val}
    raw_str = json.dumps(payload, separators=(',', ':'))

    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute(
            "INSERT INTO messages (timestamp, src, dst, text, ack, ref) VALUES (?, ?, ?, ?, -1, ?)",
            (now, LOCAL_NODE_CALL, dst, text, ref_val)
        )
        conn.commit()
    finally:
        if conn: conn.close()

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.sendto(raw_str.encode("utf-8"), (NODE_IP, UDP_PORT))

    last_udp_packets.appendleft({"time": now.split(" ")[1], "ip": f"TX ➔ {NODE_IP}", "raw": raw_str})
    return ref_val


def beacon_scheduler_loop():
    """Prüft alle 20 Sekunden auf fällige Kalender-Beacons und sendet sie automatisch."""
    while True:
        conn = None
        try:
            now = datetime.datetime.now()
            wd = str(now.weekday())  # 0=Mo .. 6=So
            hm = now.strftime("%H:%M")
            today_hm = now.strftime("%Y-%m-%d %H:%M")

            conn = get_db_connection()
            c = conn.cursor()
            c.execute("SELECT id, days, send_time, dst, text, last_sent FROM beacons WHERE enabled = 1")
            rows = c.fetchall()

            for bid, days_str, send_time, dst, text, last_sent in rows:
                day_list = [d.strip() for d in str(days_str).split(",") if d.strip()]
                if wd in day_list and send_time == hm and last_sent != today_hm:
                    try:
                        dispatch_message(dst.strip(), text.strip())
                        c.execute("UPDATE beacons SET last_sent = ? WHERE id = ?", (today_hm, bid))
                        conn.commit()
                        print(f"[Beacon #{bid}] Gesendet an {dst}: {text}")
                    except Exception as send_err:
                        print(f"[Beacon #{bid} Fehler] {send_err}")
        except Exception as e:
            print(f"[Beacon Scheduler Error] {e}")
        finally:
            if conn: conn.close()
        time.sleep(20)


def haversine(lat1, lon1, lat2, lon2):
    if lat1 == 0.0 or lon1 == 0.0 or lat2 == 0.0 or lon2 == 0.0: return -1.0
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c


def get_maidenhead(lat, lon):
    try:
        if lat == 0.0 or lon == 0.0: return "AA00aa"
        lon = float(lon) + 180.0
        lat = float(lat) + 90.0
        chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        loc = chars[int(lon/20)] + chars[int(lat/10)]
        lon = (lon % 20)
        lat = (lat % 10)
        loc += str(int(lon/2)) + str(int(lat/1))
        lon = (lon % 2) * 60
        lat = (lat % 1) * 60
        loc += chars[int(lon/5)].lower() + chars[int(lat/2.5)].lower()
        return loc
    except:
        return "AA00aa"


def resolve_hardware_name(node_data: dict) -> str:
    if isinstance(node_data.get("hw"), str) and node_data["hw"].strip(): return node_data["hw"].strip()
    hw_id = node_data.get("hw_id")
    if hw_id is not None:
        try:
            hid = int(hw_id)
            if hid in HW_ID_MAP: return HW_ID_MAP[hid]
            return f"HW #{hid}"
        except: pass
    return "-"


def extract_firmware(node_data: dict) -> str:
    fw = node_data.get("firmware")
    sub = str(node_data.get("fw_sub", "")).strip()
    if fw is None or fw == "": return "-"
    fw_str = str(fw).strip()
    if "." in fw_str: return f"{fw_str}{sub}"
    try:
        fw_int = int(fw_str)
        if fw_int == 0: return f"0{sub}"
        return f"4.{fw_int}{sub}"
    except ValueError:
        return f"{fw_str}{sub}"


def send_pushover(title: str, msg: str) -> None:
    if not PUSHOVER_TOKEN or not PUSHOVER_USER: return
    url = "https://api.pushover.net/1/messages.json"
    data = urllib.parse.urlencode({"token": PUSHOVER_TOKEN, "user": PUSHOVER_USER, "title": title, "message": msg}).encode("utf-8")
    req = urllib.request.Request(url, data=data)
    try:
        with urllib.request.urlopen(req, timeout=4): pass
    except: pass


def save_link_chain(conn, path_str, now):
    if not path_str or "," not in path_str: return
    nodes = [n.strip() for n in path_str.split(",") if n.strip()]
    if len(nodes) < 2: return
    c = conn.cursor()
    for i in range(len(nodes) - 1):
        n1, n2 = nodes[i], nodes[i + 1]
        if n1 == n2: continue
        pair = sorted([n1, n2])
        c.execute("""INSERT INTO links (node1, node2, last_seen) VALUES (?, ?, ?)
                     ON CONFLICT(node1, node2) DO UPDATE SET last_seen=excluded.last_seen""",
                  (pair[0], pair[1], now))


def clean_meshcom_text(text: str) -> str:
    if not text: return ""
    return re.sub(r"\{\d+\}?$", "", text).strip()


def extract_coordinates(payload: dict):
    lat = payload.get("lat") or payload.get("latitude") or payload.get("LAT")
    lon = payload.get("lon") or payload.get("long") or payload.get("longitude") or payload.get("LON") or payload.get("LONG")
    if (lat is None or lon is None) and isinstance(payload.get("pos"), dict):
        p = payload["pos"]
        lat = p.get("lat") or p.get("latitude")
        lon = p.get("lon") or p.get("long") or p.get("longitude")
    try:
        if lat is not None and lon is not None:
            f_lat = float(lat)
            f_lon = float(lon)
            if str(payload.get("lat_dir", "N")).upper() == "S" and f_lat > 0: f_lat = -f_lat
            if str(payload.get("long_dir", "E")).upper() == "W" and f_lon > 0: f_lon = -f_lon
            if f_lat == 0.0 and f_lon == 0.0: return None, None
            return f_lat, f_lon
        return None, None
    except: return None, None


# --- APRS-IS (UPLOAD) ---
def dec_to_aprs_lat(lat):
    direction = 'N' if lat >= 0 else 'S'
    deg = int(abs(lat))
    min_val = (abs(lat) - deg) * 60
    return f"{deg:02d}{min_val:05.2f}{direction}"

def dec_to_aprs_lon(lon):
    direction = 'E' if lon >= 0 else 'W'
    deg = int(abs(lon))
    min_val = (abs(lon) - deg) * 60
    return f"{deg:03d}{min_val:05.2f}{direction}"

def try_aprs_upload(origin_call, path, lat, lon, is_me):
    if not APRS_ENABLE or lat == 0.0 or lon == 0.0: return
    is_direct = ("," not in path)
    if not is_me and not is_direct: return

    now_ts = time.time()
    last_upload = aprs_upload_cache.get(origin_call, 0)
    if (now_ts - last_upload) < 900: return

    sym_str = APRS_SYM_OWN if is_me else APRS_SYM_REMOTE
    if len(sym_str) < 2: sym_str = "/I" if is_me else "/#"
    
    comment = " MeshCom Communicator Gateway" if is_me else " MeshCom Node"
    
    packet = f"{origin_call}>APRS,TCPIP*:={dec_to_aprs_lat(lat)}{sym_str[0]}{dec_to_aprs_lon(lon)}{sym_str[1]}{comment}\r\n"
    auth = f"user {LOCAL_NODE_CALL} pass {APRS_PASSCODE} vers MeshComComm 1.1\r\n"

    def do_upload():
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(5.0)
                s.connect((APRS_SERVER, APRS_PORT))
                s.sendall(auth.encode('utf-8'))
                s.sendall(packet.encode('utf-8'))
                aprs_upload_cache[origin_call] = now_ts
                
                now_time = datetime.datetime.now().strftime("%H:%M:%S")
                last_udp_packets.appendleft({
                    "time": now_time, "ip": f"APRS ➔ {APRS_SERVER}", "raw": f"Uploaded {origin_call}: {dec_to_aprs_lat(lat)} {dec_to_aprs_lon(lon)}"
                })
        except: pass
    threading.Thread(target=do_upload, daemon=True).start()


# --- APRS-IS (WX LISTENER) ---
def parse_aprs_wx(line, my_lat, my_lon):
    match = re.search(r'(\d{2})(\d{2}\.\d{2})([NS])[\\\/]?(\d{3})(\d{2}\.\d{2})([EW])_(.*)', line)
    if not match: return None
    
    deg_lat, min_lat, dir_lat, deg_lon, min_lon, dir_lon, wx_str = match.groups()
    try:
        lat = float(deg_lat) + float(min_lat) / 60.0
        if dir_lat == 'S': lat = -lat
        lon = float(deg_lon) + float(min_lon) / 60.0
        if dir_lon == 'W': lon = -lon
        
        dist = haversine(my_lat, my_lon, lat, lon)
        if dist < 0: return None
        
        temp_c = None
        temp_m = re.search(r't(\d{3}|-\d{2})', wx_str)
        if temp_m and temp_m.group(1) not in ['...', '   ']:
            temp_c = (float(temp_m.group(1)) - 32) * 5.0 / 9.0
        if temp_c is None: return None
            
        hum = None
        hum_m = re.search(r'h(\d{2})', wx_str)
        if hum_m and hum_m.group(1) != '..':
            hum = int(hum_m.group(1))
            if hum == 0: hum = 100
            
        wind = None
        wind_m = re.match(r'^.{3}/(\d{3})', wx_str)
        if wind_m:
            wind = float(wind_m.group(1)) * 1.60934
            
        press = None
        press_m = re.search(r'b(\d{5})', wx_str)
        if press_m and press_m.group(1) != '.....': press = float(press_m.group(1)) / 10.0
            
        rain = None
        rain_m = re.search(r'p(\d{3})', wx_str) or re.search(r'P(\d{3})', wx_str)
        if rain_m and rain_m.group(1) != '...': rain = float(rain_m.group(1)) * 0.254

        call_match = re.match(r'^([^>]+)>', line)
        call = call_match.group(1) if call_match else "Unbekannt"
        
        return {
            "call": call, "dist": dist, "temp": temp_c, "hum": hum, 
            "wind": wind, "press": press, "rain": rain, "ts": time.time()
        }
    except: return None

def aprs_wx_listener_loop():
    global aprs_wx_cache
    while True:
        if not APRS_WX_ENABLE:
            time.sleep(15)
            continue
            
        my_lat, my_lon = 0.0, 0.0
        try:
            conn = get_db_connection()
            c = conn.cursor()
            c.execute("SELECT lat, lon FROM mheard WHERE callsign = ?", (LOCAL_NODE_CALL,))
            row = c.fetchone()
            conn.close()
            if row and row[0] and row[1]: my_lat, my_lon = row[0], row[1]
        except: pass
            
        if my_lat == 0.0 and my_lon == 0.0:
            time.sleep(30)
            continue

        auth = f"user {LOCAL_NODE_CALL} pass {APRS_PASSCODE} vers MeshComComm 1.1 filter r/{my_lat}/{my_lon}/25 t/w\r\n"
        
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(120.0)
                s.connect((APRS_SERVER, APRS_PORT))
                s.sendall(auth.encode('utf-8'))
                
                f = s.makefile('r', encoding='utf-8', errors='ignore')
                while True:
                    if not APRS_WX_ENABLE: break
                    line = f.readline()
                    if not line: break
                        
                    if ">" in line and "_" in line:
                        parsed = parse_aprs_wx(line.strip(), my_lat, my_lon)
                        if parsed:
                            aprs_wx_cache[parsed["call"]] = parsed
                            
        except socket.timeout: pass
        except Exception as e:
            print(f"[APRS WX Listener] Verbindungsabbruch: {e}")
            
        time.sleep(15)


def upsert_map_node(c, node_data: dict, fallback_call: str, now: str):
    raw_call = node_data.get("call") or node_data.get("callsign") or node_data.get("name") or fallback_call
    if not raw_call or raw_call == "Unbekannt": return

    parts = [p.strip() for p in str(raw_call).split(",") if p.strip()]
    if not parts: return
    origin_call = parts[0]
    path = ("," + ",".join(parts[1:])) if len(parts) > 1 else ""

    hw = resolve_hardware_name(node_data)
    fw = extract_firmware(node_data)
    snr = float(node_data.get("snr") or 0.0)
    rssi = float(node_data.get("rssi") or 0.0)
    dist = float(node_data.get("dist") or node_data.get("distance") or -1.0)
    alt = float(node_data.get("alt") or 0.0)
    lat, lon = extract_coordinates(node_data)

    c.execute("""INSERT INTO mheard (callsign, path, last_seen, hw, snr, rssi, distance, lat, lon, alt, fw)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                 ON CONFLICT(callsign) DO UPDATE SET
                 path=CASE WHEN excluded.path != '' THEN excluded.path ELSE mheard.path END,
                 last_seen=excluded.last_seen,
                 hw=CASE WHEN excluded.hw != '-' THEN excluded.hw ELSE mheard.hw END,
                 snr=CASE WHEN excluded.snr != 0.0 THEN excluded.snr ELSE mheard.snr END,
                 rssi=CASE WHEN excluded.rssi != 0.0 THEN excluded.rssi ELSE mheard.rssi END,
                 distance=CASE WHEN excluded.distance != -1.0 THEN excluded.distance ELSE mheard.distance END,
                 lat=CASE WHEN excluded.lat IS NOT NULL THEN excluded.lat ELSE mheard.lat END,
                 lon=CASE WHEN excluded.lon IS NOT NULL THEN excluded.lon ELSE mheard.lon END,
                 alt=CASE WHEN excluded.alt != 0.0 THEN excluded.alt ELSE mheard.alt END,
                 fw=CASE WHEN excluded.fw != '-' THEN excluded.fw ELSE mheard.fw END""",
              (origin_call, path, now, hw, snr, rssi, dist, lat, lon, alt, fw))

    if lat is not None and lon is not None:
        is_me = (origin_call.upper() == LOCAL_NODE_CALL.upper())
        try_aprs_upload(origin_call, path, lat, lon, is_me)


def upsert_direct_heard(c, node_data: dict, fallback_call: str, now: str):
    raw_call = node_data.get("call") or node_data.get("callsign") or node_data.get("name") or fallback_call
    if not raw_call or raw_call == "Unbekannt": return

    try: rssi = float(node_data.get("rssi") or 0.0)
    except (ValueError, TypeError): return
    if rssi == 0.0: return

    parts = [p.strip() for p in str(raw_call).split(",") if p.strip()]
    if not parts: return
    if parts[-1].upper() == LOCAL_NODE_CALL.upper(): parts.pop()
    if not parts: return

    is_single_hop = (len(parts) == 1)
    direct_call = parts[-1]
    if direct_call.upper() == LOCAL_NODE_CALL.upper(): return

    try: snr = float(node_data.get("snr") or 0.0)
    except: snr = 0.0
    hw = resolve_hardware_name(node_data) if is_single_hop else "-"
    fw = extract_firmware(node_data) if is_single_hop else "-"
    try: dist = float(node_data.get("dist") or -1.0) if is_single_hop else -1.0
    except: dist = -1.0
    try: neighbours = int(node_data.get("nb") or 0)
    except: neighbours = 0

    c.execute("""INSERT INTO direct_heard (callsign, last_seen, hw, snr, rssi, distance, neighbours, fw)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                 ON CONFLICT(callsign) DO UPDATE SET
                 last_seen=excluded.last_seen, hw=CASE WHEN excluded.hw != '-' THEN excluded.hw ELSE direct_heard.hw END,
                 snr=excluded.snr, rssi=excluded.rssi,
                 distance=CASE WHEN excluded.distance != -1.0 THEN excluded.distance ELSE direct_heard.distance END,
                 neighbours=CASE WHEN excluded.neighbours != 0 THEN excluded.neighbours ELSE direct_heard.neighbours END,
                 fw=CASE WHEN excluded.fw != '-' THEN excluded.fw ELSE direct_heard.fw END""",
              (direct_call, now, hw, snr, rssi, dist, neighbours, fw))


def udp_listener():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((UDP_BIND_IP, UDP_PORT))
    print(f"[UDP] Lausche auf Port {UDP_PORT}...")

    while True:
        conn = None
        try:
            data, addr = sock.recvfrom(8192)
            raw = data.decode("utf-8", errors="ignore").strip()
            now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            last_udp_packets.appendleft({"time": now.split(" ")[1], "ip": f"RX ⬅ {addr[0]}", "raw": raw})
            try: payload = json.loads(raw)
            except json.JSONDecodeError: continue

            pkt_type = payload.get("type")

            conn = get_db_connection()
            c = conn.cursor()

            # 1. Quittung der Annahme (msgid) -> ref zuordnen, msg_id eintragen, Rang 1
            if pkt_type == "msgid":
                mid = str(payload.get("msg_id") or "").strip().upper()
                ref_val = str(payload.get("ref") or "").strip()
                dst_val = str(payload.get("dst") or "").strip().upper()
                if mid:
                    updated = False
                    if ref_val:
                        c.execute(
                            "UPDATE messages SET msg_id = ?, ack = MAX(COALESCE(ack, -1), 1) WHERE ref = ?",
                            (mid, ref_val)
                        )
                        updated = (c.rowcount > 0)
                    if not updated and dst_val:
                        c.execute(
                            """SELECT id FROM messages
                               WHERE ack = -1 AND (msg_id IS NULL OR msg_id = '') AND UPPER(dst) = ?
                               ORDER BY id ASC LIMIT 1""",
                            (dst_val,)
                        )
                        row = c.fetchone()
                        if row:
                            c.execute("UPDATE messages SET msg_id = ?, ack = 1 WHERE id = ?", (mid, row[0]))
                    conn.commit()
                continue

            # 2. Neues JSON-ACK-Format (PR #1386) mit strenger Rangregel
            if pkt_type == "ack":
                raw_status = payload.get("status")
                if not isinstance(raw_status, int) or isinstance(raw_status, bool) or raw_status not in RANK_BY_STATUS:
                    print(f"[UDP ACK] Ungültiger oder fehlender status verworfen: {raw}")
                    continue

                ack_msg_id = str(payload.get("msg_id") or "").strip().upper()
                if ack_msg_id:
                    new_rank = RANK_BY_STATUS[raw_status]
                    c.execute(
                        "UPDATE messages SET ack = MAX(COALESCE(ack, 0), ?) WHERE UPPER(msg_id) = ?",
                        (new_rank, ack_msg_id)
                    )
                    conn.commit()
                continue

            src = payload.get("src", payload.get("from", "Unbekannt"))
            dst = str(payload.get("dst", payload.get("to", "")))
            try: pkt_rssi = float(payload.get("rssi") or 0.0)
            except: pkt_rssi = 0.0

            link_path = src
            if pkt_rssi < 0.0:
                parts_upper = [p.strip().upper() for p in src.split(",")]
                if LOCAL_NODE_CALL.upper() not in parts_upper: link_path = f"{src},{LOCAL_NODE_CALL}"

            if "," in link_path: save_link_chain(conn, link_path, now)

            raw_msg = payload.get("msg", payload.get("text", ""))
            if raw_msg and pkt_type != "pos":
                ack_match = re.match(r"^[\w-]+:ack(\d+)$", raw_msg.strip(), re.IGNORECASE)
                if ack_match:
                    ack_id = ack_match.group(1)
                    c.execute("UPDATE messages SET ack = MAX(COALESCE(ack, 0), 6) WHERE ack_id = ?", (ack_id,))
                    conn.commit()
                else:
                    clean_text = clean_meshcom_text(raw_msg)

                    # 3. Überlast-Ablehnung (QRT NOT SENT - ... / QTA NOT SENT - ...) abfangen
                    rej_match = re.match(r"^(?:QRT|QTA)\s+NOT\s+SENT\s*-\s*(.*)$", clean_text, re.IGNORECASE)
                    if rej_match:
                        rej_prefix = rej_match.group(1).strip()
                        c.execute(
                            "SELECT id, text FROM messages WHERE ack = -1 ORDER BY id DESC LIMIT 10"
                        )
                        for row_id, row_text in c.fetchall():
                            if not rej_prefix or row_text.startswith(rej_prefix) or rej_prefix.startswith(row_text[:20]):
                                c.execute("UPDATE messages SET ack = -2 WHERE id = ?", (row_id,))
                                conn.commit()
                                break
                        continue

                    msg_id_match = re.search(r"\{(\d+)\}?$", raw_msg.strip())
                    ack_id_val = msg_id_match.group(1) if msg_id_match else None
                    json_msg_id = str(payload.get("msg_id") or "").strip().upper() or None

                    if clean_text:
                        already_tracked = False
                        if json_msg_id:
                            c.execute("SELECT id FROM messages WHERE UPPER(msg_id) = ? LIMIT 1", (json_msg_id,))
                            existing = c.fetchone()
                            if existing:
                                if ack_id_val:
                                    c.execute("UPDATE messages SET ack_id = ? WHERE id = ?", (ack_id_val, existing[0]))
                                    conn.commit()
                                already_tracked = True

                        if not already_tracked:
                            origin_call = src.split(",")[0].strip().upper()
                            if origin_call == LOCAL_NODE_CALL.upper():
                                c.execute(
                                    """SELECT id FROM messages
                                       WHERE ack = -1 AND UPPER(dst) = ? AND text = ?
                                       ORDER BY id DESC LIMIT 1""",
                                    (dst.upper(), clean_text)
                                )
                                open_row = c.fetchone()
                                if open_row:
                                    c.execute(
                                        "UPDATE messages SET msg_id = COALESCE(msg_id, ?), ack_id = COALESCE(ack_id, ?), ack = MAX(ack, 1) WHERE id = ?",
                                        (json_msg_id, ack_id_val, open_row[0])
                                    )
                                    conn.commit()
                                    already_tracked = True

                        if not already_tracked:
                            c.execute("INSERT INTO messages (timestamp, src, dst, text, ack, ack_id, msg_id) VALUES (?, ?, ?, ?, 0, ?, ?)",
                                      (now, src, dst, clean_text, ack_id_val, json_msg_id))
                            conn.commit()

                            origin_call = src.split(",")[0].strip().upper()
                            is_local_gateway = (origin_call == LOCAL_NODE_CALL.upper() or origin_call == MY_CALL.upper())

                            if not is_local_gateway:
                                should_alert = False
                                alert_title = ""
                                dst_upper = dst.upper()
                                if dst_upper.startswith(MY_CALL.upper()) or dst_upper == LOCAL_NODE_CALL.upper():
                                    should_alert = True
                                    alert_title = f"MeshCom [DM] {src} ➔ {dst}"
                                elif MY_CALL.upper() in clean_text.upper():
                                    should_alert = True
                                    alert_title = f"MeshCom [Erwähnung] von {src} (an {dst})"
                                elif dst in UI_TGS:
                                    should_alert = True
                                    alert_title = f"MeshCom [TG {dst}] von {src}"
                                if should_alert: send_pushover(alert_title, clean_text)

            node_list = payload.get("mh") or payload.get("nodes") or payload.get("mheard") or payload.get("list")
            if isinstance(node_list, list):
                for item in node_list:
                    if isinstance(item, dict):
                        upsert_map_node(c, item, fallback_call="", now=now)
                        upsert_direct_heard(c, item, fallback_call="", now=now)
            else:
                upsert_map_node(c, payload, fallback_call=src, now=now)
                upsert_direct_heard(c, payload, fallback_call=src, now=now)

            conn.commit()
        except Exception as ex:
            print(f"[UDP Loop Exception] {ex}")
        finally:
            if conn: conn.close()


@app.route("/")
def index():
    wx_enabled = bool(FOSHK_URL.strip())
    resp = make_response(render_template("index.html", my_call=MY_CALL, default_tg=TARGET_TG, ui_tgs=UI_TGS, wx_enabled=wx_enabled, aprs_enabled=APRS_ENABLE, aprs_wx_enabled=APRS_WX_ENABLE))
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


@app.route("/api/beacons", methods=["GET"])
def api_get_beacons():
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("SELECT id, enabled, days, send_time, dst, text, last_sent FROM beacons ORDER BY send_time ASC, id ASC")
        rows = [
            {"id": r[0], "enabled": bool(r[1]), "days": r[2], "send_time": r[3], "dst": r[4], "text": r[5], "last_sent": r[6] or "-"}
            for r in c.fetchall()
        ]
        return jsonify({"beacons": rows})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        if conn: conn.close()


@app.route("/api/beacons", methods=["POST"])
def api_add_beacon():
    data = request.json or {}
    days = str(data.get("days", "")).strip()
    send_time = str(data.get("send_time", "")).strip()
    dst = str(data.get("dst", TARGET_TG)).strip()
    text = str(data.get("text", "")).strip()

    if not days or not re.match(r"^\d{2}:\d{2}$", send_time) or not dst or not text:
        return jsonify({"status": "error", "message": "Bitte Wochentage, Uhrzeit (HH:MM), Ziel und Text angeben."}), 400
    if len(text.encode("utf-8")) > 150:
        return jsonify({"status": "error", "message": "Text darf maximal 150 UTF-8-Bytes lang sein."}), 400

    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("INSERT INTO beacons (enabled, days, send_time, dst, text, last_sent) VALUES (1, ?, ?, ?, ?, '')",
                  (days, send_time, dst, text))
        conn.commit()
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        if conn: conn.close()


@app.route("/api/beacons/<int:bid>/toggle", methods=["POST"])
def api_toggle_beacon(bid):
    conn = None
    try:
        conn = get_db_connection()
        conn.execute("UPDATE beacons SET enabled = CASE WHEN enabled = 1 THEN 0 ELSE 1 END WHERE id = ?", (bid,))
        conn.commit()
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        if conn: conn.close()


@app.route("/api/beacons/<int:bid>", methods=["DELETE"])
def api_delete_beacon(bid):
    conn = None
    try:
        conn = get_db_connection()
        conn.execute("DELETE FROM beacons WHERE id = ?", (bid,))
        conn.commit()
        return jsonify({"status": "ok"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        if conn: conn.close()


@app.route("/api/config", methods=["GET"])
def get_config():
    return jsonify({
        "Network": {"UDP_BIND_IP": UDP_BIND_IP, "UDP_PORT": UDP_PORT, "WEB_PORT": WEB_PORT, "NODE_IP": NODE_IP},
        "Radio": {"MY_CALL": MY_CALL, "LOCAL_NODE_CALL": LOCAL_NODE_CALL, "TARGET_TG": TARGET_TG, "UI_TGS": ", ".join(UI_TGS)},
        "Pushover": {"TOKEN": PUSHOVER_TOKEN, "USER": PUSHOVER_USER},
        "Weather": {"FOSHK_URL": FOSHK_URL},
        "Database": {"DB_FILE": raw_db_path},
        "APRS": {
            "ENABLE": str(APRS_ENABLE),
            "WX_ENABLE": str(APRS_WX_ENABLE),
            "SERVER": APRS_SERVER, "PORT": APRS_PORT, "PASSCODE": APRS_PASSCODE,
            "SYM_OWN": APRS_SYM_OWN, "SYM_REMOTE": APRS_SYM_REMOTE
        }
    })


@app.route("/api/config", methods=["POST"])
def save_config():
    global UDP_BIND_IP, UDP_PORT, WEB_PORT, NODE_IP, MY_CALL, LOCAL_NODE_CALL, TARGET_TG, UI_TGS
    global PUSHOVER_TOKEN, PUSHOVER_USER, FOSHK_URL, raw_db_path, DB_FILE
    global APRS_ENABLE, APRS_WX_ENABLE, APRS_SERVER, APRS_PORT, APRS_PASSCODE, APRS_SYM_OWN, APRS_SYM_REMOTE

    data = request.json or {}
    for sec in ['Network', 'Radio', 'Pushover', 'Weather', 'Database', 'APRS']:
        if not config.has_section(sec): config.add_section(sec)

    config.set('Network', 'NODE_IP', str(data.get('NODE_IP', NODE_IP)))
    config.set('Network', 'UDP_BIND_IP', str(data.get('UDP_BIND_IP', UDP_BIND_IP)))
    config.set('Network', 'UDP_PORT', str(data.get('UDP_PORT', UDP_PORT)))
    config.set('Network', 'WEB_PORT', str(data.get('WEB_PORT', WEB_PORT)))
    config.set('Radio', 'MY_CALL', str(data.get('MY_CALL', MY_CALL)))
    config.set('Radio', 'LOCAL_NODE_CALL', str(data.get('LOCAL_NODE_CALL', LOCAL_NODE_CALL)))
    config.set('Radio', 'TARGET_TG', str(data.get('TARGET_TG', TARGET_TG)))
    config.set('Radio', 'UI_TGS', str(data.get('UI_TGS', ", ".join(UI_TGS))))
    config.set('Pushover', 'TOKEN', str(data.get('PUSHOVER_TOKEN', PUSHOVER_TOKEN)))
    config.set('Pushover', 'USER', str(data.get('PUSHOVER_USER', PUSHOVER_USER)))
    config.set('Weather', 'FOSHK_URL', str(data.get('FOSHK_URL', FOSHK_URL)))
    config.set('Database', 'DB_FILE', str(data.get('DB_FILE', raw_db_path)))

    aprs_en_str = str(data.get('APRS_ENABLE', 'False'))
    aprs_wx_str = str(data.get('APRS_WX_ENABLE', 'False'))
    config.set('APRS', 'ENABLE', aprs_en_str)
    config.set('APRS', 'WX_ENABLE', aprs_wx_str)
    config.set('APRS', 'SERVER', str(data.get('APRS_SERVER', APRS_SERVER)))
    config.set('APRS', 'PORT', str(data.get('APRS_PORT', APRS_PORT)))
    config.set('APRS', 'PASSCODE', str(data.get('APRS_PASSCODE', APRS_PASSCODE)))
    config.set('APRS', 'SYM_OWN', str(data.get('APRS_SYM_OWN', APRS_SYM_OWN)))
    config.set('APRS', 'SYM_REMOTE', str(data.get('APRS_SYM_REMOTE', APRS_SYM_REMOTE)))

    try:
        with open(ini_path, 'w') as configfile: config.write(configfile)
    except Exception as e: return jsonify({"status": "error", "message": str(e)}), 500

    NODE_IP = str(data.get('NODE_IP', NODE_IP))
    MY_CALL = str(data.get('MY_CALL', MY_CALL))
    LOCAL_NODE_CALL = str(data.get('LOCAL_NODE_CALL', LOCAL_NODE_CALL))
    TARGET_TG = str(data.get('TARGET_TG', TARGET_TG))
    raw_ui = str(data.get('UI_TGS', ""))
    UI_TGS = [t.strip() for t in raw_ui.split(',') if t.strip()]
    if not UI_TGS: UI_TGS = [TARGET_TG]
    PUSHOVER_TOKEN = str(data.get('PUSHOVER_TOKEN', PUSHOVER_TOKEN))
    PUSHOVER_USER = str(data.get('PUSHOVER_USER', PUSHOVER_USER))
    FOSHK_URL = str(data.get('FOSHK_URL', FOSHK_URL))
    APRS_ENABLE = (aprs_en_str.lower() in ('true', '1', 'yes', 'on'))
    APRS_WX_ENABLE = (aprs_wx_str.lower() in ('true', '1', 'yes', 'on'))
    APRS_SERVER = str(data.get('APRS_SERVER', APRS_SERVER))
    APRS_PORT = int(data.get('APRS_PORT', APRS_PORT))
    APRS_PASSCODE = str(data.get('APRS_PASSCODE', APRS_PASSCODE))
    APRS_SYM_OWN = str(data.get('APRS_SYM_OWN', APRS_SYM_OWN))
    APRS_SYM_REMOTE = str(data.get('APRS_SYM_REMOTE', APRS_SYM_REMOTE))

    return jsonify({"status": "ok"})


@app.route("/api/wx_header", methods=["GET"])
def api_wx_header():
    if not APRS_WX_ENABLE: return jsonify({"status": "disabled"})
        
    now = time.time()
    valid_stations = [v for k, v in aprs_wx_cache.items() if (now - v["ts"]) < 7200]
    
    if not valid_stations: return jsonify({"status": "empty"})
        
    closest = min(valid_stations, key=lambda x: x["dist"])
    
    def f(val, dec=1): return f"{val:.{dec}f}" if val is not None else "k.A."
    
    return jsonify({
        "status": "ok",
        "call": closest["call"], "dist": f(closest["dist"]),
        "temp": f(closest["temp"]), "hum": f(closest["hum"], 0),
        "wind": f(closest["wind"]), "press": f(closest["press"]),
        "rain": f(closest["rain"]), "age_min": int((now - closest["ts"]) / 60)
    })


@app.route("/api/data")
def get_data():
    try: hours = int(request.args.get("hours", 24))
    except (ValueError, TypeError): hours = 24
    conn = None
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("SELECT timestamp, src, dst, text, ack FROM messages ORDER BY id DESC LIMIT 100")
        msgs = [{"time": r[0], "src": r[1], "dst": r[2], "text": r[3], "ack": r[4]} for r in c.fetchall()]
        c.execute("SELECT lat, lon FROM mheard WHERE callsign = ?", (LOCAL_NODE_CALL,))
        loc_row = c.fetchone()
        my_lat, my_lon = (loc_row[0], loc_row[1]) if loc_row and loc_row[0] and loc_row[1] else (0.0, 0.0)

        c.execute("""SELECT d.callsign, d.last_seen, d.hw, d.snr, d.rssi, d.neighbours, m.lat, m.lon, d.fw
                     FROM direct_heard d LEFT JOIN mheard m ON d.callsign = m.callsign ORDER BY d.last_seen DESC LIMIT 30""")
        direct_nodes = []
        for r in c.fetchall():
            call, last, hw, snr, rssi, nb, lat, lon, fw = r
            calc_dist = -1.0
            if my_lat != 0.0 and my_lon != 0.0 and lat and lon and lat != 0.0 and lon != 0.0:
                calc_dist = haversine(my_lat, my_lon, lat, lon)
            c.execute("""SELECT COUNT(DISTINCT CASE WHEN node1 = ? THEN node2 ELSE node1 END) 
                         FROM links WHERE (node1 = ? OR node2 = ?) AND last_seen >= datetime('now', 'localtime', '-24 hours')""", (call, call, call))
            db_nb = c.fetchone()[0]
            final_nb = db_nb if db_nb > 0 else (nb or 0)
            direct_nodes.append({"call": call, "last": last, "hw": hw, "snr": snr, "rssi": rssi, "dist": calc_dist, "neighbours": final_nb, "fw": fw})

        c.execute("""SELECT m.callsign, m.path, MAX(m.last_seen, COALESCE(d.last_seen, '')) as recent_time,
                            m.hw, m.snr, m.rssi, m.distance, m.lat, m.lon, m.alt, m.fw 
                     FROM mheard m LEFT JOIN direct_heard d ON m.callsign = d.callsign
                     WHERE m.last_seen >= datetime('now', 'localtime', ?) OR d.last_seen >= datetime('now', 'localtime', ?)
                     ORDER BY recent_time DESC LIMIT 100""", (f"-{hours} hours", f"-{hours} hours"))
        map_nodes = [{"call": r[0], "path": r[1] or "", "last": r[2], "hw": r[3], "snr": r[4], "rssi": r[5], "dist": r[6], "lat": r[7], "lon": r[8], "alt": r[9], "fw": r[10]} for r in c.fetchall()]

        c.execute("SELECT node1, node2, last_seen FROM links WHERE last_seen >= datetime('now', 'localtime', ?)", (f"-{hours} hours",))
        links = [{"from": r[0], "to": r[1], "last": r[2]} for r in c.fetchall()]
    except Exception as e: return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        if conn: conn.close()

    resp = jsonify({"messages": msgs, "direct_nodes": direct_nodes, "nodes": map_nodes, "links": links, "raw_udp": list(last_udp_packets)})
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


@app.route("/api/clear_heard", methods=["POST"])
def clear_heard():
    conn = None
    try:
        conn = get_db_connection()
        conn.execute("DELETE FROM direct_heard")
        conn.commit()
        return jsonify({"status": "ok"})
    except Exception as e: return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        if conn: conn.close()


@app.route("/api/send", methods=["POST"])
def send_msg():
    data = request.json or {}
    dst = data.get("dst", TARGET_TG).strip()
    text = data.get("text", "").strip()
    if not text: return jsonify({"status": "error", "message": "Text darf nicht leer sein"}), 400
    try:
        dispatch_message(dst, text)
        return jsonify({"status": "ok"})
    except Exception as e: return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/get_wx", methods=["GET"])
def get_wx():
    if not FOSHK_URL: return jsonify({"status": "error", "message": "Keine Wetter-URL konfiguriert."}), 400
    
    def get_val(raw_text, key, decimals=1):
        match = re.search(rf"\b{key}\b[^\d-]*([-\d.]+)", raw_text, re.IGNORECASE)
        if match:
            try: return f"{float(match.group(1)):.{decimals}f}"
            except: pass
        return "k.A."
        
    my_locator = "AA00aa"
    try:
        conn = get_db_connection()
        c = conn.cursor()
        c.execute("SELECT lat, lon FROM mheard WHERE callsign = ?", (LOCAL_NODE_CALL,))
        row = c.fetchone()
        conn.close()
        if row and row[0] and row[1]:
            my_locator = get_maidenhead(row[0], row[1])
    except: pass
        
    try:
        req = urllib.request.Request(FOSHK_URL)
        with urllib.request.urlopen(req, timeout=5) as response:
            raw_text = response.read().decode('utf-8', errors='replace')
        temp = get_val(raw_text, "tempc", 1)
        hum = get_val(raw_text, "humidity", 0)
        wind = get_val(raw_text, "windspeedkmh", 1)
        press = get_val(raw_text, "baromrelhpa", 1)
        gust = get_val(raw_text, "windgustkmh", 1)
        rain_day = get_val(raw_text, "dailyrainmm", 1)
        rain_week = get_val(raw_text, "weeklyrainmm", 1)
        
        wx_text = f"WX {my_locator} 🌡️{temp}°C 💧{hum}% 💨{wind}km/h (Böen {gust}) 📉{press}hPa ☔Tag:{rain_day}mm/Wo:{rain_week}mm"
        
        return jsonify({"status": "ok", "text": wx_text})
    except Exception as e: return jsonify({"status": "error", "message": f"Fehler beim Abruf: {str(e)}"}), 500


if __name__ == "__main__":
    init_db()
    threading.Thread(target=udp_listener, daemon=True).start()
    threading.Thread(target=aprs_wx_listener_loop, daemon=True).start()
    threading.Thread(target=beacon_scheduler_loop, daemon=True).start()
    app.run(host=UDP_BIND_IP, port=WEB_PORT, debug=False)