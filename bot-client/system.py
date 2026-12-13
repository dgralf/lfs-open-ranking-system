#!/usr/bin/env python3
# bot/system.py - Sistema ELO para LFS - v8.0.0 FINAL GOSSIP FIX

import argparse
import sys
import hashlib
from datetime import datetime
import json
import logging
import logging.handlers
import re
import threading
import time
import os
import struct
import socket
import random
import urllib.request
import urllib.error
import mysql.connector
from collections import Counter
from cachetools import TTLCache
from typing import Dict, Any, Optional, List
import string
import math
import traceback
from cryptography.hazmat.primitives.asymmetric import ed25519

# --- NEW: show_records ---
def show_records(ucid: int, page: int = 1):
    conn = get_db_connection()
    if not conn: return
    try:
        with conn.cursor(dictionary=True) as c:
            c.execute("SELECT COUNT(*) as count FROM track_records")
            total = c.fetchone()['count']
            limit = 10
            total_pages = math.ceil(total / limit) if total > 0 else 1
            offset = (page - 1) * limit
            
            c.execute("SELECT track, car, uname, lap_time FROM track_records ORDER BY track ASC, car ASC LIMIT %s OFFSET %s", (limit, offset))
            rows = c.fetchall()
            
            if not rows and page == 1:
                return send_message(get_msg('err_no_data', ucid), ucid)
                
            headers = [get_msg('header_track', ucid), get_msg('header_car', ucid), get_msg('header_pilot', ucid), get_msg('header_time', ucid)]
            data = [[r['track'], r['car'], r['uname'], format_lap_time(r['lap_time'])] for r in rows]
            
            PAGE_STATE[ucid] = {'cmd': '!sr', 'page': page, 'total_pages': total_pages}
            display_table_with_menu(ucid, get_msg('top_wr_title', ucid), headers, data, "!sr", page, total_pages)
    finally:
        conn.close()

# --- Logging Configuration ---
log_formatter = logging.Formatter('%(asctime)s - %(levelname)s - [%(threadName)s] - %(message)s')
log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs')
os.makedirs(log_dir, exist_ok=True)
log_path = os.path.join(log_dir, 'system.log')
log_handler = logging.handlers.RotatingFileHandler(log_path, maxBytes=2 * 1024 * 1024, backupCount=5, encoding='utf-8')
log_handler.setFormatter(log_formatter)
console_handler = logging.StreamHandler()
console_handler.setFormatter(log_formatter)
logging.basicConfig(level=logging.INFO, handlers=[log_handler, console_handler])

# --- Global Data Structure ---
class GlobalState:
    def __init__(self):
        # --- Core Race State ---
        self.current_race: Dict[str, Any] = {
            'status': 'idle', 'players': {}, 'results': [],
            'num_players_at_start': 0, 'restarting': False,
            'started_players': {}
        }
        self.current_race_id: int = 0
        self.consecutive_races: int = 0
        self.previous_track: str = ""
        self.current_track: str = ""
        
        # --- Configuration & Filters ---
        self.current_allowed_cars: int = 0
        self.previous_allowed_cars: int = 0
        self.previous_mod_id: Optional[str] = None
        self.allowed_cars_filter: Optional[int] = None 
        self.server_name: str = "lfsrank.com"
        self.config: Dict[str, bool] = { 
            'voting': True, 'stats': True, 'help': True, 'welcome_msg': True 
        }
        
        # --- Infrastructure ---
        self.player_cache: TTLCache = TTLCache(maxsize=200, ttl=600)
        self.api_cache: TTLCache = TTLCache(maxsize=50, ttl=60)
        self.preloaded_rankings: List[Dict] = []  # For local speed
        self.insim_sock: Optional[socket.socket] = None
        self.lock: threading.RLock = threading.RLock()
        self.track_change_in_progress: bool = False
        
        # --- Voting & Timers ---
        self.active_vote: Optional[Dict] = None
        self.voting_active: bool = False # Legacy flag
        self.votes: Dict[int, int] = {}
        self.current_voting_options: List[Dict] = []
        self.voting_timer: Optional[threading.Timer] = None
        self.empty_server_timer: Optional[threading.Timer] = None
        self.qual_timer: Optional[threading.Timer] = None
        self.practice_timer: Optional[threading.Timer] = None
        self.on_track_plids: set = set()
        self.qual_finishing_players: set = set()
        self.qual_temporarily_disabled: bool = False
        self._last_qual_restore_ts: float = 0.0

        # --- Scheduled Events & Championships ---
        self.active_scheduled_event: Optional[Dict] = None
        self.upcoming_scheduled_event: Optional[Dict] = None
        self.scheduled_warned: Dict[int, set] = {}
        self.scheduled_event_lock_voting: bool = False
        self.scheduled_temp_pass: bool = False
        self.qual_pole_uname: Optional[str] = None
        self.event_elig_cache: TTLCache = TTLCache(maxsize=200, ttl=45)
        self.scheduled_event_block_restart: bool = False
        self.pending_due_event: Optional[Dict] = None
        self.pending_due_notified: set = set()
        self.banner_dismissed: set = set()
        self.cached_next_calendar_event: Optional[Dict] = None
        self.last_calendar_cache_ts: float = 0.0

        # --- Mods Data ---
        self.mods: List[Dict] = []
        self.mod_map: Dict[str, str] = {} 
        self.pending_mod_resolutions: set = set()

        # --- Admin & Auth ---
        admins_env = os.environ.get('LFS_ADMINS', "")
        self.admin_list: List[str] = [a.strip() for a in admins_env.split(',') if a.strip()]
        logging.info(f"DEBUG: Loaded Admin List: {self.admin_list}")
        self.admin_pass: str = "" 

        # --- Initialization ---
        # self.load_persistence() # Defer until ARGS are loaded

    def load_persistence(self):
        """Loads state from JSON files with proper error handling."""
        state_dir = os.path.dirname(os.path.abspath(__file__))
        
        # 1. Load Current Race State
        race_file = os.path.join(state_dir, 'current_race.json')
        if os.path.exists(race_file):
            try:
                with open(race_file, 'r') as f:
                    data = json.load(f)
                    self.current_allowed_cars = data.get('allowed_cars', 0)
                    self.consecutive_races = data.get('consecutive_races', 0)
                    self.allowed_cars_filter = data.get('allowed_cars_filter', None)
                    logging.info(f"Loaded persistence state: cars={self.current_allowed_cars}, races={self.consecutive_races}")
            except Exception as e:
                logging.error(f"Failed to load current_race.json: {e}")
        else:
             logging.info("No current_race.json found, starting fresh state.")

        # 2. Load Mods
        mods_file = os.path.join(state_dir, 'mods.json')
        if os.path.exists(mods_file):
            try:
                with open(mods_file, 'r') as f:
                    self.mods = json.load(f)
                    for m in self.mods:
                        if m.get('id'):
                            self.mod_map[m['name'].upper()] = m['id']
                            self.mod_map[m['id']] = m['name'] 
                    logging.info(f"Loaded {len(self.mods)} mods from mods.json")
            except Exception as e:
                logging.error(f"Failed to load mods.json: {e}")
        
        # 3. Load Blacklist (Global Consensus via API)
        self.blacklist = set()
        
        # Helper to fetch blacklist in main thread (blocking optional or async)
        # Since this is startup/reload, blocking is fine for simple script, 
        # but to avoid issues, let's try-catch API.
        try:
             # We construct payload manually because send_to_api expects action in arg 1
             # but here we want result immediately.
             # Actually, let's just use send_to_api synchronously-ish?
             pass 
             # We will do it below
        except: pass

        # Fetch from API
        try:
            resp = send_to_api('get_bad_combos', {})
            if resp and resp.get('status') == 'success':
                 for row in resp.get('blacklist', []):
                     self.blacklist.add( (row['track'], row['car_class']) )
                 logging.info(f"Loaded {len(self.blacklist)} blacklisted configs from Global Consensus.")
            else:
                 logging.warning("Failed to load blacklist from API.")
        except Exception as e:
            logging.error(f"Error loading blacklist: {e}")


STATE = GlobalState()
ARGS = None

# --- Globals for buttons ---
CLOSE_BUTTON_REQ_I: Dict[int, int] = {}
MENU_BUTTONS_REQ_I: Dict[int, Dict[str, int]] = {}
PAGE_STATE: Dict[int, Dict[str, Any]] = {} # ucid -> {cmd, page, total_pages, args}

# --- API HELPER ---

import cryptography.hazmat.primitives.serialization as serialization

def generate_identity():
    print("Generating Ed25519 Identity...")
    priv_key = ed25519.Ed25519PrivateKey.generate()
    pub_key = priv_key.public_key()
    
    priv_bytes = priv_key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption()
    )
    pub_bytes = pub_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw
    )
    
    identity = {
        "private_key": priv_bytes.hex(),
        "public_key": pub_bytes.hex()
    }
    with open("identity.json", "w") as f:
        json.dump(identity, f, indent=4)
    print("identity.json created successfully. Public Key:", pub_bytes.hex())
    print("Keep this file safe!")
    sys.exit(0)

def register_node(name: str):
    if not os.path.exists("identity.json"):
        print("identity.json not found. Run the bot normally first or use --generate_identity.")
        sys.exit(1)
        
    with open("identity.json", "r") as f:
        identity = json.load(f)
        
    pub_key = identity["public_key"]
    print(f"=== LFSRank Node Identity ===")
    print(f"Server Name: {name}")
    print(f"Public Key:  {pub_key}")
    print("============================")
    print("\nTo join the decentralized LFSRank network, you must send this Public Key")
    print("to a trusted network administrator to receive a 'Vouch'.")
    print("Once vouched, your race results will be accepted by the network validators.")
    sys.exit(0)

def send_to_api(action: str, payload: Dict[str, Any]):
    try:
        if not ARGS.api_key and not getattr(STATE, 'identity', None):
            logging.warning("API Key missing, skipping API call.")
            return None
            
        data = payload.copy()
        data['action'] = action
        data['api_key'] = ARGS.api_key or STATE.identity.get('public_key', '')
        
        json_data = json.dumps(data).encode('utf-8')
        pub_key = ARGS.api_key or (getattr(STATE, 'identity', None) and STATE.identity.get('public_key', ''))
        headers = {
            'Content-Type': 'application/json',
            'X-API-KEY': pub_key,
            'X-Public-Key': pub_key
        }
        
        # Signing (Ed25519)
        private_key_hex = os.environ.get('INSIM_PRIVATE_KEY')
        if not private_key_hex and getattr(STATE, 'identity', None):
            private_key_hex = STATE.identity.get('private_key', '')
            
        if private_key_hex:
            try:
                private_bytes = bytes.fromhex(private_key_hex)
                priv_key = ed25519.Ed25519PrivateKey.from_private_bytes(private_bytes)
                signature = priv_key.sign(json_data)
                headers['X-Signature'] = signature.hex()
            except Exception as e:
                logging.error(f"Signing Error: {e}")

        req_url = ARGS.api_url
        req = urllib.request.Request(req_url, data=json_data, headers=headers)
        
        with urllib.request.urlopen(req, timeout=5) as response:
            return json.load(response)
    except Exception as e:
        logging.error(f"Error sending to API {action}: {e}")
        return None

def send_discord_webhook(results: List[Dict], track: str):
    url = STATE.config.get('discord_webhook')
    if not url: return

    try:
        fields = []
        for i, res in enumerate(results[:3]): # Top 3
            t_time = res.get('total_time', 0)
            time_str = format_lap_time(t_time) if t_time > 0 else "DNF"
            fields.append({
                "name": f"#{i+1} {res['uname']}",
                "value": f"Car: {res.get('car','?')}\nTime: {time_str}",
                "inline": True
            })
            
        data = {
            "embeds": [{
                "title": f"­ƒÅü Race Results: {track}",
                "color": 3066993, # Green-ish
                "fields": fields,
                "footer": {"text": f"LFS Ranking System ÔÇó {STATE.server_name}"},
                "timestamp": datetime.utcnow().isoformat()
            }]
        }
        
        req = urllib.request.Request(url, json.dumps(data).encode('utf-8'), {
            'Content-Type': 'application/json', 
            'User-Agent': 'LFSBot/21.0'
        })
        with urllib.request.urlopen(req, timeout=5) as response:
            pass
            
    except Exception as e:
        logging.error(f"Discord Webhook Failed: {e}")

# --- STYLE CONSTANTS (LFS INSIM) ---
ISB_COLOR_LIGHT_GREY = 0 # Not user editable
ISB_COLOR_TITLE      = 1 # Yellow
ISB_COLOR_UNSELECTED = 2 # Black
ISB_COLOR_SELECTED   = 3 # White
ISB_COLOR_OK         = 4 # Green
ISB_COLOR_CANCEL     = 5 # Red
ISB_COLOR_STRING     = 6 # Pale Blue
ISB_COLOR_UNAVAILABLE= 7 # Grey

ISB_CLICK = 8
ISB_LIGHT = 16
ISB_DARK  = 32
ISB_LEFT  = 64
ISB_RIGHT = 128


def get_car_names(bitmask: int, lang: str = 'es') -> str:
    CARS = ["XFG", "XRG", "XRT", "RB4", "FXO", "LX4", "LX6", "MRT", "UF1", "RAC", "FZ5", "FOX", "XFR", "UFR", "FO8", "FXR", "XRR", "FZR", "BF1", "FBM"]
    found = []
    
    t = TRANSLATIONS.get(lang, TRANSLATIONS['es'])

    if bitmask == 0: 
        # Check if mods are active?
        if STATE.config.get('mod_id') or STATE.config.get('cars_mod_ids'):
             return "Mods/Custom"
        return t.get('car_any', "Todos / Custom")
    
    vals = [1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024, 2048, 4096, 8192, 16384, 32768, 65536, 131072, 262144, 524288]
    for i, v in enumerate(vals):
        if (bitmask & v):
            if i < len(CARS): found.append(CARS[i])
            
    if len(found) == len(CARS): return t.get('car_all', "Todos")
    if not found: return t.get('car_unknown', "Desconocido")
    if len(found) == len(CARS): return t.get('car_all', "Todos")
    if not found: return t.get('car_unknown', "Desconocido")
    return "/".join(found)

def expand_mod_id(cname_bytes: bytes) -> str:
    """Converts 3-byte CName to Hex Mod ID if not official."""
    if len(cname_bytes) > 3: cname_bytes = cname_bytes[:3]
    if len(cname_bytes) < 3: return "???"
    
    # Check official: Alphanumeric string
    try:
        s = cname_bytes.decode('latin-1')
        # Official cars are ASCII Alphanumeric (e.g. XFG) and usually 3 chars
        if s.isalnum() and s.isascii(): return s
    except: pass
    
    # It is a mod -> Hex String of Little Endian Int
    val = int.from_bytes(cname_bytes, 'little')
    mod_id = f"{val:06X}"
    
    # Auto-resolve if unknown
    if mod_id not in STATE.mod_map:
        # Avoid spamming requests for the same unknown ID
        if mod_id not in getattr(STATE, 'pending_mod_resolutions', set()):
            if not hasattr(STATE, 'pending_mod_resolutions'): STATE.pending_mod_resolutions = set()
            STATE.pending_mod_resolutions.add(mod_id)
            threading.Thread(target=resolve_mod_name_from_web, args=(mod_id,), daemon=True).start()
            
    return mod_id

def resolve_mod_name_from_web(mod_id: str):
    url = f"https://www.lfs.net/files/vehmods/{mod_id}"
    logging.info(f"Resolving Mod ID {mod_id} from {url}...")
    try:
        # Simple headers that don't trigger 403 on LFS
        headers = {
            'User-Agent': 'Mozilla/5.0',
        }
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as response:
            html = response.read().decode('utf-8', errors='ignore')
            
        # Try multiple patterns
        import re
        # Pattern 1: Title (LFS - Files - Vehicle Mods - NAME)
        match = re.search(r'<title>.*?Vehicle Mods - (.*?)</title>', html, re.IGNORECASE)
        
        # Pattern 2: H1 (If title fails)
        if not match:
             match = re.search(r'<h1>(.*?)</h1>', html, re.IGNORECASE)
             
        if match:
            mod_name = match.group(1).strip()
            logging.info(f"Resolved Mod {mod_id} -> {mod_name}")
            
            with STATE.lock:
                STATE.mod_map[mod_id] = mod_name
                # Update mods list
                found = False
                for m in STATE.mods:
                    if m.get('id') == mod_id:
                        m['name'] = mod_name # Update name if it was wrong? or populate
                        found = True
                        break
                    if m['name'].upper() == mod_name.upper() and not m.get('id'):
                         m['id'] = mod_id
                         found = True
                         break
                
                if not found:
                    STATE.mods.append({"name": mod_name, "id": mod_id})
                    
                # Save to file
                try:
                    with open(os.path.join(os.path.dirname(__file__), 'mods.json'), 'w') as f:
                        json.dump(STATE.mods, f, indent=4)
                    logging.info(f"Saved {mod_name} to mods.json")
                except Exception as e:
                    logging.error(f"Error saving mods.json: {e}")
            
            # Update active players
            with STATE.lock:
                for uid, p in STATE.current_race['players'].items():
                     if p.get('car') == mod_id:
                         p['car'] = mod_name
                         logging.info(f"Updated Player {p.get('uname')} car to {mod_name}")
                    
    except Exception as e:
        logging.error(f"Failed to resolve Mod {mod_id}: {e}")
    finally:
        if hasattr(STATE, 'pending_mod_resolutions'):
            STATE.pending_mod_resolutions.discard(mod_id)

# --- TRANSLATIONS ---
TRANSLATIONS = {
    'es': {
        'welcome_base': "^7Bienvenido ^3{uname}^7! Usa ^2!help^7 para ver comandos.",
        'welcome_reg': "^7Nuevo aqui? Escribe ^2!register^7 para guardar tu progreso.",
        'welcome_status_line': "^3[Servidor] ^7Modo: ^2{mode} ^7| ^6{cfg}",
        'welcome_next_event': "^3[Proximo] ^7{title} ^7({combo}) en ^2{when} ^7| ^2!calendar ^7(o ^2!signup^7)",
        'banner_next_short': "Prox: {title} ({when})",
        'banner_no_event': "!calendar para eventos",
        'help_title': "^1Comandos Disponibles",
        'top_title': "^1Top 10 Tiempos ({track} - {car})",
        'teams_title': "^1Top Equipos",
        'pb_title': "^3PB Actual ({track}/{car})",
        'tb_title': "^3Mejor Teorico ({track}/{car})",
        'wr_title': "^1Record ({track}/{car})",
        'no_pb': "^7Sin registro",
        'no_wr': "^7Sin registro",
        'pb_msg': "^3PB Actual ({track}/{car}): ^2{time}",
        'wr_msg': "^1Record ({track}/{car}): ^7{holder} - ^3{time}^7",
        'tb_msg': "^3Mejor Teorico ({track}/{car}): ^1{time}^7 ({splits})",
        'lang_set': "^7Idioma cambiado a ^2Espanol^7.",
        'cmd_desc': "^3Descripcion",
        'cmd_cmd': "^3Comando",
        'desc_top': "^7Top 10 Tiempos (Combo actual)",
        'desc_teams': "^7Top Equipos",
        'desc_pb': "^7Tu PB (Pista/Coche actual)",
        'desc_tb': "^7Mejor Teorico (Mejores parciales)",
        'desc_wr': "^7Record del Servidor (SR)",
        'desc_stats': "^7Estadisticas globales",
        'desc_reg': "^7Obtener contrasena web",
        'desc_vote': "^7Votar siguiente combo",
        'desc_lang': "^7Cambiar idioma (es/en)",
        'desc_rank': "^7Ranking de pilotos (ELO)",
        'desc_topwins': "^7Top victorias",
        'desc_topcars': "^7Coches mas usados",
        'desc_elo': "^7Ver tu ELO",
        'desc_team': "^7Gestion de equipos",
        'desc_nations': "^7Ranking de paises",
        'desc_calendar': "^7Ver proximas carreras programadas",
        'desc_signup': "^7Inscribirse a una carrera (!signup [ID])",
        'desc_unreg': "^7Cancelar inscripcion (!unreg [ID])",
        'desc_resetui': "^7Resetear interfaz",
        'desc_mods': "^7Ver Mods activos",
        'desc_random': "^7Randomizar Grid (Admin)",
        'desc_allcars': "^7Todos los coches (Admin)",
        'desc_admin': "^7Menu de Admin",
        'desc_badcombo': "^7Reportar Combo Malo",
        'err_track_car': "Debes estar en pista con un coche.",
        'err_no_data': "No hay datos registrados.",
        'vote_started': "^2íVotacion iniciada! ^3!vote [ID]^2 para votar.",
        'vote_ended': "^3Votacion finalizada. ^7Ganador: ^2{name} ^7({votes} votos)",

        'vote_cancelled': "^1Votacion cancelada por insuficientes votos.",
        'voting_cancelled': "^1Votacion cancelada por Admin.",
        'vote_registered': "^2Voto registrado.",
        'new_pb': "^3íNUEVO PB! ^7{uname} registra su primer tiempo en {track} con {car}: ^2{time}^7",
        'impr_pb': "^3íPB! ^7{uname} mejora su record en {track} con {car}: ^2{time}^7 (^1-{diff}^7)",
        'new_wr': "^1íNUEVO RECORD! ^7{uname} establece el record en {track} con {car}: ^3{time}^7",
        'impr_wr': "^1íRECORD DEL SERVIDOR! ^7{uname} rompe el record en {track} con {car}: ^3{time}^7 (^1-{diff}^7)",
        'btn_rank': "[Rank]",
        'btn_topwins': "[Top Wins]",
        'btn_topcars': "[Top Cars]",
        'btn_mypb': "[Mis PB]",
        'btn_sr': "[Records]",
        'btn_teams': "[Equipos]",
        'btn_nations': "[Paises]",
        'btn_calendar': "[Calendario]",
        'calendar_title': "^3Calendario de Carreras",
        'calendar_col_when': "Inicio",
        'calendar_col_event': "Evento",
        'calendar_col_combo': "Combo",
        'calendar_col_req': "Acceso",
        'calendar_col_action': "Accion",
        'calendar_btn_signup': "Inscribirse",
        'calendar_btn_unreg': "^2Inscrito ^1[X]",
        'calendar_btn_full': "^1Completo",
        'calendar_live': "^2EN CURSO",
        'calendar_open': "Libre",
        'calendar_reg_short': "Insc.",
        'calendar_empty': "^3[Calendario] ^7No hay carreras programadas. Web: ^2lfsrank.com/calendar.php",
        'calendar_web_hint': "^7Pulsa ^2Inscribirse ^7o una fila | ^2lfsrank.com/calendar.php",
        'calendar_detail': "^3[Evento] ^7{title} | ^6{start_utc} UTC ^7({when})",
        'calendar_detail_meta': "^7Combo: ^2{combo} ^7| {meta}",
        'calendar_detail_signup': "^7Inscribirse: ^2!signup {id} ^7| Web: ^2lfsrank.com/calendar.php?event={id}",
        'calendar_error': "^1No se pudo cargar el calendario.",
        'signup_ok': "^2[Calendario] ^7Inscrito en ^3#{id} {title}^7 (ELO {elo}, {regs} insc.)",
        'unreg_ok': "^3[Calendario] ^7Inscripcion cancelada en ^7#{id} {title}",
        'signup_err_min_elo': "^1[Calendario] ^7ELO insuficiente ({elo} < {min_elo}).",
        'signup_err_max_elo': "^1[Calendario] ^7Tu ELO ({elo}) supera el maximo ({max_elo}).",
        'signup_err_full': "^1[Calendario] ^7Plazas completas para este evento.",
        'signup_err_banned': "^1[Calendario] ^7No puedes inscribirte en este campeonato.",
        'signup_err_not_found': "^1[Calendario] ^7Evento no encontrado. Usa !calendar para ver los IDs.",
        'signup_err_generic': "^1[Calendario] ^7No se pudo completar la inscripcion.",
        'team_usage_join': "Uso: !team join <ID>",
        'invalid_id': "ID invalido",
        'db_error': "Error de BD",
        'team_not_found': "Equipo no encontrado",
        'already_in_team': "Ya estas en este equipo",
        'already_in_a_team': "Ya estas en un equipo. Usa !team leave",
        'team_join_success': "Te has unido a ^2{name}^7 (ID: {id})",
        'not_in_team': "No estas en ningun equipo",
        'team_leave_success': "Has salido del equipo",
        'team_help_msg': "^3Comandos de Equipo:\n^2!team info^7 - Info\n^2!team create <nombre>^7 - Crear\n^2!team join <id>^7 - Unirse\n^2!team leave^7 - Salir\n^2!team pending^7 - Solicitudes",
        'team_menu_title': "Gestión de Equipo",
        'team_btn_info': "Ver Información",
        'team_desc_info': "Muestra los miembros y stats",
        'team_btn_pending': "Solicitudes",
        'team_desc_pending': "Aceptar/Rechazar miembros",
        'team_btn_leave': "Abandonar",
        'team_desc_leave': "Salir de este equipo",
        'team_btn_create': "Crear Equipo",
        'team_btn_join': "Unirse",
        'team_usage_decline': "Uso: !team decline <usuario>",
        'team_usage_promote': "Uso: !team promote <usuario>",
        'team_accepted': "^2Has aceptado a {user} en el equipo",
        'team_declined': "^1Has rechazado a {user}",
        'team_kicked': "^1Has expulsado a {user} del equipo",
        'team_promoted': "^3Has modificado los permisos de {user}",
        'team_left': "^1Has abandonado tu equipo",
        'no_pending_requests': "No hay solicitudes pendientes",
        'api_error': "^1Error conectando con la base de datos central",
        'not_in_a_team': "^1No estás en ningún equipo",
        'no_permission': "^1No tienes permisos para hacer esto",
        'cannot_target_self': "^1No puedes usar este comando en ti mismo",
        'target_not_in_team': "^1Ese usuario no está en el equipo",
        'target_already_in_team': "^1Ese usuario ya está en otro equipo",
        'no_request': "^1No hay ninguna solicitud de ese usuario",
        
        'team_info_msg': "Equipo: ^2{name}^7 | Puntos: {points} | Miembros: {members}",
        'no_teams': "No hay equipos creados",
        'teams_list_title': "^3Lista de Equipos:^7\n",
        'must_be_on_track_tb': "Debes estar en pista para ver tu TB.",
        'cmd_disabled': "^1Comando desactivado en este servidor.",
        'vote_menu': "^3Menu de Votacion:\n^2!vote skip ^7- Saltar Pista (Random)\n^2!vote restart ^7- Reiniciar\n^2!vote cancel ^7- Cancelar",
        'vote_active': "^3Votacion en curso: ^2{type}^7. Votos: ^2{yes}/{needed}^7. ^2!vote yes^7 para votar.",
        'vote_passed': "^2íVotacion Aprobada! ^3Ejecutando...",
        'vote_failed': "^1Votacion Fallida (Tiempo/Votos insuficientes).",
        'vote_already': "^1Ya has votado.",
        'no_vote_active': "^1No hay votacion activa. Usa !vote start",
        'vote_started_user': "^2{uname} ^3inicio votacion: ^2{type}^7. Escribe ^2!vote yes ^7para apoyar.",
        'no_splits': "No tienes parciales registrados para este combo.",
        'no_pbs_target': "No hay PBs registrados para {target}",
        'invalid_track': "Pista invalida",
        'invalid_car': "Coche invalido",
        'pb_target_track_car': "PB en {track} con {car}: ^2{uname}^7 - ^3{time}^7",
        'no_pb_target_track_car': "No hay PB registrado en {track} con {car}",
        'no_pbs_track': "No hay PBs en {track}",
        'user_unknown': "Usuario desconocido.",
        'already_registered': "^1Ya estas registrado. ^7Usa tu contrasena en la web.",
        'reg_code_msg': "^7Tu codigo de verificacion es: ^3{code}",
        'reg_code_help': "^7Ingresalo en ^3lfsrank.com^7 para completar el registro.",
        'reg_code_expiry': "^7Este codigo expira en 10 minutos.",
        'reg_error': "Error al generar el codigo.",
        'reg_disabled': "^1Registro desactivado actualmente.",
        'reg_srv_gen': "^2íToken de Servidor Generado!",
        'reg_srv_token': "^3Token: ^7{token}",
        'reg_srv_help': "^7Pon este token en la consola del bot al iniciarlo.",
        'reg_srv_fail': "^1Error al generar token: {err}",
        'reg_type': "Tipo",
        'reg_info': "Informacion",
        'reg_web_prof': "^3Perfil Web",
        'reg_web_goto': "^7Ve a ^2lfsrank.com/login",
        'reg_login_code': "^3Codigo Login",
        'reg_new_srv': "^3Nuevo Servidor",
        'reg_click': "^7Click para registrar",
        'reg_menu_title': "Menu de Registro",
        'reg_fail': "^1Fallo en el registro: {err}",
        # Admin Panel
        'adm_race_ctrl': "Control de Carrera",
        'adm_race_ctrl_desc': "Start, Stop, Restart...",
        'adm_rot': "Forzar Rotacion",
        'adm_rot_desc': "Forzar combos aleatorios...",
        'adm_mc': "Multi-Clase",
        'adm_mc_desc': "Max Cats: {max}",
        'adm_cats': "Clases Permitidas",
        'adm_cats_desc': "Activar/Desactivar GTI, TBO...",
        'adm_mods': "Mods ({state})",
        'adm_mods_desc': "Permitir descargar Mods",
        'adm_all_cars': "Permitir Todos los Coches",
        'adm_all_cars_desc': "Aplica /cars=ALL al servidor",
        'adm_all_mods': "Permitir Todos los Mods",
        'adm_all_mods_desc': "Aplica /mods=ALL al servidor",
        'adm_reset_cars': "Resetear !setcars",
        'adm_reset_cars_desc': "Limpia el filtro de !setcars",
        'adm_abort_vote': "Abortar Votacion",
        'adm_abort_vote_desc': "Cancela la votacion actual",
        'adm_action': "Accion",
        'adm_open': "Abrir",
        'adm_run': "Ejecutar",
        'adm_select': "Elegir",
        'adm_toggle': "Cambiar",
        'adm_main_title': "Panel de Admin - MAIN",
        'adm_start': "Iniciar Carrera",
        'adm_start_desc': "Fuerza inicio (/start)",
        'adm_restart': "Reiniciar",
        'adm_restart_desc': "Reinicia la sesion (/restart)",
        'adm_end': "Finalizar Sesion",
        'adm_end_desc': "Termina la sesion (/end)",
        'adm_force_vote': "Iniciar Votacion",
        'adm_force_vote_desc': "Fuerza votacion inmediata",
        'adm_back': "<- Volver",
        'adm_back_desc': "Volver al Menu Principal",
        'adm_ctrl_title': "Admin - CONTROL DE CARRERA",
        'adm_rand': "Config Aleatoria",
        'adm_rand_desc': "Auto (Mix/Mods)",
        'adm_rand_std': "Aleatorio STD",
        'adm_rand_std_desc': "Solo Coches Vanilla",
        'adm_rand_mods': "Aleatorio MODS",
        'adm_rand_mods_desc': "Solo Mods",
        'adm_rot_title': "Admin - ROTACION",
        'adm_mc_max': "Max Categorias: {n}",
        'adm_mc_single': "Monocategoria",
        'adm_mc_dual': "Dual Class",
        'adm_mc_tri': "Tri Class",
        'adm_mc_quad': "Quad Class",
        'adm_fixed': "Modo Fijo ({state})",
        'adm_fixed_desc': "ON: Fija exacto. OFF: Aleatorio hasta max",
        'adm_mc_smart': "Emparejamiento ({state})",
        'adm_mc_smart_desc': "Coherente: clases compatibles. Libre: mezcla total",
        'adm_mc_smart_on': "^2COHERENTE",
        'adm_mc_smart_off': "^3LIBRE",
        'adm_mc_title': "Admin - MULTI-CLASE",
        'adm_cat_toggle': "Cambiar {c}",
        'adm_cat_curr': "Actual: {status}",
        'adm_allow_all': "Permitir Todos",
        'adm_allow_all_desc': "Habilita todas las categorias",
        'adm_category': "Categoria",
        'adm_status': "Estado",
        'adm_cats_title': "Admin - CLASES PERMITIDAS",


        'top_wr_title': "Records del Sistema",
        'no_wr_track': "No hay records en {track}",
        'vote_registered': "Voto registrado!",
        'stats_title': "Estadisticas",
        'stats_players': "Jugadores",
        'stats_avg_elo': "ELO Promedio",
        'stats_races': "Carreras",
        'rank_title': "Ranking de Pilotos",
        'rank_pos': "^3Pos",
        'rank_player': "^3Jugador",
        'rank_elo': "^3ELO",
        'rank_wins': "^3Victorias",
        'teams_rank_title': "Ranking de Equipos",
        'nations_rank_title': "Ranking de Paises",
        'topwins_title': "Top Victorias",
        'topcars_title': "Coches Mas Usados",
        'topcars_car': "^3Coche",
        'topcars_uses': "^3Usos",
        'no_car_data': "Sin datos de coches.",
        'elo_msg': "{uname}, tu ELO es: ^2{elo}^7",
        'team_create_usage': "Uso: !team create <nombre>",
        'team_name_len': "El nombre no puede exceder 30 caracteres",
        'team_exists': "Ya existe un equipo con ese nombre",
        'team_created': "Equipo ^2{name}^7 creado. Eres el jefe (ID: {id})",
        'lang_usage': "Uso/Use: !lang <es|en>",
        'lang_options': "Idiomas/Languages: es, en",
        'vote_title': "VOTA PROXIMA CARRERA",
        'vote_time': "Tiempo: {time}s",
        'close_btn': "Cerrar",
        'team_info_msg': "Equipo: ^2{name}^7 | Puntos: {points} | Miembros: {members}",
        'team_list_title': "^3Lista de Equipos:^7\n",
        'team_request_sent': "Solicitud enviada para unirse a ^2{name}^7",
        'team_request_exists': "Ya tienes una solicitud pendiente para este equipo",
        'team_request_not_found': "Solicitud no encontrada",
        'team_member_added': "Anadido ^2{uname}^7 al equipo",
        'team_member_kicked': "Expulsado ^2{uname}^7 del equipo",
        'team_not_leader': "Solo el jefe de equipo puede hacer esto",
        'team_pending_title': "Solicitudes Pendientes",
        'team_no_pending': "No hay solicitudes pendientes",
        'team_request_declined': "Solicitud de {uname} rechazada",
        'team_promoted': "Has ascendido a {uname} a jefe",
        'team_usage_accept': "Uso: !team accept <usuario>",
        'team_usage_kick': "Uso: !team kick <usuario>",
        'vote_no_votes': "Sin votos. Reiniciando.",
        'setcars_success': "^2Coches fijados para votacion: ^3{cars}",
        'setcars_reset': "^2Restriccion de coches eliminada. Votacion normal.",
        'err_no_valid_cars': "^1No se encontraron coches validos en el comando. Usa nombres como XFG, GTR, etc.",
        'qual_ended_msg': "^3Clasificacion Finalizada. ^2Iniciando Carrera...",
        'vote_winner_simple': "^7GANADOR: ^2{name}",
        'restart_msg': "^3Reinicio en {time}...",
        'admin_only_random': "Solo los admins pueden usar este comando",
        'admin_only': "Solo los admins pueden usar este comando",
        'new_config_msg': "NUEVA CONFIGURACION ({source})!",
        'random_activated': "{uname} activo configuracion ALEATORIA!",
        'changing_track_wait': "^3Cambiando de circuito en 10 segundos...",
        # Table Headers
        'header_track': "^3Pista",
        'header_car': "^3Coche",
        'header_pilot': "^3Piloto",
        'header_player': "^3Piloto",
        'header_elo': "^3ELO",
        'header_time': "^3Tiempo",
        'header_pos': "^3#",
        'header_team': "^3Equipo",
        'header_points': "^3Puntos",
        'header_role': "^3Rol",
        'header_member': "^3Miembro",
        'header_user': "^3Usuario",
        'header_date': "^3Fecha",
        'header_acc': "^3Acc",
        'header_dec': "^3Dec",
        'header_kick': "^3Kick",
        'header_prom': "^3Prom",
        'header_name': "^3Nombre",
        'header_members_short': "^3Mems",
        # Race Control
        'qual_start_msg': "^3Clasificacion: ^7{track} ({car_names}) ^3{qual_mins} min.",
        'race_start_msg': "^7Carrera: ^3{track} ^7({car_names}) ^3{laps} vueltas",
        'race_finished_pos': "^7{uname} ha terminado ^3#{pos}^7. Tiempo: ^2{t_str}",
        'race_winner': "^1íVICTORIA! ^7{uname} gana la carrera con ^2{t_str}",
        'results_separator': "^7--- ^3Resultados ^7---",
        'voting_remaining_msg': "^7Faltan ^3{remaining}^7 carreras para la votacion.",
        'qual_finished_restart': "^1Clasificacion Finalizada. Iniciando Carrera...",
        'track_empty_skip': "^3Pista vacia por 1 minuto. Saltando Clasificacion...",
        'time_extra_expired': "^1Tiempo extra expirado. Iniciando carrera...",
        'qual_overtime_start': "^3Clasificacion terminada. Esperando ^2{wait:.0f}s ^3para finalizar vueltas (110%).",
        'session_finished': "^1Sesion Finalizada. Iniciando Carrera...",
        'qual_time_expired': "^3Tiempo expirado. Termina tu vuelta.",
        'time_limit_reached': "^1Tiempo limite alcanzado. Procesando resultados...",
        'time_limit_warn': "^3Tiempo limite (110%): {time} (+{wait}s)",
        'api_sync_error': "^1Error sincronizando resultados con la API.",
        # Cars
        'car_any': "Todos los Coches",
        'car_all': "Todos",
        'car_unknown': "Desconocido",
        'invalid_car_selection': "Seleccion de coche invalida",
        'btn_kick': "KICK",
        'btn_prom': "PROM",
        'header_kick': "Kick",
        'header_prom': "Prom",
        'role_leader': "Jefe",
        'role_member': "Miembro",
        'records_title': "Records en {track}",
        'track_loaded': "^2Pista Cargada. ^3íHaced /ready cuando esteis listos!",
        'ui_reset_wait': "^3Reset UI... Espere...",
        'ui_reset_done': "^2UI Reset Completado.",
        'vote_random_choice': "^3Sin votos. Eligiendo opcion aleatoria...",
        'sys_record_msg': "^3íRECORD DE SISTEMA! ^7{uname} en {track}: ^3{time}",
        'elo_change_msg': "^3#{pos} ^7{uname}{car}: ^3{elo} ^7({change}^7)",
        'elo_no_change_msg': "^3#{pos} ^7{uname}{car}: (Sin cambios)",
        'header_nation': "^3Pais",
        'header_wins': "^3Victorias",
        'track_info': "^3Pista: ^7{track} ({len} km) | ^3Viento: ^7{wind} | ^3Clima: ^7{weather}",
        'web_info': "^3Ranking Web: ^2https://lfsrank.com",
        'rank_header_pos': "^3#",
        'rank_header_pilot': "^3Piloto",
        'rank_header_elo': "^3ELO",
        'rank_header_wins': "^3Wins",
        'topwins_header_pos': "^3#",
        'topwins_header_pilot': "^3Piloto",
        'topwins_header_wins': "^3Victorias",
        'stats_not_found': "^1No se encontraron estadisticas.",
        'qual_results_title': "^3--- RESULTADOS DE CLASIFICACION ---",
        'qual_no_times': "^7(Sin tiempos registrados)",
        'btn_accept': "Aceptar",
        'btn_decline': "Rechazar",
        'btn_promote': "Ascender",
        'err_arg_missing': "^1Falta un argumento.",
        'err_no_admin': "^1Solo administradores pueden usar este comando.",
        'err_no_mods': "^1No hay mods configurados.",
        'err_no_mods_id': "^1Hay mods configurados pero sin ID.",
        'qual_start_msg_header': "^3Iniciando sesion de clasificacion...",
        'pre_race_start_msg': "^3Clasificacion finalizada. La carrera empieza en ^2{sec}s ^3(prepara setup/combustible).",
        'pre_race_first_join_msg': "^2Piloto en pista! ^3La carrera empieza en ^2{sec}s^3...",
        'pre_race_tick_msg': "^3Carrera en ^2{sec}s^3...",
        'pre_race_go_msg': "^2Iniciando carrera ahora!",
        'pre_race_pending_msg': "^3Sin pilotos en pista. La carrera empezara en cuanto alguien salga a pista.",
        'adm_max_races_add': "^3Max Carreras +1",
        'adm_max_races_sub': "^3Max Carreras -1",
        'adm_pre_race_add': "^3Espera Carrera +5s",
        'adm_pre_race_sub': "^3Espera Carrera -5s",
        'adm_current_val': "Actual: {val}",
        'cmd_setraces_usage': "^1Uso: !setraces <numero>",
        'cmd_setraces_set': "^2Max carreras cambiado a: ^3{num}",
        'cmd_prerace_usage': "^1Uso: !prerace <0-120> (segundos entre cali y carrera)",
        'cmd_prerace_set': "^2Espera antes de carrera fijada en: ^3{sec}s",
        'sched_warn_msg': "^3[EVENTO] ^7{title} ^3empieza en ^2{mins} min^3! ({track})",
        'sched_start_msg': "^2[EVENTO INICIADO] ^7{title} ^3en ^7{track}^3!",
        'sched_vote_locked': "^3Votacion bloqueada: hay un evento programado inminente.",
        'sched_spec_min_elo': "^1Evento restringido: necesitas ELO min {min_elo} (tienes {elo}).",
        'sched_spec_max_elo': "^1Evento restringido: ELO max permitido {max_elo} (tienes {elo}).",
        'sched_spec_not_reg': "^1Evento con inscripcion previa obligatoria en lfsrank.com/calendar.php",
        'sched_finished_msg': "^2[EVENTO FINALIZADO] ^7Resultados de ^3{title} ^7enviados a la web.",
        'sched_waiting_race_msg': "^3[EVENTO] ^7Esperando a que termine la carrera actual para iniciar ^2{title}^3.",
        'sched_no_new_race_msg': "^3[EVENTO] ^7Sin nueva carrera random: evento programado inminente.",
    },
    'en': {
        'welcome_base': "^7Welcome ^3{uname}^7! Use ^2!help^7 for commands.",
        'welcome_reg': "^7New? Type ^2!register^7 to save your progress.",
        'welcome_status_line': "^3[Server] ^7Mode: ^2{mode} ^7| ^6{cfg}",
        'welcome_next_event': "^3[Next] ^7{title} ^7({combo}) in ^2{when} ^7| ^2!calendar ^7(or ^2!signup^7)",
        'banner_next_short': "Next: {title} ({when})",
        'banner_no_event': "!calendar for events",
        'help_title': "^1Available Commands",
        'top_title': "^1Top 10 Times ({track} - {car})",
        'teams_title': "^1Top Teams",
        'pb_title': "^3Current PB ({track}/{car})",
        'tb_title': "^3Theoretical Best ({track}/{car})",
        'wr_title': "^1Record ({track}/{car})",
        'no_pb': "^7No record",
        'no_wr': "^7No record",
        'pb_msg': "^3PB: ^7{track} - {car} - ^3{time}",
        'wr_msg': "^3SYSTEM RECORD: ^7{track} - {car} - ^2{holder} ^7- ^3{time}",
        'tb_msg': "^3Theoretical Best ({track}/{car}): ^1{time}^7 ({splits})",
        'lang_set': "^7Language changed to ^2English^7.",
        'cmd_desc': "^3Description",
        'cmd_cmd': "^3Command",
        'desc_top': "^7Top 10 Times (Current Combo)",
        'desc_teams': "^7Top Teams",
        'desc_pb': "^7Your PB (Current Track/Car)",
        'desc_tb': "^7Theoretical Best (Best Splits)",
        'desc_wr': "^7Server Record (SR)",
        'desc_stats': "^7Global Stats",
        'desc_reg': "^7Get Web Password",
        'desc_vote': "^7Vote Next Combo",
        'desc_lang': "^7Change Language (es/en)",
        'desc_rank': "^7Driver Ranking (ELO)",
        'desc_topwins': "^7Top Wins",
        'desc_topcars': "^7Most Used Cars",
        'desc_elo': "^7View your ELO",
        'desc_team': "^7Team Management",
        'desc_nations': "^7Nations Ranking",
        'desc_calendar': "^7View upcoming scheduled races",
        'desc_signup': "^7Sign up for a race (!signup [ID])",
        'desc_unreg': "^7Withdraw registration (!unreg [ID])",
        'desc_resetui': "^7Reset UI",
        'err_track_car': "You must be on track with a car.",
        'err_no_data': "No data found.",
        'vote_started': "^3Voting started! ^7Use buttons or !vote <id>",
        'desc_mods': "^7View active Mods",
        'cmd_disabled': "^1Command disabled on this server.",
        'vote_menu': "^3Voting Menu:\n^2!vote skip ^7- Skip Track (Random)\n^2!vote restart ^7- Restart\n^2!vote cancel ^7- Cancel",
        'desc_admin': "^7Admin Menu",
        'setcars_reset': "^2Car restriction removed. Normal voting.",
        'vote_active': "^3Voting in progress: ^2{type}^7. Votes: ^2{yes}/{needed}^7. ^2!vote yes^7 to support.",
        'vote_already': "^1You have already voted.",
        'desc_random': "^7Randomize Grid (Admin)",
        'err_no_valid_cars': "^1No valid cars found in command. Use names like XFG, GTR, etc.",
        'desc_badcombo': "^7Report Bad Combo",
        'setcars_success': "^2Cars fixed for voting: ^3{cars}",
        'vote_passed': "^2Voting Passed! ^3Executing...",
        'vote_failed': "^1Voting Failed (Time/Votes insufficient).",
        'vote_started_user': "^2{uname} ^3started a vote: ^2{type}^7. Type ^2!vote yes ^7to support.",
        'no_vote_active': "^1No active voting. Use !vote start",
        'desc_allcars': "^7All cars (Admin)",
        'voting_cancelled': "^1Voting cancelled by Admin.",
        'qual_ended_msg': "^3Qualification Ended. ^2Starting Race...",
        'vote_cancelled': "^1Voting cancelled due to insufficient votes.",

        'vote_ended': "^3Voting ended. ^7Winner: ^2{name} ^7({votes} votes)",
        'new_pb': "^3NEW PB! ^7{uname} sets first time on {track} in {car}: ^2{time}^7",
        'impr_pb': "^3PB! ^7{uname} improves on {track} in {car}: ^2{time}^7 (^1-{diff}^7)",
        'new_wr': "^1NEW RECORD! ^7{uname} sets record on {track} in {car}: ^3{time}^7",
        'impr_wr': "^1SERVER RECORD! ^7{uname} breaks record on {track} in {car}: ^3{time}^7 (^1-{diff}^7)",
        'btn_rank': "[Rank]",
        'btn_topwins': "[Top Wins]",
        'btn_topcars': "[Top Cars]",
        'btn_mypb': "[My PB]",
        'btn_sr': "[Records]",
        'btn_teams': "[Teams]",
        'btn_nations': "[Nations]",
        'btn_calendar': "[Calendar]",
        'calendar_title': "^3Race Calendar",
        'calendar_col_when': "Starts",
        'calendar_col_event': "Event",
        'calendar_col_combo': "Combo",
        'calendar_col_req': "Access",
        'calendar_col_action': "Action",
        'calendar_btn_signup': "Sign up",
        'calendar_btn_unreg': "^2Joined ^1[X]",
        'calendar_btn_full': "^1Full",
        'calendar_live': "^2LIVE",
        'calendar_open': "Open",
        'calendar_reg_short': "Reg",
        'calendar_empty': "^3[Calendar] ^7No upcoming scheduled races. Web: ^2lfsrank.com/calendar.php",
        'calendar_web_hint': "^7Click ^2Sign up ^7or a row | ^2lfsrank.com/calendar.php",
        'calendar_detail': "^3[Event] ^7{title} | ^6{start_utc} UTC ^7({when})",
        'calendar_detail_meta': "^7Combo: ^2{combo} ^7| {meta}",
        'calendar_detail_signup': "^7Sign up: ^2!signup {id} ^7| Web: ^2lfsrank.com/calendar.php?event={id}",
        'calendar_error': "^1Could not load calendar.",
        'signup_ok': "^2[Calendar] ^7Registered for ^3#{id} {title}^7 (ELO {elo}, {regs} reg.)",
        'unreg_ok': "^3[Calendar] ^7Withdrawn from ^7#{id} {title}",
        'signup_err_min_elo': "^1[Calendar] ^7Insufficient ELO ({elo} < {min_elo}).",
        'signup_err_max_elo': "^1[Calendar] ^7Your ELO ({elo}) exceeds max ({max_elo}).",
        'signup_err_full': "^1[Calendar] ^7Event is full.",
        'signup_err_banned': "^1[Calendar] ^7You cannot register for this championship.",
        'signup_err_not_found': "^1[Calendar] ^7Event not found. Use !calendar to view event IDs.",
        'signup_err_generic': "^1[Calendar] ^7Could not complete registration.",
        'team_usage_join': "Usage: !team join <ID>",
        'invalid_id': "Invalid ID",
        'db_error': "DB Error",
        'team_not_found': "Team not found",
        'already_in_team': "You are already in this team",
        'already_in_a_team': "You are already in a team. Use !team leave",
        'team_join_success': "Joined team ^2{name}^7 (ID: {id})",
        'not_in_team': "You are not in any team",
        'team_leave_success': "You left the team",
        'team_help_msg': "^3Team Commands:\n^2!team info^7 - Info\n^2!team create <name>^7 - Create\n^2!team join <id>^7 - Join\n^2!team leave^7 - Leave\n^2!team pending^7 - Requests",
        'team_menu_title': "Team Management",
        'team_btn_info': "View Info",
        'team_desc_info': "Show members and stats",
        'team_btn_pending': "Pending Requests",
        'team_desc_pending': "Accept/Decline members",
        'team_btn_leave': "Leave Team",
        'team_desc_leave': "Leave this team",
        'team_btn_create': "Create Team",
        'team_btn_join': "Join Team",
        'team_usage_decline': "Usage: !team decline <user>",
        'team_usage_promote': "Usage: !team promote <user>",
        'team_accepted': "^2You have accepted {user} into the team",
        'team_declined': "^1You have declined {user}",
        'team_kicked': "^1You have kicked {user} from the team",
        'team_promoted': "^3You have modified permissions for {user}",
        'team_left': "^1You have left your team",
        'no_pending_requests': "No pending requests",
        'api_error': "^1Error connecting to central database",
        'not_in_a_team': "^1You are not in a team",
        'no_permission': "^1You don't have permission to do this",
        'cannot_target_self': "^1You cannot use this command on yourself",
        'target_not_in_team': "^1That user is not in the team",
        'target_already_in_team': "^1That user is already in a team",
        'no_request': "^1There is no request from that user",
        
        'team_info_msg': "Team: ^2{name}^7 | Points: {points} | Members: {members}",
        'no_teams': "No teams created",
        'teams_list_title': "^3Teams List:^7\n",
        'must_be_on_track_tb': "You must be on track to see your TB.",
        'no_splits': "No splits recorded for this combo.",
        'no_pbs_target': "No PBs found for {target}",
        'invalid_track': "Invalid track",
        'invalid_car': "Invalid car",
        'pb_target_track_car': "PB on {track} in {car}: ^2{uname}^7 - ^3{time}^7",
        'no_pb_target_track_car': "No PB recorded on {track} in {car}",
        'no_pbs_track': "No PBs on {track}",
        'user_unknown': "Error: Could not identify your user.",
        'already_registered': "^1Already registered. ^7Use your password on the web.",
        'reg_code_msg': "^3Your registration code is: ^2{code}",
        'reg_code_help': "^7Enter it on the web to complete registration/login.",
        'reg_code_expiry': "^7This code expires in 10 minutes.",
        'reg_error': "Error generating code.",
        'reg_disabled': "^1Registration is currently disabled.",
        'reg_srv_gen': "^2Server Token Generated!",
        'reg_srv_token': "^3Token: ^7{token}",
        'reg_srv_help': "^7Put this token in your bot console when starting.",
        'reg_srv_fail': "^1Token generation failed: {err}",
        'reg_type': "Type",
        'reg_info': "Information",
        'reg_web_prof': "^3Web Profile",
        'reg_web_goto': "^7Go to ^2lfsrank.com/login",
        'reg_login_code': "^3Login Code",
        'reg_new_srv': "^3New Server",
        'reg_click': "^7Click to register",
        'reg_menu_title': "Registration Menu",
        'reg_fail': "^1Registration failed: {err}",
        # Admin Panel
        'adm_race_ctrl': "Race Control",
        'adm_race_ctrl_desc': "Start, Stop, Restart...",
        'adm_rot': "Force Rotation",
        'adm_rot_desc': "Force Random Combos...",
        'adm_mc': "Multi-Class",
        'adm_mc_desc': "Max Cats: {max}",
        'adm_cats': "Allowed Classes",
        'adm_cats_desc': "Toggle GTI, TBO, GTR...",
        'adm_mods': "Mods ({state})",
        'adm_mods_desc': "Toggle Mods Allow",
        'adm_all_cars': "Allow All Cars",
        'adm_all_cars_desc': "Applies /cars=ALL to server",
        'adm_all_mods': "Allow All Mods",
        'adm_all_mods_desc': "Applies /mods=ALL to server",
        'adm_reset_cars': "Reset !setcars",
        'adm_reset_cars_desc': "Clear user !setcars Filter",
        'adm_abort_vote': "Abort Vote",
        'adm_abort_vote_desc': "Cancel Current Vote",
        'adm_action': "Action",
        'adm_open': "Open",
        'adm_run': "Run",
        'adm_select': "Select",
        'adm_toggle': "Toggle",
        'adm_main_title': "Admin Panel - MAIN",
        'adm_start': "Start Race",
        'adm_start_desc': "Force Start (/start)",
        'adm_restart': "Restart",
        'adm_restart_desc': "Restart Session (/restart)",
        'adm_end': "End Session",
        'adm_end_desc': "End Session (/end)",
        'adm_force_vote': "Start Vote",
        'adm_force_vote_desc': "Force New Voting",
        'adm_back': "<- Back",
        'adm_back_desc': "Return to Main Menu",
        'adm_ctrl_title': "Admin - RACE CONTROL",
        'adm_rand': "Random Config",
        'adm_rand_desc': "Auto (Mix/Mods)",
        'adm_rand_std': "Random STD",
        'adm_rand_std_desc': "Standard Cars Only",
        'adm_rand_mods': "Random MODS",
        'adm_rand_mods_desc': "Mods Only",
        'adm_rot_title': "Admin - ROTATION",
        'adm_mc_max': "Set Max Categories: {n}",
        'adm_mc_single': "Single Spec",
        'adm_mc_dual': "Dual Class",
        'adm_mc_tri': "Tri Class",
        'adm_mc_quad': "Quad Class",
        'adm_fixed': "Fixed Mode ({state})",
        'adm_fixed_desc': "If ON, exact number is forced. If OFF, random up to max.",
        'adm_mc_smart': "Class Pairing ({state})",
        'adm_mc_smart_desc': "Smart: compatible classes. Free: mix any classes",
        'adm_mc_smart_on': "^2SMART",
        'adm_mc_smart_off': "^3FREE MIX",
        'adm_mc_title': "Admin - MULTI-CLASS",
        'adm_cat_toggle': "Toggle {c}",
        'adm_cat_curr': "Current: {status}",
        'adm_allow_all': "Allow All",
        'adm_allow_all_desc': "Enable all categories",
        'adm_category': "Category",
        'adm_status': "Status",
        'adm_cats_title': "Admin - ALLOWED CLASSES",


        'top_wr_title': "System Records",
        'no_wr_track': "No records on {track}",
        'vote_registered': "Vote registered!",
        'stats_title': "Statistics",
        'stats_players': "Drivers",
        'stats_avg_elo': "Avg ELO",
        'stats_races': "Races",
        'rank_title': "Driver Ranking",
        'rank_pos': "^3Pos",
        'rank_player': "^3Driver",
        'rank_elo': "^3ELO",
        'rank_wins': "^3Wins",
        'topwins_title': "Wins Ranking",
        'topcars_title': "Most Used Cars",
        'topcars_car': "^3Car",
        'topcars_uses': "^3Uses",
        'no_car_data': "No car data.",
        'elo_msg': "{uname}, your ELO is: ^2{elo}^7",
        'team_create_usage': "Usage: !team create <name>",
        'team_name_len': "Name cannot exceed 30 chars",
        'team_exists': "Team name already exists",
        'team_created': "Team ^2{name}^7 created. You are the leader (ID: {id})",
        'lang_usage': "Uso/Use: !lang <es|en>",
        'lang_options': "Idiomas/Languages: es, en",
        'vote_title': "VOTE NEXT RACE",
        'vote_time': "Time: {time}s",
        'close_btn': "Close",
        'team_info_msg': "Team: ^2{name}^7 | Points: {points} | Members: {members}",
        'team_list_title': "^3Teams List:^7\n",
        'team_request_sent': "Request sent to join ^2{name}^7",
        'team_request_exists': "You already have a pending request for this team",
        'team_request_not_found': "Request not found",
        'team_member_added': "Added ^2{uname}^7 to the team",
        'team_member_kicked': "Kicked ^2{uname}^7 from the team",
        'team_not_leader': "Only the team leader can do this",
        'team_pending_title': "Pending Requests",
        'team_no_pending': "No pending requests",
        'team_request_declined': "Declined request from {uname}",
        'team_promoted': "Promoted {uname} to leader",
        'team_usage_accept': "Usage: !team accept <username>",
        'team_usage_kick': "Usage: !team kick <username>",
        'vote_no_votes': "No votes. Restarting.",
        'vote_winner_simple': "^7WINNER: ^2{name}",
        'restart_msg': "^3Restart in {time}...",
        'admin_only_random': "Only admins can use this command",
        'admin_only': "Only admins can use this command",
        'new_config_msg': "NEW CONFIG ({source})!",
        'random_activated': "{uname} activated RANDOM config!",
        'changing_track_wait': "^3Changing track in 10 seconds...",
        # HEADERS
        'header_track': "^3Track",
        'header_car': "^3Car",
        'header_pilot': "^3Driver",
        'header_player': "^3Driver",
        'header_elo': "^3ELO",
        'header_time': "^3Time",
        'header_pos': "^3#",
        'header_team': "^3Team",
        'header_points': "^3Points",
        'header_role': "^3Role",
        'header_member': "^3Member",
        'header_user': "^3User",
        'header_date': "^3Date",
        'header_acc': "^3Acc",
        'header_dec': "^3Dec",
        'header_kick': "^3Kick",
        'header_prom': "^3Prom",
        'header_name': "^3Name",
        'header_members_short': "^3Mems",
        # Race Control
        'qual_start_msg': "^3Qualification: ^7{track} ({car_names}) ^3{qual_mins} min.",
        'race_start_msg': "^7Race: ^3{track} ^7({car_names}) ^3{laps} laps",
        'race_finished_pos': "^7{uname} finished ^3#{pos}^7. Time: ^2{t_str}",
        'race_winner': "^1VICTORY! ^7{uname} wins the race with ^2{t_str}",
        'results_separator': "^7--- ^3Results ^7---",
        'voting_remaining_msg': "^7^3{remaining}^7 races remaining until voting.",
        'qual_finished_restart': "^1Qualification Finished. Starting Race...",
        'track_empty_skip': "^3Track empty for 1 minute. Skipping Qualification...",
        'time_extra_expired': "^1Extra time expired. Starting race...",
        'qual_overtime_start': "^3Qual Finished. Waiting ^2{wait:.0f}s ^3for finishes (110% rule).",
        'session_finished': "^1Session Finished. Starting Race...",
        'qual_time_expired': "^3Time expired. Finish your lap.",
        'time_limit_reached': "^1Time limit reached. Processing results...",
        'time_limit_warn': "^3Time limit (110%): {time} (+{wait}s)",
        'api_sync_error': "^1Error syncing results with API.",
        # Cars
        'car_unknown': "Unknown",
        'btn_kick': "KICK",
        'btn_prom': "PROM",
        'header_kick': "Kick",
        'header_prom': "Prom",
        'role_leader': "Leader",
        'role_member': "Member",
        'car_all': "All",
        'car_any': "Any Car",
        'invalid_car_selection': "Invalid car selection",
        'nations_rank_title': "Nations Rank",
        'teams_rank_title': "Teams Rank",
        'records_title': "Records at {track}",
        'track_loaded': "^2Track Loaded. ^3Type /ready when ready!",
        'ui_reset_wait': "^3Reset UI... Wait...",
        'ui_reset_done': "^2UI Reset Complete.",
        'vote_random_choice': "^3No votes. Choosing random option...",
        'sys_record_msg': "^3SYSTEM RECORD! ^7{uname} at {track}: ^3{time}",
        'elo_change_msg': "^3#{pos} ^7{uname}{car}: ^3{elo} ^7({change}^7)",
        'elo_no_change_msg': "^3#{pos} ^7{uname}{car}: (No change)",
        'header_nation': "^3Nation",
        'header_wins': "^3Wins",
        'track_info': "^3Track: ^7{track} ({len} km) | ^3Wind: ^7{wind} | ^3Weather: ^7{weather}",
        'web_info': "^3Web Ranking: ^2https://lfsrank.com",
        'rank_header_pos': "^3#",
        'rank_header_pilot': "^3Driver",
        'rank_header_elo': "^3ELO",
        'rank_header_wins': "^3Wins",
        'topwins_header_pos': "^3#",
        'topwins_header_pilot': "^3Driver",
        'topwins_header_wins': "^3Wins",
        'stats_not_found': "^1Stats not found.",
        'qual_results_title': "^3--- QUALIFICATION RESULTS ---",
        'qual_no_times': "^7(No times recorded)",
        'btn_accept': "Accept",
        'btn_decline': "Decline",
        'btn_promote': "Promote",
        'err_arg_missing': "^1Missing argument.",
        'err_no_admin': "^1Only administrators can use this command.",
        'err_no_mods': "^1No mods configured.",
        'err_no_mods_id': "^1Mods configured but no IDs set.",
        'qual_start_msg_header': "^3Starting qualification session...",
        'pre_race_start_msg': "^3Qualification finished. Race starts in ^2{sec}s ^3(check setup/fuel).",
        'pre_race_first_join_msg': "^2Driver on track! ^3Race starts in ^2{sec}s^3...",
        'pre_race_tick_msg': "^3Race starting in ^2{sec}s^3...",
        'pre_race_go_msg': "^2Starting race now!",
        'pre_race_pending_msg': "^3No drivers on track. Race will start automatically when someone joins track.",
        'adm_max_races_add': "^3Max Races +1",
        'adm_max_races_sub': "^3Max Races -1",
        'adm_pre_race_add': "^3Pre-Race Delay +5s",
        'adm_pre_race_sub': "^3Pre-Race Delay -5s",
        'adm_current_val': "Current: {val}",
        'cmd_setraces_usage': "^1Usage: !setraces <number>",
        'cmd_setraces_set': "^2Max races set to: ^3{num}",
        'cmd_prerace_usage': "^1Usage: !prerace <0-120> (seconds between qual and race)",
        'cmd_prerace_set': "^2Pre-race delay set to: ^3{sec}s",
        'sched_warn_msg': "^3[EVENT] ^7{title} ^3starts in ^2{mins} min^3! ({track})",
        'sched_start_msg': "^2[EVENT STARTED] ^7{title} ^3at ^7{track}^3!",
        'sched_vote_locked': "^3Voting locked: a scheduled event is starting soon.",
        'sched_spec_min_elo': "^1Restricted event: minimum ELO {min_elo} required (yours: {elo}).",
        'sched_spec_max_elo': "^1Restricted event: max ELO {max_elo} allowed (yours: {elo}).",
        'sched_spec_not_reg': "^1Registration required first at lfsrank.com/calendar.php",
        'sched_finished_msg': "^2[EVENT COMPLETED] ^7Results for ^3{title} ^7submitted to web.",
        'sched_waiting_race_msg': "^3[EVENT] ^7Waiting for active race to finish before starting ^2{title}^3.",
        'sched_no_new_race_msg': "^3[EVENT] ^7Skipping new random race: scheduled event starting soon.",
    },
}

def get_msg(key: str, ucid: int, **kwargs) -> str:
    lang = 'es'
    with STATE.lock:
        if ucid in STATE.current_race['players']:
            lang = STATE.current_race['players'][ucid].get('language', 'es')
    
    msg = TRANSLATIONS.get(lang, TRANSLATIONS['es']).get(key, key)
    try:
        return msg.format(**kwargs)
    except KeyError:
        return msg

def broadcast_localized(key: str, **kwargs):
    """Sends a message to ALL connected players, localized to their language."""
    # Snapshot of players to avoid lock issues during iteration
    players_copy = {}
    with STATE.lock:
        players_copy = STATE.current_race['players'].copy()
        
    for ucid in players_copy.keys():
        # Handle special kwargs that might differ per user (like car names)
        # For now, we assume kwargs are static strings unless handled specifically.
        # But car names DO depend on language.
        
        # We can pass a callback in kwargs? No, too complex.
        # Simple solution: If 'car_names_bitmask' is in kwargs, we compute car_names.
        current_kwargs = kwargs.copy()
        
        if 'car_names_bitmask' in kwargs:
             bitmask = kwargs['car_names_bitmask']
             lang = players_copy[ucid].get('language', 'es')
             current_kwargs['car_names'] = get_car_names(bitmask, lang)
             # Remove bitmask from kwargs passed to format
             del current_kwargs['car_names_bitmask']

        msg = get_msg(key, ucid, **current_kwargs)
        send_message(msg, ucid)

# --- CAR AND TRACK LISTS ---
# CORRECTED AND SORTED CAR_LIST
CAR_LIST = {
    1: "XFG",
    2: "XRG",
    4: "XRT",
    8: "RB4",
    16: "FXO",
    32: "LX4",
    64: "LX6",
    128: "MRT",
    256: "UF1",
    512: "RAC",
    1024: "FZ5",
    2048: "FOX",
    4096: "XFR",
    8192: "UFR",
    16384: "FO8",
    32768: "FXR",   # FIXED (Previously FZR was here)
    65536: "XRR",
    131072: "FZR",  # FIXED (Previously FXR was here)
    262144: "BF1",
    524288: "FBM"
}

BALANCED_CLASSES = [
    {"name": "UF1", "cars": ["UF1"], "code": 256},
    {"name": "XFG", "cars": ["XFG"], "code": 1},
    {"name": "XRG", "cars": ["XRG"], "code": 2},
    {"name": "XFG + XRG", "cars": ["XFG", "XRG"], "code": 1+2},
    {"name": "LX4", "cars": ["LX4"], "code": 32},
    {"name": "LX6", "cars": ["LX6"], "code": 64},
    {"name": "RB4", "cars": ["RB4"], "code": 8},
    {"name": "FXO", "cars": ["FXO"], "code": 16},
    {"name": "XRT", "cars": ["XRT"], "code": 4},
    {"name": "RAC", "cars": ["RAC"], "code": 512},
    {"name": "FZ5", "cars": ["FZ5"], "code": 1024},
    {"name": "RAC + FZ5", "cars": ["RAC", "FZ5"], "code": 512+1024},
    {"name": "UFR", "cars": ["UFR"], "code": 8192},
    {"name": "XFR", "cars": ["XFR"], "code": 4096},
    {"name": "UFR + XFR", "cars": ["UFR", "XFR"], "code": 8192+4096},
    {"name": "FXR", "cars": ["FXR"], "code": 32768},     # FIXED
    {"name": "XRR", "cars": ["XRR"], "code": 65536},     # OK
    {"name": "FZR", "cars": ["FZR"], "code": 131072},    # FIXED
    {"name": "GTR Mix", "cars": ["FXR", "XRR", "FZR"], "code": 229376}, # Sum of the 3
    {"name": "MRT", "cars": ["MRT"], "code": 128},
    {"name": "FBM", "cars": ["FBM"], "code": 524288},
    {"name": "FOX", "cars": ["FOX"], "code": 2048},
    {"name": "FO8", "cars": ["FO8"], "code": 16384},
    {"name": "BF1", "cars": ["BF1"], "code": 262144},
]

VALID_TRACKS = [
    "BL1", "BL1R", "BL2", "BL2R", "BL3", "BL3R",
    "SO1", "SO1R", "SO2", "SO2R", "SO3", "SO3R", "SO4", "SO4R", "SO5", "SO5R", "SO6", "SO6R",
    "FE1", "FE1R", "FE2", "FE2R", "FE3", "FE3R", "FE4", "FE4R", "FE5", "FE5R", "FE6", "FE6R",
    "KY1", "KY1R", "KY2", "KY2R", "KY3", "KY3R", 
    "KY4", "KY4R", "KY5", "KY5R", "KY6", "KY6R", "KY7", "KY7R", "KY8", "KY8R",
    "WE1", "WE1R", "WE2", "WE2R", "WE4", "WE4R", "WE5", "WE5R", "WE6", "WE6R", "WE7", "WE7R",
    "AS1", "AS1R", "AS2", "AS2R", "AS3", "AS3R", "AS4", "AS4R", "AS5", "AS5R", "AS6", "AS6R", "AS7", "AS7R", "AS8", "AS8R", "AS9", "AS9R",
    "RO1", "RO2", "RO3", "RO4", "RO5", "RO6", "RO7", "RO8", "RO9", "RO10", "RO11"
]

RALLY_TRACKS = ["BL3", "BL3R", "FE5", "FE5R", "FE6", "FE6R"]
TARMAC_TRACKS = [t for t in VALID_TRACKS if t not in RALLY_TRACKS]
NO_LIGHTS_CAR_MASK = 128 | 524288 | 2048 | 16384 | 262144  # MRT, FBM, FOX, FO8, BF1

def _track_has_floodlights(track: str) -> bool:
    t_up = str(track or "").strip().upper()
    if not t_up:
        return True
    # Rockingham has no floodlights; Fern Bay has unlit sections (Scawen 0.8); BL3 is rallycross
    if t_up.startswith("RO") or t_up.startswith("FE") or t_up in RALLY_TRACKS:
        return False
    return True

# Classes that must stay on Tarmac (Slicks, Formula, Kart)
TARMAC_ONLY_CLASSES = [
    "U17", "GTR", "UFR", "XFR", "UFR + XFR", "FXR", "XRR", "FZR", "GTR Mix",
    "MRT", "FBM", "FOX", "FO8", "BF1",
    "GT3", "GT4", "MOD_GTR", "JGT", "TOURING", "MOD_FORMULA", "MOD_F1", "PROTOTYPE", "BIKE", "STREET"
]

# Small/Kart tracks (No big cars here)
SMALL_TRACKS = ["WE4", "WE4R", "WE5", "WE5R", "AS1", "AS1R", "RO6", "RO7", "RO11", "KY8", "KY8R"]
# Big/Fast classes that shouldn't race on small tracks
BIG_CLASSES = [
    "U17", "GTR", "UFR", "XFR", "UFR + XFR", "FXR", "XRR", "FZR", "GTR Mix", "FO8", "BF1",
    "GT3", "GT4", "MOD_GTR", "JGT", "MOD_FORMULA", "MOD_F1", "PROTOTYPE"
]

# Track Lengths in KM (Approx)
TRACK_LENGTHS = {
    "BL1": 3.3, "BL2": 3.3, "BL3": 1.8,
    "SO1": 2.0, "SO2": 2.0, "SO3": 1.3, "SO4": 4.0, "SO5": 3.1, "SO6": 2.9,
    "FE1": 1.6, "FE2": 3.1, "FE3": 3.5, "FE4": 6.6, "FE5": 2.0, "FE6": 0.7,
    "KY1": 3.0, "KY2": 5.2, "KY3": 7.4,
    "KY4": 9.9, "KY5": 3.1, "KY6": 3.0, "KY7": 7.7, "KY8": 2.1,
    "WE1": 4.4, "WE2": 5.8, "WE4": 0.5, "WE5": 1.3,
    "WE6": 5.7, "WE7": 4.4,
    "AS1": 1.9, "AS2": 3.1, "AS3": 5.6, "AS4": 8.1, "AS5": 8.8, "AS6": 8.0, "AS7": 5.2,
    "AS8": 5.4, "AS9": 3.9,
    "RO1": 3.1, "RO2": 2.7, "RO3": 2.4, "RO4": 3.3, "RO5": 1.0, "RO6": 1.6, "RO7": 3.9, "RO8": 3.6, "RO9": 2.2, "RO10": 4.1, "RO11": 2.7
}

# Est Avg Speed in KM/H (Conservative estimates)
CLASS_SPEEDS = {
    "UF1": 105, "XFG": 130, "XRG": 130, "XFG + XRG": 130, "GTI": 130,
    "RB4": 150, "FXO": 160, "XRT": 160, "TBO": 158, "LX4": 150, "LX6": 160, "LRF": 158,
    "RAC": 165, "FZ5": 170, "RAC + FZ5": 168,
    "MRT": 110, "FBM": 170, "FOX": 180,
    "XFR": 190, "UFR": 190, "UFR + XFR": 190, "U17": 190,
    "FXR": 195, "XRR": 195, "FZR": 195, "GTR": 195, "GTR Mix": 195,
    "FO8": 220, "BF1": 250,
    "GT3": 195, "GT4": 180, "MOD_GTR": 190, "JGT": 195,
    "TOURING": 165, "RALLY": 140, "MOD_FORMULA": 205, "MOD_F1": 245,
    "PROTOTYPE": 225, "BIKE": 175, "BUGGY": 115, "STREET": 145
}
def get_expected_lap_time_ms(track: str, class_name: str) -> float:
    base_track = track[:3]
    if track.startswith("RO") and len(track) >= 4 and track[2:4].isdigit():
        base_track = track[:4]
        
    if track.endswith("R") and track not in TRACK_LENGTHS:
         if track[:-1] in TRACK_LENGTHS:
             base_track = track[:-1]
             
    try:
        conn = get_db_connection()
        if conn:
            with conn.cursor() as c:
                target_cars = []
                for cls in BALANCED_CLASSES:
                    if cls['name'] == class_name:
                        target_cars = cls['cars']
                        break
                
                if not target_cars and class_name in CLASS_SPEEDS:
                     target_cars = [class_name]

                if target_cars:
                    placeholders = ', '.join(['%s'] * len(target_cars))
                    query = f"SELECT AVG(lap_time) FROM track_records WHERE track = %s AND car IN ({placeholders}) AND lap_time > 20000"
                    c.execute(query, [track] + target_cars)
                    row = c.fetchone()
                    if row and row[0]:
                        return float(row[0])
    except Exception as e:
        logging.error(f"Error fetching historical lap data for expected time: {e}")
    finally:
        if 'conn' in locals() and conn: conn.close()

    # Fallback to length / speed calculation
    length_km = max(0.4, float(TRACK_LENGTHS.get(base_track, TRACK_LENGTHS.get(track, 3.0)) or 3.0))
    speed_kmh = CLASS_SPEEDS.get(class_name, 150)
    expected_hours = length_km / speed_kmh
    return expected_hours * 3600.0 * 1000.0


def calculate_laps(track: str, class_name: str, duration_min: int = 10, avg_w_per_kg: Optional[float] = None) -> int:
    # Handle Reverse/Club suffix (assume same length approx, or strip)
    # BL1R -> BL1. BL2C is gone.
    base_track = track[:3] # BL1, SO4
    # Handling numeric suffixes > 9 (RO10, RO11) -> 4 chars
    if track.startswith("RO") and len(track) >= 4 and track[2:4].isdigit():
        base_track = track[:4]
    elif track.startswith("AS") and len(track) >= 4 and track[2:4].isdigit(): # AS10? No.
         pass
    
    # Strip 'R' if at end and not part of name (RO11R?)
    if track.endswith("R") and track not in TRACK_LENGTHS: # Simple strip check
         if track[:-1] in TRACK_LENGTHS:
             base_track = track[:-1]
    
    # Try to get average lap time from DB
    avg_lap_msg = ""
    try:
        conn = get_db_connection()
        if conn:
            with conn.cursor() as c:
                # Map class_name to car codes if possible, or just query by car IN (...)
                # CLASS_SPEEDS keys are "UF1", "XFG + XRG", etc.
                # Need to resolve class string to list of cars
                target_cars = []
                # Find matching class in BALANCED_CLASSES to get exact car list
                for cls in BALANCED_CLASSES:
                    if cls['name'] == class_name:
                        target_cars = cls['cars'] # e.g. ['XFG', 'XRG']
                        break
                
                if not target_cars and class_name in CLASS_SPEEDS:
                     # Fallback if class_name matches a car name exactly
                     target_cars = [class_name]

                if target_cars:
                    placeholders = ', '.join(['%s'] * len(target_cars))
                    query = f"SELECT AVG(lap_time) FROM track_records WHERE track = %s AND car IN ({placeholders}) AND lap_time > 20000"
                    c.execute(query, [track] + target_cars)
                    row = c.fetchone()
                    if row and row[0]:
                        avg_lap_display = float(row[0])
                        # If we have avg lap, use it!
                        # Laps = Duration / AvgLap
                        laps = int((duration_min * 60 * 1000) / avg_lap_display)
                        logging.info(f"Using Historical Data for {track} ({class_name}): Avg Lap {avg_lap_display/1000:.2f}s -> {laps} laps")
                        return max(2, laps)
    except Exception as e:
        logging.error(f"Error fetching historical lap data: {e}")
    finally:
        if conn: conn.close()

    length_km = max(0.4, float(TRACK_LENGTHS.get(base_track, TRACK_LENGTHS.get(track, 3.0)) or 3.0))
    cls_tokens = [tok.strip().upper() for tok in str(class_name or "").split("+") if tok.strip()]
    token_speeds = [CLASS_SPEEDS[tok] for tok in cls_tokens if tok in CLASS_SPEEDS]
    speed_kmh = max(token_speeds) if token_speeds else CLASS_SPEEDS.get(class_name, 150)
    if avg_w_per_kg is not None and float(avg_w_per_kg) > 0:
        wpkg_speed = max(90, min(250, int(68 + 5.6 * math.sqrt(max(10.0, float(avg_w_per_kg))))))
        aero_classes = {"GT3", "GT4", "JGT", "PROTOTYPE", "MOD_F1"}
        if len(cls_tokens) > 1:
            speed_kmh = max(speed_kmh, wpkg_speed)
        elif any(tok in aero_classes for tok in cls_tokens):
            speed_kmh = max(wpkg_speed, speed_kmh)
        elif "BIKE" in cls_tokens:
            speed_kmh = min(210, wpkg_speed)
        else:
            speed_kmh = wpkg_speed

    dist_needed = (speed_kmh * duration_min) / 60.0
    laps = int(round(dist_needed / length_km))
    return max(2, laps) # Minimum 2 laps


# --- Check if is admin ---
def is_admin(uname: str, ucid: int = -1) -> bool:
    # 1. Check Hardcoded/Config Admin List
    if uname and uname.lower() in [admin.lower() for admin in STATE.admin_list]:
        logging.info(f"DEBUG: is_admin TRUE (List match) for {uname}")
        return True
    
    # 2. Check InSim Admin Flag (if UCID provided)
    if ucid >= 0:
        with STATE.lock:
             if ucid in STATE.current_race['players']:
                 if STATE.current_race['players'][ucid].get('admin', False):
                     logging.info(f"DEBUG: is_admin TRUE (InSim Flag) for {uname} (UCID {ucid})")
                     return True
    
    logging.info(f"DEBUG: is_admin FALSE for {uname} (UCID {ucid}). Admins: {STATE.admin_list}")
    return False

# --- Base Categories for Multi-Class ---
BASE_CATEGORIES = [
    {"name": "GTI", "cars": ["XFG", "XRG"], "code": 1 | 2},
    {"name": "TBO", "cars": ["XRT", "RB4", "FXO"], "code": 4 | 8 | 16},
    {"name": "GTR", "cars": ["FXR", "XRR", "FZR"], "code": 32768 | 65536 | 131072},
    {"name": "U17", "cars": ["UFR", "XFR"], "code": 8192 | 4096},
    {"name": "LRF", "cars": ["LX4", "LX6", "RAC"], "code": 32 | 64 | 512},
    {"name": "UF1", "cars": ["UF1"], "code": 256},
    {"name": "FZ5", "cars": ["FZ5"], "code": 1024},
    {"name": "MRT", "cars": ["MRT"], "code": 128},
    {"name": "FBM", "cars": ["FBM"], "code": 524288},
    {"name": "FOX", "cars": ["FOX"], "code": 2048},
    {"name": "FO8", "cars": ["FO8"], "code": 16384},
    {"name": "BF1", "cars": ["BF1"], "code": 262144}
]

MOD_CATEGORY_NAMES = [
    "GT3", "GT4", "MOD_GTR", "JGT", "TOURING", "RALLY",
    "MOD_FORMULA", "MOD_F1", "PROTOTYPE", "BIKE", "BUGGY", "STREET"
]
ALL_CATEGORY_NAMES = [c["name"] for c in BASE_CATEGORIES] + MOD_CATEGORY_NAMES

MOD_CATEGORY_MAX_CARS = {
    "GT3": 6, "GT4": 5, "MOD_GTR": 4, "JGT": 6,
    "TOURING": 4, "RALLY": 4, "MOD_FORMULA": 3, "MOD_F1": 3,
    "PROTOTYPE": 5, "BIKE": 5, "BUGGY": 3, "STREET": 4
}

CATEGORY_ALIASES = {
    "XFG": "GTI", "XRG": "GTI",
    "XRT": "TBO", "RB4": "TBO", "FXO": "TBO",
    "XRR": "GTR", "FXR": "GTR", "FZR": "GTR",
    "UFR": "U17", "XFR": "U17",
    "LX4": "LRF", "LX6": "LRF", "RAC": "LRF",
    "GT": "MOD_GTR", "MODGTR": "MOD_GTR",
    "FORMULA": "MOD_FORMULA", "MODFORMULA": "MOD_FORMULA",
    "F1": "MOD_F1", "MODF1": "MOD_F1",
    "PROTO": "PROTOTYPE", "PROTOTYPES": "PROTOTYPE", "LMP": "PROTOTYPE",
    "BIKES": "BIKE", "MOTO": "BIKE", "MOTOS": "BIKE",
    "TCR": "TOURING", "SUPERGT": "JGT", "JGTC": "JGT",
    "BUGGIES": "BUGGY", "OFFROAD": "BUGGY"
}

def _resolve_mod_category(mod: Dict) -> str:
    cat = str(mod.get("category") or "").strip().upper()
    if cat == "OTHER":
        return "OTHER"
    if cat in MOD_CATEGORY_NAMES:
        return cat
    lfs_cls = str(mod.get("lfs_class") or "").strip()
    cls_map = {
        "GT": "MOD_GTR",
        "Formula": "MOD_FORMULA",
        "Formula SAE": "MOD_FORMULA",
        "Formula 1": "MOD_F1",
        "Prototype": "PROTOTYPE",
        "Bike": "BIKE",
        "Buggy": "BUGGY",
        "Touring car": "TOURING",
        "Saloon car": "STREET",
    }
    return cls_map.get(lfs_cls, "STREET")

def _normalize_category_arg(arg: str) -> Optional[str]:
    if not arg:
        return None
    up = arg.strip().upper()
    if up in ALL_CATEGORY_NAMES:
        return up
    return CATEGORY_ALIASES.get(up)

def _select_balanced_mod_rivals(items: List[Dict], max_cars: int) -> List[Dict]:
    if not items:
        return []
    with_wpkg = [it for it in items if it.get("w_per_kg")]
    seed = random.choice(with_wpkg if with_wpkg else items)
    if max_cars <= 1 or len(items) <= 1:
        return [seed]

    if seed.get("w_per_kg"):
        sw = float(seed["w_per_kg"])
        peers = [it for it in items if it["id"] != seed["id"] and it.get("w_per_kg")]
        in_band = [
            it for it in peers
            if abs(float(it["w_per_kg"]) - sw) / max(sw, 1.0) <= 0.22
        ]
        if not in_band and sw >= 80:
            widened = [
                it for it in peers
                if abs(float(it["w_per_kg"]) - sw) / max(sw, 1.0) <= 0.28
            ]
            widened.sort(key=lambda it: (0 if it.get("drive") == seed.get("drive") else 1, abs(float(it["w_per_kg"]) - sw)))
            lo, hi = sw, sw
            for it in widened:
                w = float(it["w_per_kg"])
                nlo, nhi = min(lo, w), max(hi, w)
                if nhi / max(nlo, 1.0) <= 1.60:
                    in_band.append(it)
                    lo, hi = nlo, nhi

        if not in_band:
            return [seed]

        in_band.sort(key=lambda it: (0 if it.get("drive") == seed.get("drive") else 1, abs(float(it["w_per_kg"]) - sw)))
        need = max_cars - 1
        if len(in_band) <= need:
            chosen_peers = in_band
        else:
            tight_pool = in_band[:max(need, 2 * need)]
            chosen_peers = random.sample(tight_pool, need)
        return [seed] + chosen_peers

    return items if len(items) <= max_cars else random.sample(items, max_cars)


def _build_mod_category_pool(allowed_classes: List[str], ignore_filter: bool = False) -> List[Dict]:
    grouped: Dict[str, List[Dict]] = {}
    with STATE.lock:
        mods_snapshot = list(STATE.mods)
    for m in mods_snapshot:
        mid = str(m.get("id") or "").strip().upper()
        if not mid:
            continue
        cat = _resolve_mod_category(m)
        if cat == "OTHER":
            continue
        default_lights = cat not in ("MOD_FORMULA", "MOD_F1")
        default_dirt = cat in ("RALLY", "BUGGY")
        grouped.setdefault(cat, []).append({
            "name": m.get("name") or mid,
            "id": mid,
            "w_per_kg": m.get("w_per_kg"),
            "drive": m.get("drive"),
            "has_headlights": bool(m["has_headlights"]) if "has_headlights" in m else default_lights,
            "dirt_capable": bool(m["dirt_capable"]) if "dirt_capable" in m else default_dirt,
        })

    pool = []
    for cat in MOD_CATEGORY_NAMES:
        items = grouped.get(cat)
        if not items:
            continue
        if not ignore_filter and allowed_classes and cat not in allowed_classes:
            continue
        pick_n = min(len(items), MOD_CATEGORY_MAX_CARS.get(cat, 4))
        chosen = _select_balanced_mod_rivals(items, pick_n)
        wpkgs = [float(it["w_per_kg"]) for it in chosen if it.get("w_per_kg")]
        avg_wpkg = round(sum(wpkgs) / len(wpkgs), 1) if wpkgs else None
        pool.append({
            "name": cat,
            "cars": [it["name"] for it in chosen],
            "code": 0,
            "mod_ids": [it["id"] for it in chosen],
            "is_mod_cat": True,
            "has_headlights": all(it.get("has_headlights", True) for it in chosen),
            "dirt_capable": all(it.get("dirt_capable", False) for it in chosen),
            "avg_w_per_kg": avg_wpkg,
        })
    return pool

SMART_MULTICLASS_GROUPS = [
    ["PROTOTYPE", "GT3", "GT4", "JGT"],
    ["PROTOTYPE", "GT3", "GTR", "U17"],
    ["GT3", "GT4", "MOD_GTR", "TOURING"],
    ["JGT", "GT3", "GT4", "MOD_GTR"],
    ["GTR", "U17", "TBO", "GTI"],
    ["TOURING", "STREET", "TBO", "GTI"],
    ["MOD_GTR", "FZ5", "LRF", "TBO"],
    ["LRF", "FZ5", "TBO", "GTI"],
    ["TBO", "GTI", "UF1", "STREET"],
    ["RALLY", "BUGGY", "TBO", "GTI"],
    ["RALLY", "BUGGY", "LRF", "UF1"],
    ["MOD_F1", "MOD_FORMULA", "BF1", "FO8"],
    ["MOD_FORMULA", "FO8", "FOX", "FBM"],
    ["FOX", "FBM", "MRT"],
]

def _select_multiclass_categories(chosen_pool: List[Dict], num_to_pick: int, smart_multi: bool) -> List[Dict]:
    count = max(1, min(num_to_pick, len(chosen_pool)))
    if count <= 1 or not smart_multi:
        return random.sample(chosen_pool, count)

    pool_by_name = {c["name"]: c for c in chosen_pool}
    eligible = []
    for grp in SMART_MULTICLASS_GROUPS:
        avail = [pool_by_name[name] for name in grp if name in pool_by_name]
        if len(avail) >= count:
            eligible.append(avail)

    if eligible:
        grp_avail = random.choice(eligible)
        return random.sample(grp_avail, count)

    return random.sample(chosen_pool, count)

def _collect_classes_with_fair_mod_cap(selected_classes: List[Dict], max_mods: int = 6):
    cls_code = 0
    std_car_names = []
    combined_class_names = []
    wpkg_values = []
    mod_buckets = []
    seen_ids = set()

    for c in selected_classes:
        cls_code |= c['code']
        combined_class_names.append(c['name'])
        if c.get('avg_w_per_kg'):
            wpkg_values.append(float(c['avg_w_per_kg']))

        m_ids = list(c.get('mod_ids') or ([] if not c.get('mod_id') else [c['mod_id']]))
        c_names = list(c.get('cars') or [])
        if m_ids:
            bucket = []
            for idx, mid in enumerate(m_ids):
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
                mname = c_names[idx] if idx < len(c_names) else mid
                bucket.append((mid, mname))
            if bucket:
                mod_buckets.append(bucket)
        else:
            std_car_names.extend(c_names)

    total_mods = sum(len(b) for b in mod_buckets)
    if total_mods > max_mods and mod_buckets:
        k = len(mod_buckets)
        quotas = [min(len(b), max_mods // k) for b in mod_buckets]
        rem = max_mods - sum(quotas)
        while rem > 0:
            spare_idxs = [i for i, b in enumerate(mod_buckets) if quotas[i] < len(b)]
            if not spare_idxs:
                break
            random.shuffle(spare_idxs)
            progressed = False
            for i in spare_idxs:
                if rem <= 0:
                    break
                quotas[i] += 1
                rem -= 1
                progressed = True
            if not progressed:
                break
        kept_buckets = [
            b if len(b) <= q else random.sample(b, q)
            for b, q in zip(mod_buckets, quotas) if q > 0
        ]
    else:
        kept_buckets = mod_buckets

    mod_ids = [mid for b in kept_buckets for mid, _ in b]
    kept_mod_names = [mname for b in kept_buckets for _, mname in b]
    car_names_list = std_car_names + kept_mod_names
    avg_w_per_kg = round(max(wpkg_values), 1) if len(wpkg_values) > 1 else (round(wpkg_values[0], 1) if wpkg_values else None)
    return cls_code, car_names_list, mod_ids, combined_class_names, avg_w_per_kg

# --- Generate balanced configuration ---
def generate_balanced_config(
    allow_mods: Optional[bool] = None,
    allow_standard: bool = True,
    forced_category: Optional[str] = None,
    _depth: int = 0
) -> Dict:
    if allow_mods is None:
        with STATE.lock:
            allow_mods = bool(STATE.config.get('allow_mods', True))

    # Check for Admin Override
    override_cars = getattr(STATE, 'allowed_cars_filter', None) if not forced_category else None
    mod_id = None
    has_headlights = True
    requires_tarmac = False
    avg_w_per_kg = None
    
    if override_cars:
        # User defined cars
        cls_code = override_cars
        cls_name = "Admin Selection"
        has_headlights = not bool(cls_code & NO_LIGHTS_CAR_MASK)
        # We don't easily know if it's TARMAC or RALLY without looking up cars.
        possible_tracks = VALID_TRACKS
    else:
        # 1. Read Multi-Class Config from STATE
        with STATE.lock:
            max_multi = int(STATE.config.get('max_multi_class', 1))
            fixed_multi = bool(STATE.config.get('multi_class_fixed', False))
            smart_multi = bool(STATE.config.get('multi_class_smart', True))
            allowed_classes = list(STATE.config.get('allowed_classes', []))
        
        forced_norm = _normalize_category_arg(forced_category) if forced_category else None
        num_classes = 1 if forced_norm else (max_multi if fixed_multi else random.randint(1, max(1, max_multi)))
        
        # 2. Build Pools
        pool_std = []
        if allow_standard or (forced_norm and forced_norm in [c['name'] for c in BASE_CATEGORIES]):
            for c in BASE_CATEGORIES:
                if forced_norm:
                    if c['name'] == forced_norm:
                        pool_std.append(c)
                elif not allowed_classes or c['name'] in allowed_classes:
                    pool_std.append(c)
                    
        pool_mods = []
        if allow_mods or (forced_norm and forced_norm in MOD_CATEGORY_NAMES):
            all_mod_cats = _build_mod_category_pool(allowed_classes, ignore_filter=bool(forced_norm))
            for mc in all_mod_cats:
                if forced_norm:
                    if mc['name'] == forced_norm:
                        pool_mods.append(mc)
                else:
                    pool_mods.append(mc)
        
        # Combine pools if both are allowed
        chosen_pool = []
        if forced_norm:
            chosen_pool = pool_mods if forced_norm in MOD_CATEGORY_NAMES else pool_std
        elif allow_mods and allow_standard:
            chosen_pool = pool_std + pool_mods
        elif allow_mods:
            chosen_pool = pool_mods
        else:
            chosen_pool = pool_std
            
        if not chosen_pool:
            chosen_pool = BASE_CATEGORIES # Fallback
            
        # 3. Select Multiple Classes (Smart compatible groups or Free Mix)
        num_to_pick = min(num_classes, len(chosen_pool))
        selected_classes = _select_multiclass_categories(chosen_pool, num_to_pick, smart_multi)
        
        # 4. Combine them (fairly cap mod_ids at 6 max so /mods=... stays under 63-byte IS_MST limit)
        cls_code, car_names_list, mod_ids, combined_class_names, avg_w_per_kg = _collect_classes_with_fair_mod_cap(
            selected_classes, max_mods=6
        )
        cls_name = " + ".join(combined_class_names)
        if len(car_names_list) <= 3:
            car_names = " + ".join(car_names_list)
        else:
            car_names = f"{cls_name} ({len(car_names_list)} cars)"
        mod_id = ",".join(mod_ids) if mod_ids else None
        has_headlights = all(
            c.get("has_headlights", True)
            and (c["name"] not in ("MRT", "FBM", "FOX", "FO8", "BF1", "MOD_FORMULA", "MOD_F1"))
            for c in selected_classes
        )
    
        # Filter tracks based on class type (keep RALLY and BUGGY eligible for Rally tracks)
        possible_tracks = VALID_TRACKS
        
        # If any selected class requires tarmac or is a big class, restrict tracks
        requires_tarmac = any(
            (c["name"] in TARMAC_ONLY_CLASSES)
            or (c.get("is_mod_cat") and not c.get("dirt_capable", False))
            for c in selected_classes
        )
        is_big = any(c in BIG_CLASSES for c in combined_class_names)
        all_rally_offroad = all(c["name"] in ("RALLY", "BUGGY") for c in selected_classes)
        
        if requires_tarmac:
            possible_tracks = TARMAC_TRACKS
            
        if is_big:
            possible_tracks = [t for t in possible_tracks if t not in SMALL_TRACKS]

        if not requires_tarmac and all_rally_offroad and RALLY_TRACKS:
            if random.random() < 0.5:
                possible_tracks = list(RALLY_TRACKS)

    if not possible_tracks: possible_tracks = VALID_TRACKS # Fallback
    
    track = random.choice(possible_tracks)

    if (
        track == STATE.previous_track
        and cls_code == STATE.previous_allowed_cars
        and mod_id == getattr(STATE, 'previous_mod_id', None)
    ):
         # Avoid recursion depth issues if only 1 option exists
         if override_cars or _depth >= 5:
             pass 
         else:
             return generate_balanced_config(
                 allow_mods=allow_mods,
                 allow_standard=allow_standard,
                 forced_category=forced_category,
                 _depth=_depth + 1
             )
             
    # Resolve car names (Optional, for display)
    if override_cars:
       # Reconstruct names from bitmask
        CAR_BITMASKS = {
            'XFG': 1, 'XRG': 2, 'XRT': 4, 'RB4': 8, 'FXO': 16, 'LX4': 32, 'LX6': 64, 'MRT': 128,
            'UF1': 256, 'RAC': 512, 'FZ5': 1024, 'FOX': 2048, 'XFR': 4096, 'UFR': 8192, 'FO8': 16384,
            'FXR': 32768, 'XRR': 65536, 'FZR': 131072, 'BF1': 262144, 'FBM': 524288
        }
        found = []
        for name, mask in CAR_BITMASKS.items():
            if (cls_code & mask): found.append(name)
        car_names = " + ".join(found)
    else:
        pass # Already combined above

    return {
        "track": track,
        "cars": cls_code,
        "name": f"{track} - {car_names}",
        "class": cls_name,
        "mod_id": mod_id,
        "has_headlights": has_headlights,
        "dirt_capable": not requires_tarmac,
        "avg_w_per_kg": avg_w_per_kg,
    }

# --- Generate voting options (AHORA 5 OPCIONES) ---
def generate_random_voting_options() -> List[Dict]:
    options = []
    used = set()
    attempts = 0
    while len(options) < 5 and attempts < 40: # CAMBIO: 5 opciones en lugar de 10
        attempts += 1
        config = generate_balanced_config()
        key = (config["track"], config["cars"], config.get("mod_id") or "")
        if key in used: continue
        used.add(key)
        options.append({
            "name": config["name"],
            "track": config["track"],
            "cars": config["cars"],
            "mod_id": config.get("mod_id"),
            "class": config.get("class"),
            "has_headlights": config.get("has_headlights", True),
            "dirt_capable": config.get("dirt_capable", False),
            "avg_w_per_kg": config.get("avg_w_per_kg"),
        })
    return options
def set_random_configuration(source: str = "auto", allow_mods: Optional[bool] = None, allow_standard: bool = True, config: Dict = None, forced_category: Optional[str] = None):
    with STATE.lock:
        if source != "scheduled" and (
            getattr(STATE, 'scheduled_event_lock_voting', False)
            or getattr(STATE, 'active_scheduled_event', None) is not None
        ):
            if source in ("empty_server_rotation", "voting", "auto"):
                logging.info(f"Ignored set_random_configuration({source}): scheduled event imminent or active.")
                return
        if getattr(STATE, 'track_change_in_progress', False):
            logging.info("Ignored set_random_configuration: already in progress.")
            return
        STATE.track_change_in_progress = True
        if STATE.qual_timer:
            STATE.qual_timer.cancel()
            STATE.qual_timer = None
        STATE.current_race['status'] = 'idle'
        STATE.current_race['qual_end_ts'] = 0
        STATE.current_race['pre_race_end_ts'] = 0
        STATE.current_race['race_token'] = time.time()
        STATE.qual_temporarily_disabled = False
    
    # 1. Force End of current session
    send_message("/end")
    time.sleep(1.0)
    
    if config is None:
        config = generate_balanced_config(allow_mods=allow_mods, allow_standard=allow_standard, forced_category=forced_category)
    logging.info(f"{source.upper()} -> Config: {config['name']}")
    
    # 2. Apply New Config
    
    # 2. Apply New Config
    base_cars = config.get('cars', 0)
    mod_ids = config.get('mod_id')

    # Clear UI just to be safe
    for btn_id in range(0, 255):
        send_packet(struct.pack('<BBBBBBBB', 2, 42, 0, 1, 0, btn_id, 0, 0))
    
    send_message("/mods=NONE")
    time.sleep(0.1)

    if mod_ids:
        mods_str = mod_ids.replace(",", "+")
        send_message(f"/mods={mods_str}")
        logging.info(f"Set Mods: {mods_str}")
        time.sleep(0.2)

    if base_cars > 0:
        # Translate bitmask to string of names for LFS chat command
        CAR_BITMASKS = {
            'XFG': 1, 'XRG': 2, 'XRT': 4, 'RB4': 8, 'FXO': 16, 'LX4': 32, 'LX6': 64, 'MRT': 128,
            'UF1': 256, 'RAC': 512, 'FZ5': 1024, 'FOX': 2048, 'XFR': 4096, 'UFR': 8192, 'FO8': 16384,
            'FXR': 32768, 'XRR': 65536, 'FZR': 131072, 'BF1': 262144, 'FBM': 524288
        }
        found_cars = [name for name, mask in CAR_BITMASKS.items() if (base_cars & mask)]
        cars_str = "+".join(found_cars)
        
        send_message(f"/cars {cars_str}")
        logging.info(f"Set Cars: {cars_str} (Mask: {base_cars})")
        time.sleep(0.2)
    elif mod_ids:
        # Only mods allowed, disable all base cars
        send_message("/cars=NONE")
        logging.info("Set Cars: NONE (Mods Only)")
        time.sleep(0.2)
    else:
        # Fallback if no cars found
        logging.error("No cars found in config!")
        send_message("/cars XFG")
        
    time.sleep(0.5)

    # ALIGNMENT WITH VOTING: Wait 10s before changing track
    broadcast_localized('changing_track_wait')
    time.sleep(10.0)
    
    # --- Logic: Determine Headlights & Safe Lighting/Weather ---
    NO_LIGHTS_CLASSES = ["MRT", "FBM", "FOX", "FO8", "BF1", "MOD_FORMULA", "MOD_F1", "FORMULA"]
    has_headlights = config.get('has_headlights')
    if not isinstance(has_headlights, bool):
        has_headlights = True
    if base_cars & NO_LIGHTS_CAR_MASK:
        has_headlights = False
    cfg_cls_up = str(config.get('class') or '').upper()
    cfg_name_up = str(config.get('name') or '').upper()
    if any(c in cfg_cls_up or c in cfg_name_up for c in NO_LIGHTS_CLASSES):
        has_headlights = False
    track_has_flood = _track_has_floodlights(config['track'])

    # Randomize or use event overrides for Wind (0: None/Low, 1: Low/High, 2: Strong)
    wind_ov = config.get('wind')
    if wind_ov is not None and str(wind_ov).strip() in ('0', '1', '2'):
        r_wind = int(wind_ov)
    else:
        r_wind = random.randint(0, 2)

    # Randomize or use event overrides for Weather (1: Day, 2: Sunset, 3: Night)
    allowed_weather = [1, 2] if (not has_headlights and not track_has_flood) else [1, 2, 3]
    weather_ov = config.get('weather')
    if weather_ov is not None and str(weather_ov).strip() in ('1', '2', '3'):
        w_req = int(weather_ov)
        r_weather = w_req if w_req in allowed_weather else 2
    else:
        r_weather = random.choice(allowed_weather)

    # Set Track & Weather (IS_MST)
    if config.get('qual_mins') is not None and int(config.get('qual_mins')) >= 0:
        qual_mins = min(60, int(config.get('qual_mins')))
    else:
        qual_mins = STATE.config.get('qualify_duration', 8)

    if config.get('laps') is not None and int(config.get('laps')) > 0:
        laps = int(config.get('laps'))
    else:
        race_laps_cfg = STATE.config.get('race_laps', 0)
        laps = race_laps_cfg if race_laps_cfg > 0 else calculate_laps(
            config['track'],
            config.get('class') or config['name'],
            10,
            avg_w_per_kg=config.get('avg_w_per_kg'),
        )
    
    # Command: /track [TRACK] [WEATHER] /qual [MINS] /laps [LAPS] /wind [WIND]
    cmd_str = f"/track {config['track']} /weather {r_weather} /qual {qual_mins} /laps {laps} /wind {r_wind}"
    send_message(cmd_str)
    # track_cmd = cmd_str.encode('latin-1')
    # track_cmd_padded = track_cmd.ljust(64, b'\x00')
    # send_packet(struct.pack('<BBBB64s', 17, 13, 0, 0, track_cmd_padded)) 
    
    # WAIT FOR TRACK LOAD (stop waiting early once track loads, then settle)
    target_track_upper = str(config['track']).upper()
    load_start = time.time()
    while time.time() - load_start < 8.0:
        time.sleep(0.5)
        elapsed = time.time() - load_start
        with STATE.lock:
            cur_t = str(getattr(STATE, 'current_track', '') or '').upper()
            cur_s = STATE.current_race.get('status')
        if elapsed >= 3.0 and (cur_t == target_track_upper or cur_s in ('qualifying', 'qualifying_overtime', 'racing')):
            break
    time.sleep(1.5)
    broadcast_localized("track_loaded")

    # --- Time (New 0.7G+ Command, supporting scheduled event override) ---
    time_ov = str(config.get('time_of_day') or '').strip()
    if time_ov and ':' in time_ov:
        try:
            parts = time_ov.split(':', 1)
            r_hour = max(0, min(23, int(parts[0])))
            r_min = max(0, min(59, int(parts[1])))
        except Exception:
            r_hour, r_min = (14, 0)
    elif time_ov.isdigit():
        r_hour = max(0, min(23, int(time_ov)))
        r_min = 0
    else:
        if not has_headlights and not track_has_flood:
            valid_hours = list(range(7, 17)) # 07:00 - 16:45 (Daylight only without floodlights)
        else:
            valid_hours = list(range(0, 24))
        r_hour = random.choice(valid_hours)
        r_min = random.choice([0, 15, 30, 45])

    if not has_headlights and not track_has_flood and (r_hour >= 17 or r_hour < 7):
        r_hour, r_min = (14, 0)
    send_message(f"/time set {r_hour:02}:{r_min:02}")

    # Night & Circuit Floodlight Logic (supporting scheduled event override)
    is_night = (r_hour >= 17 or r_hour < 7)
    lights_label = None
    flood_ov = config.get('floodlights')
    if isinstance(flood_ov, str):
        flood_ov_norm = flood_ov.strip().lower()
    elif isinstance(flood_ov, bool):
        flood_ov_norm = 'on' if flood_ov else 'off'
    else:
        flood_ov_norm = 'auto'

    if flood_ov_norm == 'on':
        send_message("/flood yes")
        lights_label = "Flood ON"
    elif flood_ov_norm == 'off' and (has_headlights or not is_night):
        send_message("/flood no")
        lights_label = "Headlights Only" if is_night else None
    elif is_night:
        if not has_headlights:
            send_message("/flood yes")
            lights_label = "Flood ON"
            logging.info(f"No-headlight class at night on {config['track']}: Floodlights forced ON.")
        elif track_has_flood and random.random() < 0.65:
            send_message("/flood yes")
            lights_label = "Flood ON"
        else:
            send_message("/flood no")
            lights_label = "Headlights Only"
    else:
        send_message("/flood no")
    
    # Report Config (kept concise to stay within 63-byte IS_MST limit)
    wind_desc = ["Low", "High", "Strong"][r_wind]
    lights_part = f"{lights_label}, " if lights_label else ""
    prefix = "Event" if source == "scheduled" else "Random"
    msg = f"^3{prefix}: ^7{config['track']} (Time {r_hour:02}:{r_min:02}, {lights_part}Wind {wind_desc})"
    send_message(msg)

    time.sleep(0.5)
    # Only restart if LFS didn't already start qualifying/racing and players are on track.
    # Sending /restart while qualifying is already active skips straight to the race!
    with STATE.lock:
        cur_status = STATE.current_race.get('status')
        on_track_now = _count_on_track_players()

    should_restart = False
    if cur_status in ('qualifying', 'qualifying_overtime', 'racing'):
        logging.info(f"Skipping /restart after track load: session already active (status={cur_status}).")
    elif on_track_now == 0:
        logging.info("Skipping /restart after track load: 0 players on track (LFS will start qualifying when first driver joins).")
    elif qual_mins > 0:
        time.sleep(3.0)
        with STATE.lock:
            cur_status_after = STATE.current_race.get('status')
            on_track_after = _count_on_track_players()
        if cur_status_after in ('qualifying', 'qualifying_overtime', 'racing') or on_track_after == 0:
            logging.info(f"Skipping /restart after track load settle: status={cur_status_after}, on_track={on_track_after}.")
        else:
            should_restart = True
    else:
        should_restart = True

    if should_restart:
        logging.info(f"Sending /restart after track load (status={cur_status}, on_track={on_track_now}, qual={qual_mins}).")
        send_message("/restart")

    send_message(get_msg('new_config_msg', 0, source=source))
    send_message(f"{config['track']} - {config['name'].split(' - ', 1)[1] if ' - ' in config['name'] else config['name']}")

    with STATE.lock:
        STATE.previous_track = config['track']
        STATE.previous_allowed_cars = config['cars']
        STATE.previous_mod_id = config.get('mod_id')
        STATE.current_allowed_cars = config['cars']
        STATE.current_config_name = config.get('name', '')
        STATE.consecutive_races = 0 # Reset counter on manual random? Yes.
        STATE.track_change_in_progress = False


def _build_config_from_scheduled_event(event: Dict) -> Dict:
    cfg_raw = event.get('config') or {}
    if isinstance(cfg_raw, str):
        try:
            cfg_raw = json.loads(cfg_raw)
        except Exception:
            cfg_raw = {}
    if not isinstance(cfg_raw, dict):
        cfg_raw = {}

    CAR_BITMASKS = {
        'XFG': 1, 'XRG': 2, 'XRT': 4, 'RB4': 8, 'FXO': 16, 'LX4': 32, 'LX6': 64, 'MRT': 128,
        'UF1': 256, 'RAC': 512, 'FZ5': 1024, 'FOX': 2048, 'XFR': 4096, 'UFR': 8192, 'FO8': 16384,
        'FXR': 32768, 'XRR': 65536, 'FZR': 131072, 'BF1': 262144, 'FBM': 524288
    }

    req_cats = cfg_raw.get('categories') or []
    if isinstance(req_cats, str):
        req_cats = [s.strip().upper() for s in req_cats.split(',') if s.strip()]
    else:
        req_cats = [str(s).strip().upper() for s in req_cats if str(s).strip()]

    custom_cars = cfg_raw.get('custom_cars') or []
    if isinstance(custom_cars, str):
        custom_cars = [s.strip().upper() for s in custom_cars.replace('+', ',').split(',') if s.strip()]
    else:
        custom_cars = [str(s).strip().upper() for s in custom_cars if str(s).strip()]

    custom_mods = cfg_raw.get('custom_mods') or []
    if isinstance(custom_mods, str):
        custom_mods = [s.strip().upper() for s in re.split(r'[,+\s]+', custom_mods) if s.strip()]
    else:
        custom_mods = [str(s).strip().upper() for s in custom_mods if str(s).strip()]

    cls_code = 0
    car_names_list = []
    mod_ids = []
    class_tokens = []
    wpkg_values = []
    has_headlights = True
    requires_tarmac = False
    is_big = False

    if custom_cars or custom_mods:
        for sc in custom_cars:
            if sc in CAR_BITMASKS:
                cls_code |= CAR_BITMASKS[sc]
                car_names_list.append(sc)
                if sc in ('MRT', 'FBM', 'FOX', 'FO8', 'BF1'):
                    has_headlights = False
                if sc in ('UFR', 'XFR', 'FXR', 'XRR', 'FZR', 'MRT', 'FBM', 'FOX', 'FO8', 'BF1'):
                    requires_tarmac = True
                if sc in ('UFR', 'XFR', 'FXR', 'XRR', 'FZR', 'FO8', 'BF1'):
                    is_big = True
                class_tokens.append(sc)
        with STATE.lock:
            mod_lookup = {str(m.get('id') or '').upper(): m for m in STATE.mods}
        for mid in custom_mods[:6]:
            if mid not in mod_ids:
                mod_ids.append(mid)
            m = mod_lookup.get(mid, {})
            car_names_list.append(m.get('name') or mid)
            if m.get('w_per_kg'):
                wpkg_values.append(float(m['w_per_kg']))
            if m and not m.get('has_headlights', True):
                has_headlights = False
            if not m or not m.get('dirt_capable', False):
                requires_tarmac = True
            if str(m.get('category') or '').upper() in BIG_CLASSES:
                is_big = True
        cls_name = " + ".join(class_tokens) if class_tokens else ("Custom Mods" if mod_ids else "Custom")
    elif req_cats:
        std_by_name = {c['name']: c for c in BASE_CATEGORIES}
        mod_by_name = {mc['name']: mc for mc in _build_mod_category_pool([], ignore_filter=True)}
        selected_classes = []
        for rc in req_cats:
            norm = _normalize_category_arg(rc) or rc
            if norm in std_by_name:
                selected_classes.append(std_by_name[norm])
            elif norm in mod_by_name:
                selected_classes.append(mod_by_name[norm])
        if not selected_classes:
            base = generate_balanced_config()
            base.update({k: cfg_raw[k] for k in ('qual_mins', 'laps', 'time_of_day', 'floodlights', 'weather', 'wind') if k in cfg_raw and cfg_raw[k] != ''})
            return base
        cls_code, car_names_list, mod_ids, class_tokens, avg_wpkg = _collect_classes_with_fair_mod_cap(selected_classes, max_mods=6)
        if avg_wpkg:
            wpkg_values.append(avg_wpkg)
        cls_name = " + ".join(class_tokens)
        has_headlights = all(
            c.get("has_headlights", True)
            and (c["name"] not in ("MRT", "FBM", "FOX", "FO8", "BF1", "MOD_FORMULA", "MOD_F1"))
            for c in selected_classes
        )
        requires_tarmac = any(
            (c["name"] in TARMAC_ONLY_CLASSES)
            or (c.get("is_mod_cat") and not c.get("dirt_capable", False))
            for c in selected_classes
        )
        is_big = any(c in BIG_CLASSES for c in class_tokens)
    else:
        base = generate_balanced_config()
        ev_track = str(event.get('track') or '').strip().upper()
        if ev_track and ev_track != 'RANDOM' and ev_track in VALID_TRACKS:
            base['track'] = ev_track
            tail = base['name'].split(' - ', 1)[1] if ' - ' in base['name'] else base['name']
            base['name'] = f"{ev_track} - {tail}"
        for k in ('qual_mins', 'laps', 'time_of_day', 'floodlights', 'weather', 'wind'):
            if k in cfg_raw and cfg_raw[k] != '' and cfg_raw[k] is not None:
                base[k] = cfg_raw[k]
        return base

    ev_track = str(event.get('track') or '').strip().upper()
    if ev_track and ev_track != 'RANDOM' and ev_track in VALID_TRACKS:
        track = ev_track
    else:
        possible = list(TARMAC_TRACKS if requires_tarmac else VALID_TRACKS)
        if is_big:
            possible = [t for t in possible if t not in SMALL_TRACKS]
        track = random.choice(possible or VALID_TRACKS)

    mod_id = ",".join(mod_ids) if mod_ids else None
    if len(car_names_list) <= 3 and car_names_list:
        car_label = " + ".join(car_names_list)
    elif car_names_list:
        car_label = f"{cls_name} ({len(car_names_list)} cars)"
    else:
        car_label = cls_name

    out = {
        "track": track,
        "cars": cls_code,
        "name": f"{track} - {car_label}",
        "class": cls_name,
        "mod_id": mod_id,
        "has_headlights": has_headlights,
        "dirt_capable": not requires_tarmac,
        "avg_w_per_kg": round(max(wpkg_values), 1) if wpkg_values else None,
    }
    for k in ('qual_mins', 'laps', 'time_of_day', 'floodlights', 'weather', 'wind'):
        if k in cfg_raw and cfg_raw[k] != '' and cfg_raw[k] is not None:
            out[k] = cfg_raw[k]
    return out


def _enforce_event_eligibility_async(ucid: int, uname: str, event: Dict):
    try:
        if not event or not event.get('id') or not uname:
            return
        if is_admin(uname, ucid):
            return
        if not event.get('enforce_spec', True):
            return
        need_check = (
            int(event.get('min_elo') or 0) > 0
            or int(event.get('max_elo') or 0) > 0
            or bool(event.get('registration_required'))
        )
        if not need_check:
            return

        cache_key = f"{event['id']}:{uname.lower()}"
        res = STATE.event_elig_cache.get(cache_key)
        if res is None:
            resp = send_to_api('check_event_eligibility', {'scheduled_race_id': event['id'], 'uname': uname})
            if resp and isinstance(resp, dict) and resp.get('status') == 'success':
                res = resp
                if res.get('allowed', False):
                    STATE.event_elig_cache[cache_key] = res
        if not res or res.get('allowed', True):
            return

        reason = res.get('reason', '')
        elo = int(res.get('elo') or 1500)
        min_elo = int(res.get('min_elo') or 0)
        max_elo = int(res.get('max_elo') or 0)
        send_message(f"/spec {uname}")
        if reason == 'not_registered':
            send_message(get_msg('sched_spec_not_reg', ucid), ucid)
        elif reason == 'max_elo':
            send_message(get_msg('sched_spec_max_elo', ucid, max_elo=max_elo, elo=elo), ucid)
        else:
            send_message(get_msg('sched_spec_min_elo', ucid, min_elo=min_elo, elo=elo), ucid)
        logging.info(f"Scheduled event #{event['id']}: forced /spec {uname} (reason={reason}, elo={elo}).")
    except Exception as e:
        logging.error(f"Eligibility check error for {uname}: {e}")


def apply_scheduled_event(event: Dict):
    try:
        ev_id = event.get('id')
        title = str(event.get('title') or f"Event #{ev_id}")
        with STATE.lock:
            if STATE.voting_active:
                STATE.voting_active = False
                if STATE.voting_timer:
                    STATE.voting_timer.cancel()
                    STATE.voting_timer = None
            STATE.active_scheduled_event = event
            STATE.scheduled_event_lock_voting = True
            STATE.qual_pole_uname = None
            on_track_now = [
                (ucid, p.get('uname'))
                for ucid, p in STATE.current_race['players'].items()
                if p.get('plid') is not None and p.get('uname')
            ]

        cfg = _build_config_from_scheduled_event(event)
        ev_raw_cfg = event.get('config') or {}
        ev_pass = str(ev_raw_cfg.get('password') or '').strip() if isinstance(ev_raw_cfg, dict) else ''
        if ev_pass:
            send_message(f"/pass {ev_pass}")
            with STATE.lock:
                STATE.scheduled_temp_pass = True

        broadcast_localized("sched_start_msg", title=title, track=cfg['track'])
        set_random_configuration(source="scheduled", config=cfg)

        for ucid, u_name in on_track_now:
            threading.Thread(target=_enforce_event_eligibility_async, args=(ucid, u_name, event), daemon=True).start()
    except Exception as e:
        logging.error(f"Failed applying scheduled event: {e}")


def poll_scheduled_events_tick():
    try:
        if not (ARGS.api_key or getattr(STATE, 'identity', None)):
            return
        resp = send_to_api('poll_scheduled_events', {})
        if not resp or resp.get('status') != 'success':
            return

        next_ev = resp.get('next_event')
        due_ev = resp.get('due_event')

        with STATE.lock:
            STATE.upcoming_scheduled_event = next_ev
            active_ev = STATE.active_scheduled_event
            if next_ev:
                sec_until = int(next_ev.get('seconds_until') or 0)
                STATE.scheduled_event_lock_voting = (sec_until <= 300) or (active_ev is not None)
                STATE.scheduled_event_block_restart = (sec_until <= 600) or (active_ev is not None)
                ev_id = int(next_ev['id'])
                warned_set = STATE.scheduled_warned.setdefault(ev_id, set())
                mins_left = math.ceil(sec_until / 60.0) if sec_until > 0 else 0
                warn_bucket = None
                for t_min in (1, 2, 5, 15):
                    if mins_left <= t_min and t_min not in warned_set:
                        warn_bucket = t_min
                        break
                if warn_bucket is not None:
                    for w_m in (1, 2, 5, 15):
                        if w_m >= warn_bucket:
                            warned_set.add(w_m)
                    ev_title = str(next_ev.get('title') or f"Event #{ev_id}")
                    ev_track = str(next_ev.get('track') or 'AUTO')
                else:
                    ev_title = None
            else:
                STATE.scheduled_event_lock_voting = (active_ev is not None) or (getattr(STATE, 'pending_due_event', None) is not None)
                STATE.scheduled_event_block_restart = (active_ev is not None) or (getattr(STATE, 'pending_due_event', None) is not None)
                ev_title = None
                warn_bucket = None

        if next_ev and warn_bucket is not None and ev_title:
            broadcast_localized("sched_warn_msg", title=ev_title, mins=warn_bucket, track=ev_track)

        if due_ev:
            with STATE.lock:
                already_active = (STATE.active_scheduled_event is not None)
                changing = getattr(STATE, 'track_change_in_progress', False)
                cur_status = STATE.current_race.get('status')
                on_track_now = _count_on_track_players()
            if not already_active and not changing:
                wait_policy = bool(due_ev.get('wait_for_race', True))
                overdue_sec = max(0, -int(due_ev.get('seconds_until') or 0))
                if wait_policy and cur_status == 'racing' and on_track_now > 0 and overdue_sec < 720:
                    due_id = int(due_ev['id'])
                    due_title = str(due_ev.get('title') or f"Event #{due_id}")
                    should_notify = False
                    with STATE.lock:
                        STATE.pending_due_event = due_ev
                        STATE.scheduled_event_lock_voting = True
                        STATE.scheduled_event_block_restart = True
                        if due_id not in STATE.pending_due_notified:
                            STATE.pending_due_notified.add(due_id)
                            should_notify = True
                    if should_notify:
                        broadcast_localized("sched_waiting_race_msg", title=due_title)
                        logging.info(f"Scheduled event #{due_id} waiting for active race to finish (overdue={overdue_sec}s).")
                else:
                    with STATE.lock:
                        STATE.pending_due_event = None
                    claim_resp = send_to_api('start_scheduled_event', {'scheduled_race_id': due_ev['id']})
                    if claim_resp and claim_resp.get('claimed'):
                        threading.Thread(target=apply_scheduled_event, args=(due_ev,), daemon=True).start()
    except Exception as e:
        logging.error(f"poll_scheduled_events_tick error: {e}")
    
    time.sleep(1)
    request_full_state_update()

# --- ADMIN COMMAND: !random ---
def admin_random_command(ucid: int, uname: str, args: list = []):
    # Only allow if admin (and not voting period?)
    if not is_admin(uname, ucid):
        send_message(get_msg('admin_only', ucid), ucid)
        return
    
    # Parse filter args (default to !admin allow_mods setting)
    allow_mods = None
    allow_standard = True
    forced_category = None
    
    if args:
        sub = args[0].lower()
        if sub in ['mods', 'mod']:
             with STATE.lock:
                 has_valid_mods = any(m.get('id') for m in STATE.mods)
             if not has_valid_mods:
                 send_message("^1No valid mod IDs loaded in mods.json.", ucid)
                 return
             allow_mods = True
             allow_standard = False
             logging.info(f"ADMIN {uname} !random MODS ONLY")
             send_message(f"^3!random: ^2MODS ONLY")
        elif sub in ['std', 'standard', 'original', 'ori']:
             allow_mods = False
             allow_standard = True
             logging.info(f"ADMIN {uname} !random STANDARD ONLY")
             send_message(f"^3!random: ^2STANDARD CARS ONLY")
        else:
             cat = _normalize_category_arg(sub)
             if not cat:
                 send_message(f"^3Categories: ^7GTI, TBO, GTR, U17, LRF, GT3, GT4, JGT, MOD_GTR, TOURING, RALLY, MOD_FORMULA, MOD_F1, PROTOTYPE, BIKE, BUGGY, STREET", ucid)
                 return
             forced_category = cat
             is_mod_cat = cat in MOD_CATEGORY_NAMES
             allow_mods = is_mod_cat
             allow_standard = not is_mod_cat
             logging.info(f"ADMIN {uname} !random CATEGORY {cat}")
             send_message(f"^3!random: ^2{cat}")

    with STATE.lock:
        effective_allow_mods = bool(STATE.config.get('allow_mods', True)) if allow_mods is None else allow_mods
    
    logging.info(f"ADMIN {uname} executed !random filter=[Mods:{effective_allow_mods}, Std:{allow_standard}, Cat:{forced_category}]")
    send_message(get_msg('random_activated', 0, uname=uname))
    threading.Thread(
        target=lambda: set_random_configuration("admin", effective_allow_mods, allow_standard, forced_category=forced_category),
        daemon=True
    ).start()

# --- Utilities ---
def get_db_connection():
    if not getattr(ARGS, 'db_pass', None):
        return None
    try:
        return mysql.connector.connect(
            host=ARGS.db_host, user=ARGS.db_user, password=ARGS.db_pass,
            database=ARGS.db_name, connection_timeout=10
        )
    except mysql.connector.Error as e:
        logging.error(f"DB Connection Error: {e}")
        return None


def _write_temp_state(state_name: str, extra: Optional[dict] = None):
    sf = os.environ.get('TEMP_STATE_FILE', '').strip()
    if not sf:
        return
    try:
        with STATE.lock:
            players_n = len(STATE.current_race.get('players', {}))
            payload = {
                'state': state_name,
                'ts': time.time(),
                'server_name': STATE.server_name,
                'track': STATE.current_track,
                'players': players_n,
            }
        if extra and isinstance(extra, dict):
            payload.update(extra)
        tmp = sf + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(payload, f)
        os.replace(tmp, sf)
    except Exception:
        pass


def _enforce_no_password_now():
    if not getattr(ARGS, 'enforce_no_password', False):
        return
    if not getattr(STATE, 'insim_sock', None):
        return
    try:
        send_message('/pass=')
    except Exception:
        pass


def update_server_config(key: str, value):
    with STATE.lock:
        STATE.config[key] = value
    conn = get_db_connection()
    if not conn: return
    try:
        with conn.cursor(dictionary=True) as c:
            c.execute("SELECT config FROM servers WHERE ip = %s AND port = %s", (ARGS.host, ARGS.insim_port))
            row = c.fetchone()
            cfg = {}
            if row and row['config']:
                try:
                    import json
                    cfg = json.loads(row['config'])
                except: pass
            cfg[key] = value
            import json
            c.execute("UPDATE servers SET config = %s WHERE ip = %s AND port = %s", (json.dumps(cfg), ARGS.host, ARGS.insim_port))
            conn.commit()
    except Exception as e:
        logging.error(f"Error updating server config in DB: {e}")
    finally:
        conn.close()

def calculate_elo(results: list):
    n = len(results)
    if n < 2: return
    K_FACTOR = 32
    for p_i in results:
        actual = (n - p_i['position']) / (n - 1)
        expected = sum(1 / (1 + 10 ** ((p_j['elo'] - p_i['elo']) / 400)) for p_j in results if p_j != p_i) / (n - 1)
        change = K_FACTOR * (actual - expected)
        p_i['new_elo'] = round(p_i['elo'] + change)
        p_i['elo_change'] = p_i['new_elo'] - p_i['elo']

def clean_string(data: bytes) -> str:
    try:
        decoded = data.decode('latin-1', errors='ignore')
        return decoded.split('\x00')[0].strip()
    except:
        return ""

def send_packet(packet: bytes):
    if STATE.insim_sock:
        try:
            STATE.insim_sock.sendall(packet)
        except (BrokenPipeError, OSError) as e:
            logging.error(f"Failed to send packet: {e}. Marking for reconnection.")
            STATE.insim_sock = None

def send_message(msg: str, ucid: int = 0):
    msg_bytes = msg.encode('latin-1')
    if ucid > 0:
        # IS_MTC (Msg To Connection) - Type 14
        msg_bytes = (msg_bytes[:127] + b'\x00')
        total_len = 8 + len(msg_bytes)
        padding = (4 - (total_len % 4)) % 4
        msg_bytes_padded = msg_bytes + (b'\x00' * padding)
        total_size = 8 + len(msg_bytes_padded)
        packet = struct.pack(f'<BBBBBBBB{len(msg_bytes_padded)}s', total_size // 4, 14, 0, 0, ucid, 0, 0, 0, msg_bytes_padded)
    else:
        # IS_MST (Msg Type) - Type 13 - Global Msg
        msg_bytes = (msg_bytes[:63] + b'\x00')
        packet = struct.pack('<BBBB64s', 17, 13, 0, 0, msg_bytes)
    send_packet(packet)

# --- Generate verification code ---
def generate_verification_code(length=8):
    return ''.join(random.choices(string.ascii_uppercase + string.digits, k=length))

# --- Create button ---
def create_button(click_id: int, style: int, L: int, T: int, W: int, H: int, text: str, ucid: int, req_i_counter: list):
    req_i = req_i_counter[0]
    req_i_counter[0] += 1
    if req_i_counter[0] > 255: req_i_counter[0] = 1
    
    if len(text) > 238: text = text[:235] + "..."
    text_bytes = text.encode('latin-1', errors='replace')[:239] + b'\x00'
    
    text_len = len(text_bytes)
    padding = (4 - ((12 + text_len) % 4)) % 4
    padded_text = text_bytes + (b'\x00' * padding)
    
    total_size = 12 + len(padded_text)
    
    packet = struct.pack(
        f'<BBBBBBBBBBBB{len(padded_text)}s',
        total_size // 4, 45, req_i, ucid,
        click_id, 0, style, 0,
        L, T, W, H, padded_text
    )
    send_packet(packet)
    return req_i

# --- Button menu ---
def create_menu_buttons(ucid: int, current_cmd: str, start_y: int, req_i_counter: list):
    buttons = [
        ("!rank", get_msg('btn_rank', ucid), 200),
        ("!topwins", get_msg('btn_topwins', ucid), 201),
        ("!topcars", get_msg('btn_topcars', ucid), 202),
        ("!mypb", get_msg('btn_mypb', ucid), 203),
        ("!sr", get_msg('btn_sr', ucid), 204),
        ("!teams", get_msg('btn_teams', ucid), 205),
        ("!nations", get_msg('btn_nations', ucid), 206),
        ("!calendar", get_msg('btn_calendar', ucid), 207)
    ]
    req_is = {}
    
    # Grid Layout: 4 Columns
    cols = 4
    col_width = 25
    y = start_y
    base_x = 10 # Matches table start
    
    for i, (cmd, text, click_id) in enumerate(buttons):
        if cmd == current_cmd: continue
        
        row = i // cols
        col = i % cols
        
        x = base_x + (col * col_width)
        btn_y = y + (row * 5)
        
        # Style: LIGHT + CLICK + UNSELECTED
        style = ISB_LIGHT | ISB_CLICK | ISB_COLOR_UNSELECTED
        req_i = create_button(click_id, style, x, btn_y, col_width - 1, 4, text, ucid, req_i_counter)
        req_is[cmd] = req_i
    
    MENU_BUTTONS_REQ_I[ucid] = req_is

# --- Table with menu ---
def display_table_with_menu(ucid: int, title: str, headers: List[str], data: List[List[str]], source_cmd: str, page: int = 1, total_pages: int = 1):
    clear_table(ucid)
    time.sleep(0.05)
    
    req_i_counter = [1]
    
    base_l, table_w, title_w, close_l = 10, 140, 130, 10 + 140 - 8
    bg_height = 8 + (len(data) + 1) * 5 + 25

    # 1. Background: ID 50
    create_button(50, ISB_DARK | ISB_COLOR_UNAVAILABLE, base_l, 70, table_w, bg_height, "", ucid, req_i_counter)
    
    # 2. Title: ID 51
    title_text = f"{title} ^7({page}/{total_pages})" if total_pages > 1 else title
    create_button(51, ISB_DARK | ISB_COLOR_TITLE, base_l + 2, 71, title_w, 4, title_text, ucid, req_i_counter)
    
    # 3. Close Button: ID 52
    close_req_i = create_button(52, ISB_LIGHT | ISB_CLICK | ISB_COLOR_CANCEL, close_l, 71, 6, 4, "[X]", ucid, req_i_counter)
    CLOSE_BUTTON_REQ_I[ucid] = close_req_i

    # Dynamic Column Widths
    # If 4 cols (Track, Car, Pilot, Time), allocate more to Car/Pilot
    # Total width ~136 (140-4).
    # Default: Even split.
    if source_cmd == "!calendar" and len(headers) == 5:
         col_widths = [18, 46, 24, 24, 24]
    elif len(headers) == 4:
         # Standard !sr table: Track(6), Car(30), Pilot(20), Time(15) -> Total ~70chars
         # Weights: 0.1, 0.4, 0.3, 0.2
         col_widths = [int((table_w - 4) * 0.15), int((table_w - 4) * 0.45), int((table_w - 4) * 0.25), int((table_w - 4) * 0.15)]
    else:
         col_width = (table_w - 4) // max(len(headers), 1)
         col_widths = [col_width] * len(headers)

    # 4. Headers: ID 60+
    current_x = base_l + 2
    for i, header in enumerate(headers):
        w = col_widths[i]
        if source_cmd == "!calendar" and i == 4:
            hdr_style = ISB_DARK | ISB_COLOR_TITLE
            hdr_text = header[:20]
        else:
            hdr_style = ISB_DARK | ISB_LEFT | ISB_COLOR_TITLE
            hdr_text = " " + header[:20]
        create_button(60 + i, hdr_style, current_x, 76, w - 1, 4, hdr_text, ucid, req_i_counter)
        current_x += w

    row_y = 81
    start_id = 100 # Rows start at 100
    for row_idx, row in enumerate(data):
        current_x = base_l + 2
        for col_idx, cell in enumerate(row):
            w = col_widths[col_idx] if col_idx < len(col_widths) else (table_w // len(row))
            # Rough char limit based on width (approx 1.5 chars per unit width? No, button width is virtual units)
            # Just let InSim truncate or use a larger safe limit like 30
            cell_str = str(cell)[:32]
            # 5. Rows: ID 100 + row*10 + col
            if source_cmd == "!calendar" and col_idx == 4:
                if cell_str.startswith("^"):
                    btn_style = ISB_DARK | ISB_CLICK
                else:
                    btn_style = ISB_LIGHT | ISB_CLICK | ISB_COLOR_UNSELECTED
                btn_caption = cell_str
            else:
                btn_style = ISB_DARK | ISB_LEFT | ISB_COLOR_SELECTED | ISB_CLICK
                btn_caption = " " + cell_str
            create_button(
                start_id + row_idx * 10 + col_idx,
                btn_style,
                current_x,
                row_y + row_idx * 5,
                w - 1, 4, btn_caption, ucid, req_i_counter)
            current_x += w


    menu_y = row_y + len(data) * 5 + 5

    # 6. Pagination: ID 53, 54
    if total_pages > 1:
        # Prev (<) - ID 53
        if page > 1:
            create_button(53, ISB_LIGHT | ISB_CLICK | ISB_COLOR_SELECTED, base_l + 2, menu_y, 8, 4, "<", ucid, req_i_counter)
        
        # Next (>) - ID 54
        if page < total_pages:
            create_button(54, ISB_LIGHT | ISB_CLICK | ISB_COLOR_SELECTED, base_l + 12, menu_y, 8, 4, ">", ucid, req_i_counter)
        
        menu_y += 5

    # Save state for interaction
    existing_state = PAGE_STATE.get(ucid, {})
    existing_rows = existing_state.get('rows', []) if existing_state.get('cmd') == source_cmd else []
    
    PAGE_STATE[ucid] = {
        'cmd': source_cmd,
        'page': page,
        'total_pages': total_pages,
        'rows': existing_rows if existing_rows else [
            {'sys_id': i, 'uname': r[1] if len(r) > 1 else ''} 
            for i, r in enumerate(data)
        ] 
    }

    create_menu_buttons(ucid, source_cmd, menu_y, req_i_counter)

# --- Clear buttons ---
def clear_table(ucid: int):
    # IS_BFN SubT=0 (BFN_DEL_BTN) deletes ClickID..ClickMax in a single packet
    # without clearing buttons < 40 (such as spectator banner ClickIDs 10-11).
    try:
        send_packet(struct.pack('<BBBBBBBB', 2, 42, 0, 0, ucid, 40, 239, 0))
    except Exception:
        pass
    
    # Clear state tracking
    if ucid in CLOSE_BUTTON_REQ_I: del CLOSE_BUTTON_REQ_I[ucid]
    if ucid in MENU_BUTTONS_REQ_I: del MENU_BUTTONS_REQ_I[ucid]

def force_reset_ui(ucid: int):
    # "Hostile Takeover" of legacy IDs to ensure clearing
    # Robust/Slow clear to prevent Broken Pipe
    send_message(get_msg('ui_reset_wait', ucid), ucid)
    
    # We loop through ALL potential UI IDs (New and Old)
    # Range 40 to 250 covers all used IDs
    for i in range(40, 250):
         # Create 1x1 button off-screen to steal ownership
         try: 
             create_button(i, 0, 0, 0, 1, 1, "", ucid, [1])
             time.sleep(0.002) # Vital delay to prevent socket flood
         except: pass
    
    # Now clear
    clear_table(ucid)
    send_message(get_msg('ui_reset_done', ucid), ucid)

# --- Voting table ---
def display_voting_table(ucid: int):
    clear_table(ucid)
    time.sleep(0.05)
    start_id = 150
    req_i_counter = [1]
    base_l, table_w, title_w, close_l = 10, 120, 110, 10 + 120 - 8

    bg_height = 8 + len(STATE.current_voting_options) * 5 + 10
    
    # Background
    create_button(start_id, ISB_DARK | ISB_COLOR_UNAVAILABLE, base_l, 60, table_w, bg_height, "", ucid, req_i_counter)
    
    # Title (Yellow)
    create_button(start_id + 1, ISB_DARK | ISB_COLOR_TITLE, base_l + 2, 61, title_w, 5, get_msg('vote_title', ucid), ucid, req_i_counter)
    # Calculate time left using END TIME
    with STATE.lock: # Lock to check state
         end_time = getattr(STATE, 'voting_end_time', 0)
         
    time_left = max(0, int(end_time - time.time()))
    # Timer (Pale Blue)
    create_button(start_id + 2, ISB_DARK | ISB_COLOR_STRING, base_l + 2, 67, 30, 4, get_msg('vote_time', ucid, time=time_left), ucid, req_i_counter)

    # Close (Red)
    close_req_i = create_button(199, ISB_LIGHT | ISB_CLICK | ISB_COLOR_CANCEL, close_l, 61, 8, 5, get_msg('close_btn', ucid), ucid, req_i_counter)
    CLOSE_BUTTON_REQ_I[ucid] = close_req_i

    y = 72
    for i, opt in enumerate(STATE.current_voting_options):
        click_id = 210 + i
        # Base style: LIGHT + CLICK + LEFT
        style = ISB_LIGHT | ISB_CLICK | ISB_LEFT | ISB_COLOR_UNSELECTED
        
        # If selected: Change to OK (Green)
        if ucid in STATE.votes and STATE.votes[ucid] == i:
            style = ISB_LIGHT | ISB_CLICK | ISB_LEFT | ISB_COLOR_OK
            
        create_button(click_id, style, base_l + 2, y, table_w - 6, 4, f"{i+1}. {opt['name']}", ucid, req_i_counter)
        y += 5

# --- on_button_click ---
def on_button_click(packet: bytes):
    if len(packet) < 8: return
    _, _, req_i, ucid, click_id, _, _, _ = struct.unpack('<BBBBBBBB', packet)

    # Spectator Status Banner (ClickIDs 10 & 11)
    if click_id == 10:
        show_calendar(ucid)
        return
    if click_id == 11:
        STATE.banner_dismissed.add(ucid)
        hide_spectator_banner(ucid)
        return
    
    # Close Button - ID 52 (New) OR ID 199 (Legacy/Ghost)
    if click_id == 52 or click_id == 199:
        if click_id == 199:
            force_reset_ui(ucid) # Use the new function for legacy cleanup
        else:
            clear_table(ucid) # For new buttons, just clear the table
        if ucid in PAGE_STATE: del PAGE_STATE[ucid]
        return
        
    # Visual Voting Menu
    if 210 <= click_id <= 215:
        if getattr(STATE, 'voting_active', False) and STATE.voting_end_time > 0:
            opt = click_id - 210
            if 0 <= opt < len(STATE.current_voting_options):
                STATE.votes[ucid] = opt
                uname = STATE.current_race['players'].get(ucid, {}).get('uname', 'Alguien')
                send_message(f"^3{uname}^7 voted for option {opt+1}")
                display_voting_table(ucid)
                if len(STATE.votes) >= max(1, len(STATE.current_race['players'])):
                    if hasattr(STATE, 'voting_timer') and STATE.voting_timer:
                        STATE.voting_timer.cancel()
                    threading.Thread(target=end_voting, daemon=True).start()
        return

    # Pagination - IDs 53, 54 OR 180, 181 (Legacy)
    if click_id in [53, 54]:
        state = PAGE_STATE.get(ucid)
        if state:
            new_page = state['page']
            if click_id == 53: new_page -= 1 # Prev
            elif click_id == 54: new_page += 1 # Next
            
            if 1 <= new_page <= state['total_pages']:
                 cmd = state['cmd']
                 args = state.get('args', [])
                 if cmd == "!rank": show_rank(ucid, new_page)
                 elif cmd == "!topwins": show_topwins(ucid, new_page)
                 elif cmd == "!team": teams_list(ucid, new_page)
                 elif cmd == "!sr": show_records(ucid, new_page)
                 elif cmd == "!teams": show_teams(ucid, new_page)
                 elif cmd == "!nations": show_nations(ucid, new_page)
                 elif cmd == "!calendar": show_calendar(ucid, new_page, silent=True)
                 elif cmd == "!help": cmd_help(ucid, new_page)
                 elif cmd == "!admin_categories": show_admin_categories(ucid, new_page)
        return

    # Bottom Menu Buttons - IDs 200-207
    if 200 <= click_id <= 207:
        if click_id == 200: show_rank(ucid)
        elif click_id == 201: show_topwins(ucid)
        elif click_id == 202: show_topcars(ucid)
        elif click_id == 203: cmd_pb(ucid, [])
        elif click_id == 204: cmd_wr(ucid, [])
        elif click_id == 205: show_teams(ucid)
        elif click_id == 206: show_nations(ucid)
        elif click_id == 207: show_calendar(ucid)
        return

    # Interaction Logic for Tables - IDs 100-239
    # NOTE: Legacy IDs (110-200) overlap with New IDs.
    # This is fine as we want to handle clicks on both if they map to rows.
    if 100 <= click_id < 240: # Table Row Clicks
        row_idx = (click_id - 100) // 10
        # Check for legacy mapping?
        # Legacy: row 0 starts at 110. New: row 0 starts at 100.
        # If we see ID 110: It could be New Row 1 OR Legacy Row 0.
        # We assume New ID scheme is active.
        
        col_idx = (click_id - 100) % 10
        
        state = PAGE_STATE.get(ucid)
        
        if state and state.get('cmd') == '!badcombo':
            handle_badcombo_click(ucid, click_id)
            return

        if state and state.get('cmd') == '!calendar':
            events = state.get('events', [])
            if 0 <= row_idx < len(events):
                ev = events[row_idx]
                if col_idx == 4:
                    uname = STATE.current_race['players'].get(ucid, {}).get('uname', '')
                    if uname and ev.get('id'):
                        cmd_signup(ucid, uname, [str(ev['id'])], unregister=bool(ev.get('is_registered')))
                        show_calendar(ucid, int(state.get('page') or 1), silent=True)
                else:
                    show_calendar_event_detail(ucid, ev)
            return

        logging.info(f"TABLE CLICK: ucid={ucid} click_id={click_id} row={row_idx} col={col_idx} cmd={state.get('cmd') if state else 'None'}")

        if state and 'rows' in state and row_idx < len(state['rows']):
            target_data = state['rows'][row_idx]
            target_uname = target_data.get('uname')
            uname = STATE.current_race['players'].get(ucid, {}).get('uname')
            
            logging.info(f"ACTION TARGET: {target_uname} | Leader: {state.get('is_leader')}")

            if state['cmd'] == '!team info' and state.get('is_leader'):
                 if col_idx == 2: # Kick
                     team_kick(ucid, uname, [target_uname])
                     team_info(ucid, uname) # Refresh
                 elif col_idx == 3: # Promote
                     team_promote(ucid, uname, [target_uname])
                     team_info(ucid, uname) # Refresh
            
            elif state['cmd'] == '!team pending':
                 if col_idx == 2: # Accept
                     team_accept(ucid, uname, [target_uname])
                     team_pending(ucid, uname) # Refresh
                 elif col_idx == 3: # Decline
                     team_decline(ucid, uname, [target_uname])
                     team_pending(ucid, uname) # Refresh
            
            elif state['cmd'] == '!team_menu':
                action_id = target_data.get('id')
                if action_id == 'team_info': team_info(ucid, uname)
                elif action_id == 'team_pending': team_pending(ucid, uname)
                elif action_id == 'team_leave': team_leave(ucid, uname)
                elif action_id == 'team_create': send_message(get_msg('team_create_usage', ucid), ucid)
                elif action_id == 'team_join': send_message(get_msg('team_usage_join', ucid), ucid)
                
            elif state['cmd'] == '!register':
                if target_data.get('id') == 'server':
                    cmd_register(ucid, ['server'])
                    
            elif state['cmd'].startswith('!admin'):
                if col_idx == 2: # ACTION button
                    action_id = target_data.get('id')
                    uname = STATE.current_race['players'].get(ucid, {}).get('uname', 'Server') # Re-fetch to be safe
                    # Verify admin again just in case
                    if not is_admin(uname, ucid): return 
                    
                    if state['cmd'] == '!admin':
                        if action_id == 'menu_control': show_admin_control(ucid)
                        elif action_id == 'menu_rotation': show_admin_rotation(ucid)
                        elif action_id == 'menu_multiclass': show_admin_multiclass(ucid)
                        elif action_id == 'menu_categories': show_admin_categories(ucid)
                        elif action_id == 'toggle_mods':
                            with STATE.lock:
                                 STATE.config['allow_mods'] = not STATE.config.get('allow_mods', True)
                                 save_live_data()
                                 sync_config_to_api()
                            show_admin_menu(ucid)
                        elif action_id == 'all_cars':
                            cmd_allcars(ucid)
                            send_message("^2Activando todos los coches...", ucid)
                            show_admin_menu(ucid)
                        elif action_id == 'all_mods':
                            send_message("/mods=ALL")
                            send_message("^2Mods activados.", ucid)
                            show_admin_menu(ucid)
                        elif action_id == 'reset_cars':
                            with STATE.lock:
                                STATE.allowed_cars_filter = None
                            send_message(get_msg('setcars_reset', ucid), ucid)
                            show_admin_menu(ucid)
                        elif action_id == 'abort_vote':
                            with STATE.lock:
                                if getattr(STATE, 'voting_active', False):
                                    if STATE.voting_timer: STATE.voting_timer.cancel()
                                    STATE.voting_active = False
                                    send_message("^1Admin aborted the vote.", 0)
                            show_admin_menu(ucid)

                    elif state['cmd'] == '!admin_control':
                        if action_id == 'start': send_message("/start")
                        elif action_id == 'restart': send_message("/restart")
                        elif action_id == 'end': send_message("/end")
                        elif action_id == 'force_vote':
                            with STATE.lock:
                                 STATE.current_voting_options = generate_random_voting_options()
                            threading.Thread(target=start_voting, daemon=True).start()
                        elif action_id == 'max_races_add':
                            update_server_config('max_races', int(STATE.config.get('max_races', 5)) + 1)
                            show_admin_control(ucid)
                        elif action_id == 'max_races_sub':
                            update_server_config('max_races', max(0, int(STATE.config.get('max_races', 5)) - 1))
                            show_admin_control(ucid)
                        elif action_id == 'pre_race_add':
                            update_server_config('pre_race_delay', min(120, _get_pre_race_delay() + 5))
                            show_admin_control(ucid)
                        elif action_id == 'pre_race_sub':
                            update_server_config('pre_race_delay', max(0, _get_pre_race_delay() - 5))
                            show_admin_control(ucid)
                        elif action_id == 'back': show_admin_menu(ucid)

                    elif state['cmd'] == '!admin_rotation':
                        if action_id == 'random': admin_random_command(ucid, uname)
                        elif action_id == 'random_std': admin_random_command(ucid, uname, ['std'])
                        elif action_id == 'random_mods': admin_random_command(ucid, uname, ['mods'])
                        elif action_id == 'back': show_admin_menu(ucid)

                    elif state['cmd'] == '!admin_multiclass':
                        with STATE.lock:
                            if action_id == 'mc_1': STATE.config['max_multi_class'] = 1
                            elif action_id == 'mc_2': STATE.config['max_multi_class'] = 2
                            elif action_id == 'mc_3': STATE.config['max_multi_class'] = 3
                            elif action_id == 'mc_4': STATE.config['max_multi_class'] = 4
                            elif action_id == 'toggle_fixed':
                                STATE.config['multi_class_fixed'] = not STATE.config.get('multi_class_fixed', False)
                            elif action_id == 'toggle_smart':
                                STATE.config['multi_class_smart'] = not STATE.config.get('multi_class_smart', True)
                            
                            if action_id != 'back':
                                save_live_data()
                                sync_config_to_api()
                        
                        if action_id == 'back': show_admin_menu(ucid)
                        else: show_admin_multiclass(ucid)

                    elif state['cmd'] == '!admin_categories':
                        cur_page = int(state.get('page', 1))
                        with STATE.lock:
                            allowed = list(STATE.config.get('allowed_classes', []))
                            
                            if action_id.startswith('toggle_cat_'):
                                cat = target_data['cat']
                                if not allowed:
                                    # If empty, all are allowed. Populate with everything EXCEPT the toggled one
                                    cats = list(ALL_CATEGORY_NAMES)
                                    if cat in cats:
                                        cats.remove(cat)
                                    STATE.config['allowed_classes'] = cats
                                else:
                                    if cat in allowed: allowed.remove(cat)
                                    else: allowed.append(cat)
                                    if set(ALL_CATEGORY_NAMES).issubset(set(allowed)):
                                        allowed = []
                                    STATE.config['allowed_classes'] = allowed
                            elif action_id == 'allow_all':
                                STATE.config['allowed_classes'] = [] # Empty means all
                                
                            if action_id != 'back':
                                save_live_data()
                                sync_config_to_api()
                        
                        if action_id == 'back': show_admin_menu(ucid)
                        else: show_admin_categories(ucid, cur_page)
            
            elif state['cmd'] == '!badcombo':
                 if col_idx == 2: # REPORT button
                     reason_id = target_data.get('id')
                     reason_name = target_data.get('name')
                     
                     # Get current state
                     c_track = STATE.previous_track
                     c_cars = STATE.previous_allowed_cars
                     # Determine car name/class string
                     c_class_name = "Unknown"
                     # Try to reverse lookup or use generated name potentially?
                     # For now, store the raw code or name from config if available?
                     # STATE doesn't store full config object, only track/cars code.
                     # We can try to use STATE.current_race info if running, or just store code.
                     
                     # Better: Let's store simple string for now.
                     c_car_str = str(c_cars)
                     
                     # Environment (Time/Weather) - Not strictly tracked in STATE globally easily
                     # We might need to fetch it or rely on what we set.
                     # For now, store 0/0 and rely on track/car primarily.
                     
                     conn = get_db_connection()
                     if conn:
                         try:
                             with conn.cursor() as c:
                                 c.execute("""
                                     INSERT INTO config_reports (track, car_class, reason, reporter, reporter_ucid)
                                     VALUES (%s, %s, %s, %s, %s)
                                 """, (c_track, c_car_str, reason_name, uname, ucid))
                                 conn.commit()
                             send_message(f"^3Report Submitted: ^2{reason_name}", ucid)
                             logging.info(f"REPORT: {uname} reported {c_track}/{c_car_str} for {reason_name}")
                             clear_table(ucid) # Close menu on submit
                             del PAGE_STATE[ucid]
                         except Exception as e:
                             logging.error(f"Failed to save report: {e}")
                             send_message("^1Error saving report.", ucid)
                         finally:
                             conn.close()
                             
        return

    # Menu Buttons
    if ucid in MENU_BUTTONS_REQ_I:
        for cmd, btn_req_i in MENU_BUTTONS_REQ_I[ucid].items():
            if req_i == btn_req_i:
                clear_table(ucid)
                time.sleep(0.1)
                uname = STATE.current_race['players'].get(ucid, {}).get('uname', '')
                if cmd == "!rank": show_rank(ucid)
                elif cmd == "!topwins": show_topwins(ucid)
                elif cmd == "!topcars": show_topcars(ucid)
                elif cmd == "!mypb": cmd_pb(ucid, [])
                elif cmd == "!sr": cmd_wr(ucid, [])
                elif cmd == "!teams": show_teams(ucid)
                elif cmd == "!nations": show_nations(ucid)
                elif cmd == "!calendar": show_calendar(ucid)
                return
    with STATE.lock:
        if STATE.voting_active and 210 <= click_id < 210 + len(STATE.current_voting_options):
            option_idx = click_id - 210
            STATE.votes[ucid] = option_idx
            send_message(get_msg('vote_registered', ucid), ucid)
            display_voting_table(ucid)
            if len(STATE.votes) >= len(STATE.current_race['players']):
                if hasattr(STATE, 'voting_timer') and STATE.voting_timer:
                     STATE.voting_timer.cancel()
                threading.Thread(target=end_voting, daemon=True).start()

# --- Table Commands ---
def show_stats(ucid: int):
    conn = get_db_connection()
    if not conn: return
    try:
        with conn.cursor(dictionary=True) as c:
            c.execute("SELECT COUNT(*) as total_players, AVG(elo) as avg_elo FROM players")
            player_stats = c.fetchone()
            c.execute("SELECT COUNT(*) as total_races FROM races")
            race_stats = c.fetchone()
            headers = [get_msg('stats_title', ucid), get_msg('stats_players', ucid)]
            data = [
                [get_msg('stats_players', ucid), player_stats['total_players']],
                [get_msg('stats_avg_elo', ucid), round(player_stats['avg_elo'] or 0)],
                [get_msg('stats_races', ucid), race_stats['total_races']],
            ]
        display_table_with_menu(ucid, get_msg('stats_title', ucid), headers, data, "!stats")
    finally:
        conn.close()

def show_rank(ucid: int, page: int = 1):
    conn = get_db_connection()
    if not conn: return
    try:
        with conn.cursor(dictionary=True) as c:
            # Count Total
            c.execute("SELECT COUNT(*) as count FROM players")
            total = c.fetchone()['count']
            limit = 10
            total_pages = math.ceil(total / limit)
            offset = (page - 1) * limit
            
            c.execute("SELECT uname, elo, wins FROM players ORDER BY elo DESC LIMIT %s OFFSET %s", (limit, offset))
            players = c.fetchall()
            headers = [get_msg('header_pos', ucid), 
                       get_msg('header_player', ucid), 
                       get_msg('header_elo', ucid), 
                       get_msg('header_wins', ucid)]
            data = [[offset + i + 1, p['uname'], p['elo'], p['wins']] for i, p in enumerate(players)]
            
            PAGE_STATE[ucid] = {'cmd': '!rank', 'page': page, 'total_pages': total_pages}
            display_table_with_menu(ucid, get_msg('rank_title', ucid), headers, data, "!rank", page, total_pages)
    finally:
        conn.close()

def show_topwins(ucid: int, page: int = 1):
    conn = get_db_connection()
    if not conn: return
    try:
        with conn.cursor(dictionary=True) as c:
            c.execute("SELECT COUNT(*) as count FROM players WHERE wins > 0")
            total = c.fetchone()['count']
            limit = 10
            total_pages = math.ceil(total / limit)
            offset = (page - 1) * limit
            
            c.execute("SELECT uname, wins FROM players ORDER BY wins DESC, elo DESC LIMIT %s OFFSET %s", (limit, offset))
            players = c.fetchall()
            headers = [get_msg('rank_pos', ucid), get_msg('rank_player', ucid), get_msg('rank_wins', ucid)]
            data = [[offset + i + 1, p['uname'], p['wins']] for i, p in enumerate(players)]
            
            PAGE_STATE[ucid] = {'cmd': '!topwins', 'page': page, 'total_pages': total_pages}
            display_table_with_menu(ucid, get_msg('topwins_title', ucid), headers, data, "!topwins", page, total_pages)
    finally:
        conn.close()

def fetch_api_json(endpoint: str, params: Dict = None, use_cache: bool = True) -> Any:
    key = None
    if use_cache:
        # Create a cache key based on endpoint and sorted params
        param_str = ""
        if params:
            param_str = "&".join([f"{k}={params[k]}" for k in sorted(params.keys())])
        key = f"{endpoint}?{param_str}"
        
        if key in STATE.api_cache:
            return STATE.api_cache[key]

    try:
        base_url = "https://lfsrank.com/api/" 
        if not base_url.endswith('/'): base_url += '/'
        
        # Use urllib.parse.urlencode for safety, though manual join was here before
        query = ""
        if params:
            # simple join to match previous logic, or upgrade to urlencode if desired
            # keeping it simple as per original to avoid imports if not present (though urllib.parse is standard)
            query = "?" + "&".join([f"{k}={v}" for k, v in params.items()])
            
        url = f"{base_url}{endpoint}{query}"
        # logging.info(f"API Fetch: {url}")
        
        with urllib.request.urlopen(url, timeout=5) as response:
            data = json.load(response)
            if data.get('status') == 'success':
                if use_cache and key:
                    STATE.api_cache[key] = data
                return data
    except Exception as e:
        logging.error(f"API Error ({endpoint}): {e}")
    return None

def show_topcars(ucid: int):
    # Try DB first
    conn = get_db_connection()
    if conn:
        try:
            with conn.cursor(dictionary=True) as c:
                c.execute("SELECT car, COUNT(*) as uses FROM player_race_stats WHERE car != '' GROUP BY car ORDER BY uses DESC LIMIT 5")
                rows = c.fetchall()
                data = [[i+1, r['car'], r['uses']] for i, r in enumerate(rows)]
                
                headers = [get_msg('rank_pos', ucid), get_msg('topcars_car', ucid), get_msg('topcars_uses', ucid)]
                display_table_with_menu(ucid, get_msg('topcars_title', ucid), headers, data, "!topcars")
                return
        except Exception as e:
            logging.error(f"DB TopCars Error: {e}")
        finally:
            conn.close()

    # Fallback / Lite Mode
    resp = fetch_api_json('stats_global.php')
    if resp and 'stats' in resp and 'top_cars' in resp['stats']:
        top_cars = resp['stats']['top_cars'] # List of {car, uses}
        headers = [get_msg('rank_pos', ucid), get_msg('topcars_car', ucid), get_msg('topcars_uses', ucid)]
        data = [[i+1, c['car'], c['uses']] for i, c in enumerate(top_cars[:5])]
        display_table_with_menu(ucid, get_msg('topcars_title', ucid), headers, data, "!topcars")
    else:
        send_message(get_msg('stats_not_found', ucid), ucid)

def show_elo(ucid: int, uname: str):
    conn = get_db_connection()
    if conn:
        try:
            with conn.cursor(dictionary=True) as c:
                c.execute("SELECT elo FROM players WHERE uname = %s", (uname,))
                elo = (c.fetchone() or {}).get('elo', 1500)
            send_message(get_msg('elo_msg', ucid, uname=uname, elo=elo), ucid)
            return
        except: pass
        finally: conn.close()
    
    # API Fallback
    resp = fetch_api_json('api_player.php', {'uname': uname})
    if resp and 'player' in resp:
        elo = resp['player'].get('elo', 1500)
        send_message(get_msg('elo_msg', ucid, uname=uname, elo=elo), ucid)
    else:
         send_message(get_msg('user_unknown', ucid), ucid)



# --- MOD COMMANDS ---
def cmd_mods(ucid: int, args: List[str]):
    if not STATE.mods:
        return send_message(get_msg('err_no_mods', ucid, default="No mods configured."), ucid)
    
    page = 1
    if args and args[0].isdigit(): page = int(args[0])
    
    # Show list of mods (paginated)
    mods_with_id = [m for m in STATE.mods if m.get('id')]
    if not mods_with_id:
         return send_message(get_msg('err_no_mods_id', ucid, default="Mods configured but no IDs set."), ucid)
         
    limit = 15
    total = len(mods_with_id)
    total_pages = math.ceil(total / limit)
    page = max(1, min(page, total_pages))
    
    start = (page - 1) * limit
    page_items = mods_with_id[start:start+limit]
    
    lines = [f"^3Mods Page {page}/{total_pages}:"]
    for m in page_items:
        lines.append(f"^7{m['name']} (^2{m['id']}^7)")
        
    msg = "\n".join(lines)
    send_message(msg, ucid)

def cmd_setmod(ucid: int, uname: str, args: List[str]):
    if not is_admin(uname):
        return send_message(get_msg('err_no_admin', ucid), ucid)
        
    if not args:
        return send_message("^7Usage: !setmod <Mod Name | Mod ID>", ucid)
        
    query = " ".join(args).upper()
    target_id = None
    
    # Check if query matches an ID directly (6 hex chars)
    if len(query) == 6 and all(c in string.hexdigits for c in query):
        target_id = query
    elif query in STATE.mod_map:
        target_id = STATE.mod_map[query]
    else:
        # Partial search
        for m in STATE.mods:
            if m.get('id') and query in m['name'].upper():
                 target_id = m['id']
                 break
    
    if target_id:
        with STATE.lock:
            # We treat this as an 'Admin Override' similar to setcars, but for a mod.
            # We can't mix Mods + Official cars easily via ACI packet without InSim 9 logic, 
            # so we use /allowmod which restricts to THAT mod only usually?
            # Actually /allowmod adds to allowed list?
            # User wants to set the server to this mod.
            STATE.allowed_cars_filter = 0 # 0 usually means 'any' in bitmask logic, but we need to signal 'MOD'
            # We probably need a separate state for 'Current Mod'.
            # But for simplicity, let's just execute the command.
            pass
            
        send_message(f"/allowmod {target_id}")
        send_message(f"^2Mod allowed: {target_id}")
    else:
        send_message("^1Mod not found.", ucid)

# --- TEAM COMMANDS ---
def show_team_menu(ucid: int, uname: str):
    res = send_to_api('get_team_info', {'uname': uname})
    
    actions = []
    if res and res.get('status') == 'success':
        team = res.get('team', {})
        is_leader = False
        members = team.get('members_data', [])
        for m in members:
            if m.get('uname') == uname and m.get('role') in ['jefe', 'admin']:
                is_leader = True
                
        actions.append({'id': 'team_info', 'name': get_msg('team_btn_info', ucid), 'desc': get_msg('team_desc_info', ucid)})
        if is_leader:
            actions.append({'id': 'team_pending', 'name': get_msg('team_btn_pending', ucid), 'desc': get_msg('team_desc_pending', ucid)})
        actions.append({'id': 'team_leave', 'name': get_msg('team_btn_leave', ucid), 'desc': get_msg('team_desc_leave', ucid)})
    else:
        actions.append({'id': 'team_create', 'name': get_msg('team_btn_create', ucid), 'desc': get_msg('team_create_usage', ucid)})
        actions.append({'id': 'team_join', 'name': get_msg('team_btn_join', ucid), 'desc': get_msg('team_usage_join', ucid)})
        
    headers = [get_msg('adm_action', ucid), get_msg('cmd_desc', ucid), get_msg('adm_open', ucid)]
    data = [[f"^3{act['name']}", f"^7{act['desc']}", f"^2[{get_msg('adm_open', ucid).upper()}]"] for act in actions]
    PAGE_STATE[ucid] = {'cmd': '!team_menu', 'rows': actions, 'page': 1, 'total_pages': 1}
    display_table_with_menu(ucid, get_msg('team_menu_title', ucid), headers, data, "!team_menu")

def team_create(ucid: int, uname: str, args: List[str]):
    if len(args) < 1:
        return send_message(get_msg('team_create_usage', ucid), ucid)
    name = " ".join(args).strip()
    if len(name) > 30:
        return send_message(get_msg('team_name_len', ucid), ucid)
    
    res = send_to_api('team_create', {'uname': uname, 'name': name})
    if not res: return send_message(get_msg('api_error', ucid), ucid)
    
    if res.get('status') == 'success':
        send_message(get_msg('team_created', ucid, name=res.get('name'), id=res.get('team_id')), ucid)
    else:
        msg_key = res.get('message', 'api_error')
        send_message(get_msg(msg_key, ucid), ucid)

def team_request_join(ucid: int, uname: str, args: List[str]):
    if len(args) < 1:
        return send_message(get_msg('team_usage_join', ucid), ucid)
    try:
        team_id = int(args[0])
    except:
        return send_message(get_msg('invalid_id', ucid), ucid)

    res = send_to_api('team_request_join', {'uname': uname, 'team_id': team_id})
    if not res: return send_message(get_msg('api_error', ucid), ucid)
    
    if res.get('status') == 'success':
        send_message(get_msg('team_request_sent', ucid, name=res.get('name')), ucid)
    else:
        msg_key = res.get('message', 'api_error')
        send_message(get_msg(msg_key, ucid), ucid)

def team_accept(ucid: int, uname: str, args: List[str]):
    if len(args) < 1:
        return send_message(get_msg('team_usage_accept', ucid), ucid)
    target_uname = args[0]
    
    res = send_to_api('team_accept', {'uname': uname, 'target_uname': target_uname})
    if not res: return send_message(get_msg('api_error', ucid), ucid)
    
    if res.get('status') == 'success':
        send_message(get_msg('team_accepted', ucid, user=target_uname), ucid)
    else:
        msg_key = res.get('message', 'api_error')
        send_message(get_msg(msg_key, ucid), ucid)

def team_kick(ucid: int, uname: str, args: List[str]):
    if len(args) < 1:
        return send_message(get_msg('team_usage_kick', ucid), ucid)
    target_uname = args[0]
    
    res = send_to_api('team_kick', {'uname': uname, 'target_uname': target_uname})
    if not res: return send_message(get_msg('api_error', ucid), ucid)
    
    if res.get('status') == 'success':
        send_message(get_msg('team_kicked', ucid, user=target_uname), ucid)
    else:
        msg_key = res.get('message', 'api_error')
        send_message(get_msg(msg_key, ucid), ucid)

def team_decline(ucid: int, uname: str, args: List[str]):
    if len(args) < 1:
        return send_message(get_msg('team_usage_decline', ucid), ucid)
    target_uname = args[0]
    
    res = send_to_api('team_decline', {'uname': uname, 'target_uname': target_uname})
    if not res: return send_message(get_msg('api_error', ucid), ucid)
    
    if res.get('status') == 'success':
        send_message(get_msg('team_declined', ucid, user=target_uname), ucid)
    else:
        msg_key = res.get('message', 'api_error')
        send_message(get_msg(msg_key, ucid), ucid)

def team_promote(ucid: int, uname: str, args: List[str]):
    if len(args) < 1:
        return send_message(get_msg('team_usage_promote', ucid), ucid)
    target_uname = args[0]
    
    res = send_to_api('team_promote', {'uname': uname, 'target_uname': target_uname})
    if not res: return send_message(get_msg('api_error', ucid), ucid)
    
    if res.get('status') == 'success':
        send_message(get_msg('team_promoted', ucid, user=target_uname), ucid)
    else:
        msg_key = res.get('message', 'api_error')
        send_message(get_msg(msg_key, ucid), ucid)

def team_pending(ucid: int, uname: str):
    res = send_to_api('get_team_pending', {'uname': uname})
    if not res: return send_message(get_msg('api_error', ucid), ucid)
    
    if res.get('status') != 'success':
        msg_key = res.get('message', 'api_error')
        return send_message(get_msg(msg_key, ucid), ucid)
        
    requests = res.get('requests', [])
    if not requests:
        return send_message(get_msg('no_pending_requests', ucid), ucid)
        
    headers = [get_msg('header_player', ucid), get_msg('header_date', ucid), get_msg('btn_accept', ucid), get_msg('btn_decline', ucid)]
    data = []
    rows_context = []
    for r in requests:
        date_str = str(r.get('created_at', ''))[:10]
        data.append([f"^2{r['uname']}", f"^7{date_str}", f"^2[{get_msg('btn_accept', ucid).upper()}]", f"^1[{get_msg('btn_decline', ucid).upper()}]"])
        rows_context.append({'uname': r['uname']})
        
    PAGE_STATE[ucid] = {'cmd': '!team pending', 'page': 1, 'total_pages': 1, 'rows': rows_context, 'is_leader': True}
    display_table_with_menu(ucid, get_msg('team_pending_title', ucid), headers, data, "!team pending")

def team_leave(ucid: int, uname: str):
    res = send_to_api('team_leave', {'uname': uname})
    if not res: return send_message(get_msg('api_error', ucid), ucid)
    
    if res.get('status') == 'success':
        send_message(get_msg('team_left', ucid), ucid)
    else:
        msg_key = res.get('message', 'api_error')
        send_message(get_msg(msg_key, ucid), ucid)

def team_info(ucid: int, uname: str):
    res = send_to_api('get_team_info', {'uname': uname})
    if not res: return send_message(get_msg('api_error', ucid), ucid)
    
    if res.get('status') != 'success':
        msg_key = res.get('message', 'api_error')
        return send_message(get_msg(msg_key, ucid), ucid)
        
    team = res.get('team', {})
    members = team.get('members_data', [])
    
    is_viewer_leader = False
    for m in members:
        if m['uname'] == uname and m['role'] in ['jefe', 'admin']:
            is_viewer_leader = True

    title = f"^3[TEAM] ^7{team['name']} ^3- {team['points']} PTS"
    headers = [get_msg('header_player', ucid), get_msg('header_role', ucid)]
    if is_viewer_leader:
        headers.extend([get_msg('btn_kick', ucid), get_msg('btn_promote', ucid)])
        
    data = []
    rows_context = []
    for m in members:
        row = [f"^2{m['uname']}", f"^7{m['role']}"]
        if is_viewer_leader:
            if m['uname'] != uname:
                row.extend([f"^1[{get_msg('btn_kick', ucid).upper()}]", f"^3[{get_msg('btn_promote', ucid).upper()}]"])
            else:
                row.extend(["", ""])
        data.append(row)
        rows_context.append({'uname': m['uname']})
        
    PAGE_STATE[ucid] = {'cmd': '!team info', 'page': 1, 'total_pages': 1, 'rows': rows_context, 'is_leader': is_viewer_leader}
    display_table_with_menu(ucid, title, headers, data, "!team info")

def teams_list(ucid: int, page: int = 1):
    res = fetch_api_json('get_rankings', {'type': 'teams', 'limit': 10, 'offset': (page-1)*10}, use_cache=False)
    if not res or res.get('status') != 'success':
        return send_message(get_msg('api_error', ucid), ucid)
        
    teams = res.get('rankings', [])
    total = res.get('count', 0)
    
    if not teams:
        return send_message(get_msg('no_teams', ucid), ucid)
        
    limit = 10
    total_pages = math.ceil(total / limit) if total > 0 else 1
    
    headers = ["^3ID", get_msg('header_name', ucid), get_msg('header_points', ucid), get_msg('header_members_short', ucid)]
    data = []
    for t in teams:
        data.append([f"^1{t.get('team_id', '')}", f"^2{t.get('name', '')}", f"^3{t.get('total_wins', 0)}", f"^7{t.get('member_count', 0)}"])
        
    PAGE_STATE[ucid] = {'cmd': '!team', 'page': page, 'total_pages': total_pages}
    display_table_with_menu(ucid, get_msg('teams_title', ucid), headers, data, "!team", page, total_pages)

# --- COMMAND HANDLER ---
def cmd_help(ucid: int, page: int = 1):
    lang = 'es'
    with STATE.lock:
        if ucid in STATE.current_race['players']:
            lang = STATE.current_race['players'][ucid].get('language', 'es')
    
    t = TRANSLATIONS.get(lang, TRANSLATIONS['es'])
    headers = [get_msg('cmd_cmd', ucid), get_msg('cmd_desc', ucid)]
    
    # Define capabilities with Key to check config
    # Format: [CmdStr, DescKey, ConfigKey]
    caps = [
        ["!stats", 'desc_stats', 'stats'],
        ["!rank", 'desc_rank', 'stats'],
        ["!top", 'desc_top', 'stats'],
        ["!topwins", 'desc_topwins', 'stats'],
        ["!topcars", 'desc_topcars', 'stats'],
        ["!pb", 'desc_pb', 'stats'],
        ["!sr", 'desc_wr', 'stats'],
        ["!tb", 'desc_tb', 'stats'],
        ["!elo", 'desc_elo', 'stats'],
        ["!team", 'desc_team', 'teams'],
        ["!teams", 'desc_teams', 'teams'],
        ["!nations", 'desc_nations', 'teams'],
        ["!calendar", 'desc_calendar', None],
        ["!signup", 'desc_signup', None],
        ["!unreg", 'desc_unreg', None],
        ["!vote", 'desc_vote', 'voting'],
        ["!register", 'desc_reg', 'register'],
        ["!lang", 'desc_lang', 'help'],
        ["!resetui", 'desc_resetui', 'help'],
        ["!mods", 'desc_mods', 'help'],
        ["!random", 'desc_random', 'help'],
        ["!allcars", 'desc_allcars', 'help'],
        ["!admin", 'desc_admin', 'help'],
        ["!badcombo", 'desc_badcombo', 'voting']
    ]
    
    data = []
    for c_str, d_key, cfg_key in caps:
        # Check enabled
        if cfg_key:
             is_enabled = STATE.config.get(cfg_key, True)
             if isinstance(is_enabled, str) and is_enabled.lower() in ['0', 'false', 'off']: is_enabled = False
             if is_enabled is False or is_enabled == 0: continue
        
        data.append([f"^2{c_str}", t.get(d_key, "Desc")])

    limit = 10
    total_items = len(data)
    total_pages = math.ceil(total_items / limit) if total_items > 0 else 1
    if page < 1: page = 1
    if page > total_pages: page = total_pages
    
    start_idx = (page - 1) * limit
    end_idx = start_idx + limit
    data = data[start_idx:end_idx]

    display_table_with_menu(ucid, t['help_title'], headers, data, "!help", page, total_pages)


def preload_rankings_loop():
    """Background task to fetch top 500 rankings periodically for local speed."""
    while True:
        try:
            # logging.info("Preloading bookings (Top 500)...")
            data = fetch_api_json("rankings.php", {'limit': 500, 'offset': 0}, use_cache=False)
            if data and 'rankings' in data:
                with STATE.lock:
                    STATE.preloaded_rankings = data['rankings']
                # logging.info(f"Preloaded {len(STATE.preloaded_rankings)} rankings.")
        except Exception as e:
            logging.error(f"Preload Error: {e}")
        
        time.sleep(300)  # Every 5 minutes

def fetch_rankings_api(page: int, limit: int = 15) -> List[Dict]:
    """Helper to fetch rankings from API when DB is not available."""
    # Try preloaded first
    offset = (page - 1) * limit
    with STATE.lock:
        if STATE.preloaded_rankings and len(STATE.preloaded_rankings) > offset:
            # We have at least some data for this page locally
            # If the page extends beyond what we have, we might return partial or need to fetch
            # But usually folks look at top pages.
            end = offset + limit
            if end <= len(STATE.preloaded_rankings):
                # We have the full page locally!
                return STATE.preloaded_rankings[offset:end]

    try:
        offset = (page - 1) * limit
        base_url = "https://lfsrank.com/api/" # http://.../api
        url = f"{base_url}/rankings.php?limit={limit}&offset={offset}"
        
        # Use existing cache for these dedicated calls too
        return fetch_api_json("rankings.php", {'limit': limit, 'offset': offset}).get('rankings', [])
    except Exception as e:
        logging.error(f"API Rank Fetch Error: {e}")
    return []
    params = {'limit': limit, 'offset': (page - 1) * limit}
    data = fetch_api_json('rankings.php', params)
    if data and 'rankings' in data:
        return data['rankings']
    return []

def cmd_rank(ucid: int, args: List[str]):
    page = 1
    if args and args[0].isdigit():
        page = int(args[0])
    
    limit = 15
    offset = (page - 1) * limit
    
    headers = [get_msg('rank_header_pos', ucid), get_msg('rank_header_pilot', ucid), get_msg('rank_header_elo', ucid), get_msg('rank_header_wins', ucid)]
    data = []

    conn = get_db_connection()
    if conn:
        try:
            with conn.cursor(dictionary=True) as c:
                c.execute("SELECT uname, elo, wins FROM players ORDER BY elo DESC LIMIT %s OFFSET %s", (limit, offset))
                rows = c.fetchall()
        except Exception as e:
            logging.error(f"Error in cmd_rank DB: {e}")
            rows = []
        finally:
            conn.close()
    else:
        # Fallback to API
        rows = fetch_rankings_api(page, limit)

    # Process rows (common for both DB and API results)
    for i, r in enumerate(rows):
        # API might return different keys? JSON from API: uname, elo, wins. Matches.
        # DB row: uname, elo, wins. Matches.
        data.append([str(offset + i + 1), r['uname'], str(r['elo']), str(r['wins'])])
    
    if not data and not conn:
        # Only show error if both failed
        send_message(get_msg('db_error', ucid) + " / API Error", ucid)
        return

    display_table_with_menu(ucid, f"Global Ranking (Page {page})", headers, data, f"!rank {page}")

def cmd_topwins(ucid: int):
    headers = [get_msg('topwins_header_pos', ucid), get_msg('topwins_header_pilot', ucid), get_msg('topwins_header_wins', ucid)]
    data = []

    conn = get_db_connection()
    if conn:
        try:
            with conn.cursor(dictionary=True) as c:
                c.execute("SELECT uname, wins FROM players ORDER BY wins DESC LIMIT 15")
                rows = c.fetchall()
                for i, r in enumerate(rows):
                    data.append([str(i+1), r['uname'], str(r['wins'])])
        except Exception as e:
            logging.error(f"DB TopWins Error: {e}")
        finally:
            conn.close()
    
    if not data:
        # API Fallback
        resp = fetch_api_json('rankings.php', {'sort': 'wins', 'limit': 15})
        if resp and 'rankings' in resp:
            for i, r in enumerate(resp['rankings']):
                data.append([str(i+1), r['uname'], str(r['wins'])])
                
    if data:
        display_table_with_menu(ucid, "Top Victorias", headers, data, "!topwins")
    else:
        send_message(get_msg('db_error', ucid) + " / API Error", ucid)

def cmd_me(ucid: int):
    conn = get_db_connection()
    if not conn: return
    try:
        with conn.cursor(dictionary=True) as c:
            with STATE.lock:
                uname = STATE.current_race['players'].get(ucid, {}).get('uname')
            
            if not uname: return
            
            c.execute("SELECT elo, wins, races_completed, total_laps, total_distance FROM players WHERE uname = %s", (uname,))
            r = c.fetchone()
            
            if r:
                msg = f"^3Stats de {uname}:^7\nELO: ^2{r['elo']}^7 | Wins: ^2{r['wins']}^7 | Carreras: ^2{r['races_completed']}^7"
                send_message(msg, ucid)
                msg2 = f"Laps: ^2{r['total_laps']}^7 | Dist: ^2{r['total_distance']:.1f} km"
                send_message(msg2, ucid)
            else:
                send_message(get_msg('stats_not_found', ucid), ucid)
    finally:
        conn.close()

def cmd_allcars(ucid: int):
    logging.info("ACTIVATING ALL CARS + MODS")
    send_message("/cars all")
    send_message("/mid 1") # Enable Mod Support Check
    
    count = 0
    for m in STATE.mods:
        if m.get('id'):
            send_message(f"/allowmod {m['id']}")
            count += 1
            time.sleep(0.1) # Prevent flooding
            
    send_message(f"^2All standard cars and {count} mods allowed!")

def cmd_list_mods(ucid: int):
    msg = "^3Mods Configurados: "
    for m in STATE.mods:
        msg += f"^7{m['name']}, "
    send_message(msg[:-2], ucid)

def cmd_setmod(ucid: int, args: List[str]):
    if not args: return send_message("^1Uso: !setmod <ModID/Nombre>", ucid)
    query = " ".join(args).upper()
    
    mod_id = None
    # 1. Search by exact ID in map
    if query in STATE.mod_map:
        mod_id = query
    elif query in STATE.mod_map.values():
        # Iterate to find ID (slow but fine)
        for mid, name in STATE.mod_map.items():
            if name == query:
                mod_id = mid
                break
    
    # 2. Search by fuzzy name in STATE.mods
    if not mod_id:
        for m in STATE.mods:
            if m['name'].upper() == query or m['id'] == query:
                mod_id = m['id']
                break
    
    # 3. If raw ID provided (6 chars hex)
    if not mod_id and len(query) == 6:
        mod_id = query
        
    if mod_id:
        send_message(f"/allowmod {mod_id}")
        send_message(f"^2Mod {mod_id} permitido.")
    else:
        send_message("^1Mod no encontrado.")

def cmd_lang(ucid: int, args: List[str]):
    logging.info(f"DEBUG: cmd_lang called for UCID {ucid} with args: {args}")

    if not args:
        return send_message(get_msg('lang_usage', ucid), ucid)
    
    new_lang = args[0].lower()
    if new_lang not in ['es', 'en']:
        return send_message(get_msg('lang_options', ucid), ucid)
    
    conn = get_db_connection()
    if not conn: return
    try:
        with conn.cursor() as c:
            with STATE.lock:
                if ucid in STATE.current_race['players']:
                    uname = STATE.current_race['players'][ucid]['uname']
                    STATE.current_race['players'][ucid]['language'] = new_lang
                    c.execute("UPDATE players SET language = %s WHERE uname = %s", (new_lang, uname))
                    conn.commit()
                    send_message(get_msg('lang_set', ucid), ucid)
                else:
                    send_message("^1Error: No te encuentro en la lista de jugadores. ^7Reconecta para arreglarlo.", ucid)
    finally:
        conn.close()

def cmd_top(ucid: int):
    conn = get_db_connection()
    if not conn: return
    try:
        with conn.cursor(dictionary=True) as c:
            with STATE.lock:
                player = STATE.current_race['players'].get(ucid)
                current_car = player['car'] if player else None
            current_track = STATE.current_track

            if not current_track:
                current_track = "FE1" # Fallback for track
            
            if not current_car or current_car == 'N/A':
                # If car is unknown, we cannot query for a specific car's top times.
                # The !top command is designed for track/car combinations.
                # Let's fail gracefully like !pb does when car is missing.
                return send_message(get_msg('err_track_car', ucid), ucid)

            c.execute("SELECT uname, lap_time FROM track_records WHERE track = %s AND car = %s ORDER BY lap_time ASC LIMIT 10", (current_track, current_car))
            rows = c.fetchall()
            if not rows:
                return send_message(get_msg('err_no_data', ucid), ucid)

            headers = ["^3#", get_msg('header_pilot', ucid), get_msg('header_time', ucid)]
            data = [[f"^1{i+1}", f"^7{r['uname']}", f"^2{format_lap_time(r['lap_time'])}"] for i, r in enumerate(rows)]
            display_table_with_menu(ucid, get_msg('top_title', ucid, track=current_track, car=current_car), headers, data, "!top")
    finally:
        conn.close()

def cmd_tb(ucid: int):
    conn = get_db_connection()
    if not conn: return
    try:
        with conn.cursor(dictionary=True) as c:
            with STATE.lock:
                player = STATE.current_race['players'].get(ucid)
                if not player: return
                uname = player['uname']
                current_car = player['car']
            current_track = STATE.current_track

            if not current_track or not current_car or current_car == 'N/A':
                return send_message(get_msg('must_be_on_track_tb', ucid), ucid)

            c.execute("""
                SELECT split_number, MIN(split_time) as best_split 
                FROM split_times 
                WHERE uname = %s AND track = %s AND car = %s 
                GROUP BY split_number 
                ORDER BY split_number ASC
            """, (uname, current_track, current_car))
            rows = c.fetchall()
            
            if not rows:
                return send_message(get_msg('no_splits', ucid), ucid)

            total_time = 0
            split_strs = []
            for r in rows:
                total_time += r['best_split']
                split_strs.append(f"S{r['split_number']}: ^2{format_lap_time(r['best_split'])}^7")
            
            msg = f"^3Theoretical TB ({current_track}/{current_car}): ^1{format_lap_time(total_time)}^7 (" + ", ".join(split_strs) + ")"
            send_message(msg, ucid)
    finally:
        conn.close()

def show_badcombo_menu(ucid: int):
    # Reasons for reporting - Updated based on user feedback
    reasons = [
        {'id': 'no_lights', 'name': 'No Lights @ Night', 'desc': 'Car has no lights in dark conditions'},
        {'id': 'wrong_tires', 'name': 'Slicks on Dirt', 'desc': 'Car unsuitable for surface (Rally/Road mismatch)'},
        {'id': 'too_big', 'name': 'Car Too Big', 'desc': 'Car too large for small track (e.g. Karting)'},
        {'id': 'broken_mod', 'name': 'Broken Mod/Track', 'desc': 'Glitched geometry or unplayable'},
        {'id': 'other', 'name': 'Other / Troll', 'desc': 'Other issue'},
    ]
    
    headers = ["Report Reason", "Description", "Submit"]
    data = []
    
    for r in reasons:
        data.append([
            f"^3{r['name']}",
            f"^7{r['desc']}",
            f"^1[REPORT]"
        ])
        
    PAGE_STATE[ucid] = {'cmd': '!badcombo', 'rows': reasons, 'page': 1, 'total_pages': 1}
    display_table_with_menu(ucid, "Report Config Mala", headers, data, "!badcombo")

def sync_config_to_api():
    if not getattr(ARGS, 'api_key', None): return
    threading.Thread(target=send_to_api, args=('save_server_config', {'config': STATE.config}), daemon=True).start()

def show_admin_menu(ucid: int):
    state_mods = '^2ON' if STATE.config.get('allow_mods', True) else '^1OFF'
    actions = [
        {'id': 'menu_control', 'name': get_msg('adm_race_ctrl', ucid), 'desc': get_msg('adm_race_ctrl_desc', ucid)},
        {'id': 'menu_rotation', 'name': get_msg('adm_rot', ucid), 'desc': get_msg('adm_rot_desc', ucid)},
        {'id': 'menu_multiclass', 'name': get_msg('adm_mc', ucid), 'desc': get_msg('adm_mc_desc', ucid, max=STATE.config.get('max_multi_class', 1))},
        {'id': 'menu_categories', 'name': get_msg('adm_cats', ucid), 'desc': get_msg('adm_cats_desc', ucid)},
        {'id': 'toggle_mods', 'name': get_msg('adm_mods', ucid, state=state_mods), 'desc': get_msg('adm_mods_desc', ucid)},
        {'id': 'all_cars', 'name': get_msg('adm_all_cars', ucid), 'desc': get_msg('adm_all_cars_desc', ucid)},
        {'id': 'all_mods', 'name': get_msg('adm_all_mods', ucid), 'desc': get_msg('adm_all_mods_desc', ucid)},
        {'id': 'reset_cars', 'name': get_msg('adm_reset_cars', ucid), 'desc': get_msg('adm_reset_cars_desc', ucid)},
        {'id': 'abort_vote', 'name': get_msg('adm_abort_vote', ucid), 'desc': get_msg('adm_abort_vote_desc', ucid)},
    ]
    headers = [get_msg('adm_action', ucid), get_msg('cmd_desc', ucid), get_msg('adm_open', ucid)]
    data = [[f"^3{act['name']}", f"^7{act['desc']}", f"^2[{get_msg('adm_open', ucid).upper()}]"] for act in actions]
    PAGE_STATE[ucid] = {'cmd': '!admin', 'rows': actions, 'page': 1, 'total_pages': 1}
    display_table_with_menu(ucid, get_msg('adm_main_title', ucid), headers, data, "!admin")

def show_admin_control(ucid: int):
    max_races = int(STATE.config.get('max_races', 5))
    pre_race = _get_pre_race_delay()
    actions = [
        {'id': 'start', 'name': get_msg('adm_start', ucid), 'desc': get_msg('adm_start_desc', ucid)},
        {'id': 'restart', 'name': get_msg('adm_restart', ucid), 'desc': get_msg('adm_restart_desc', ucid)},
        {'id': 'end', 'name': get_msg('adm_end', ucid), 'desc': get_msg('adm_end_desc', ucid)},
        {'id': 'force_vote', 'name': get_msg('adm_force_vote', ucid), 'desc': get_msg('adm_force_vote_desc', ucid)},
        {'id': 'max_races_add', 'name': get_msg('adm_max_races_add', ucid), 'desc': get_msg('adm_current_val', ucid, val=max_races)},
        {'id': 'max_races_sub', 'name': get_msg('adm_max_races_sub', ucid), 'desc': get_msg('adm_current_val', ucid, val=max_races)},
        {'id': 'pre_race_add', 'name': get_msg('adm_pre_race_add', ucid), 'desc': get_msg('adm_current_val', ucid, val=f"{pre_race}s")},
        {'id': 'pre_race_sub', 'name': get_msg('adm_pre_race_sub', ucid), 'desc': get_msg('adm_current_val', ucid, val=f"{pre_race}s")},
        {'id': 'back', 'name': get_msg('adm_back', ucid), 'desc': get_msg('adm_back_desc', ucid)},
    ]
    headers = [get_msg('adm_action', ucid), get_msg('cmd_desc', ucid), get_msg('adm_run', ucid)]
    data = [[f"^3{act['name']}", f"^7{act['desc']}", f"^2[{get_msg('adm_run', ucid).upper()}]"] for act in actions]
    PAGE_STATE[ucid] = {'cmd': '!admin_control', 'rows': actions, 'page': 1, 'total_pages': 1}
    display_table_with_menu(ucid, get_msg('adm_ctrl_title', ucid), headers, data, "!admin_control")

def show_admin_rotation(ucid: int):
    actions = [
        {'id': 'random', 'name': get_msg('adm_rand', ucid), 'desc': get_msg('adm_rand_desc', ucid)},
        {'id': 'random_std', 'name': get_msg('adm_rand_std', ucid), 'desc': get_msg('adm_rand_std_desc', ucid)},
        {'id': 'random_mods', 'name': get_msg('adm_rand_mods', ucid), 'desc': get_msg('adm_rand_mods_desc', ucid)},
        {'id': 'back', 'name': get_msg('adm_back', ucid), 'desc': get_msg('adm_back_desc', ucid)},
    ]
    headers = [get_msg('adm_action', ucid), get_msg('cmd_desc', ucid), get_msg('adm_run', ucid)]
    data = [[f"^3{act['name']}", f"^7{act['desc']}", f"^2[{get_msg('adm_run', ucid).upper()}]"] for act in actions]
    PAGE_STATE[ucid] = {'cmd': '!admin_rotation', 'rows': actions, 'page': 1, 'total_pages': 1}
    display_table_with_menu(ucid, get_msg('adm_rot_title', ucid), headers, data, "!admin_rotation")

def show_admin_multiclass(ucid: int):
    max_mc = int(STATE.config.get('max_multi_class', 1))
    fixed = bool(STATE.config.get('multi_class_fixed', False))
    fixed_str = "^2ON" if fixed else "^1OFF"
    smart = bool(STATE.config.get('multi_class_smart', True))
    smart_str = get_msg('adm_mc_smart_on' if smart else 'adm_mc_smart_off', ucid)
    
    actions = [
        {'id': 'mc_1', 'name': get_msg('adm_mc_max', ucid, n=1), 'desc': f"{'^2[ACTIVE]' if max_mc == 1 else ''} {get_msg('adm_mc_single', ucid)}"},
        {'id': 'mc_2', 'name': get_msg('adm_mc_max', ucid, n=2), 'desc': f"{'^2[ACTIVE]' if max_mc == 2 else ''} {get_msg('adm_mc_dual', ucid)}"},
        {'id': 'mc_3', 'name': get_msg('adm_mc_max', ucid, n=3), 'desc': f"{'^2[ACTIVE]' if max_mc == 3 else ''} {get_msg('adm_mc_tri', ucid)}"},
        {'id': 'mc_4', 'name': get_msg('adm_mc_max', ucid, n=4), 'desc': f"{'^2[ACTIVE]' if max_mc == 4 else ''} {get_msg('adm_mc_quad', ucid)}"},
        {'id': 'toggle_fixed', 'name': get_msg('adm_fixed', ucid, state=fixed_str), 'desc': get_msg('adm_fixed_desc', ucid)},
        {'id': 'toggle_smart', 'name': get_msg('adm_mc_smart', ucid, state=smart_str), 'desc': get_msg('adm_mc_smart_desc', ucid)},
        {'id': 'back', 'name': get_msg('adm_back', ucid), 'desc': get_msg('adm_back_desc', ucid)},
    ]
    headers = [get_msg('adm_action', ucid), get_msg('cmd_desc', ucid), get_msg('adm_select', ucid)]
    data = [[f"^3{act['name']}", f"^7{act['desc']}", f"^2[{get_msg('adm_select', ucid).upper()}]"] for act in actions]
    PAGE_STATE[ucid] = {'cmd': '!admin_multiclass', 'rows': actions, 'page': 1, 'total_pages': 1}
    display_table_with_menu(ucid, get_msg('adm_mc_title', ucid), headers, data, "!admin_multiclass")

def show_admin_categories(ucid: int, page: int = 1):
    cats = list(ALL_CATEGORY_NAMES)
    per_page = 8
    total_pages = max(1, math.ceil(len(cats) / per_page))
    page = max(1, min(page, total_pages))
    start = (page - 1) * per_page
    slice_cats = cats[start:start + per_page]

    allowed = STATE.config.get('allowed_classes', [])
    
    actions = []
    for c in slice_cats:
        is_on = (not allowed) or (c in allowed)
        status = "^2[ON]" if is_on else "^1[OFF]"
        c_label = f"{c} [MOD]" if c in MOD_CATEGORY_NAMES else c
        actions.append({'id': f'toggle_cat_{c}', 'name': get_msg('adm_cat_toggle', ucid, c=c_label), 'desc': get_msg('adm_cat_curr', ucid, status=status), 'cat': c})
        
    actions.append({'id': 'allow_all', 'name': get_msg('adm_allow_all', ucid), 'desc': get_msg('adm_allow_all_desc', ucid)})
    actions.append({'id': 'back', 'name': get_msg('adm_back', ucid), 'desc': get_msg('adm_back_desc', ucid)})
    
    headers = [get_msg('adm_category', ucid), get_msg('adm_status', ucid), get_msg('adm_toggle', ucid)]
    data = [[f"^3{act['name']}", f"^7{act['desc']}", f"^2[{get_msg('adm_toggle', ucid).upper()}]"] for act in actions]
    PAGE_STATE[ucid] = {'cmd': '!admin_categories', 'rows': actions, 'page': page, 'total_pages': total_pages}
    display_table_with_menu(ucid, get_msg('adm_cats_title', ucid), headers, data, "!admin_categories", page, total_pages)


def show_teams(ucid: int, page: int = 1):
    conn = get_db_connection()
    if not conn: return
    try:
        with conn.cursor(dictionary=True) as c:
            c.execute("SELECT COUNT(*) as count FROM teams")
            total = c.fetchone()['count']
            limit = 10
            total_pages = math.ceil(total / limit) if total > 0 else 1
            offset = (page - 1) * limit
            
            c.execute("SELECT name, points FROM teams ORDER BY points DESC LIMIT %s OFFSET %s", (limit, offset))
            rows = c.fetchall()
            
            headers = [get_msg('header_pos', ucid), get_msg('header_team', ucid), get_msg('header_points', ucid)]
            data = [[offset + i + 1, f"^7{r['name']}", f"^2{r['points']}"] for i, r in enumerate(rows)]
            
            PAGE_STATE[ucid] = {'cmd': '!teams', 'page': page, 'total_pages': total_pages}
            display_table_with_menu(ucid, get_msg('teams_rank_title', ucid), headers, data, "!teams", page, total_pages)
    finally:
        conn.close()

def show_nations(ucid: int, page: int = 1):
    conn = get_db_connection()
    if not conn: return
    try:
        with conn.cursor(dictionary=True) as c:
            # Aggregate wins by nation. Filter out NULLs.
            c.execute("SELECT COUNT(DISTINCT nation) as count FROM players WHERE nation IS NOT NULL AND nation != ''")
            res = c.fetchone()
            total = res['count'] if res else 0
            
            limit = 10
            total_pages = math.ceil(total / limit) if total > 0 else 1
            offset = (page - 1) * limit
            
            # Group by nation and sum wins
            c.execute("""
                SELECT nation, SUM(wins) as total_wins 
                FROM players 
                WHERE nation IS NOT NULL AND nation != '' 
                GROUP BY nation 
                ORDER BY total_wins DESC 
                LIMIT %s OFFSET %s
            """, (limit, offset))
            rows = c.fetchall()
            
            headers = [get_msg('rank_pos', ucid), get_msg('header_nation', ucid), get_msg('header_wins', ucid)]
            data = [[offset + i + 1, f"^7{r['nation']}", f"^2{r['total_wins']}"] for i, r in enumerate(rows)]
            
            PAGE_STATE[ucid] = {'cmd': '!nations', 'page': page, 'total_pages': total_pages}
            display_table_with_menu(ucid, get_msg('nations_rank_title', ucid), headers, data, "!nations", page, total_pages)
    finally:
        conn.close()

def _format_calendar_countdown(seconds_until: int, status: str, ucid: int) -> str:
    if str(status or '').lower() in ('running', 'starting') or int(seconds_until or 0) <= 0:
        return get_msg('calendar_live', ucid)
    secs = max(0, int(seconds_until))
    days = secs // 86400
    hours = (secs % 86400) // 3600
    mins = (secs % 3600) // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{max(1, mins)}m"

def _format_calendar_access(ev: Dict[str, Any], ucid: int) -> str:
    parts = []
    min_elo = int(ev.get('min_elo') or 0)
    max_elo = int(ev.get('max_elo') or 0)
    if min_elo > 0 and max_elo > 0:
        parts.append(f"{min_elo}-{max_elo}")
    elif min_elo > 0:
        parts.append(f"ELO {min_elo}+")
    elif max_elo > 0:
        parts.append(f"ELO <={max_elo}")
    if ev.get('registration_required'):
        parts.append(get_msg('calendar_reg_short', ucid))
    return " ".join(parts) if parts else get_msg('calendar_open', ucid)

def _format_calendar_combo(ev: Dict[str, Any]) -> str:
    track = str(ev.get('track') or 'RANDOM').strip() or 'RANDOM'
    car = str(ev.get('car') or '').strip()
    return f"{track} {car}" if car else track

def show_calendar_event_detail(ucid: int, ev: Dict[str, Any]):
    start_utc = str(ev.get('start_time_utc') or '')[:16]
    when = _format_calendar_countdown(int(ev.get('seconds_until') or 0), str(ev.get('status') or 'scheduled'), ucid)
    title = str(ev.get('title') or '').strip()
    champ_name = str(ev.get('championship_name') or '').strip()
    rnd = int(ev.get('round_number') or 0)
    if champ_name:
        full_title = f"{champ_name} R{rnd}: {title}" if (rnd > 0 and title) else (f"{champ_name} R{rnd}" if rnd > 0 else (title or champ_name))
    else:
        full_title = title or f"Event #{ev.get('id', '?')}"

    combo = _format_calendar_combo(ev)
    meta_parts = []
    laps = int(ev.get('laps') or 0)
    qual = int(ev.get('qual_mins') or 0)
    if laps > 0:
        meta_parts.append(f"{laps}L")
    if qual > 0:
        meta_parts.append(f"Q{qual}m")
    meta_parts.append(_format_calendar_access(ev, ucid))
    reg_cnt = int(ev.get('reg_count') or 0)
    max_slots = int(ev.get('max_slots') or 0)
    if max_slots > 0:
        meta_parts.append(f"{reg_cnt}/{max_slots}")
    elif reg_cnt > 0:
        meta_parts.append(f"{reg_cnt} {get_msg('calendar_reg_short', ucid)}")
    if ev.get('has_password'):
        meta_parts.append("Pass")

    send_message(get_msg('calendar_detail', ucid, title=full_title, start_utc=start_utc, when=when), ucid)
    send_message(get_msg('calendar_detail_meta', ucid, combo=combo, meta=" | ".join(meta_parts)), ucid)
    if ev.get('id'):
        send_message(get_msg('calendar_detail_signup', ucid, id=ev['id']), ucid)

def cmd_signup(ucid: int, uname: str, args: List[str], unregister: bool = False):
    if not uname:
        return
    event_id = 0
    if args:
        raw_id = str(args[0]).strip().lstrip('#')
        if raw_id.isdigit():
            event_id = int(raw_id)
        else:
            send_message(get_msg('signup_err_not_found', ucid), ucid)
            return

    action = 'unregister_scheduled_event' if unregister else 'register_scheduled_event'
    res = send_to_api(action, {'scheduled_race_id': event_id, 'uname': uname})
    if not res or not isinstance(res, dict):
        send_message(get_msg('signup_err_generic', ucid), ucid)
        return

    if res.get('status') == 'success':
        res_ev_id = int(res.get('event_id') or event_id or 0)
        STATE.event_elig_cache.pop(f"{res_ev_id}:{uname.lower()}", None)
        title = str(res.get('title') or f"Event #{res_ev_id}")
        if unregister:
            send_message(get_msg('unreg_ok', ucid, id=res_ev_id, title=title), ucid)
        else:
            send_message(get_msg(
                'signup_ok',
                ucid,
                id=res_ev_id,
                title=title,
                elo=int(res.get('elo') or 1500),
                regs=int(res.get('reg_count') or 1),
            ), ucid)
        return

    reason = str(res.get('reason') or '')
    if reason == 'min_elo':
        send_message(get_msg('signup_err_min_elo', ucid, elo=int(res.get('elo') or 0), min_elo=int(res.get('min_elo') or 0)), ucid)
    elif reason == 'max_elo':
        send_message(get_msg('signup_err_max_elo', ucid, elo=int(res.get('elo') or 0), max_elo=int(res.get('max_elo') or 0)), ucid)
    elif reason == 'full':
        send_message(get_msg('signup_err_full', ucid), ucid)
    elif reason == 'banned':
        send_message(get_msg('signup_err_banned', ucid), ucid)
    elif reason == 'not_found':
        send_message(get_msg('signup_err_not_found', ucid), ucid)
    else:
        send_message(get_msg('signup_err_generic', ucid), ucid)

def show_calendar(ucid: int, page: int = 1, silent: bool = False):
    uname = STATE.current_race['players'].get(ucid, {}).get('uname', '')
    res = send_to_api('get_scheduled_events', {'page': page, 'limit': 6, 'uname': uname})
    if not res or res.get('status') != 'success':
        send_message(get_msg('calendar_error', ucid), ucid)
        return

    events = res.get('events') or []
    if not events:
        send_message(get_msg('calendar_empty', ucid), ucid)
        return

    cur_page = max(1, int(res.get('page') or page))
    total_pages = max(1, int(res.get('total_pages') or 1))
    headers = [
        get_msg('calendar_col_when', ucid),
        get_msg('calendar_col_event', ucid),
        get_msg('calendar_col_combo', ucid),
        get_msg('calendar_col_req', ucid),
        get_msg('calendar_col_action', ucid),
    ]
    data = []
    for ev in events:
        title = str(ev.get('title') or '').strip()
        champ_name = str(ev.get('championship_name') or '').strip()
        rnd = int(ev.get('round_number') or 0)
        if rnd > 0 and title and not title.upper().startswith((f"R{rnd}", f"ROUND {rnd}", f"RONDA {rnd}")):
            ev_label = f"R{rnd} {title}"
        elif title:
            ev_label = title
        elif champ_name:
            ev_label = f"{champ_name} R{rnd}" if rnd > 0 else champ_name
        else:
            ev_label = f"Event #{ev.get('id', '?')}"
        max_slots = int(ev.get('max_slots') or 0)
        reg_count = int(ev.get('reg_count') or 0)
        if ev.get('is_registered'):
            action_lbl = get_msg('calendar_btn_unreg', ucid)
        elif max_slots > 0 and reg_count >= max_slots:
            action_lbl = get_msg('calendar_btn_full', ucid)
        else:
            action_lbl = get_msg('calendar_btn_signup', ucid)
        data.append([
            _format_calendar_countdown(int(ev.get('seconds_until') or 0), str(ev.get('status') or 'scheduled'), ucid),
            ev_label[:28],
            _format_calendar_combo(ev),
            _format_calendar_access(ev, ucid),
            action_lbl,
        ])

    display_table_with_menu(ucid, get_msg('calendar_title', ucid), headers, data, "!calendar", cur_page, total_pages)
    if ucid in PAGE_STATE:
        PAGE_STATE[ucid]['events'] = events
    if not silent:
        send_message(get_msg('calendar_web_hint', ucid), ucid)

def _cfg_bool(key: str, default: bool = True) -> bool:
    val = STATE.config.get(key, default)
    if isinstance(val, str):
        return val.strip().lower() not in ('0', 'false', 'off', 'no', '')
    return bool(val)

def _get_next_calendar_event(force_refresh: bool = False) -> Optional[Dict]:
    with STATE.lock:
        up = getattr(STATE, 'upcoming_scheduled_event', None)
        if up and isinstance(up, dict) and up.get('id'):
            return dict(up)
        cached = getattr(STATE, 'cached_next_calendar_event', None)
        last_ts = float(getattr(STATE, 'last_calendar_cache_ts', 0.0) or 0.0)

    now = time.time()
    if force_refresh or (now - last_ts > 120):
        res = send_to_api('get_scheduled_events', {'page': 1, 'limit': 1})
        with STATE.lock:
            STATE.last_calendar_cache_ts = now
            if res and isinstance(res, dict) and res.get('status') == 'success':
                evs = res.get('events') or []
                STATE.cached_next_calendar_event = evs[0] if evs else None
            cached = getattr(STATE, 'cached_next_calendar_event', None)

    if cached and isinstance(cached, dict):
        ev_copy = dict(cached)
        if ev_copy.get('start_ts'):
            ev_copy['seconds_until'] = int(ev_copy['start_ts']) - int(time.time())
        return ev_copy
    return None

def _build_server_status_parts() -> tuple:
    with STATE.lock:
        act = getattr(STATE, 'active_scheduled_event', None)
        if act and isinstance(act, dict):
            ev_t = str(act.get('title') or f"#{act.get('id', '?')}")[:22]
            mode_str = f"EVENT: {ev_t}"
        else:
            mode_str = "Random"

        allow_mods = _cfg_bool('allow_mods', True)
        try:
            max_mc = max(1, min(4, int(STATE.config.get('max_multi_class', 1) or 1)))
        except Exception:
            max_mc = 1
        mc_smart = _cfg_bool('multi_class_smart', True)

    tags = ["Mods ON" if allow_mods else "Vanilla"]
    if max_mc > 1:
        tags.append(f"Multi x{max_mc} {'Smart' if mc_smart else 'Free'}")
    tags.append("ELO")
    return mode_str, " | ".join(tags)

def send_join_status_summary(ucid: int):
    if ucid == 0:
        return
    try:
        mode_str, cfg_str = _build_server_status_parts()
        send_message(get_msg('welcome_status_line', ucid, mode=mode_str, cfg=cfg_str), ucid)
        nx = _get_next_calendar_event(force_refresh=False)
        if nx and nx.get('id'):
            when = _format_calendar_countdown(int(nx.get('seconds_until') or 0), str(nx.get('status') or 'scheduled'), ucid)
            combo = _format_calendar_combo(nx)
            title = str(nx.get('title') or f"Event #{nx['id']}")[:26]
            send_message(get_msg('welcome_next_event', ucid, title=title, combo=combo, when=when, id=nx['id']), ucid)
    except Exception as e:
        logging.error(f"Join status summary error: {e}")

def hide_spectator_banner(ucid: int):
    if ucid == 0:
        return
    try:
        # SubT=0 (BFN_DEL_BTN) for ClickID range 10..11 only
        send_packet(struct.pack('<BBBBBBBB', 2, 42, 0, 0, ucid, 10, 11, 0))
    except Exception:
        pass

def show_spectator_banner(ucid: int):
    if ucid == 0 or ucid in STATE.banner_dismissed:
        return
    try:
        mode_str, _ = _build_server_status_parts()
        mods_tag = "Mods ON" if _cfg_bool('allow_mods', True) else "Vanilla"
        srv_clean = re.sub(r'\^[0-9a-zA-Z]', '', str(getattr(STATE, 'server_name', 'lfsrank.com') or 'lfsrank.com'))[:18]
        nx = _get_next_calendar_event(force_refresh=False)
        if nx and nx.get('id'):
            when = _format_calendar_countdown(int(nx.get('seconds_until') or 0), str(nx.get('status') or 'scheduled'), ucid)
            title = str(nx.get('title') or f"#{nx['id']}")[:20]
            next_txt = get_msg('banner_next_short', ucid, title=title, when=when)
        else:
            next_txt = get_msg('banner_no_event', ucid)

        banner_text = f" ^3{srv_clean} ^7| ^2{mode_str} ^7| ^6{mods_tag} ^7| ^3{next_txt}"[:110]
        req_c = [1]
        create_button(10, ISB_DARK | ISB_LEFT | ISB_CLICK | ISB_COLOR_STRING, 34, 175, 126, 5, banner_text, ucid, req_c)
        create_button(11, ISB_DARK | ISB_CLICK | ISB_COLOR_CANCEL, 160, 175, 6, 5, "[x]", ucid, req_c)
    except Exception as e:
        logging.error(f"Show spectator banner error: {e}")

def cmd_pb(ucid: int, args: List[str]):
    uname = ""
    with STATE.lock:
        if ucid in STATE.current_race['players']:
            uname = STATE.current_race['players'][ucid]['uname']
    
    if not uname: return

    conn = get_db_connection()
    if conn:
        try:
            with conn.cursor(dictionary=True) as c:
                if not args:
                    # Case 1: My PB on Current Track/Car
                    track = STATE.current_track
                    car = ""
                    with STATE.lock:
                        if ucid in STATE.current_race['players']:
                            car = STATE.current_race['players'][ucid].get('car', 'N/A')
                    
                    if not track or not car or car == 'N/A':
                        return send_message(get_msg('err_track_car', ucid), ucid)

                    # Fix: Ensure uname is clean
                    clean_uname = re.sub(r'\^[A-Za-z0-9]', '', uname)
                    c.execute("SELECT lap_time FROM track_records WHERE uname = %s AND track = %s AND car = %s", (clean_uname, track, car))
                    row = c.fetchone()
                    if row:
                        send_message(get_msg('pb_msg', ucid, track=track, car=car, time=format_lap_time(row['lap_time'])), ucid)
                    else:
                        send_message(get_msg('pb_title', ucid, track=track, car=car) + ": " + get_msg('no_pb', ucid), ucid)
                    return

                # Case 2: Target User or Target Track
                target = args[0]
                # Heuristic: If arg is a track or car, handle differently?
                # Simplified: Assume it's a username query if not a known track
                
                # Check if it looks lik a track
                if target.upper() in VALID_TRACKS:
                     # Show PBs on track?
                     pass # Not implemented fully in legacy either?
                else:
                    # Show partial PBs for user
                    c.execute("SELECT track, car, lap_time FROM track_records WHERE uname = %s ORDER BY lap_time ASC LIMIT 5", (target,))
                    rows = c.fetchall()
                    if not rows: return send_message(get_msg('no_pbs_target', ucid, target=target), ucid)
                    headers = [get_msg('header_track', ucid), get_msg('header_car', ucid), get_msg('header_time', ucid)]
                    data = [[r['track'], r['car'], format_lap_time(r['lap_time'])] for r in rows]
                    display_table_with_menu(ucid, f"PB de {target}", headers, data, "!pb")
        finally:
            conn.close()
    else:
        # API Fallback (Only supports current track/car PB for now)
        if not args:
            track = STATE.current_track
            car = ""
            with STATE.lock:
                if ucid in STATE.current_race['players']:
                    car = STATE.current_race['players'][ucid].get('car', 'N/A')
            
            if not track or not car or car == 'N/A':
                 return send_message(get_msg('err_track_car', ucid), ucid)

            resp = fetch_api_json('api_player.php', {'uname': uname, 'track': track, 'car': car})
            if resp and 'pb' in resp and resp['pb']:
                t_str = format_lap_time(int(resp['pb']['time']))
                send_message(get_msg('pb_msg', ucid, track=track, car=car, time=t_str), ucid)
            else:
                 send_message(get_msg('pb_title', ucid, track=track, car=car) + ": " + get_msg('no_pb', ucid), ucid)
        else:
             send_message(get_msg('db_error', ucid) + " / API Limited", ucid)

def cmd_track(ucid: int):
    track = STATE.current_track
    curr_len = TRACK_LENGTHS.get(track, 0.0)
    # Placeholder for weather/wind as we don't parse NPL detailed info yet or RST
    wind = "0" 
    weather = "0"
    send_message(get_msg('track_info', ucid, track=track, len=curr_len, wind=wind, weather=weather), ucid)

def cmd_web(ucid: int):
    send_message(get_msg('web_info', ucid), ucid)

def cmd_register(ucid: int, args: list = []):
    uname = ""
    with STATE.lock:
        if ucid in STATE.current_race.get('players', {}):
            uname = STATE.current_race['players'][ucid].get('uname', '')
            
    if not STATE.config.get('register', True):
        send_message(get_msg('reg_disabled', ucid), ucid)
        return
        
    if not uname: return
    
    # Server Registration Logic (Generate Token)
    if args and args[0].lower() == 'server':
        resp = send_to_api('generate_server_token', {'uname': uname})
        if resp and resp.get('status') == 'success':
            token = resp.get('token')
            send_message(get_msg('reg_srv_gen', ucid), ucid)
            send_message(get_msg('reg_srv_token', ucid, token=token), ucid)
            send_message(get_msg('reg_srv_help', ucid), ucid)
        else:
            err = resp.get('message', 'Unknown error') if resp else "Network/Timeout error"
            send_message(get_msg('reg_srv_fail', ucid, err=err), ucid)
        return
    
    # Send to API (P2P Node generates Web login code)
    resp = send_to_api('generate_auth_code', {'uname': uname})
    
    if resp and resp.get('status') == 'success' and resp.get('code'):
        code = resp['code']
        headers = [get_msg('reg_type', ucid), get_msg('reg_info', ucid)]
        data = [
            [get_msg('reg_web_prof', ucid), get_msg('reg_web_goto', ucid)],
            [get_msg('reg_login_code', ucid), f"^2{code}"],
            [get_msg('reg_new_srv', ucid), get_msg('reg_click', ucid)]
        ]
        # Setup PAGE_STATE to make the 3rd row clickable
        PAGE_STATE[ucid] = {'cmd': '!register', 'rows': [{'id': 'web'}, {'id': 'code'}, {'id': 'server'}]}
        display_table_with_menu(ucid, get_msg('reg_menu_title', ucid), headers, data, "!register")
    else:
        err = resp.get('message', 'Unknown') if resp else "Network Error"
        send_message(get_msg('reg_fail', ucid, err=err), ucid)

def cmd_wr(ucid: int, args: List[str]):
    conn = get_db_connection()
    if not conn: return send_message(get_msg('db_error', ucid), ucid)
    try:
        with conn.cursor(dictionary=True) as c:
            current_track = STATE.current_track
            if not args:
                with STATE.lock:
                    player = STATE.current_race['players'].get(ucid)
                    current_car = player.get('car', 'N/A') if player else None
                
                if current_track and current_car and current_car != 'N/A':
                    c.execute("SELECT uname, lap_time FROM track_records WHERE track = %s AND car = %s", (current_track, current_car))
                    row = c.fetchone()
                    if row:
                        send_message(get_msg('wr_msg', ucid, track=current_track, car=current_car, holder=row['uname'], time=format_lap_time(row['lap_time'])), ucid)
                    else:
                        send_message(get_msg('wr_title', ucid, track=current_track, car=current_car) + ": " + get_msg('no_wr', ucid), ucid)
                    return

                # Call paginated show_records
                show_records(ucid)
                return
            else:
                track = args[0].upper()
                car = args[1].upper() if len(args) > 1 else None
                if track not in VALID_TRACKS: return send_message(get_msg('invalid_track', ucid), ucid)
                if car and car not in CAR_LIST.values(): return send_message(get_msg('invalid_car', ucid), ucid)
                
                if car:
                    c.execute("SELECT uname, lap_time FROM track_records WHERE track = %s AND car = %s", (track, car))
                    row = c.fetchone()
                    if row: send_message(get_msg('wr_msg', ucid, track=track, car=car, holder=row['uname'], time=format_lap_time(row['lap_time'])), ucid)
                    else: send_message(get_msg('wr_title', ucid, track=track, car=car) + ": " + get_msg('no_wr', ucid), ucid)
                else:
                    c.execute("SELECT car, uname, lap_time FROM track_records WHERE track = %s ORDER BY lap_time ASC", (track,))
                    rows = c.fetchall()
                    if not rows: return send_message(get_msg('no_wr_track', ucid, track=track), ucid)
                    headers = [get_msg('header_car', ucid), get_msg('header_pilot', ucid), get_msg('header_time', ucid)]
                    data = [[r['car'], r['uname'], format_lap_time(r['lap_time'])] for r in rows]
                    display_table_with_menu(ucid, get_msg('records_title', ucid, track=track), headers, data, "!sr")
    finally:
        conn.close()

# --- INSIM HANDLERS ---

def on_new_connection(packet: bytes):
    if len(packet) < 56: return
    try:
        _, _, req_i, ucid, uname_b, pname_b, admin, total, flags, sp3 = struct.unpack('<BBBB24s24sBBBB', packet[:56])
    except struct.error as e:
        logging.error(f"Failed to unpack NCN packet: {e}")
        return

    uname = clean_string(uname_b)
    pname = clean_string(pname_b)

    if ucid == 0:
        logging.info(f"HOST Connected (UCID 0). Ignoring player registration.")
        return

    with STATE.lock:
        # --- CANCEL ROTATION IF SOMEONE JOINS ---
        if STATE.empty_server_timer and STATE.empty_server_timer.is_alive():
            logging.info("Player connected. Canceling empty server rotation.")
            STATE.empty_server_timer.cancel()
            STATE.empty_server_timer = None

        if ucid not in STATE.current_race['players']:
            STATE.current_race['players'][ucid] = {}
        
        player = STATE.current_race['players'][ucid]
        player['uname'] = uname
        player['pname'] = pname
        player['admin'] = (admin > 0)
        
        # Retrieve language from DB
        conn = get_db_connection()
        lang = 'es'
        tid = None
        if conn:
            try:
                with conn.cursor() as c:
                    c.execute("SELECT language, team_id FROM players WHERE uname = %s", (uname,))
                    row = c.fetchone()
                    if row:
                        if row[0]: lang = row[0]
                        if row[1]: tid = row[1]
            except Exception as e:
                logging.error(f"Error retrieving player data for {uname}: {e}")
            finally:
                conn.close()
        
        STATE.current_race['players'][ucid]['language'] = lang
        STATE.current_race['players'][ucid]['team_id'] = tid
        
        logging.info(f"NEW CONNECTION (NCN): {uname} (UCID: {ucid})")
        # Only send welcome if it's a NEW connection (ReqI == 0)
        # If ReqI > 0, it's a response to a status request (IS_TINY_NCN)
        if req_i == 0:
            if STATE.config.get('welcome_msg', True):
                cust_msg = STATE.config.get('welcome_msg_text', '')
                if cust_msg:
                    # Allow formatting with uname
                    try:
                        formatted = cust_msg.format(uname=uname)
                        send_message(formatted, ucid)
                    except:
                        send_message(cust_msg, ucid)
                else:
                    send_message(get_msg('welcome_base', ucid, uname=uname), ucid)
                
                if STATE.config.get('register', True):
                    send_message(get_msg('welcome_reg', ucid), ucid)

            def _async_join_banner(u=ucid):
                send_join_status_summary(u)
                show_spectator_banner(u)
            threading.Thread(target=_async_join_banner, daemon=True).start()

def on_connection_leave(packet: bytes):
    # ISP_CNL - Packet Type 19
    if len(packet) < 8: return
    
    # Structure: Size, Type, ReqI, UCID, Reason, Total, Sp2, Sp3
    try:
         _, _, _, ucid, _, total, _, _ = struct.unpack('<BBBBBBBB', packet[:8])
    except:
        return

    restore_qual_empty = False
    with STATE.lock:
        if ucid in STATE.current_race['players']:
            pname = STATE.current_race['players'][ucid].get('uname', 'Unknown')
            logging.info(f"DISCONNECT (CNL): {pname} (UCID: {ucid}). Total remaining: {total}")
            del STATE.current_race['players'][ucid]
        STATE.banner_dismissed.discard(ucid)
        
        # --- EMPTY SERVER LOGIC ---
        # If total reported by LFS is 0, or our local list is empty
        if total == 0 or len(STATE.current_race['players']) == 0:
            STATE.current_race['status'] = 'idle'
            STATE.current_race['qual_end_ts'] = 0
            STATE.current_race['pre_race_end_ts'] = 0
            if STATE.qual_timer:
                STATE.qual_timer.cancel()
                STATE.qual_timer = None
            restore_qual_empty = True
            logging.info("Empty server. Set status to idle. Starting rotation timer (30s)...")
            if STATE.empty_server_timer:
                STATE.empty_server_timer.cancel()
            
            # Rotate to random configuration after 30 seconds of inactivity
            # CHECK: Only if Auto Random is enabled
            if STATE.config.get('auto_random', True):
                logging.info("Auto-Rotation Enabled. Timer started.")
                rot_time = float(STATE.config.get('rotation_time', 30.0))
                STATE.empty_server_timer = threading.Timer(rot_time, lambda: set_random_configuration("empty_server_rotation"))
                STATE.empty_server_timer.start()
            else:
                logging.info("Auto-Rotation Disabled in Config.")

    if restore_qual_empty:
        _restore_qual_if_needed("empty_server", force=True)

def on_player_join(packet: bytes):
    if len(packet) < 44: return
    try:
        # LFS NPL: 0=Size, 1=Type, 2=ReqI, 3=PLID, 4=UCID
        if len(packet) < 44: return
        plid = packet[3]
        ucid, cname_b = struct.unpack('<B35x4s', packet[4:44])
    except struct.error as e:
        logging.error(f"Failed to unpack NPL packet: {e}")
        return

    if ucid == 0: return
    hide_spectator_banner(ucid)

    # Parse Car Name using expand_mod_id (supports Mods)
    car_code = expand_mod_id(cname_b[:3])
    
    # Resolve Name if it's a known mod ID
    
    # Resolve Name if it's a known mod ID
    if car_code in STATE.mod_map:
        car = STATE.mod_map[car_code]
    else:
        car = car_code
    
    # Fallback to simple clean if it was official, but expand_mod_id handles official too
    # clean_string might effectively be done by decode in expand_mod_id
    
    triggered_pending_start = False
    pending_race_token = None
    with STATE.lock:
        if ucid in STATE.current_race['players']:
            player_state = STATE.current_race['players'][ucid]
            player_state['plid'] = plid
            player_state['car'] = car
            
            uname = player_state.get('uname', 'Unknown')
            logging.info(f"PLAYER ON TRACK (NPL): {uname} | PLID: {plid} | Car: {car} ({car_code})")
            
            # Track Active Players for Qual Skip
            if hasattr(STATE, 'on_track_plids'):
                STATE.on_track_plids.add(plid)
            active_sched_ev = getattr(STATE, 'active_scheduled_event', None)
        else:
            active_sched_ev = None

    if active_sched_ev and uname:
        threading.Thread(target=_enforce_event_eligibility_async, args=(ucid, uname, active_sched_ev), daemon=True).start()

    with STATE.lock:
        if ucid in STATE.current_race['players']:
                cur_status = STATE.current_race.get('status')
                if cur_status in ('qualifying', 'qualifying_overtime'):
                    STATE.current_race['last_qual_activity'] = time.time()
                elif cur_status == 'qualifying_pending_start':
                    STATE.current_race['status'] = 'pre_race_countdown'
                    pending_race_token = STATE.current_race.get('race_token')
                    triggered_pending_start = True

    if triggered_pending_start:
        logging.info("First player joined track after empty qualifying. Starting pre-race countdown.")
        def _delayed_pending_start():
            time.sleep(1.0)
            _run_pre_race_countdown(pending_race_token, first_join=True)
        threading.Thread(target=_delayed_pending_start, daemon=True).start()

def on_car_select(packet: bytes):
    if len(packet) < 8: return
    ucid = packet[3]
    if ucid == 0: return
    
    cname_b = packet[4:8]
    # Parse Car Name using expand_mod_id (supports Mods)
    car_code = expand_mod_id(cname_b[:3])
    
    # Resolve Name if it's a known mod ID
    if car_code in STATE.mod_map:
        car = STATE.mod_map[car_code]
    else:
        car = car_code
        
    if not car: return
    with STATE.lock:
        if ucid in STATE.current_race['players']:
            STATE.current_race['players'][ucid]['car'] = car
            logging.info(f"MANUAL SELECTION: UCID {ucid} -> {car} ({car_code})")

# --- FINAL FIX: ROBUST MESSAGE CLEARING ---
def on_message(packet: bytes):
    if len(packet) < 10: return
    ucid = packet[4]
    user_type = packet[6]
    text_start = packet[7]

    try:
        msg_raw = packet[text_start:]
        msg = clean_string(msg_raw)
    except Exception:
        return

    # Clear LFS colors and formats (e.g. ^L, ^7, ^1)
    clean_msg = re.sub(r'\^[A-Za-z0-9]', '', msg)

    if getattr(ARGS, 'enforce_no_password', False):
        low_msg = clean_msg.lower()
        if '/pass ' in low_msg or ('password' in low_msg and ('set' in low_msg or 'changed' in low_msg or 'contrase' in low_msg)):
            _enforce_no_password_now()
            send_message("^3[LFSRank] ^7Public ELO temp host: password disabled.")

    if user_type == 0 or ucid == 0: return # Ignorar mensajes del sistema y Host

    # 2. Look for a '!' command in the clean message
    if '!' not in clean_msg:
        if msg: logging.info(f"CHAT (UCID {ucid}): {msg} -> IGNORADO (No es comando)")
        return

    # 3. Cut everything before the '!' (name prefixes, tags, etc.)
    # E.g. "G] : !top" -> "!top"
    try:
        command_part = clean_msg[clean_msg.index('!'):]
        
        # --- ALIAS PROCESSING ---
        aliases_str = STATE.config.get('command_aliases', '')
        if aliases_str:
             for line in aliases_str.split('\n'):
                 if '=' in line:
                     parts = line.split('=', 1)
                     alias = parts[0].strip().lower()
                     target = parts[1].strip().lower()
                     cmd_lower = command_part.lower()
                     
                     if cmd_lower == alias or cmd_lower.startswith(alias + ' '):
                          # Replace logic
                          # e.g. alias=!votar, target=!vote
                          # cmd=!votar skip -> !vote skip
                          command_part = target + command_part[len(alias):]
                          logging.info(f"ALIAS RESOLVED: {alias} -> {target}")
                          break
        # ------------------------
    except ValueError:
        return

    logging.info(f"COMANDO DETECTADO (UCID {ucid}): {command_part}")
    
    parts = command_part.split()
    cmd = parts[0].lower()
    args = parts[1:]
    
    uname = ""
    with STATE.lock:
        if ucid in STATE.current_race['players']:
            uname = STATE.current_race['players'][ucid]['uname']
    
    # --- COMMAND TOGGLES CHECK ---
    feature_map = {
        '!vote': 'voting',
        '!stats': 'stats', '!top': 'stats', '!rank': 'stats', '!topwins': 'stats', '!tb': 'stats', '!mypb': 'enable_pb', '!sr': 'stats', '!topcars': 'stats',
        '!elo': 'stats',
        '!team': 'teams', '!nations': 'teams',
        '!register': 'register',
        '!help': 'help',
        '!mods': 'enable_mods',
        '!pb': 'enable_pb',
        '!track': 'enable_track', '!tr': 'enable_track',
        '!web': 'enable_web', '!website': 'enable_web'
    }
    
    feat_key = feature_map.get(cmd)
    if feat_key:
        is_enabled = STATE.config.get(feat_key, True) # Default to True (Enabled)
        logging.info(f"CMD CHECK: {cmd} -> Key: {feat_key}, Val: {is_enabled} ({type(is_enabled)}) - Config: {STATE.config}")
        # Handle string "0" or "false" from JSON if loose typing
        if isinstance(is_enabled, str) and is_enabled.lower() in ['0', 'false', 'off']: is_enabled = False
        if is_enabled is False or is_enabled == 0:
            return send_message(get_msg('cmd_disabled', ucid), ucid)

    # Command dispatcher
    if cmd in ['!register', '!webpass']:
        cmd_register(ucid, args)
    elif cmd == '!rank':
        cmd_rank(ucid, args)
    elif cmd == '!topwins':
        cmd_topwins(ucid)
    elif cmd == '!topcars':
        show_topcars(ucid)
    elif cmd == '!stats':
        cmd_me(ucid)
    elif cmd == '!help':
        cmd_help(ucid)
    elif cmd == '!top':
        cmd_top(ucid)
    elif cmd == '!tb':
        cmd_tb(ucid)
    elif cmd == '!sr':
        cmd_wr(ucid, args)
    elif cmd == '!mypb':
        cmd_pb(ucid, [])
    # Team Commands
    elif cmd == '!team':
        if len(args) > 0:
            sub = args[0].lower()
            if sub == 'create': team_create(ucid, uname, args[1:])
            elif sub == 'join': team_request_join(ucid, uname, args[1:])
            elif sub == 'leave': team_leave(ucid, uname)
            elif sub == 'accept': team_accept(ucid, uname, args[1:])
            elif sub == 'decline': team_decline(ucid, uname, args[1:])
            elif sub == 'kick': team_kick(ucid, uname, args[1:])
            elif sub == 'promote': team_promote(ucid, uname, args[1:])
            elif sub == 'pending': team_pending(ucid, uname)
            elif sub == 'info': team_info(ucid, uname)
            elif sub == 'list': teams_list(ucid, args[1:])
            else: show_team_menu(ucid, uname)
        else:
            show_team_menu(ucid, uname)
    # New Commands around here
    elif cmd == '!nations':
        show_nations(ucid)
    elif cmd in ('!calendar', '!cal', '!events'):
        show_calendar(ucid)
    elif cmd in ('!signup', '!join', '!inscribir'):
        cmd_signup(ucid, uname, args, unregister=False)
    elif cmd in ('!unreg', '!leave', '!baja'):
        cmd_signup(ucid, uname, args, unregister=True)
    elif cmd == '!mods':
        cmd_list_mods(ucid)
    elif cmd == '!allcars':
        if is_admin(uname, ucid):
            cmd_allcars(ucid)
        else:
            send_message(get_msg('admin_only', ucid), ucid)
    
    # ... check existing code structure
    elif cmd == '!setmod':
        if is_admin(uname, ucid):
            cmd_setmod(ucid, args)
        else:
            send_message(get_msg('admin_only', ucid), ucid)

    elif cmd == '!vote':
         cmd_vote(ucid, args)
    
    elif cmd == '!badcombo':
        cmd_badcombo(ucid)
    # Old dispatcher commands merged into main dispatcher
    elif cmd in ["!tr", "!track"]: 
        if STATE.config.get('help', True): cmd_track(ucid)
    elif cmd in ["!web", "!website"]: 
        cmd_web(ucid)
    elif cmd == "!elo": 
        if STATE.config.get('stats', True): show_elo(ucid, uname)
    elif cmd == "!teams": 
        show_teams(ucid)
    elif cmd == "!pb": 
        cmd_pb(ucid, args)
    elif cmd == "!lang": 
        cmd_lang(ucid, args)
    elif cmd == "!random": admin_random_command(ucid, uname, args)
    elif cmd == "!badcombo": show_badcombo_menu(ucid)
    elif cmd == "!admin":
        if is_admin(uname, ucid):
            show_admin_menu(ucid)
        else:
             send_message(get_msg('admin_only', ucid), ucid)
    elif cmd == "!setraces":
        if is_admin(uname, ucid):
            if not args or not args[0].isdigit():
                send_message(get_msg('cmd_setraces_usage', ucid), ucid)
            else:
                num = int(args[0])
                update_server_config('max_races', num)
                send_message(get_msg('cmd_setraces_set', ucid, num=num), ucid)
        else:
            send_message(get_msg('err_no_admin', ucid), ucid)
    elif cmd == "!prerace":
        if is_admin(uname, ucid):
            if not args or not args[0].isdigit() or int(args[0]) > 120:
                send_message(get_msg('cmd_prerace_usage', ucid), ucid)
            else:
                secs = int(args[0])
                update_server_config('pre_race_delay', secs)
                send_message(get_msg('cmd_prerace_set', ucid, sec=secs), ucid)
        else:
            send_message(get_msg('err_no_admin', ucid), ucid)
    elif cmd == "!setcars":
        if is_admin(uname, ucid):
            if not args:
                send_message(get_msg('err_arg_missing', ucid), ucid)
            else:
                arg = args[0].upper()
                if arg in ['RESET', 'ALL', 'TODOS']:
                    with STATE.lock:
                        STATE.allowed_cars_filter = None
                        save_live_data()
                    send_message(get_msg('setcars_reset', ucid), ucid)
                else:
                    CAR_BITMASKS = {
                        'XFG': 1, 'XRG': 2, 'XRT': 4, 'RB4': 8, 'FXO': 16, 'LX4': 32, 'LX6': 64, 'MRT': 128,
                        'UF1': 256, 'RAC': 512, 'FZ5': 1024, 'FOX': 2048, 'XFR': 4096, 'UFR': 8192, 'FO8': 16384,
                        'FXR': 32768, 'XRR': 65536, 'FZR': 131072, 'BF1': 262144, 'FBM': 524288
                    }
                    requested_cars = arg.split('+')
                    path_mask = 0
                    valid_names = []
                    for c in requested_cars:
                         c = c.strip()
                         if c in CAR_BITMASKS:
                             path_mask |= CAR_BITMASKS[c]
                             valid_names.append(c)
                    
                    if path_mask > 0:
                         with STATE.lock:
                             STATE.allowed_cars_filter = path_mask
                             save_live_data()
                         cars_str = "+".join(valid_names)
                         send_message(get_msg('setcars_success', ucid, cars=cars_str), ucid)
                    else:
                         send_message(get_msg('err_no_valid_cars', ucid), ucid)
        else:
            send_message(get_msg('err_no_admin', ucid), ucid)

def connect_insim(host: str, port: int, admin_pass: str) -> Optional[socket.socket]:
    is_temp = bool(getattr(ARGS, 'temp_mode', False))
    max_attempts = 2 if is_temp else 5
    for attempt in range(max_attempts):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(8 if is_temp else 10)
            sock.connect((host, port))
            
            flags = 1 | 32 
            
            isi_packet = struct.pack(
                '<BBBBHHBBH16s16s',
                44 // 4, # Size/4
                1, # ISP_ISI
                1, # ReqI
                0, # Zero
                0, # UDPPort
                flags,
                9, # InSimVer
                0, # Prefix
                200, # Interval (ms)
                admin_pass.encode('latin-1')[:16],
                b"LFS_ELO_BOT"[:16]
            )
            sock.sendall(isi_packet)
            # Request Server Info (TINY_ISM)
            # Size 4, Type 3 (TINY), ReqI 1, SubT 10 (TINY_ISM)
            tiny_ism = struct.pack('<BBBB', 1, 3, 1, 10)
            sock.sendall(tiny_ism)
            
            # Request All Connections (TINY_NCN) -> SubT 13
            tiny_ncn = struct.pack('<BBBB', 1, 3, 1, 13)
            sock.sendall(tiny_ncn)
            
            # Request All Players (TINY_NPL) -> SubT 14
            tiny_npl = struct.pack('<BBBB', 1, 3, 1, 14)
            sock.sendall(tiny_npl)
            logging.info(f"Connected to InSim at {host}:{port}")
            sock.settimeout(None)
            STATE.last_connect_error = ""
            return sock
        except Exception as e:
            STATE.last_connect_error = str(e)
            logging.error(f"Attempt {attempt + 1}/{max_attempts} failed: {e}")
            if attempt + 1 < max_attempts:
                time.sleep(2 if is_temp else (5 + attempt * 2))
    return None

def handle_packet(packet: bytes):
    if len(packet) < 2: return
    pkt_type = packet[1]

    try:
        if pkt_type == 2:   # ISP_VER
            STATE.insim_handshake_ok = True
            _write_temp_state('running')
        elif pkt_type == 3:   # ISP_TINY
            on_tiny(packet)
        elif pkt_type == 5: # ISP_STA (State)
            on_state(packet)
        elif pkt_type == 8:   # ISP_SLC
            on_car_select(packet)
        elif pkt_type == 11: # ISP_MSO (Incoming Message)
            on_message(packet)
        elif pkt_type == 17: # ISP_RST
            on_race_start(packet)
        elif pkt_type == 18: # ISP_NCN
            on_new_connection(packet)
        elif pkt_type == 19: # ISP_CNL (NUEVO: Connection Leave)
            on_connection_leave(packet)
        elif pkt_type == 21: # ISP_NPL
            on_player_join(packet)
        elif pkt_type == 23: # ISP_PLL (Player Leave Race - Spectate/Pit)
            on_player_leave_race(packet)
        elif pkt_type == 24: # ISP_LAP
            on_lap(packet)
        elif pkt_type == 25: # ISP_SPX
            on_split(packet)
        elif pkt_type == 35: # ISP_RES
            on_result(packet)
        elif pkt_type == 38: # ISP_MCI
            on_mci(packet)
        elif pkt_type == 46: # ISP_BTC
            on_button_click(packet)
        elif pkt_type == 10: # ISP_ISM (Info)
            on_ism(packet)
    except Exception as e:
        logging.error(f"Error handling packet type {pkt_type}: {e}")
        logging.error(traceback.format_exc())

def on_ism(packet: bytes):
    # struct IS_ISM { byte Size; byte Type; byte ReqI; byte Zero; byte Host; byte Zero1; byte Zero2; byte Zero3; char HName[32]; };
    if len(packet) < 40: return
    try:
        # HName starts at offset 8, length 32
        hname_bytes = packet[8:40]
        hname = hname_bytes.decode('utf-8', errors='ignore').strip('\x00')
        # Filter LFS colors
        hname_clean = re.sub(r'\^[0-7]', '', hname)
        
        with STATE.lock:
            STATE.server_name = hname_clean
            logging.info(f"Updated Server Name from ISM: {STATE.server_name}")
        STATE.insim_handshake_ok = True
        _enforce_no_password_now()
        _write_temp_state('running')
    except Exception as e:
        logging.error(f"Error parsing ISP_ISM: {e}")


def on_tiny(packet: bytes):
    if len(packet) < 4: return
    reqi, subt = struct.unpack('<BB', packet[2:4])
    logging.info(f"TINY Packet Received: SubT={subt}")
    if subt == 0: # TINY_NONE - Keep Alive
        send_packet(struct.pack('<BBBB', 1, 3, 0, 0))
    elif subt == 14: # TINY_REN - Race End
        need_empty_force_start = False
        with STATE.lock:
             status = STATE.current_race['status']
             
             if status == 'qualifying':
                 logging.info("Qualifying Finished (TINY_REN). Checking for active laps...")
                 active_plids = [p['plid'] for p in STATE.current_race['players'].values() if p.get('plid') is not None]
                 
                 if not active_plids:
                     logging.info("TINY_REN: No active players on track. Delegating to force_race_start_now.")
                     need_empty_force_start = True
                 else:
                     STATE.current_race['status'] = 'qualifying_overtime'
                     STATE.qual_finishing_players = set(active_plids)
                     broadcast_localized("qual_time_expired")
                     threading.Thread(target=check_qual_overtime, daemon=True).start()
                 
             elif status == 'racing':
                 logging.info("Race Finished (TINY_REN). Processing results immediately.")
                 threading.Thread(target=process_and_display_results, daemon=True).start()
        if need_empty_force_start:
            threading.Thread(target=force_race_start_now, daemon=True).start()

def on_state(packet: bytes):
    if len(packet) < 28: return
    try:
        num_p = packet[12]
        race_in_prog = packet[15]
        qual_mins = packet[16]
        track_bytes = packet[20:26]
        track = track_bytes.split(b'\0', 1)[0].decode('utf-8', errors='ignore')
        
        logging.info(f"ISP_STA: Track='{track}', RaceInProg={race_in_prog}, NumP={num_p}")

        need_recover = False
        recover_token = None
        need_force_start = False
        need_restore_idle_qual = False

        with STATE.lock:
            if track and track.strip():
                STATE.current_track = track

            old_status = STATE.current_race.get('status', 'idle')

            if race_in_prog == 2 and old_status not in ['qualifying', 'qualifying_overtime', 'pre_race_countdown', 'qualifying_pending_start', 'qualifying_starting']:
                STATE.current_race['status'] = 'qualifying'
                STATE.current_race['pre_race_end_ts'] = 0
                recover_token = STATE.current_race.get('race_token') or time.time()
                STATE.current_race['race_token'] = recover_token
                STATE.current_race['last_qual_activity'] = time.time()
                STATE.qual_temporarily_disabled = False
                if STATE.qual_timer:
                    STATE.qual_timer.cancel()
                q_mins = qual_mins if qual_mins > 0 else int(STATE.config.get('qualify_duration', 8) or 8)
                STATE.current_race['qual_mins'] = int(q_mins)
                if int(STATE.current_race.get('qual_end_ts') or 0) <= int(time.time()):
                    STATE.current_race['qual_end_ts'] = int(time.time() + max(1, q_mins) * 60)
                duration = max(1, q_mins) * 60 + 5
                STATE.qual_timer = threading.Timer(duration, end_qualification)
                STATE.qual_timer.daemon = True
                STATE.qual_timer.start()
                need_recover = True
            elif race_in_prog == 1 and old_status in ['qualifying', 'qualifying_overtime', 'pre_race_countdown', 'qualifying_pending_start', 'qualifying_starting']:
                STATE.current_race['status'] = 'racing'
                STATE.current_race['qual_end_ts'] = 0
                STATE.current_race['pre_race_end_ts'] = 0
                if STATE.qual_timer:
                    STATE.qual_timer.cancel()
                    STATE.qual_timer = None
            elif old_status in ['qualifying', 'qualifying_overtime'] and race_in_prog == 0 and not getattr(STATE, 'track_change_in_progress', False):
                need_force_start = True
            elif race_in_prog == 0 and qual_mins == 0 and not getattr(STATE, 'track_change_in_progress', False) and old_status not in ('qualifying_pending_start', 'pre_race_countdown', 'qualifying_starting'):
                need_restore_idle_qual = True

        if need_recover:
            logging.info(f"ISP_STA: Recovered qualifying state on reconnect (Q={qual_mins}m). Armed timer & monitor.")
            send_packet(struct.pack('<BBBB', 1, 3, 1, 14)) # TINY_NPL = 14
            threading.Thread(target=monitor_qual_emptiness, args=(recover_token,), daemon=True).start()
        elif need_force_start:
            logging.info("ISP_STA: Qualification Ended (RaceInProg=0). Triggering race start flow.")
            threading.Thread(target=force_race_start_now, daemon=True).start()
        elif need_restore_idle_qual:
            _restore_qual_if_needed("idle_sta_qual_zero", force=True)

    except Exception as e:
        logging.error(f"Error parsing ISP_STA: {e}")

def check_qual_overtime():
    start_wait = time.time()
    
    # Calculate Dynamic Max Wait based on Best Lap of the SESSION
    best_lap = 0
    with STATE.lock:
        laps = []
        for p in STATE.current_race['players'].values():
            bl = p.get('best_lap', 0)
            logging.info(f"QUAL CHECK: Player {p.get('uname')} (PLID {p.get('plid')}) - BestLap: {bl}")
            if bl > 0:
                laps.append(bl)
        
        if laps:
            best_lap = min(laps)

    # USER REQUEST: "if no time in 8 min, skip to race"
    if best_lap == 0:
        logging.info("Qual Time Expired and NO times set. Using default fallback (120s) to allow first laps.")
        # Default fallback if no one set a time yet (e.g. short qual)
        max_wait = 120.0
    else:
        # USER REQUEST: "110% margin of best time"
        # best_lap is in ms. 
        # Example: 1:00.000 (60000ms) * 1.1 = 66000ms = 66s.
        max_wait = (best_lap * 1.1) / 1000.0
    
    # Cap at reasonable max (e.g. 5 mins) to prevent infinite loops
    if max_wait > 300: max_wait = 300
    if max_wait < 30: max_wait = 30 # Minimum 30s just in case
    
    logging.info(f"Qual Overtime: Waiting {max_wait:.1f}s (Based on BestLap: {format_lap_time(best_lap)})")

    broadcast_localized("qual_overtime_start", wait=max_wait)

    while True:
        with STATE.lock:
             if STATE.current_race['status'] != 'qualifying_overtime':
                 return
             
             remaining = len(STATE.qual_finishing_players)
             if remaining == 0:
                 logging.info("All players finished/pitted. Restarting.")
                 break
        
        if time.time() - start_wait > max_wait:
            logging.info("Qual Overtime Timeout. Forcing End.")
            broadcast_localized("time_extra_expired")
            break
            
        time.sleep(1)
    
    do_force = False
    with STATE.lock:
        if STATE.current_race['status'] == 'qualifying_overtime':
            do_force = True
    if do_force:
        force_race_start_now()

def on_player_leave_race(packet: bytes): # ISP_PLL
    if len(packet) < 4: return
    plid = packet[3]
    with STATE.lock:
        # Remove from players list logic if needed, but mainly for Qual Overtime
        # Usually NPL adds, PLL removes from track (spectating/pitting)
        # If they pit, they send PLL? Or just disappear? 
        # PLL = Player Leave (Spectate). Pitting is usually implied by PLL if they go to specs/garage.
        # Check standard InSim PLL usage.
        
        # Remove from qual finishing set
        if hasattr(STATE, 'qual_finishing_players') and plid in STATE.qual_finishing_players:
            STATE.qual_finishing_players.discard(plid)
            
        # Update On-Track List (for Empty Qual Check)
        if hasattr(STATE, 'on_track_plids') and plid in STATE.on_track_plids:
            STATE.on_track_plids.discard(plid)
            logging.info(f"Player Left Track (PLID {plid}). Remaining: {len(STATE.on_track_plids)}")

        # Also remove from players dict as they are no longer "In Race" (on track)
        found_ucid = None
        for u, p in STATE.current_race['players'].items():
            if p.get('plid') == plid:
                # Mark as not on track
                p['plid'] = None 
                found_ucid = u
                break
        if STATE.current_race.get('status') in ('qualifying', 'qualifying_overtime'):
            STATE.current_race['last_qual_activity'] = time.time()

    if found_ucid is not None:
        show_spectator_banner(found_ucid)
        
def monitor_qual_emptiness(race_token):
    logging.info("Starting Emptiness Monitor...")
    # Initialize activity timestamp
    with STATE.lock:
        STATE.current_race['last_qual_activity'] = time.time()

    should_force = False
    empty_since = None
    while True:
        time.sleep(5)
        with STATE.lock:
            # Check if race changed
            if STATE.current_race.get('race_token') != race_token:
                return

            # If race started or already pending/starting/countdown, stop the qual monitor
            if STATE.current_race.get('status') in ('racing', 'pre_race_countdown', 'qualifying_pending_start', 'qualifying_starting'):
                return

            # Calculate active players (having a valid PLID means on track)
            on_track_count = _count_on_track_players()

            # Check time since last activity
            last_act = STATE.current_race.get('last_qual_activity', time.time())
            idle_time = time.time() - last_act

            # Dynamic Timeout
            if on_track_count > 0:
                empty_since = None
                best_lap = 0
                laps = [p.get('best_lap', 0) for p in STATE.current_race['players'].values() if p.get('best_lap', 0) > 0]
                if laps: best_lap = min(laps)

                if best_lap > 0:
                    expected_ms = best_lap
                else:
                    class_name = getattr(STATE, 'current_allowed_cars_filter', 'UF1')
                    expected_ms = get_expected_lap_time_ms(STATE.current_track, class_name)

                timeout = max(120.0, (expected_ms * 1.1) / 1000.0)
                if idle_time >= timeout:
                    logging.info(f"Idle for {idle_time:.1f}s despite {on_track_count} players. Transitioning to race.")
                    should_force = True
                    break
            else:
                if empty_since is None:
                    empty_since = time.time()
                empty_elapsed = time.time() - empty_since
                if empty_elapsed >= 60.0:
                    logging.info(f"Empty (0 players on track) continuously for {empty_elapsed:.1f}s. Preparing race start on first driver join.")
                    should_force = True
                    break

    if should_force:
        force_race_start_now()

def on_mci(packet: bytes):
    if len(packet) < 4: return
    try:
        numc = packet[3]
        offset = 4
        with STATE.lock:
            for _ in range(numc):
                if offset + 28 > len(packet): break
                node, lap, plid, position, info, sp3, _pad, x, y, z, speed, direction, heading, angvel = struct.unpack('<HBBBBBBiiiHHHh', packet[offset:offset+28])
                player = next((p for p in STATE.current_race['players'].values() if p.get('plid') == plid), None)
                if player:
                    player['position'] = position
                    player['laps_done'] = lap - 1 if lap > 0 else 0
                    
                    # Detect Stopped Cars during Qual Overtime
                    if STATE.current_race.get('status') == 'qualifying_overtime':
                        # Speed unit: 32768 = 100 m/s. So 1 m/s = 327.
                        if speed < 327: 
                            player['stopped_ticks'] = player.get('stopped_ticks', 0) + 1
                            # MCI usually 4-5 times per sec. 
                            # Increased threshold to 120 ticks (~30s) to avoid kicking spinning players.
                            if player['stopped_ticks'] > 120:
                                if plid in getattr(STATE, 'qual_finishing_players', set()):
                                    STATE.qual_finishing_players.discard(plid)
                                    logging.info(f"Player {player['uname']} stopped ({speed}) for >30s. Removing from Qual Overtime.")
                        else:
                             player['stopped_ticks'] = 0
                             
                offset += 28
    except Exception:
        pass

def receive_packets(sock: socket.socket):
    buffer = b''
    while True:
        try:
            data = sock.recv(4096)
            if not data: break
            buffer += data
            while len(buffer) >= 4:
                packet_size = buffer[0] * 4
                if packet_size == 0: 
                    buffer = buffer[1:]
                    continue
                if len(buffer) < packet_size: break
                
                packet = buffer[:packet_size]
                buffer = buffer[packet_size:]
                
                handle_packet(packet)
        except Exception as e:
            logging.error(f"Error in receive_packets: {e}")
            break
            break
    STATE.insim_sock = None

def _count_on_track_players() -> int:
    with STATE.lock:
        return sum(1 for p in STATE.current_race['players'].values() if p.get('plid') is not None)


def _get_pre_race_delay() -> int:
    with STATE.lock:
        ev = getattr(STATE, 'active_scheduled_event', None)
        if ev and isinstance(ev.get('config'), dict) and ev['config'].get('pre_race_delay') is not None:
            try:
                return max(0, min(120, int(ev['config']['pre_race_delay'])))
            except Exception:
                pass
        try:
            val = int(STATE.config.get('pre_race_delay', 15))
        except Exception:
            val = 15
    return max(0, min(120, val))


def _get_configured_qual_mins() -> int:
    with STATE.lock:
        try:
            val = int(STATE.config.get('qualify_duration', 8))
        except Exception:
            val = 8
    return max(0, min(60, val))


def _restore_qual_if_needed(reason: str, force: bool = False) -> bool:
    """Restore LFS /qual setting after an empty-track /qual 0 skip or idle reset."""
    with STATE.lock:
        if not force and not getattr(STATE, 'qual_temporarily_disabled', False):
            return False
        now = time.time()
        if force and (now - getattr(STATE, '_last_qual_restore_ts', 0.0)) < 10.0 and not getattr(STATE, 'qual_temporarily_disabled', False):
            return False
        STATE.qual_temporarily_disabled = False
        STATE._last_qual_restore_ts = now
    q_mins = _get_configured_qual_mins()
    if q_mins > 0:
        logging.info(f"Restoring /qual {q_mins} ({reason})")
        send_message(f"/qual {q_mins}")
        return True
    return False


def _run_pre_race_countdown(race_token: Any, first_join: bool = False):
    delay = _get_pre_race_delay()
    if delay > 0:
        end_ts = int(time.time() + delay)
        with STATE.lock:
            if STATE.current_race.get('race_token') != race_token or STATE.current_race.get('status') == 'racing':
                return
            STATE.current_race['status'] = 'pre_race_countdown'
            STATE.current_race['pre_race_end_ts'] = end_ts
        broadcast_localized("pre_race_first_join_msg" if first_join else "pre_race_start_msg", sec=delay)
        while True:
            time.sleep(1.0)
            with STATE.lock:
                if STATE.current_race.get('race_token') != race_token or STATE.current_race.get('status') != 'pre_race_countdown':
                    return
                rem = max(0, end_ts - int(time.time()))
            if rem <= 0:
                break
            if rem in (30, 15, 10, 5, 3, 2, 1) and rem < delay:
                broadcast_localized("pre_race_tick_msg", sec=rem)

    with STATE.lock:
        if STATE.current_race.get('race_token') != race_token or STATE.current_race.get('status') == 'racing':
            return
        STATE.current_race['status'] = 'qualifying_starting'
        STATE.current_race['pre_race_end_ts'] = 0

    if delay > 0 or first_join:
        broadcast_localized("pre_race_go_msg")
    else:
        broadcast_localized("qual_finished_restart")
    time.sleep(0.5)
    send_message("/restart")

    def _start_watchdog():
        time.sleep(4.0)
        with STATE.lock:
            still_waiting = (
                STATE.current_race.get('race_token') == race_token
                and STATE.current_race.get('status') == 'qualifying_starting'
                and _count_on_track_players() > 0
            )
        if still_waiting:
            logging.info("Race-start watchdog: still not racing after /restart, sending /start.")
            send_message("/start")

    threading.Thread(target=_start_watchdog, daemon=True).start()


def force_race_start_now():
    """Start the race cleanly with configurable pre-race countdown (or wait for first driver if 0 on track)."""
    with STATE.lock:
        cur_status = STATE.current_race.get('status')
        if cur_status in ('pre_race_countdown', 'qualifying_starting'):
            return
        qual_best = [
            (p.get('best_lap', 0), p.get('uname'))
            for p in STATE.current_race['players'].values()
            if p.get('best_lap', 0) > 1000 and p.get('uname')
        ]
        if qual_best:
            qual_best.sort(key=lambda x: x[0])
            STATE.qual_pole_uname = qual_best[0][1]
        race_token = STATE.current_race.get('race_token')
        on_track = _count_on_track_players()
        if on_track == 0:
            STATE.current_race['status'] = 'qualifying_pending_start'
            STATE.current_race['pre_race_end_ts'] = 0
            STATE.qual_temporarily_disabled = True
        else:
            STATE.current_race['status'] = 'pre_race_countdown'

    if on_track == 0:
        logging.info("Qual finished/idle with 0 players on track. Sending /qual 0 and waiting for first player to join track.")
        send_message("/qual 0")
        broadcast_localized("pre_race_pending_msg")
        return

    threading.Thread(target=_run_pre_race_countdown, args=(race_token, False), daemon=True).start()

def end_qualification():
    """Called when qualification timer expires."""
    active_plids = []
    with STATE.lock:
        STATE.qual_timer = None
        current_status = STATE.current_race.get('status')
        # If we are not qualifying anymore, do nothing
        if current_status != 'qualifying':
            return 
            
        # Check for active players
        for p in STATE.current_race['players'].values():
            if p.get('plid') is not None:
                active_plids.append(p['plid'])
    
    if not active_plids:
        logging.info("Qual Timer Expired. No active players. Forcing race start.")
        force_race_start_now()
    else:
        logging.info(f"Qual Timer Expired. {len(active_plids)} players on track. Entering Overtime.")
        with STATE.lock:
            STATE.current_race['status'] = 'qualifying_overtime'
            STATE.qual_finishing_players = set(active_plids)
            
        broadcast_localized("qual_time_expired")
        threading.Thread(target=check_qual_overtime, daemon=True).start()

def on_race_start(packet: bytes):
    if len(packet) < 28: return
    
    # RST Packet Structure:
    # 4: RaceLaps, 5: QualMins, 6: NumP, 8-14: Track
    try:
        laps = packet[4]
        qual_mins = packet[5]
        num_players = packet[6]
        track = clean_string(packet[8:14]).upper()
        
        with STATE.lock:
            STATE.current_track = track
            STATE.current_race['track'] = track
            STATE.current_race['laps'] = laps
            
            if qual_mins > 0:
                 STATE.current_race['status'] = 'qualifying'
            else:
                 STATE.current_race['status'] = 'racing'

            logging.info(f"RST/RaceStart: Track={track}, Laps={laps}, Q={qual_mins}")
            
    except Exception as e:
        logging.error(f"Error parsing RST: {e}")
        return

    _enforce_no_password_now()

    with STATE.lock:
        STATE.current_race.update({
            'status': 'qualifying' if qual_mins > 0 else 'racing', 'results': [], 'restarting': False,
            'num_players_at_start': num_players,
            'started_players': {},
            'race_token': time.time(),
            'qual_mins': int(qual_mins),
            'qual_end_ts': int(time.time() + int(qual_mins) * 60) if qual_mins > 0 else 0,
            'pre_race_end_ts': 0
        })
        STATE.current_track = track
        for ucid, p in STATE.current_race['players'].items():
            p.update({'splits': [], 'laps_done': 0, 'current_split': 0, 'split_time': 0, 'last_lap_time': 0, 'position': 0, 'finished': False})
            # Snapshot for DNF detection (only if they are effectively in race? assume everyone connected is)
            STATE.current_race['started_players'][p['uname']] = {
                'uname': p['uname'],
                'car': p.get('car', 'UNK'),
                'team_id': p.get('team_id')
            }
    
    
    # Use getattr to default to 0
    allowed = getattr(STATE, 'current_allowed_cars', 0)
    
    # Use config name to get the FULL list of allowed cars (including empty ones)
    car_names = getattr(STATE, 'current_config_name', None)
    if car_names:
        if ' - ' in car_names:
            car_names = car_names.split(' - ', 1)[1]
    else:
        # Detect cars from active players (fallback)
        active_cars = set()
        with STATE.lock:
             for ucid, p in STATE.current_race['players'].items():
                 c = p.get('car')
                 if c: active_cars.add(c)
                 
        if active_cars:
            car_names = "/".join(sorted(active_cars))
        else:
            car_names = None
        
    if qual_mins > 0:
        logging.info(f"QUAL START: {track}, Mins={qual_mins}, Players={num_players}")
        if car_names:
            broadcast_localized("qual_start_msg", track=track, car_names=car_names, qual_mins=qual_mins)
        else:
            broadcast_localized("qual_start_msg", track=track, car_names_bitmask=allowed, qual_mins=qual_mins)
        
        with STATE.lock: 
            STATE.current_race['status'] = 'qualifying'
            STATE.qual_temporarily_disabled = False
            # Remove legacy reset, relying on TINY_NPL
            # STATE.on_track_plids = set() 
            
            # Start Qualification Timer
            if STATE.qual_timer:
                STATE.qual_timer.cancel()
            
            # Duration in seconds + buffer (5s)
            duration = qual_mins * 60 + 5
            STATE.qual_timer = threading.Timer(duration, end_qualification)
            STATE.qual_timer.daemon = True
            STATE.qual_timer.start()
            logging.info(f"Qual Timer started for {duration}s")
            
        # Send TINY_NPL to refresh on-track status
        send_packet(struct.pack('<BBBB', 1, 3, 1, 14)) # TINY_NPL = 14
            
        # Start Empty Monitor
        threading.Thread(target=monitor_qual_emptiness, args=(STATE.current_race['race_token'],), daemon=True).start()

        # No DB insert for Qual? Or insert as 'qualification'? 
        # User only cares about Race results usually.
        # We can skip DB insert or mark it.
        # Let's Skip DB insert for Qual to avoid "Race ID" confusion.
    else:
        logging.info(f"RACE START: {track}, Laps={laps}, Players={num_players}")
        if laps > 0:
            _restore_qual_if_needed("race_started")
        
        # Force NPL update (Type 14 = TINY_NPL) with ReqI=1
        send_packet(struct.pack('<BBBB', 1, 3, 1, 14))

        def announce_race_start():
             time.sleep(2.0) # Wait for NPL packets to be processed
             
             car_msg = getattr(STATE, 'current_config_name', None)
             if car_msg:
                 if ' - ' in car_msg:
                     car_msg = car_msg.split(' - ', 1)[1]
             else:
                 active_cars = set()
                 with STATE.lock:
                      for ucid, p in STATE.current_race['players'].items():
                          c = p.get('car')
                          if c: active_cars.add(c)
                 
                 car_msg = None
                 if active_cars:
                     car_msg = "/".join(sorted(active_cars))
                     
             if car_msg:
                  broadcast_localized("race_start_msg", track=track, car_names=car_msg, laps=laps)
             else:
                  # If state empty, fallback to allowed but log it
                  logging.warning("Active cars empty on Race Start (Delayed). Fallback to Allowed.")
                  broadcast_localized("race_start_msg", track=track, car_names_bitmask=allowed, laps=laps)
        
        threading.Thread(target=announce_race_start, daemon=True).start()
        
        request_full_state_update()
        
        # Ensure Race ID is reset
        STATE.current_race_id = 0
        
        conn = get_db_connection()
        if conn:
            try:
                with conn.cursor() as c:
                    # Fetch Previous Hash
                    c.execute("SELECT signature FROM races ORDER BY id DESC LIMIT 1")
                    row = c.fetchone()
                    prev_hash = row[0] if row and row[0] else 'GENESIS'
                    
                    # Generate Signature
                    race_date_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                    results_json = json.dumps([])
                    payload = f"{prev_hash}{results_json}{race_date_str}"
                    signature = hashlib.sha256(payload.encode('utf-8')).hexdigest()

                    c.execute("INSERT INTO races (results, track, allowed_cars, previous_hash, signature, race_date) VALUES (%s, %s, %s, %s, %s, %s)", 
                              (results_json, STATE.current_track, STATE.current_allowed_cars, prev_hash, signature, race_date_str))
                    STATE.current_race_id = c.lastrowid
                    conn.commit()
                # STATE.current_race_id = 0 # Dummy ID for logging
                logging.info(f"Race Started. Status: racing. Race ID: {STATE.current_race_id}")
            except Exception as e:
                logging.error(f"Error DB Race Start: {e}")
            finally:
                conn.close()
        else:
             logging.error("DB Connection failed at Race Start.")

    # Practice Mode Detection (Legacy / Fallback)
    # We now handle 'waiting_for_ready' explicitly in end_voting, but if manual /track usage:
    if qual_mins == 0 and laps == 0:
        # If we arrived here manually, we might be in practice.
        # But end_voting overrides this usually.
        with STATE.lock: 
            if STATE.current_race['status'] != 'waiting_for_ready':
                STATE.current_race['status'] = 'practice'
                logging.info("PRACTICE START (Manual?)")

def start_qual_session():
    with STATE.lock: STATE.current_race['status'] = 'qualifying' # Assume successful start? Or wait for TINY?
    broadcast_localized("qual_start_msg_header")
    laps = getattr(STATE, 'next_laps', 5)
    
    logging.info("START_QUAL_SESSION: Sending /ready...")
    
    # /ready to set ready
    commands = [
        "/ready"
    ]
    for cmd in commands:
        logging.info(f"Sending Command: {cmd}")
        send_message(cmd, 0)
        time.sleep(1.0)
        
    # Reset practice timer if it exists
    if hasattr(STATE, 'practice_timer') and STATE.practice_timer:
        STATE.practice_timer.cancel()

    # Handling Qualification Status - Removed Redundant Block (Merged above)
    # if qual_mins > 0: ... handled above


def on_result(packet: bytes):
    if len(packet) < 20: return
    # CRITICAL FIX: Ignore results if not racing (e.g. Qualification results)
    if STATE.current_race.get('status') != 'racing':
        return

    plid = packet[3]
    with STATE.lock:
        player_entry = None
        for p in STATE.current_race['players'].values():
            if p.get('plid') == plid:
                player_entry = p
                break
        
        if player_entry:
            uname = player_entry['uname']
            if not any(r['uname'] == uname for r in STATE.current_race['results']):
                # Extract time (Offset 68, uint32)
                t_time = 0
                if len(packet) >= 72:
                    t_time = struct.unpack('<I', packet[68:72])[0]

                best_lap = 0
                if len(packet) >= 76:
                    best_lap = struct.unpack('<I', packet[72:76])[0]

                STATE.current_race['results'].append({
                    'uname': uname, 
                    'car': player_entry.get('car', 'N/A'), 
                    'team_id': player_entry.get('team_id'),
                    'total_time': t_time,
                    'best_lap': best_lap
                })
                
                pos = len(STATE.current_race['results'])
                t_str = format_lap_time(t_time)
                
                broadcast_localized("race_finished_pos", uname=uname, pos=pos, t_str=t_str)
                if pos == 1:
                    broadcast_localized("race_winner", uname=uname, t_str=t_str)
                    # Flexible timeout: 110% of winner time
                    # means wait (time * 0.1) seconds
                    wait_ms = t_time * 0.10
                    wait_sec = max(30, int(wait_ms / 1000)) # Min 30s
                    
                    race_token = STATE.current_race.get('race_token')
                    threading.Thread(target=force_race_end_countdown, args=(wait_sec, race_token), daemon=True).start()
                    broadcast_localized("time_limit_warn", time=format_lap_time(int(t_time * 1.1)), wait=wait_sec)
        
        if len(STATE.current_race['results']) >= STATE.current_race['num_players_at_start'] and not STATE.current_race.get('restarting'):
            STATE.current_race['restarting'] = True
            threading.Thread(target=process_and_display_results, daemon=True).start()

def process_and_display_results():
    with STATE.lock:
        logging.info(f"Processing results. Status: {STATE.current_race['status']}, Results: {len(STATE.current_race.get('results', []))}")
        # Relaxed check: logic flow relies on results being ready.
        if STATE.current_race['status'] != 'racing' and not STATE.current_race.get('results'):
            logging.info("Ignoring result processing: Status is not 'racing' and no results.")
            # STATE.current_race['status'] = 'idle'  <-- Don't force idle, might be waiting
            return
        
        # If we have results, we proceed even if status got messed up (e.g. to 'finished' by duplicate call)
        if STATE.current_race['status'] == 'finished':
             logging.info("Results already processed (Status: finished). Ignoring.")
             return

        
        if (STATE.current_track == STATE.previous_track and
            STATE.current_allowed_cars == STATE.previous_allowed_cars):
            STATE.consecutive_races += 1
        else:
            STATE.consecutive_races = 1
            STATE.previous_track = STATE.current_track
            STATE.previous_allowed_cars = STATE.current_allowed_cars

        # Voting check moved to end to ensure results are processed first


        STATE.current_race['status'] = 'finished'
        
        # Detect DNFs (Started but not in Results)
        started = STATE.current_race.get('started_players', {})
        finished_unames = set(r['uname'] for r in STATE.current_race['results'])
        
        for p_data in started.values():
            if p_data['uname'] not in finished_unames:
                STATE.current_race['results'].append({
                    'uname': p_data['uname'],
                    'car': p_data.get('car', 'UNK'),
                    'team_id': p_data.get('team_id'),
                    'total_time': 0, # 0 = DNF
                    'best_lap': 0
                })

        for i, res in enumerate(STATE.current_race['results']): res['position'] = i + 1
        results_copy = list(STATE.current_race['results'])

    is_single_player = len(results_copy) < 2
    is_single_player = len(results_copy) < 2
    
    # --- API INTEGRATION ---
    # Prepare payload for API
    api_results = []
    for res in results_copy:
        api_results.append({
            'uname': res['uname'],
            'position': res['position'],
            'car': res.get('car', 'UNK'),
            'best_lap': res.get('best_lap', 0),    # Best lap in race (ms)
            'total_time': res.get('total_time', 0) # Total race time (ms)
        })

    with STATE.lock:
        active_ev = getattr(STATE, 'active_scheduled_event', None)
        pole_uname = getattr(STATE, 'qual_pole_uname', None)

    skip_elo = bool(active_ev and not bool(active_ev.get('count_elo', True)))
    payload = {
        'track': STATE.current_track,
        'server_name': STATE.server_name or "LFS Elo Bot",
        'results': api_results,
        'skip_elo': skip_elo,
    }
    
    logging.info("Sending race results to API...")
    response = send_to_api('process_race_results', payload)
    submitted_race_id = response.get('race_id') if isinstance(response, dict) else None
    
    if response and response.get('status') == 'success':
        updates = response.get('updates', {})
        # Update local STATE/DB with new ELOs if needed, or just display
        broadcast_localized("results_separator")
        for res in results_copy:
            uname = res['uname']
            car = f" ({res.get('car', '')})"
            
            if uname in updates:
                new_elo = updates[uname]['new_elo']
                diff = updates[uname]['elo_diff']
                res['new_elo'] = new_elo
                res['elo_change'] = diff
                # change = f"+{diff}" if diff >= 0 else str(diff)
                # send_message(f"#{res['position']} {uname}{car}: {new_elo} ({change})")
            else:
                 res['new_elo'] = res.get('elo', 1500)
                 res['elo_change'] = 0
                 # send_message(f"#{res['position']} {uname}{car}: (Sin cambios)")
    else:
        logging.error("API failed to process results. Fallback to local (Partial).")
        broadcast_localized("api_sync_error")
        # Ensure keys exist for fallback
        for res in results_copy:
            res['new_elo'] = res.get('elo', 1500)
            res['elo_change'] = 0

    # SEND DISCORD WEBHOOK
    send_discord_webhook(results_copy, STATE.current_track)

    # UPDATE LOCAL DB FOR TEAMS ONLY (Since API might not handle teams yet?)
    # or just rely on API. The user said "quiero que funcione con la api".
    # Assuming API handles ELO/Races. Team points might be lost if API doesn't do it.
    # api_ingest.php didn't seem to have team logic.
    # I will keep LOCAL Team updates for now to be safe.
    
    conn = get_db_connection()
    if conn:
        try:
             # Just Team Points update locally
            team_points = {}
            if not is_single_player:
                num_racers = len(results_copy)
                for res in results_copy:
                    if res.get('team_id'):
                        points = num_racers - res['position'] + 1
                        team_points[res['team_id']] = team_points.get(res['team_id'], 0) + points

            with conn.cursor() as c:
                for tid, pts in team_points.items():
                    c.execute("UPDATE teams SET points = points + %s WHERE id = %s", (pts, tid))
            conn.commit()
        except Exception as e:
            logging.error(f"Error local team update: {e}")
        finally:
            conn.close()

    broadcast_localized("results_separator")
    for res in results_copy:
        car = f" ({res.get('car', '')})"
        if 'elo_change' not in res:
            res['elo_change'] = 0
            
        change = res.get('elo_change', 0)
        c_str = f"^2+{change}" if change > 0 else f"^1{change}"
        if change == 0:
             broadcast_localized("elo_no_change_msg", pos=res['position'], uname=res['uname'], car=car)
        else:
             broadcast_localized("elo_change_msg", pos=res['position'], uname=res['uname'], car=car, elo=res.get('new_elo', 1500), change=c_str)

    max_races = int(STATE.config.get('max_races', 5))
    if active_ev:
        best_fl_ms = None
        best_fl_uname = None
        for r in api_results:
            bl = int(r.get('best_lap') or 0)
            if bl > 1000 and (best_fl_ms is None or bl < best_fl_ms):
                best_fl_ms = bl
                best_fl_uname = r.get('uname')
        send_to_api('complete_scheduled_event', {
            'scheduled_race_id': active_ev['id'],
            'results': api_results,
            'pole_uname': pole_uname or '',
            'fastest_lap_uname': best_fl_uname or '',
            'fastest_lap_ms': best_fl_ms or 0,
            'race_id': submitted_race_id,
        })
        ev_title = str(active_ev.get('title') or f"Event #{active_ev['id']}")
        broadcast_localized("sched_finished_msg", title=ev_title)
        with STATE.lock:
            had_temp_pass = getattr(STATE, 'scheduled_temp_pass', False)
            STATE.active_scheduled_event = None
            STATE.scheduled_temp_pass = False
            STATE.qual_pole_uname = None
            STATE.scheduled_event_lock_voting = (getattr(STATE, 'upcoming_scheduled_event', None) is not None and int(STATE.upcoming_scheduled_event.get('seconds_until') or 9999) <= 300)
        if had_temp_pass:
            send_message("/pass ")
        STATE.consecutive_races = max_races if max_races > 0 else 1

    with STATE.lock:
        pending_ev = None if active_ev else getattr(STATE, 'pending_due_event', None)
        if pending_ev:
            STATE.pending_due_event = None
        block_restart = bool(getattr(STATE, 'scheduled_event_block_restart', False) or getattr(STATE, 'scheduled_event_lock_voting', False))

    logging.info(f"Cons. Races: {STATE.consecutive_races} / {max_races if max_races > 0 else 'inf'}")
    if getattr(STATE, 'voting_active', False):
        logging.info("Voting is already active (forced). Not auto-restarting.")
    elif active_ev:
        logging.info("Scheduled event finished: transitioning back to normal voting/rotation.")
        if not getattr(STATE, 'scheduled_event_lock_voting', False):
            STATE.current_race['status'] = 'voting'
            STATE.current_voting_options = generate_random_voting_options()
            threading.Thread(target=start_voting, daemon=True).start()
    elif pending_ev:
        logging.info(f"Active race ended: launching deferred scheduled event #{pending_ev.get('id')}.")
        claim_resp = send_to_api('start_scheduled_event', {'scheduled_race_id': pending_ev['id']})
        if claim_resp and claim_resp.get('claimed'):
            threading.Thread(target=apply_scheduled_event, args=(pending_ev,), daemon=True).start()
    elif block_restart:
        logging.info("Skipping post-race restart/voting: scheduled event starting soon.")
        broadcast_localized("sched_no_new_race_msg")
    elif max_races > 0 and STATE.consecutive_races >= max_races:
        # Race X/Max Finished -> Results shown -> Start Voting
        logging.info(f"Starting Voting (Race {max_races} Finished)")
        STATE.current_race['status'] = 'voting'
        STATE.current_voting_options = generate_random_voting_options()
        threading.Thread(target=start_voting, daemon=True).start()
    else:
        # Race X/Max Finished -> Results shown -> Restart
        logging.info("Restarting Race (Race < Max)")
        if max_races > 0:
            remaining = max_races - STATE.consecutive_races
            broadcast_localized("voting_remaining_msg", remaining=remaining)
        threading.Thread(target=race_restart_countdown, daemon=True).start()

def force_race_end_countdown(duration, race_token):
    """Waits 'duration' seconds after winner finishes, then ends race if still running."""
    time.sleep(duration)
    with STATE.lock:
        if STATE.current_race.get('race_token') != race_token:
            return # Race changed, abort

        if STATE.current_race['status'] == 'racing' and not STATE.current_race.get('restarting'):
             broadcast_localized("time_limit_reached")
             # Do not send /end to avoid "Results Screen" or stopping flow.
             # Just trigger logic.
             STATE.current_race['restarting'] = True
             threading.Thread(target=process_and_display_results, daemon=True).start() 

def update_voting_timer_loop():
    while getattr(STATE, 'voting_active', False):
        time_left = max(0, int(getattr(STATE, 'voting_end_time', 0) - time.time()))
        for ucid in list(STATE.current_race.get('players', {}).keys()):
            create_button(152, ISB_DARK | ISB_COLOR_STRING, 12, 67, 30, 4, get_msg('vote_time', ucid, time=time_left), ucid, [1])
        if time_left <= 0:
            break
        time.sleep(1)

def start_voting():
    if getattr(STATE, 'scheduled_event_lock_voting', False) or getattr(STATE, 'active_scheduled_event', None) is not None:
        broadcast_localized("sched_vote_locked")
        return
    STATE.voting_active = True
    STATE.votes = {}
    send_message(get_msg('vote_started', 0))
    
    # Store End Time for UI display
    STATE.voting_end_time = time.time() + 60.0
    
    for ucid in list(STATE.current_race['players'].keys()):
        display_voting_table(ucid)
    STATE.voting_timer = threading.Timer(60.0, end_voting)
    STATE.voting_timer.start()
    threading.Thread(target=update_voting_timer_loop, daemon=True).start()

def end_voting():
    with STATE.lock:
        STATE.voting_active = False
        votes_copy = STATE.votes.copy()
    for ucid in STATE.current_race['players'].keys():
        clear_table(ucid)
    if not votes_copy:
        send_message(get_msg('vote_random_choice', 0))
        winner_idx = random.randrange(len(STATE.current_voting_options))
    else:
        count = Counter(votes_copy.values())
        max_votes = max(count.values())
        winners = [idx for idx, cnt in count.items() if cnt == max_votes]
        winner_idx = random.choice(winners)
    
    opt = STATE.current_voting_options[winner_idx]
    
    send_message(get_msg('vote_winner_simple', 0, name=opt['name']))
    
    # Delegate to the robust apply method
    threading.Thread(target=lambda: set_random_configuration(source="voting", config=opt), daemon=True).start()
    
    with STATE.lock: STATE.current_race['status'] = 'waiting_for_ready'
    # Auto-start removed. Waiting for players to set ready.
    if hasattr(STATE, 'practice_timer') and STATE.practice_timer:
        STATE.practice_timer.cancel()
    STATE.practice_timer = None

def race_restart_countdown():
    broadcast_localized("restart_msg", time="10s")
    time.sleep(10)
    if _restore_qual_if_needed("post_race_restart", force=True):
        time.sleep(0.3)
    send_message("/restart")

def request_full_state_update():
    # TINY_NCN (13), TINY_NPL (14), TINY_MCI (17), TINY_RST (6)
    for subt in [13, 14, 17, 6]:
        send_packet(struct.pack('<BBBB', 1, 3, 1, subt))
        time.sleep(0.05)


def end_qualifying():
    with STATE.lock:
        logging.info("Qualifying ended. Displaying times and moving to race.")
        
        # 1. Get session times
        results = []
        for ucid, p in STATE.current_race['players'].items():
            if p.get('best_lap', 0) > 0:
                results.append({
                    'uname': p['uname'],
                    'car': p.get('car', 'UNK'),
                    'best_lap': p['best_lap']
                })
        
        # Sort by Best Lap ASC
        results.sort(key=lambda x: x['best_lap'])
        
        # 2. Mostrar Tabla
        broadcast_localized("results_separator")
        broadcast_localized("qual_results_title")
        for i, res in enumerate(results):
            t_str = format_lap_time(res['best_lap'])
            send_message(f"#{i+1} {res['uname']} ({res['car']}): ^2{t_str}")
        
        if not results:
            broadcast_localized("qual_no_times")

        # 3. Restart to Race
        STATE.current_race['restarting'] = True
        # Set status to waiting to prevent double triggers
        STATE.current_race['status'] = 'waiting_for_race'
    
    time.sleep(1) 
    broadcast_localized("session_finished")
    time.sleep(2)
    logging.info("Sending /restart to start race...")
    force_race_start_now()

def on_split(packet: bytes):
    if len(packet) < 16: return
    try:
        _, _, _, plid, stime, etime, split, _, _, _ = struct.unpack('<BBBBIIBBBB', packet[:16])
    except: return

    with STATE.lock:
        player = next((p for p in STATE.current_race['players'].values() if p.get('plid') == plid), None)
        if not player: return # Player not found (maybe spectating?)
        
        # Qual Overtime Check
        status = STATE.current_race['status']
        if status == 'qualifying_overtime':
            # plid is already defined from the packet
            if plid in getattr(STATE, 'qual_finishing_players', set()):
                STATE.qual_finishing_players.discard(plid)
                logging.info(f"Player {player['uname']} finished lap. Remaining: {len(STATE.qual_finishing_players)}")
                if not STATE.qual_finishing_players:
                    logging.info("All players finished qualifying overtime. Ending Qualifying.")
                    threading.Thread(target=end_qualifying, daemon=True).start()
                    return # Do not process split further if race is ending
        
        # Normal race logic
        if STATE.current_race.get('status') == 'qualifying':
             STATE.current_race['last_qual_activity'] = time.time()

             
        if 'splits' not in player: player['splits'] = []
        # Avoid duplicates
        if not any(s['split'] == split and abs(s['stime'] - stime) < 100 for s in player['splits']):
            player['splits'].append({'split': split, 'stime': stime, 'etime': etime})
        player['current_split'] = split
        player['split_time'] = stime
        save_live_data()

def on_lap(packet: bytes):
    if len(packet) < 20: return
    try:
        _, _, _, plid, laptime, etime, laps_done, flags, _, _, _, _ = struct.unpack('<BBBBIIHHBBBB', packet[:20])
        logging.info(f"LAP DEBUG: PLID={plid} Time={laptime} Flags={flags}")
    except: return

    if laptime == 0: return

    with STATE.lock:
        player = next((p for p in STATE.current_race['players'].values() if p.get('plid') == plid), None)
        track = STATE.current_track
    
    if not player: return
    
    # Qual Overtime Check
    with STATE.lock:
         status = STATE.current_race['status']
         
         if status == 'qualifying':
             STATE.current_race['last_qual_activity'] = time.time()
             
         if status == 'qualifying_overtime':
             if plid in getattr(STATE, 'qual_finishing_players', set()):
                 STATE.qual_finishing_players.discard(plid)
                 logging.info(f"Player {player['uname']} finished lap. Remaining: {len(STATE.qual_finishing_players)}")
                 if not STATE.qual_finishing_players:
                      logging.info("All players finished overtime. Ending Qualifying.")
                      threading.Thread(target=end_qualifying, daemon=True).start()

    uname = player['uname']
    car = player.get('car', 'DESCONOCIDO')
    splits = player.get('splits', [])
    player['splits'] = []
    player['laps_done'] = laps_done
    player['last_lap_time'] = laptime
    player['current_split'] = 0
    # Capture best lap for API
    if 'best_lap' not in player or laptime < player['best_lap']:
        player['best_lap'] = laptime

    conn = get_db_connection()
    if conn:
        try:
            with conn.cursor(dictionary=True) as c:
                # Only insert Lap Times if we have a valid Race ID (RACE Mode)
                if STATE.current_race_id > 0:
                    c.execute("INSERT INTO lap_times (race_id, uname, lap_number, lap_time, total_time) VALUES (%s, %s, %s, %s, %s)",
                              (STATE.current_race_id, uname, laps_done, laptime, etime))
                    
                    # Splits
                    for s in splits:
                        c.execute("INSERT INTO split_times (race_id, uname, lap_number, split_number, split_time, total_time, track, car) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                                  (STATE.current_race_id, uname, laps_done, s['split'], s['stime'], s['etime'], track, car))

                # PB (Always check, even in Qual)
                c.execute("SELECT lap_time FROM personal_bests WHERE uname = %s AND track = %s AND car = %s", (uname, track, car))
                old_rows = c.fetchall()
                old = old_rows[0] if old_rows else None
                if not old or laptime < old['lap_time']:
                    c.execute("INSERT INTO personal_bests (uname, track, car, lap_time, laps_completed) VALUES (%s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE lap_time = VALUES(lap_time), laps_completed = VALUES(laps_completed)", (uname, track, car, laptime, laps_done))
                    
                    # Also insert into track_records immediately so !top can see the new PB without waiting for race end
                    c.execute("INSERT INTO track_records (uname, track, car, lap_time, race_date) VALUES (%s, %s, %s, %s, NOW()) ON DUPLICATE KEY UPDATE lap_time = VALUES(lap_time), race_date = VALUES(race_date)", (uname, track, car, laptime))
                    
                    diff_str = format_lap_time(old['lap_time'] - laptime) if old else ""
                    if old:
                        broadcast_localized("impr_pb", uname=uname, track=track, car=car, time=format_lap_time(laptime), diff=diff_str)
                    else:
                        broadcast_localized("new_pb", uname=uname, track=track, car=car, time=format_lap_time(laptime))
                        
                    # Check WR for announcement
                    c.execute("SELECT MIN(lap_time) as lap_time FROM track_records WHERE track = %s AND car = %s AND uname != %s", (track, car, uname))
                    wr_rows = c.fetchall()
                    wr = wr_rows[0] if wr_rows else None
                    if not wr['lap_time'] or laptime < wr['lap_time']:
                        broadcast_localized("sys_record_msg", uname=uname, track=track, time=format_lap_time(laptime))
                
            conn.commit()
        except Exception as e:
            logging.error(f"Error on_lap DB: {e}")
        finally:
            conn.close()
    save_live_data()

def format_lap_time(ms: int) -> str:
    if ms <= 0: return "0.000"
    minutes = ms // 60000
    seconds = (ms % 60000) // 1000
    millis = ms % 1000
    return f"{minutes}:{seconds:02d}.{millis:03d}" if minutes > 0 else f"{seconds}.{millis:03d}"

def save_live_data():
    try:
        data = {
            'server_name': getattr(STATE, 'server_name', 'LFS Server'),
            'status': STATE.current_race.get('status', 'offline'),
            'track': STATE.current_track,
            'allowed_cars': getattr(STATE, 'current_allowed_cars', 0),
            'consecutive_races': getattr(STATE, 'consecutive_races', 0),
            'allowed_cars_filter': getattr(STATE, 'allowed_cars_filter', None),
            'players': {},
            'results': STATE.current_race.get('results', [])
        }
        with STATE.lock:
            for ucid, p in STATE.current_race['players'].items():
                data['players'][ucid] = {
                    'uname': p['uname'],
                    'car': p.get('car', 'N/A'),
                    'position': p.get('position', 0),
                    'lap': p.get('laps_done', 0) + 1,
                    'last_lap': format_lap_time(p.get('last_lap_time', 0)),
                    'split': format_lap_time(p.get('split_time', 0)) if p.get('current_split') else '-'
                }
        
        file_path = os.path.join(ARGS.web_dir, 'current_race.json')
        temp_path = file_path + '.tmp'
        with open(temp_path, 'w') as f:
            json.dump(data, f)
        os.replace(temp_path, file_path)
    except: pass

def json_save_loop():
    last_api_update = 0
    last_sched_poll = 0
    last_pass_check = 0
    last_banner_refresh = time.time()
    while True:
        save_live_data()

        if time.time() - last_pass_check >= 30:
            last_pass_check = time.time()
            _enforce_no_password_now()
            if getattr(STATE, 'insim_handshake_ok', False):
                _write_temp_state('running')
        
        if time.time() - last_sched_poll >= 15 and (ARGS.api_key or getattr(STATE, 'identity', None)):
            last_sched_poll = time.time()
            poll_scheduled_events_tick()

        if time.time() - last_banner_refresh >= 60:
            last_banner_refresh = time.time()
            with STATE.lock:
                spec_ucids = [
                    u for u, p in STATE.current_race.get('players', {}).items()
                    if p.get('plid') is None and u not in STATE.banner_dismissed
                ]
            for sp_u in spec_ucids:
                show_spectator_banner(sp_u)

        # API Server Status Update (Every 2s for instant toggle)
        if time.time() - last_api_update > 2 and (ARGS.api_key or getattr(STATE, 'identity', None)):
            try:
                logging.info(f'Sending API Heartbeat Name: {STATE.server_name}')
                pre_delay = _get_pre_race_delay()
                _get_next_calendar_event(force_refresh=False)
                with STATE.lock:
                    cur_status = STATE.current_race.get('status', 'unknown')
                    now_ep = int(time.time())
                    q_end = int(STATE.current_race.get('qual_end_ts') or 0) if cur_status == 'qualifying' else 0
                    q_rem = max(0, q_end - now_ep) if q_end > 0 else 0
                    pr_end = int(STATE.current_race.get('pre_race_end_ts') or 0) if cur_status == 'pre_race_countdown' else 0
                    pr_rem = max(0, pr_end - now_ep) if pr_end > 0 else 0
                    act_ev = getattr(STATE, 'active_scheduled_event', None)
                    server_info = {
                        'ip': ARGS.host,
                        'port': ARGS.insim_port,
                        'name': STATE.server_name,
                        'track': STATE.current_track,
                        'status': cur_status,
                        'voting_active': bool(getattr(STATE, 'voting_active', False)),
                        'mode': 'event' if act_ev else 'random',
                        'active_event': {
                            'id': act_ev.get('id'),
                            'title': act_ev.get('title'),
                            'track': act_ev.get('track'),
                            'car': act_ev.get('car'),
                        } if isinstance(act_ev, dict) and act_ev.get('id') else None,
                        'config_badges': {
                            'allow_mods': _cfg_bool('allow_mods', True),
                            'max_multi_class': max(1, min(4, int(STATE.config.get('max_multi_class', 1) or 1))),
                            'multi_class_smart': _cfg_bool('multi_class_smart', True),
                            'multi_class_fixed': _cfg_bool('multi_class_fixed', False),
                            'auto_random': _cfg_bool('auto_random', True),
                            'voting': _cfg_bool('voting', True),
                        },
                        'laps': int(STATE.current_race.get('laps', 0) or 0),
                        'qual_mins': int(STATE.current_race.get('qual_mins', 0) or 0),
                        'qual_end_ts': q_end,
                        'qual_remaining_s': q_rem,
                        'pre_race_delay': pre_delay,
                        'pre_race_end_ts': pr_end,
                        'pre_race_remaining_s': pr_rem,
                        'players': [],
                        'timestamp': time.time()
                    }
                    for p in STATE.current_race['players'].values():
                        # Format similar to save_live_data but for API
                        p_data = {
                            'uname': p['uname'],
                            'car': p.get('car', 'N/A'),
                            'position': p.get('position', 0),
                            'lap': p.get('laps_done', 0) + 1,
                            'last_lap': format_lap_time(p.get('last_lap_time', 0)),
                            'split': format_lap_time(p.get('split_time', 0)) if p.get('current_split') else '-',
                            'spectating': (p.get('plid') is None)
                        }
                        server_info['players'].append(p_data)
                        
                resp = send_to_api('update_server_status', server_info)
                # CONFIG SYNC
                if resp and isinstance(resp, dict) and 'config' in resp and resp['config']:
                    new_cfg = resp['config']
                    with STATE.lock:
                        # Merge or Replace? Merge for safety.
                        STATE.config.update(new_cfg)
                        if 'admins' in new_cfg and isinstance(new_cfg['admins'], list):
                            # Append to existing env admins so both work
                            admins_env = os.environ.get('LFS_ADMINS', "")
                            env_list = [a.strip() for a in admins_env.split(',') if a.strip()]
                            STATE.admin_list = list(set(env_list + new_cfg['admins']))
                # No excessive logging for sync to avoid spam, maybe debug
                pass
                
            except Exception as e:
                logging.error(f"Error sending server status: {e}")
        
        time.sleep(1)

def main_loop():
    is_temp = bool(getattr(ARGS, 'temp_mode', False))
    was_running = False
    disconnect_retries = 0
    if is_temp:
        _write_temp_state('connecting')
    while True:
        try:
            STATE.insim_handshake_ok = False
            STATE.insim_sock = connect_insim(ARGS.host, ARGS.insim_port, ARGS.admin)
            if STATE.insim_sock:
                request_full_state_update()
                receiver = threading.Thread(target=receive_packets, args=(STATE.insim_sock,), daemon=True)
                receiver.start()
                
                while receiver.is_alive():
                    if getattr(STATE, 'insim_handshake_ok', False):
                        was_running = True
                        disconnect_retries = 0
                    time.sleep(1)

                if is_temp:
                    if not was_running and not getattr(STATE, 'insim_handshake_ok', False):
                        _write_temp_state('error', {
                            'error': 'InSim closed connection immediately - check Admin password and allowed IP 176.57.188.209 in lfs.net/hosting/admin.'
                        })
                        sys.exit(2)
            elif is_temp and not was_running:
                err_txt = getattr(STATE, 'last_connect_error', 'timeout') or 'timeout'
                _write_temp_state('error', {
                    'error': f"Cannot reach InSim {ARGS.host}:{ARGS.insim_port} ({err_txt}). Allow 176.57.188.209 in lfs.net/hosting/admin."
                })
                sys.exit(2)
        except SystemExit:
            raise
        except Exception:
            logging.exception("Critical Error")

        if is_temp and was_running:
            disconnect_retries += 1
            if disconnect_retries > 3:
                _write_temp_state('stopped', {'reason': 'LFS host closed or disconnected'})
                sys.exit(0)
            time.sleep(10)
        else:
            time.sleep(20)

def request_full_state_update():
    """Requests full state update (NCN + PLR + RST + ISM) from InSim."""
    if not STATE.insim_sock: return
    try:
        logging.info("Requested full state update (NCN + PLR + RST + ISM)")
        # TINY_NCN (13), TINY_NPL (14), TINY_SST (7), TINY_ISM (10)
        send_packet(struct.pack('<BBBB', 1, 3, 1, 13)) # NCN
        time.sleep(0.1)
        send_packet(struct.pack('<BBBB', 1, 3, 1, 14)) # NPL
        time.sleep(0.1)
        send_packet(struct.pack('<BBBB', 1, 3, 1, 7))  # SST (provides Track via ISP_STA)
        time.sleep(0.1)
        send_packet(struct.pack('<BBBB', 1, 3, 1, 10)) # ISM
    except Exception as e:
        logging.error(f"Error requesting full update: {e}")

def setup_args():
    if '--generate_identity' in sys.argv:
        generate_identity()
        sys.exit(0)
    if '--register_node' in sys.argv:
        idx = sys.argv.index('--register_node')
        name = sys.argv[idx+1]
        if '--api_url' not in sys.argv:
            print('Error: --api_url is required for registration')
            sys.exit(1)
        idx_api = sys.argv.index('--api_url')
        api_url = sys.argv[idx_api+1]
        class DummyArgs:
            pass
        global ARGS
        ARGS = DummyArgs()
        ARGS.api_url = api_url
        register_node(name)
        sys.exit(0)
    parser = argparse.ArgumentParser()
    parser.add_argument('--host', required=True)
    parser.add_argument('--insim_port', type=int, required=True)
    parser.add_argument('--admin', default='')
    parser.add_argument('--db_host', default='localhost')
    parser.add_argument('--db_user', default='root')
    parser.add_argument('--db_pass', default=None, help='Database Password')
    parser.add_argument('--db_name', default='lfs_elo', help='Database Name')
    parser.add_argument('--web_dir', default='/var/www/html', help='Web Directory')
    parser.add_argument('--api_url', default='https://validator.lfsrank.com/ingest', help='API URL')
    parser.add_argument('--api_key', default='', help='API Key')
    parser.add_argument('--invite_token', default='', help='Server registration token')

    parser.add_argument('--generate_identity', action='store_true', help='Generate Ed25519 identity keys')
    parser.add_argument('--register_node', type=str, help='Register this node on the network with the given server name')
    parser.add_argument('--temp_mode', action='store_true', help='Run in managed temporary host mode')
    parser.add_argument('--enforce_no_password', action='store_true', help='Enforce empty /pass= on server')

    args = parser.parse_args()
    if not args.admin:
        args.admin = os.environ.get('INSIM_ADMIN_PASS', '')
    if not args.api_key:
        args.api_key = os.environ.get('LFSRANK_API_KEY', '')
    return args




# --- NEW COMMANDS (MODS/ALLCARS) ---
def cmd_list_mods(ucid: int):
    if not STATE.mods:
         return send_message("^3No hay mods configurados.", ucid)
    msg = "^3Mods Configurados: "
    for m in STATE.mods:
        msg += f"^7{m['name']} ({m['id']}), "
    send_message(msg[:-2], ucid)

def cmd_setmod(ucid: int, args: list):
    if not args: return send_message("^1Uso: !setmod <ModID/Nombre>", ucid)
    query = " ".join(args).upper()
    
    mod_id = None
    if query in STATE.mod_map: mod_id = query
    elif query in STATE.mod_map.values():
        for mid, name in STATE.mod_map.items():
            if name == query:
                mod_id = mid
                break
    
    if not mod_id:
        for m in STATE.mods:
            if m['name'].upper() == query or m['id'] == query:
                mod_id = m['id']
                break
    
    if not mod_id and len(query) == 6: mod_id = query
        
    if mod_id:
        send_message(f"/allowmod {mod_id}")
        send_message(f"^2Mod {mod_id} permitido.")
    else:
        send_message("^1Mod no encontrado.")

# --- BADCOMBO SYSTEM ---
REPORT_REASONS = {
    1: {"text": "Car without lights (Night)", "desc": "Night track without lights"},
    2: {"text": "No dirt tires (RallyX)", "desc": "Car unsuitable for dirt"},
    3: {"text": "Car too big (Karting)", "desc": "Car too wide/long"}
}

def cmd_badcombo(ucid: int):
    # Determine page state
    headers = ["Reason", "Description", "Report"]
    data = []
    
    # Reasons 1, 2, 3
    # ID base for buttons: 300 + reason_id or use row logic.
    # We will use row logic (Col 2 clicks).
    
    for rid, info in REPORT_REASONS.items():
        data.append([
            f"^3{info['text']}",
            f"^7{info['desc']}",
            f"^1[REPORTAR]"
        ])
    
    PAGE_STATE[ucid] = {'cmd': '!badcombo', 'rows': list(REPORT_REASONS.items()), 'page': 1}
    display_table_with_menu(ucid, "Report Combo", headers, data, "!badcombo")

def handle_badcombo_click(ucid: int, click_id: int):
    # Table click IDs: 100 + row*10 + col
    # Col 2 is Report button.
    # Row 0 -> 102 (Reason 1)
    # Row 1 -> 112 (Reason 2)
    # Row 2 -> 122 (Reason 3)
    
    if click_id % 10 == 2:
        row_idx = (click_id - 100) // 10
        # Check bounds
        rids = list(REPORT_REASONS.keys())
        if 0 <= row_idx < len(rids):
            reason_id = rids[row_idx]
            r = REPORT_REASONS[reason_id]
            
            logging.info(f"REPORT BADCOMBO: User {ucid} ({STATE.current_race['players'][ucid]['uname']}) reported: {r['text']}")
            
            # API Report (Global Consensus)
            payload = {
                'action': 'report_combo',
                'track': STATE.current_track,
                'car': STATE.current_allowed_cars,
                'reason': r['text'],
                'reporter': STATE.current_race['players'][ucid]['uname'],
                'reporter_ucid': ucid
            }
            # Run in thread to not block
            threading.Thread(target=send_to_api, args=('report_combo', payload)).start()
            
            
            send_message(f"^2Reporte enviado: ^7{r['text']}", ucid)
            clear_table(ucid)
            
            # Trigger VOTE SKIP if not active
            if not STATE.active_vote:
                p_count = len(STATE.current_race['players'])
                if p_count < 1: p_count = 1
                
                vote_ratio = float(STATE.config.get('vote_ratio', 0.5))
                needed = int(p_count * vote_ratio) + 1
                vote_dur = float(STATE.config.get('vote_duration', 60.0))
                
                STATE.active_vote = {
                    'type': 'skip',
                    'initiator': ucid,
                    'expires': time.time() + vote_dur,
                    'votes': {ucid},
                    'needed': needed,
                    'reason': r['text'] # Store reason
                }
                
                uname = STATE.current_race['players'][ucid]['uname']
                msg = f"^3Vote started by ^7{uname}^3 to SKIP COMBO (Report: {r['text']}). ^7!vote y / !vote n"
                send_message(msg, 0)
                
                check_vote_pass()
            else:
                 send_message("^1There is already a vote in progress.", ucid)

def cmd_allcars(ucid: int):
    logging.info("ACTIVATING ALL CARS + MODS")
    send_message("/cars all")
    send_message("/mid 1")
    count = 0
    for m in STATE.mods:
        if m.get('id'):
            send_message(f"/allowmod {m['id']}")
            count += 1
            time.sleep(0.05)
    send_message(f"^2All standard cars and {count} mods allowed!")

# --- VOTING LOGIC ---
def cmd_vote(ucid: int, args: list):
    # If voting is active, allow casting vote via chat
    if getattr(STATE, 'voting_active', False):
        if not args:
            send_message("^3Usa !vote 1, !vote 2, etc. o haz clic en los botones.", ucid)
            return
            
        if args[0].isdigit():
            opt_idx = int(args[0]) - 1
            if 0 <= opt_idx < len(STATE.current_voting_options):
                with STATE.lock:
                    STATE.votes[ucid] = opt_idx
                send_message("^2Voto registrado.", ucid)
                display_voting_table(ucid)
                
                # Check if everyone voted
                with STATE.lock:
                    if len(STATE.votes) >= len(STATE.current_race['players']):
                        # End early
                        if hasattr(STATE, 'voting_timer') and STATE.voting_timer:
                             STATE.voting_timer.cancel()
                        threading.Thread(target=end_voting, daemon=True).start()
            else:
                send_message("^1Invalid option.", ucid)
        return
        
    # If voting is NOT active, only admins can force it early
    uname = ""
    with STATE.lock:
        if ucid in STATE.current_race.get('players', {}):
             uname = STATE.current_race['players'][ucid].get('uname', '')
             
    if not is_admin(uname, ucid):
        send_message("^1No active vote. (Will pop up at the end of round)", ucid)
        return
        
    # Admin forces vote
    send_message("^3The Administrator has forced a track vote!")
    with STATE.lock:
        STATE.current_race['status'] = 'voting'
        STATE.current_voting_options = generate_random_voting_options()
    threading.Thread(target=start_voting, daemon=True).start()

if __name__ == '__main__':
    ARGS = setup_args()
    
    # --- Auto-generate identity & Interactive Invite Flow ---
    if not ARGS.api_key and not __import__('os').path.exists('identity.json'):
        if not ARGS.invite_token:
            print("=== LFSRank Server Setup ===")
            print("No identity found. If you have an invite token, you can join the decentralized network.")
            print("To get a token, type '!register' -> 'Registrar Servidor' on any trusted LFSRank server.")
            token = input("Enter your invite token (or press Enter to skip): ").strip()
            if token: 
                ARGS.invite_token = token
        
        import cryptography.hazmat.primitives.serialization as serialization
        print("Generating Ed25519 Identity...")
        priv_key = ed25519.Ed25519PrivateKey.generate()
        pub_key = priv_key.public_key()
        priv_bytes = priv_key.private_bytes(encoding=serialization.Encoding.Raw, format=serialization.PrivateFormat.Raw, encryption_algorithm=serialization.NoEncryption())
        pub_bytes = pub_key.public_bytes(encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw)
        
        identity = {"private_key": priv_bytes.hex(), "public_key": pub_bytes.hex()}
        with open("identity.json", "w") as f:
            json.dump(identity, f, indent=4)
        print(f"Identity created! Public Key: {pub_bytes.hex()}")
        
        STATE.identity = identity
        
        if ARGS.invite_token:
            srv_name = input("Enter your server's name: ").strip() or "New Server"
            print(f"Redeeming token {ARGS.invite_token}...")
            # We need to send this to the API. 
            # We manually bypass send_to_api because send_to_api signs the request automatically if identity exists, 
            # but redeem_server_token does NOT require signature (or rather, the server isn't trusted yet so the validator will reject it if we sign and it fails).
            # Actually, the validator ignores the signature if action is redeem_server_token.
            resp = send_to_api('redeem_server_token', {'token': ARGS.invite_token, 'new_name': srv_name, 'new_key': pub_bytes.hex()})
            if resp and resp.get('status') == 'success':
                print(f"SUCCESS: {resp.get('message')}")
            else:
                err = resp.get('message', 'Unknown Error') if resp else 'Network Error'
                print(f"FAILED: {err}")
                print("Continuing as an untrusted node...")
            print("===========================\n")
            time.sleep(2)
            
    if not ARGS.api_key and getattr(STATE, 'identity', None) is None and __import__('os').path.exists('identity.json'):
        with open('identity.json', 'r') as f:
            STATE.identity = __import__('json').load(f)
    STATE.load_persistence() #    # Start Threads
    
    t_save = threading.Thread(target=json_save_loop, daemon=True)
    t_save.start()

    t_preload = threading.Thread(target=preload_rankings_loop, daemon=True)
    t_preload.start()
    main_loop()
