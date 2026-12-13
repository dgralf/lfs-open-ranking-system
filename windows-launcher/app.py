import base64
import json
import os
import sys
import webbrowser
import tkinter as tk
import requests
import webview

API_BASE = "https://lfsrank.com/api/api_temp_host.php"
VPS_IP = "176.57.188.209"


def resource_path(rel_path: str) -> str:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel_path)


def load_b64_image(rel_path: str) -> str:
    p = resource_path(rel_path)
    if not os.path.exists(p):
        return ""
    with open(p, "rb") as f:
        return "data:image/png;base64," + base64.b64encode(f.read()).decode("ascii")


def settings_file_path() -> str:
    appdata = os.environ.get("APPDATA") or os.path.expanduser("~")
    folder = os.path.join(appdata, "LFSRankLauncher")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "settings.json")


class LauncherApi:
    def __init__(self):
        self.cfg_path = settings_file_path()
        self.settings = self._load_settings()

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
        headers = {"User-Agent": "LFSRankHostLauncher/1.0"}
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
            "vps_ip": VPS_IP,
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

    def login(self, uname: str, password: str, remember: bool = True) -> dict:
        res = self._request("POST", "login", {"uname": uname.strip(), "password": password})
        if res.get("status") == "success":
            self.settings["uname"] = res.get("user", {}).get("uname", uname.strip())
            self.settings["token"] = res.get("token", "") if remember else res.get("token", "")
            self._save_settings()
        return res

    def logout(self) -> dict:
        if self.settings.get("token"):
            self._request("POST", "logout", {})
        self.settings["token"] = ""
        self._save_settings()
        return {"status": "success"}

    def get_status(self) -> dict:
        if not self.settings.get("token"):
            return {"status": "error", "auth_required": True, "message": "Login required"}
        return self._request("GET", "status")

    def start_host(self, insim_ip: str, insim_port: int, admin_pass: str, config: dict) -> dict:
        self.settings["insim_ip"] = insim_ip.strip()
        self.settings["insim_port"] = str(insim_port)
        if isinstance(config, dict):
            self.settings["config"] = config
        self._save_settings()
        return self._request("POST", "start", {
            "insim_ip": insim_ip.strip(),
            "insim_port": int(insim_port),
            "admin_pass": admin_pass,
            "config": config or {},
        })

    def update_config(self, config: dict) -> dict:
        if isinstance(config, dict):
            self.settings["config"] = config
            self._save_settings()
        return self._request("POST", "update_config", {"config": config or {}})

    def stop_host(self) -> dict:
        return self._request("POST", "stop", {})

    def copy_text(self, text: str) -> dict:
        try:
            r = tk.Tk()
            r.withdraw()
            r.clipboard_clear()
            r.clipboard_append(text)
            r.update()
            r.destroy()
            return {"status": "success"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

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


def main():
    api = LauncherApi()
    with open(resource_path("ui.html"), "r", encoding="utf-8") as f:
        html = f.read()

    webview.create_window(
        "LFSRank Host Launcher",
        html=html,
        js_api=api,
        width=1020,
        height=760,
        min_size=(840, 640),
        background_color="#090e17",
    )
    webview.start(debug=False)


if __name__ == "__main__":
    main()
