import base64
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import webbrowser
import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

API_BASE = "https://lfsrank.com/api/api_temp_host.php"
API_INTERNAL_URL = "https://lfsrank.com/api/api_internal.php"


def resource_path(rel_path: str) -> str:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel_path)


def app_data_dir() -> str:
    appdata = os.environ.get("APPDATA") or os.path.expanduser("~")
    folder = os.path.join(appdata, "LFSRankLauncher")
    os.makedirs(folder, exist_ok=True)
    return folder


def load_b64_image(rel_path: str) -> str:
    p = resource_path(rel_path)
    if not os.path.exists(p):
        return ""
    with open(p, "rb") as f:
        return "data:image/png;base64," + base64.b64encode(f.read()).decode("ascii")


def ensure_ed25519_identity(id_path: str) -> dict:
    if os.path.exists(id_path):
        try:
            with open(id_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and len(data.get("private_key", "")) == 64 and len(data.get("public_key", "")) == 64:
                return data
        except Exception:
            pass

    priv_key = ed25519.Ed25519PrivateKey.generate()
    pub_key = priv_key.public_key()
    priv_hex = priv_key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    ).hex()
    pub_hex = pub_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()
    ident = {"private_key": priv_hex, "public_key": pub_hex}
    tmp = id_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ident, f, indent=2)
    os.replace(tmp, id_path)
    return ident


class LauncherApi:
    def __init__(self):
        self.base_dir = app_data_dir()
        self.cfg_path = os.path.join(self.base_dir, "settings.json")
        self.identity_path = os.path.join(self.base_dir, "identity.json")
        self.runtime_dir = os.path.join(self.base_dir, "runtime")
        os.makedirs(self.runtime_dir, exist_ok=True)
        self.state_file = os.path.join(self.runtime_dir, "state.json")
        self.bot_log_path = os.path.join(self.runtime_dir, "bot.log")
        self.settings = self._load_settings()

        self.bot_proc = None
        self.bot_log_fh = None
        self.last_error = ""
        self.bot_status = "offline"
        self.disconnect_notified = True
        self.last_api_user_ts = 0.0
        self.cached_user = None
        self.current_ip = self.settings.get("insim_ip", "")
        self.current_port = int(self.settings.get("insim_port") or 29999)

    def _load_settings(self) -> dict:
        defaults = {
            "token": "",
            "uname": "",
            "lang": "es",
            "theme": "dark",
            "insim_ip": "",
            "insim_port": "29999",
            "config": {
                "allow_mods": True,
                "auto_random": True,
                "voting": True,
                "max_multi_class": 2,
                "multi_class_smart": True,
                "qual_mins": 5,
                "laps": 5,
            },
        }
        try:
            if os.path.exists(self.cfg_path):
                with open(self.cfg_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    defaults.update(loaded)
        except Exception:
            pass
        return defaults

    def _save_settings(self):
        try:
            tmp = self.cfg_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.settings, f, indent=2)
            os.replace(tmp, self.cfg_path)
        except Exception:
            pass

    def _request(self, method: str, action: str, payload: dict = None) -> dict:
        url = f"{API_BASE}?action={action}"
        headers = {"User-Agent": "LFSRankHostLauncher/2.0"}
        tok = (self.settings.get("token") or "").strip()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        try:
            if method == "GET":
                r = requests.get(url, headers=headers, timeout=10)
            else:
                headers["Content-Type"] = "application/json"
                r = requests.post(url, headers=headers, json=(payload or {}), timeout=12)
            data = r.json()
            if r.status_code == 401 and tok and action not in ("login", "logout"):
                self.settings["token"] = ""
                self._save_settings()
                data["auth_expired"] = True
            return data
        except requests.RequestException as e:
            return {"status": "error", "message": f"Connection error: {e}"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def get_init_state(self) -> dict:
        return {
            "has_token": bool(self.settings.get("token")),
            "uname": self.settings.get("uname", ""),
            "lang": self.settings.get("lang", "es"),
            "theme": self.settings.get("theme", "dark"),
            "insim_ip": self.settings.get("insim_ip", ""),
            "insim_port": self.settings.get("insim_port", "29999"),
            "config": self.settings.get("config", {}),
            "logo_dark": load_b64_image(os.path.join("assets", "logo_dark_theme.png")),
            "logo_light": load_b64_image(os.path.join("assets", "logo_light_theme.png")),
        }

    def set_prefs(self, lang: str = None, theme: str = None) -> dict:
        if lang in ("es", "en"):
            self.settings["lang"] = lang
        if theme in ("dark", "light"):
            self.settings["theme"] = theme
        self._save_settings()
        return {"status": "success"}

    def login(self, uname: str, password: str) -> dict:
        res = self._request("POST", "login", {"uname": uname.strip(), "password": password})
        if res.get("status") == "success":
            self.cached_user = res.get("user")
            self.last_api_user_ts = time.time()
            self.settings["uname"] = res.get("user", {}).get("uname", uname.strip())
            self.settings["token"] = res.get("token", "")
            self._save_settings()
        return res

    def _terminate_bot(self, notify_disconnect: bool = True):
        proc = self.bot_proc
        self.bot_proc = None
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
            except Exception:
                pass
        if self.bot_log_fh:
            try:
                self.bot_log_fh.close()
            except Exception:
                pass
            self.bot_log_fh = None
        if notify_disconnect and self.settings.get("token") and not self.disconnect_notified:
            self.disconnect_notified = True
            self._request("POST", "disconnect", {})

    def logout(self) -> dict:
        self._terminate_bot(notify_disconnect=True)
        if self.settings.get("token"):
            self._request("POST", "logout", {})
        self.settings["token"] = ""
        self.cached_user = None
        self.bot_status = "offline"
        self.last_error = ""
        self._save_settings()
        return {"status": "success"}

    def start_host(self, insim_ip: str, insim_port: int, admin_pass: str, config: dict) -> dict:
        ip_clean = (insim_ip or "").strip()
        try:
            port_int = int(insim_port)
        except Exception:
            return {"status": "error", "message": "Invalid InSim port."}
        if not ip_clean:
            return {"status": "error", "message": "LFS Host IP is required."}
        if not (1024 <= port_int <= 65535):
            return {"status": "error", "message": "InSim port must be between 1024 and 65535."}
        if not admin_pass or len(admin_pass) > 32:
            return {"status": "error", "message": "InSim Admin Password is required (max 32 chars)."}
        if not self.settings.get("token"):
            return {"status": "error", "auth_required": True, "message": "Login required."}

        self._terminate_bot(notify_disconnect=False)

        self.settings["insim_ip"] = ip_clean
        self.settings["insim_port"] = str(port_int)
        if isinstance(config, dict):
            self.settings["config"] = config
        self._save_settings()
        self.current_ip = ip_clean
        self.current_port = port_int

        ident = ensure_ed25519_identity(self.identity_path)
        prov = self._request("POST", "provision", {
            "host_name": "",
            "public_key": ident["public_key"],
            "config": config or {},
        })
        if prov.get("status") != "success":
            return prov

        # Stage runtime mods.json if bundled
        bundled_mods = resource_path(os.path.join("bot", "mods.json"))
        dst_mods = os.path.join(self.runtime_dir, "mods.json")
        if os.path.exists(bundled_mods):
            try:
                shutil.copy2(bundled_mods, dst_mods)
            except Exception:
                pass
        if os.path.exists(self.state_file):
            try:
                os.remove(self.state_file)
            except Exception:
                pass

        env = os.environ.copy()
        env["INSIM_ADMIN_PASS"] = admin_pass
        env["LFSRANK_API_KEY"] = prov.get("api_key", "")
        env["LFSRANK_IDENTITY_FILE"] = self.identity_path
        env["TEMP_STATE_FILE"] = self.state_file
        env["PYTHONUNBUFFERED"] = "1"

        bot_args = [
            "--run-bot",
            "--host", ip_clean,
            "--insim_port", str(port_int),
            "--web_dir", self.runtime_dir,
            "--api_url", prov.get("api_url", API_INTERNAL_URL),
            "--temp_mode",
            "--enforce_no_password",
        ]
        if getattr(sys, "frozen", False):
            cmd = [sys.executable] + bot_args
        else:
            cmd = [sys.executable, os.path.abspath(__file__)] + bot_args

        self.bot_log_fh = open(self.bot_log_path, "wb")
        popen_kw = {
            "cwd": self.runtime_dir,
            "env": env,
            "stdout": self.bot_log_fh,
            "stderr": subprocess.STDOUT,
        }
        if sys.platform == "win32":
            popen_kw["creationflags"] = subprocess.CREATE_NO_WINDOW

        self.bot_proc = subprocess.Popen(cmd, **popen_kw)
        self.bot_status = "starting"
        self.last_error = ""
        self.disconnect_notified = False
        return {"status": "success"}

    def get_status(self) -> dict:
        if not self.settings.get("token"):
            return {"status": "error", "auth_required": True, "message": "Login required"}

        now = time.time()
        if self.cached_user is None or (now - self.last_api_user_ts) >= 15:
            res = self._request("GET", "status")
            if res.get("auth_required") or res.get("auth_expired"):
                return res
            if res.get("status") == "success" and res.get("user"):
                self.cached_user = res["user"]
                self.last_api_user_ts = now

        state_data = {}
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    state_data = json.load(f)
            except Exception:
                state_data = {}

        if self.bot_proc is not None:
            rc = self.bot_proc.poll()
            if rc is None:
                self.bot_status = "running" if state_data.get("state") == "running" else "starting"
            else:
                if self.bot_log_fh:
                    try:
                        self.bot_log_fh.close()
                    except Exception:
                        pass
                    self.bot_log_fh = None
                self.bot_proc = None
                if rc != 0 or state_data.get("state") == "error":
                    self.bot_status = "error"
                    self.last_error = state_data.get("error") or f"InSim bot exited (code {rc})"
                else:
                    self.bot_status = "offline"
                    self.last_error = state_data.get("reason") or ""
                if not self.disconnect_notified:
                    self.disconnect_notified = True
                    self._request("POST", "disconnect", {})

        host_name = (state_data.get("server_name") or "").strip()
        join_url = ("lfs://join=" + urllib.parse.quote(host_name)) if (host_name and self.bot_status == "running") else ""

        return {
            "status": "success",
            "user": self.cached_user or {"uname": self.settings.get("uname", ""), "elo": 1500},
            "bot": {
                "status": self.bot_status,
                "host_name": host_name or (f"{self.current_ip}:{self.current_port}" if self.current_ip else "--"),
                "track": state_data.get("track", ""),
                "players_count": int(state_data.get("players") or 0),
                "last_error": self.last_error,
                "join_url": join_url,
            },
        }

    def update_config(self, config: dict) -> dict:
        if isinstance(config, dict):
            self.settings["config"] = config
            self._save_settings()
        return self._request("POST", "update_config", {"config": config or {}})

    def stop_host(self) -> dict:
        self._terminate_bot(notify_disconnect=True)
        self.bot_status = "offline"
        self.last_error = ""
        return {"status": "success"}

    def open_external(self, url: str) -> dict:
        allowed_prefixes = (
            "https://lfsrank.com",
            "https://www.lfs.net",
            "lfs://",
        )
        if any(str(url).startswith(p) for p in allowed_prefixes):
            webbrowser.open(url)
            return {"status": "success"}
        return {"status": "error", "message": "Blocked URL"}

    def on_closing(self):
        try:
            self._terminate_bot(notify_disconnect=True)
        except Exception:
            pass


def main():
    if "--run-bot" in sys.argv:
        sys.argv.remove("--run-bot")
        bot_dir = resource_path("bot")
        if os.path.isdir(bot_dir) and bot_dir not in sys.path:
            sys.path.insert(0, bot_dir)
        else:
            dev_bot_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "bot-client"))
            sys.path.insert(0, dev_bot_dir)
        import system
        system.run_bot_main()
        return

    import webview

    api = LauncherApi()
    with open(resource_path("ui.html"), "r", encoding="utf-8") as f:
        html = f.read()

    win = webview.create_window(
        "LFSRank Host Launcher",
        html=html,
        js_api=api,
        width=980,
        height=730,
        min_size=(820, 610),
        background_color="#090e17",
    )
    win.events.closing += api.on_closing
    webview.start(debug=False)


if __name__ == "__main__":
    main()
