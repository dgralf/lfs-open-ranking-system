#!/usr/bin/env python3
"""
LFS Open Ranking System - Reference Federated Validator (lfs-ors/1.0)

Implements SPEC_V1.md:
- Local Ed25519 keypair persistence (validator_identity.json, 32-byte raw seed)
- Peer-to-peer HTTP replication (/api/v1/federation/info, /events, /attestations)
- Local SQLite replica (federated_ledger.db)
- Deterministic rating engine ors-elo/1.0 (Global ELO, Per-Server ELO, Per-Class ELO)
- Optional read-only external REST pull helper (e.g. ZINC /api/v1/zinc) via --zinc-api
"""

import argparse
import hashlib
import ipaddress
import json
import logging
import math
import os
import socket
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

SPEC_VERSION = "lfs-ors/1.0"
RATING_ENGINE = "ors-elo/1.0"
TRUST_WEIGHTS = {0: 0.25, 1: 0.75, 2: 1.0, 3: 1.0}
MAX_HTTP_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
MAX_PAGES_PER_SYNC = 20
MAX_EVENTS_PER_PAGE = 250
MAX_RESULTS_PER_EVENT = 80
ALLOWED_EVENT_TYPES = {"unranked", "sprint", "standard", "league"}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [validator-v1] %(levelname)s: %(message)s",
)


def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def compute_event_id(event_body: Dict[str, Any]) -> str:
    body = {k: v for k, v in event_body.items() if k not in ("event_id", "signature")}
    return hashlib.sha256(canonical_json(body)).hexdigest()


def is_hex_len(val: Optional[str], length: int) -> bool:
    if not isinstance(val, str) or len(val) != length:
        return False
    try:
        bytes.fromhex(val)
        return True
    except ValueError:
        return False


def load_or_create_identity(path: str) -> Tuple[Ed25519PrivateKey, str]:
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        priv_bytes = bytes.fromhex(data["private_key_hex"])
        priv = Ed25519PrivateKey.from_private_bytes(priv_bytes)
    else:
        priv = Ed25519PrivateKey.generate()
        priv_bytes = priv.private_bytes(
            serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw,
            serialization.NoEncryption(),
        )
        pub_hex = priv.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        ).hex()
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"private_key_hex": priv_bytes.hex(), "public_key_hex": pub_hex}, f, indent=2)
        if os.name != "nt":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    pub_hex = priv.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    ).hex()
    return priv, pub_hex


def sign_event(event: Dict[str, Any], priv: Ed25519PrivateKey, pub_hex: str) -> Dict[str, Any]:
    ev = dict(event)
    ev.setdefault("spec", SPEC_VERSION)
    ev["server_pubkey"] = pub_hex
    ev["event_id"] = compute_event_id(ev)
    payload = {k: v for k, v in ev.items() if k != "signature"}
    ev["signature"] = priv.sign(canonical_json(payload)).hex()
    return ev


def verify_signed_attestation_bundle(bundle: Optional[Dict[str, Any]]) -> Optional[bool]:
    """
    Verifies a signed_bundle returned by /api/v1/federation/attestations.
    Returns True if valid, False if malformed/invalid, None if absent.
    """
    if not bundle or not isinstance(bundle, dict):
        return None
    pub_hex = bundle.get("issuer_pubkey")
    sig_hex = bundle.get("signature")
    payload = bundle.get("payload")
    payload_json_str = bundle.get("payload_json")
    expected_sha = bundle.get("payload_sha256")
    if not is_hex_len(pub_hex, 64) or not is_hex_len(sig_hex, 128) or not isinstance(payload, dict):
        return False
    if isinstance(payload_json_str, str) and payload_json_str != "":
        try:
            if json.loads(payload_json_str) != payload:
                return False
        except Exception:
            return False
        raw = payload_json_str.encode("utf-8")
    else:
        raw = canonical_json(payload)
    if expected_sha and hashlib.sha256(raw).hexdigest() != str(expected_sha).lower():
        return False
    try:
        pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub_hex))
        pub.verify(bytes.fromhex(sig_hex), raw)
        return True
    except (InvalidSignature, ValueError):
        return False


def _is_disallowed_ip(ip_obj: Any) -> bool:
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None:
        return _is_disallowed_ip(mapped)
    return False


def is_public_http_url(url: str, require_https: bool = False) -> bool:
    """Blocks non-HTTP(S), localhost, loopback, private, link-local, and reserved IPs (SSRF guard)."""
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    allowed_schemes = ("https",) if require_https else ("http", "https")
    if parsed.scheme not in allowed_schemes or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower()
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local") or host.endswith(".internal"):
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return False
    if not infos:
        return False
    for info in infos:
        ip_str = info[4][0].split("%")[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        if _is_disallowed_ip(ip_obj):
            return False
    return True


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validates every HTTP redirect target against SSRF and caps hops."""

    def __init__(self, require_https: bool = False, allow_private: bool = False) -> None:
        self.require_https = require_https
        self.allow_private = allow_private

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        count = getattr(req, "_redirect_count", 0) + 1
        if count > MAX_REDIRECTS:
            raise urllib.error.HTTPError(newurl, 403, "Too many redirects", headers, None)
        if not self.allow_private and not is_public_http_url(newurl, require_https=self.require_https):
            raise urllib.error.HTTPError(newurl, 403, f"Blocked unsafe redirect target: {newurl}", headers, None)
        if self.allow_private and self.require_https and urlparse(newurl).scheme != "https":
            raise urllib.error.HTTPError(newurl, 403, f"Blocked non-HTTPS redirect target: {newurl}", headers, None)
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            new_req._redirect_count = count
        return new_req


def verify_well_known_domain(domain_url: str, expected_pubkey_hex: str, timeout: int = 8) -> bool:
    """Fetches {domain_url}/.well-known/lfs-ors.json (after SSRF check) and matches public_key."""
    if not domain_url or not is_hex_len(expected_pubkey_hex, 64):
        return False
    base = domain_url.rstrip("/")
    if not is_public_http_url(base, require_https=True):
        return False
    try:
        data = http_get_json(f"{base}/.well-known/lfs-ors.json", timeout=timeout, require_https=True)
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    exp = expected_pubkey_hex.lower()
    pk = str(data.get("public_key") or "").strip().lower()
    if pk == exp:
        return True
    keys = data.get("public_keys")
    if isinstance(keys, list) and any(str(k).strip().lower() == exp for k in keys):
        return True
    return False


def _parse_utc_epoch(ts: Any) -> Optional[float]:
    if not isinstance(ts, str) or not ts.strip():
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def evaluate_server_trust(
    events: List[Dict[str, Any]],
    domain_verified_map: Optional[Dict[str, bool]] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Deterministic, automatic trust engine (identical rules on VPS and independent validators).
    Rules per server:
      - Valid race: >= 2 distinct racers, non-empty track, spaced >= 60s from previous race on that server.
      - Demote to Probation (0, score 5) if anomaly_ratio > 0.25 and total_races >= 4.
      - Trusted (2): valid_races >= 50, unique_drivers >= 25, active_days >= 30, anomaly_ratio <= 0.10.
      - Verified (1): (valid_races >= 15, unique_drivers >= 10, active_days >= 7, anomaly_ratio <= 0.15) or domain_verified.
      - Otherwise Probation (0).
    """
    dmap = {k.lower(): bool(v) for k, v in (domain_verified_map or {}).items()}
    ordered = sorted(
        events,
        key=lambda e: (str(e.get("timestamp_utc", "")), str(e.get("event_id", ""))),
    )

    per_srv: Dict[str, Dict[str, Any]] = {}
    for ev in ordered:
        srv_pub = str(ev.get("server_pubkey") or "").strip().lower()
        srv_name = str(ev.get("server_name") or "Unknown Server").strip()
        key = srv_pub if is_hex_len(srv_pub, 64) else srv_name.lower()
        st = per_srv.setdefault(
            key,
            {
                "server_key": key,
                "server_name": srv_name,
                "server_pubkey": srv_pub or None,
                "total_races": 0,
                "valid_races": 0,
                "anomalies": 0,
                "drivers": set(),
                "days": set(),
                "last_valid_ts": None,
            },
        )
        st["total_races"] += 1
        track = str(ev.get("track") or "").strip()
        results = ev.get("results") or []
        racers = {str(r.get("uname") or "").strip().lower() for r in results if isinstance(r, dict) and str(r.get("uname") or "").strip()}
        ts_val = _parse_utc_epoch(ev.get("timestamp_utc"))
        day_str = str(ev.get("timestamp_utc") or "")[:10]

        is_flood = st["last_valid_ts"] is not None and ts_val is not None and (ts_val - st["last_valid_ts"]) < 60.0
        if len(racers) < 2 or not track or is_flood:
            st["anomalies"] += 1
        else:
            st["valid_races"] += 1
            st["drivers"].update(racers)
            if len(day_str) == 10:
                st["days"].add(day_str)
            if ts_val is not None:
                st["last_valid_ts"] = ts_val

    out: Dict[str, Dict[str, Any]] = {}
    for key, st in per_srv.items():
        total_races = st["total_races"]
        valid_races = st["valid_races"]
        anomalies = st["anomalies"]
        unique_drivers = len(st["drivers"])
        active_days = len(st["days"])
        anomaly_ratio = round(anomalies / max(1, total_races), 4)
        dom_ok = bool(dmap.get(key) or dmap.get(st["server_name"].lower()))

        if anomaly_ratio > 0.25 and total_races >= 4:
            tl, ts = 0, 5
        elif valid_races >= 50 and unique_drivers >= 25 and active_days >= 30 and anomaly_ratio <= 0.10:
            tl, ts = 2, min(99, 75 + (valid_races - 50) // 10)
        elif (valid_races >= 15 and unique_drivers >= 10 and active_days >= 7 and anomaly_ratio <= 0.15) or dom_ok:
            tl, ts = 1, min(74, 40 + valid_races)
        else:
            tl, ts = 0, min(39, 10 + valid_races + unique_drivers)

        out[key] = {
            "server_name": st["server_name"],
            "server_pubkey": st["server_pubkey"],
            "trust_level": tl,
            "trust_score": ts,
            "valid_races": valid_races,
            "unique_drivers": unique_drivers,
            "active_days": active_days,
            "anomalies": anomalies,
            "anomaly_ratio": anomaly_ratio,
            "domain_verified": dom_ok,
        }
    return out


def verify_event_signature(event: Dict[str, Any]) -> Optional[bool]:
    """
    Returns True if canonical event_id (if present) and Ed25519 signature verify over RaceEvent v1 payload,
    False if signature/pubkey/event_id is malformed or invalid,
    or None if the historical record has no Ed25519 server_pubkey/signature attached.
    """
    if not isinstance(event, dict):
        return False

    body_for_hash = {k: v for k, v in event.items() if k not in ("event_id", "signature", "seq_id")}
    computed_id = hashlib.sha256(canonical_json(body_for_hash)).hexdigest()
    alt_body = {k: v for k, v in event.items() if k not in ("event_id", "signature")}
    alt_id = hashlib.sha256(canonical_json(alt_body)).hexdigest()

    claimed_id = str(event.get("event_id") or "").strip().lower()
    if claimed_id:
        if not is_hex_len(claimed_id, 64) or claimed_id not in (computed_id, alt_id):
            return False

    pub_hex = str(event.get("server_pubkey") or "").strip().lower()
    sig_hex = str(event.get("signature") or "").strip().lower()
    if not pub_hex and not sig_hex:
        return None
    if not is_hex_len(pub_hex, 64) or not is_hex_len(sig_hex, 128):
        return False
    try:
        pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(pub_hex))
        payload_no_seq = {k: v for k, v in event.items() if k not in ("signature", "seq_id")}
        payload_with_seq = {k: v for k, v in event.items() if k != "signature"}
        try:
            pub.verify(bytes.fromhex(sig_hex), canonical_json(payload_no_seq))
        except InvalidSignature:
            pub.verify(bytes.fromhex(sig_hex), canonical_json(payload_with_seq))
        return True
    except (InvalidSignature, ValueError):
        return False


def init_db(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS events (
            seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT UNIQUE NOT NULL,
            prev_event_id TEXT,
            timestamp_utc TEXT NOT NULL,
            server_id INTEGER,
            server_name TEXT NOT NULL,
            server_pubkey TEXT,
            track TEXT NOT NULL,
            event_type TEXT NOT NULL DEFAULT 'standard',
            race_weight REAL NOT NULL DEFAULT 1.0,
            results_json TEXT NOT NULL,
            signature TEXT,
            verified_sig INTEGER,
            source_peer TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS attestations (
            kind TEXT NOT NULL,
            entity_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            public_key TEXT,
            trust_level INTEGER NOT NULL DEFAULT 0,
            trust_score INTEGER NOT NULL DEFAULT 10,
            trust_weight REAL NOT NULL DEFAULT 0.25,
            status TEXT,
            vouched_by INTEGER,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (kind, entity_id)
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS sync_state (
            peer_url TEXT PRIMARY KEY,
            last_seq_id INTEGER NOT NULL DEFAULT 0,
            last_cursor TEXT NOT NULL DEFAULT '',
            last_sync_utc TEXT
        )
        """
    )
    try:
        cur.execute("ALTER TABLE sync_state ADD COLUMN last_cursor TEXT NOT NULL DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    conn.commit()
    return conn


def validate_event_bounds(event: Dict[str, Any]) -> bool:
    """Validates structural, weight, uniqueness, and timestamp sanity bounds on an external RaceEvent."""
    results = event.get("results")
    if not isinstance(results, list) or not (1 <= len(results) <= MAX_RESULTS_PER_EVENT):
        return False

    seen_unames = set()
    for entry in results:
        if not isinstance(entry, dict):
            return False
        uname = str(entry.get("uname") or "").strip()
        if not uname or len(uname) > 32:
            return False
        uname_l = uname.lower()
        if uname_l in seen_unames:
            return False
        seen_unames.add(uname_l)
        car = str(entry.get("car") or "UNK").strip()
        if len(car) > 32:
            return False
        if "position" in entry and entry.get("position") is not None:
            try:
                pos = int(entry["position"])
            except (TypeError, ValueError):
                return False
            if not (1 <= pos <= 100):
                return False

    track = str(event.get("track") or "").strip()
    if not track or len(track) > 16:
        return False
    srv_name = str(event.get("server_name") or "").strip()
    if len(srv_name) > 64:
        return False

    ev_type = str(event.get("event_type") or "standard").strip().lower()
    if ev_type not in ALLOWED_EVENT_TYPES:
        return False

    try:
        rw = float(event.get("race_weight", 1.0))
    except (TypeError, ValueError):
        return False
    if not math.isfinite(rw) or not (0.0 <= rw <= 2.0):
        return False

    ts_ep = _parse_utc_epoch(event.get("timestamp_utc"))
    if ts_ep is None:
        return False
    now_ep = datetime.now(timezone.utc).timestamp()
    min_ep = datetime(2003, 1, 1, tzinfo=timezone.utc).timestamp()
    if ts_ep < min_ep or ts_ep > (now_ep + 86400.0):
        return False
    return True


def store_event(
    conn: sqlite3.Connection,
    event: Dict[str, Any],
    source_peer: str,
    require_signature: bool = True,
    allowed_pubkeys: Optional[set] = None,
) -> bool:
    sig_state = verify_event_signature(event)
    if sig_state is False:
        logging.warning("Rejected event %s: invalid Ed25519 signature or hash", event.get("event_id"))
        return False
    if require_signature and sig_state is not True:
        logging.warning("Rejected unsigned event %s from %s (strict Ed25519 mode)", event.get("event_id"), source_peer)
        return False
    if allowed_pubkeys is not None:
        pub_norm = str(event.get("server_pubkey") or "").strip().lower()
        allowed_norm = {str(k).strip().lower() for k in allowed_pubkeys}
        if pub_norm not in allowed_norm:
            logging.warning("Rejected event %s: server_pubkey not listed in %s/.well-known/lfs-ors.json", event.get("event_id"), source_peer)
            return False
    if not validate_event_bounds(event):
        logging.warning("Rejected event %s from %s: failed sanity bounds", event.get("event_id"), source_peer)
        return False

    results = event.get("results")
    if not isinstance(results, list) or len(results) == 0:
        return False

    ev_id = event.get("event_id") or compute_event_id(event)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT OR IGNORE INTO events (
            event_id, prev_event_id, timestamp_utc, server_id, server_name,
            server_pubkey, track, event_type, race_weight, results_json,
            signature, verified_sig, source_peer
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            ev_id,
            event.get("prev_event_id", "GENESIS"),
            event.get("timestamp_utc", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
            event.get("server_id"),
            event.get("server_name", "Unknown Server"),
            event.get("server_pubkey"),
            event.get("track", "Unknown"),
            event.get("event_type", "standard"),
            float(event.get("race_weight", 1.0)),
            json.dumps(results, separators=(",", ":"), ensure_ascii=False),
            event.get("signature"),
            1 if sig_state is True else 0,
            source_peer,
        ),
    )
    conn.commit()
    return cur.rowcount > 0


def http_get_json(url: str, timeout: int = 15, require_https: bool = False, allow_private: bool = False) -> Any:
    if not allow_private and not is_public_http_url(url, require_https=require_https):
        raise ValueError(f"Blocked unsafe URL: {url}")
    if allow_private and require_https and urlparse(url).scheme != "https":
        raise ValueError(f"Blocked non-HTTPS URL: {url}")
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "LFS-ORS-Validator/1.0"},
        method="GET",
    )
    opener = urllib.request.build_opener(SafeRedirectHandler(require_https=require_https, allow_private=allow_private))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read(MAX_HTTP_BYTES + 1)
    if len(raw) > MAX_HTTP_BYTES:
        raise ValueError("HTTP response exceeded 2 MB safety limit")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, (dict, list)):
        raise ValueError("Expected JSON object or array")
    return data


def discover_well_known_feed(domain_or_url: str, timeout: int = 10) -> Dict[str, Any]:
    raw = str(domain_or_url or "").strip()
    if not raw.startswith(("http://", "https://")):
        raw = f"https://{raw}"
    raw = raw.rstrip("/")
    if raw.endswith("/.well-known/lfs-ors.json"):
        wk_url = raw
        domain_base = raw[: -len("/.well-known/lfs-ors.json")]
    else:
        domain_base = raw
        wk_url = f"{domain_base}/.well-known/lfs-ors.json"

    if not is_public_http_url(wk_url, require_https=True):
        raise ValueError(f"Blocked non-public or non-HTTPS discovery URL: {wk_url}")
    wk = http_get_json(wk_url, timeout=timeout, require_https=True)
    if not isinstance(wk, dict):
        raise ValueError(f"Malformed discovery JSON at {wk_url}")

    allowed_pubkeys = set()
    pk = str(wk.get("public_key") or "").strip().lower()
    if is_hex_len(pk, 64):
        allowed_pubkeys.add(pk)
    if isinstance(wk.get("public_keys"), list):
        for item in wk["public_keys"]:
            p2 = str(item or "").strip().lower()
            if is_hex_len(p2, 64):
                allowed_pubkeys.add(p2)
    if not allowed_pubkeys:
        raise ValueError(f"No valid 64-hex public_key published at {wk_url}")

    feed_url = str(wk.get("feed_url") or "").strip()
    if not feed_url or not is_public_http_url(feed_url, require_https=True):
        raise ValueError(f"Missing or invalid public https feed_url at {wk_url}")

    return {
        "domain": domain_base,
        "name": str(wk.get("name") or urlparse(domain_base).hostname or domain_base),
        "feed_url": feed_url,
        "allowed_pubkeys": allowed_pubkeys,
    }


def sync_from_feed(conn: sqlite3.Connection, domain_or_url: str, require_signature: bool = True) -> Dict[str, Any]:
    meta = discover_well_known_feed(domain_or_url)
    domain_base = meta["domain"]
    feed_url = meta["feed_url"]
    allowed_pubkeys = meta["allowed_pubkeys"]
    cur = conn.cursor()
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    cur.execute("SELECT last_seq_id, last_cursor FROM sync_state WHERE peer_url = ?", (domain_base,))
    row = cur.fetchone()
    if row:
        cursor = str(row["last_cursor"] or "")
        if not cursor and int(row["last_seq_id"] or 0) > 0:
            cursor = str(int(row["last_seq_id"]))
    else:
        cursor = ""

    inserted = 0
    seen = 0
    rejected = 0
    seen_cursors = {cursor}
    pages = 0
    while pages < MAX_PAGES_PER_SYNC:
        pages += 1
        sep = "&" if "?" in feed_url else "?"
        page_url = f"{feed_url}{sep}after={quote(cursor)}&limit=100"
        ev_resp = http_get_json(page_url, timeout=15, require_https=True)
        if not isinstance(ev_resp, dict):
            break
        events = ev_resp.get("events", [])
        if not isinstance(events, list) or not events:
            break
        for ev in events[:MAX_EVENTS_PER_PAGE]:
            seen += 1
            if store_event(conn, ev, domain_base, require_signature=require_signature, allowed_pubkeys=allowed_pubkeys):
                inserted += 1
            else:
                rejected += 1
        next_raw = ev_resp.get("next_cursor")
        if next_raw is None:
            next_raw = ev_resp.get("next_after_id")
        next_cursor = str(next_raw) if next_raw is not None else cursor
        if not next_cursor or next_cursor == cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor
        if not ev_resp.get("has_more"):
            break

    last_num = int(cursor) if cursor.isdigit() else 0
    cur.execute(
        "INSERT OR REPLACE INTO sync_state (peer_url, last_seq_id, last_cursor, last_sync_utc) VALUES (?, ?, ?, ?)",
        (domain_base, last_num, cursor, now_utc),
    )
    conn.commit()
    return {
        "domain": domain_base,
        "feed_url": feed_url,
        "events_seen": seen,
        "events_inserted": inserted,
        "events_rejected": rejected,
        "cursor": cursor,
    }


def sync_from_peer(conn: sqlite3.Connection, peer_url: str, require_signature: bool = True) -> Dict[str, int]:
    peer = peer_url.rstrip("/")
    cur = conn.cursor()

    # 1. Verify signed_bundle if provided and sync attestations
    att_resp = http_get_json(f"{peer}/api/v1/federation/attestations")
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    bundle_status = verify_signed_attestation_bundle(att_resp.get("signed_bundle"))
    if bundle_status is False:
        logging.warning("Invalid signed_bundle signature from %s", peer)
    elif bundle_status is True:
        logging.debug("Verified Genesis/Validator signed_bundle from %s", peer)
    att_count = 0
    for kind, key in (("validator", "validators"), ("server", "servers")):
        for item in att_resp.get(key, []):
            tl = int(item.get("trust_level", 0))
            tw = float(item.get("trust_weight", TRUST_WEIGHTS.get(tl, 0.25)))
            cur.execute(
                """
                INSERT OR REPLACE INTO attestations (
                    kind, entity_id, name, public_key, trust_level, trust_score,
                    trust_weight, status, vouched_by, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    kind,
                    int(item["id"]),
                    str(item.get("name", "")),
                    item.get("public_key"),
                    tl,
                    int(item.get("trust_score", 10)),
                    tw,
                    str(item.get("status", "active" if item.get("enabled") else "inactive")),
                    item.get("vouched_by"),
                    now_utc,
                ),
            )
            att_count += 1
    conn.commit()

    # 2. Paginate events incrementally
    cur.execute("SELECT last_seq_id FROM sync_state WHERE peer_url = ?", (peer,))
    row = cur.fetchone()
    after_id = int(row["last_seq_id"]) if row else 0

    inserted = 0
    seen = 0
    seen_ids = {after_id}
    pages = 0
    while pages < MAX_PAGES_PER_SYNC:
        pages += 1
        ev_resp = http_get_json(f"{peer}/api/v1/federation/events?after_id={after_id}&limit=100")
        if not isinstance(ev_resp, dict):
            break
        events = ev_resp.get("events", [])
        if not isinstance(events, list) or not events:
            break
        for ev in events[:MAX_EVENTS_PER_PAGE]:
            seen += 1
            if store_event(conn, ev, peer, require_signature=require_signature):
                inserted += 1
        next_id = int(ev_resp.get("next_after_id", after_id))
        if next_id <= after_id or next_id in seen_ids:
            break
        seen_ids.add(next_id)
        after_id = next_id
        if not ev_resp.get("has_more"):
            break

    cur.execute(
        "INSERT OR REPLACE INTO sync_state (peer_url, last_seq_id, last_sync_utc) VALUES (?, ?, ?)",
        (peer, after_id, now_utc),
    )
    conn.commit()
    return {"attestations": att_count, "events_seen": seen, "events_inserted": inserted, "cursor": after_id}


def load_trust_map(conn: sqlite3.Connection) -> Dict[str, float]:
    """Maps server_name or server_pubkey -> trust_weight (default 1.0 if not in Probation)."""
    cur = conn.cursor()
    cur.execute("SELECT name, public_key, trust_weight FROM attestations WHERE kind = 'server'")
    out: Dict[str, float] = {}
    for row in cur.fetchall():
        w = float(row["trust_weight"])
        if row["name"]:
            out[row["name"]] = w
        if row["public_key"]:
            out[row["public_key"].lower()] = w
    return out


def load_events(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    cur = conn.cursor()
    cur.execute(
        """
        SELECT seq_id, event_id, prev_event_id, timestamp_utc, server_id,
               server_name, server_pubkey, track, event_type, race_weight,
               results_json, signature
        FROM events
        ORDER BY timestamp_utc ASC, event_id ASC
        """
    )
    events = []
    for r in cur.fetchall():
        events.append(
            {
                "spec": SPEC_VERSION,
                "seq_id": r["seq_id"],
                "event_id": r["event_id"],
                "prev_event_id": r["prev_event_id"],
                "timestamp_utc": r["timestamp_utc"],
                "server_id": r["server_id"],
                "server_name": r["server_name"],
                "server_pubkey": r["server_pubkey"],
                "track": r["track"],
                "event_type": r["event_type"],
                "race_weight": r["race_weight"],
                "results": json.loads(r["results_json"]),
                "signature": r["signature"],
            }
        )
    return events


def compute_elo(
    events: List[Dict[str, Any]],
    trust_map: Optional[Dict[str, float]] = None,
    server_filter: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Deterministic ors-elo/1.0 rating engine.
    - Ordered by (timestamp_utc ASC, event_id ASC)
    - Initial ELO: 1500
    - Grid-normalized K_eff = (32.0 / max(1, N - 1)) * race_weight * trust_weight
    - Zero punitive inactivity decay (tracks last_race_utc)
    - Returns both overall drivers leaderboard and per-class ratings
    """
    ordered = sorted(events, key=lambda e: (str(e.get("timestamp_utc", "")), str(e.get("event_id", ""))))
    drivers: Dict[str, Dict[str, Any]] = {}
    class_elos: Dict[Tuple[str, str], int] = {}

    for ev in ordered:
        srv_name = str(ev.get("server_name", ""))
        srv_pub = str(ev.get("server_pubkey") or "").lower()
        if server_filter is not None and server_filter not in (srv_name, srv_pub):
            continue

        race_weight = float(ev.get("race_weight", 1.0))
        if race_weight <= 0.0:
            continue

        if server_filter is not None:
            trust_weight = 1.0
        elif trust_map:
            trust_weight = trust_map.get(srv_pub, trust_map.get(srv_name, 1.0))
        else:
            trust_weight = 1.0

        if trust_weight <= 0.0:
            continue

        results = ev.get("results") or []
        if not results:
            continue

        # Ensure all drivers exist and update stats
        ts = str(ev.get("timestamp_utc", ""))
        for res in results:
            uname = str(res.get("uname", "")).strip()
            if not uname:
                continue
            if uname not in drivers:
                drivers[uname] = {
                    "uname": uname,
                    "elo": 1500,
                    "wins": 0,
                    "races": 0,
                    "last_race_utc": ts,
                    "country": None,
                    "team": None,
                }
            c_raw = res.get("country")
            if isinstance(c_raw, str) and len(c_raw.strip()) == 2 and c_raw.strip().isalpha():
                drivers[uname]["country"] = c_raw.strip().upper()
            t_raw = res.get("team")
            if isinstance(t_raw, str) and t_raw.strip():
                drivers[uname]["team"] = t_raw.strip()
            drivers[uname]["races"] += 1
            if int(res.get("position", 999)) == 1 and len(results) >= 2:
                drivers[uname]["wins"] += 1
            if ts > drivers[uname]["last_race_utc"]:
                drivers[uname]["last_race_utc"] = ts

        # Group results by class/car for fair multi-class pairwise updates
        by_class: Dict[str, List[Dict[str, Any]]] = {}
        for res in results:
            uname = str(res.get("uname", "")).strip()
            if not uname:
                continue
            cls = str(res.get("class") or res.get("car") or "OPEN")
            by_class.setdefault(cls, []).append(res)

        for cls, group in by_class.items():
            n = len(group)
            if n < 2:
                continue
            k_eff = (32.0 / max(1, n - 1)) * race_weight * trust_weight
            deltas = {str(r["uname"]): 0.0 for r in group}
            class_deltas = {str(r["uname"]): 0.0 for r in group}

            for i in range(n):
                for j in range(i + 1, n):
                    u1 = str(group[i]["uname"])
                    u2 = str(group[j]["uname"])
                    p1 = int(group[i].get("position", i + 1))
                    p2 = int(group[j].get("position", j + 1))

                    if p1 < p2:
                        s1, s2 = 1.0, 0.0
                    elif p1 > p2:
                        s1, s2 = 0.0, 1.0
                    else:
                        s1, s2 = 0.5, 0.5

                    r1 = drivers[u1]["elo"]
                    r2 = drivers[u2]["elo"]
                    e1 = 1.0 / (1.0 + 10.0 ** ((r2 - r1) / 400.0))
                    e2 = 1.0 - e1
                    deltas[u1] += k_eff * (s1 - e1)
                    deltas[u2] += k_eff * (s2 - e2)

                    c1 = class_elos.get((u1, cls), 1500)
                    c2 = class_elos.get((u2, cls), 1500)
                    ce1 = 1.0 / (1.0 + 10.0 ** ((c2 - c1) / 400.0))
                    ce2 = 1.0 - ce1
                    class_deltas[u1] += k_eff * (s1 - ce1)
                    class_deltas[u2] += k_eff * (s2 - ce2)

            for uname, d in deltas.items():
                drivers[uname]["elo"] += round(d)
                class_elos[(uname, cls)] = class_elos.get((uname, cls), 1500) + round(class_deltas[uname])

    ranked = sorted(drivers.values(), key=lambda x: (-x["elo"], -x["wins"], x["uname"].lower()))

    # Deterministic Team & Nation standings
    team_agg: Dict[str, Dict[str, Any]] = {}
    nation_agg: Dict[str, Dict[str, Any]] = {}
    for d in ranked:
        if d["team"]:
            t = team_agg.setdefault(d["team"], {"name": d["team"], "total_elo": 0, "total_wins": 0, "total_races": 0, "drivers": 0})
            t["total_elo"] += d["elo"]
            t["total_wins"] += d["wins"]
            t["total_races"] += d["races"]
            t["drivers"] += 1
        if d["country"]:
            n = nation_agg.setdefault(d["country"], {"country": d["country"], "total_elo": 0, "total_wins": 0, "total_races": 0, "drivers": 0})
            n["total_elo"] += d["elo"]
            n["total_wins"] += d["wins"]
            n["total_races"] += d["races"]
            n["drivers"] += 1

    teams = [
        {
            "name": t["name"],
            "avg_elo": round(t["total_elo"] / t["drivers"], 1),
            "total_wins": t["total_wins"],
            "total_races": t["total_races"],
            "drivers": t["drivers"],
        }
        for t in team_agg.values()
    ]
    teams.sort(key=lambda x: (-x["avg_elo"], -x["total_wins"], -x["drivers"], x["name"].lower()))

    nations = [
        {
            "country": n["country"],
            "avg_elo": round(n["total_elo"] / n["drivers"], 1),
            "total_wins": n["total_wins"],
            "total_races": n["total_races"],
            "drivers": n["drivers"],
        }
        for n in nation_agg.values()
    ]
    nations.sort(key=lambda x: (-x["avg_elo"], -x["total_wins"], -x["drivers"], x["country"]))

    return {
        "engine": RATING_ENGINE,
        "scope": server_filter or "global",
        "drivers": ranked,
        "teams": teams,
        "nations": nations,
        "class_elos": {f"{u}:{c}": val for (u, c), val in sorted(class_elos.items())},
    }


def pull_zinc_races(
    zinc_api_base: str,
    priv: Ed25519PrivateKey,
    pub_hex: str,
    limit_pages: int = 2,
) -> List[Dict[str, Any]]:
    """
    Optional opt-in read-only adapter for ZINC (https://lfspla.net/api/v1/zinc).
    Fetches confirmed ZINC races, skips Suspended/fun combos, and converts them
    into signed RaceEvent v1 records. Only invoked when --zinc-api is passed.
    """
    base = zinc_api_base.rstrip("/")
    combos_resp = http_get_json(f"{base}/combos")
    suspended_combos = set()
    for c in combos_resp.get("data", combos_resp if isinstance(combos_resp, list) else []):
        if isinstance(c, dict):
            mode = str(c.get("safety_mode", "")).lower()
            if mode == "suspended":
                suspended_combos.add(c.get("id"))

    events: List[Dict[str, Any]] = []
    prev_id = "GENESIS"
    for page in range(1, limit_pages + 1):
        races_resp = http_get_json(f"{base}/races?page={page}&per_page=25")
        race_items = races_resp.get("data", races_resp if isinstance(races_resp, list) else [])
        if not race_items:
            break
        for summary in race_items:
            rid = summary.get("id")
            if rid is None:
                continue
            detail = http_get_json(f"{base}/races/{rid}")
            race = detail.get("data", detail)
            if race.get("combo_id") in suspended_combos:
                continue
            raw_results = race.get("results") or []
            norm_results = []
            for idx, r in enumerate(raw_results, 1):
                uname = r.get("lfs_username") or r.get("username") or r.get("driver")
                if not uname:
                    continue
                norm_results.append(
                    {
                        "uname": str(uname),
                        "car": str(r.get("vehicle") or r.get("car") or "UNK"),
                        "class": str(r.get("class") or r.get("vehicle") or "ZINC"),
                        "start_pos": int(r.get("start_position") or r.get("grid_position") or idx),
                        "position": int(r.get("finish_position") or r.get("position") or idx),
                        "total_time_ms": int(r.get("total_time_ms") or 0),
                        "best_lap_ms": int(r.get("best_lap_ms") or 0),
                        "laps": int(r.get("laps") or 0),
                        "dnf": bool(r.get("dnf", False)),
                        "country": r.get("country"),
                        "team": r.get("team") or r.get("team_name"),
                    }
                )
            if len(norm_results) < 2:
                continue
            ev = sign_event(
                {
                    "prev_event_id": prev_id,
                    "timestamp_utc": str(race.get("finished_at") or race.get("started_at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
                    "server_name": "lfspla.net ZINC",
                    "track": str(race.get("track") or "ZINC"),
                    "event_type": "standard",
                    "race_weight": 1.0,
                    "results": norm_results,
                },
                priv,
                pub_hex,
            )
            prev_id = ev["event_id"]
            events.append(ev)
    return events


def run_self_test() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        id_a = os.path.join(tmp, "srv_a.json")
        id_b = os.path.join(tmp, "srv_b.json")
        db_path = os.path.join(tmp, "test_ledger.db")

        priv_a, pub_a = load_or_create_identity(id_a)
        priv_b, pub_b = load_or_create_identity(id_b)

        ev1 = sign_event(
            {
                "prev_event_id": "GENESIS",
                "timestamp_utc": "2026-12-12T12:00:00Z",
                "server_name": "Server A",
                "track": "BL1",
                "event_type": "standard",
                "race_weight": 1.0,
                "results": [
                    {"uname": "alice", "car": "XFG", "class": "TBO", "start_pos": 2, "position": 1, "total_time_ms": 300000, "best_lap_ms": 75000, "laps": 4, "dnf": False, "country": "ES", "team": "Alpha"},
                    {"uname": "bob", "car": "XRG", "class": "TBO", "start_pos": 1, "position": 2, "total_time_ms": 302000, "best_lap_ms": 75500, "laps": 4, "dnf": False, "country": "GB", "team": "Beta"},
                ],
            },
            priv_a,
            pub_a,
        )
        ev2 = sign_event(
            {
                "prev_event_id": "GENESIS",
                "timestamp_utc": "2026-12-12T13:00:00Z",
                "server_name": "Server B",
                "track": "AS5",
                "event_type": "league",
                "race_weight": 1.5,
                "results": [
                    {"uname": "bob", "car": "FXO", "class": "TBO", "start_pos": 1, "position": 1, "total_time_ms": 600000, "best_lap_ms": 90000, "laps": 6, "dnf": False, "country": "GB", "team": "Beta"},
                    {"uname": "carol", "car": "RB4", "class": "TBO", "start_pos": 2, "position": 2, "total_time_ms": 605000, "best_lap_ms": 91000, "laps": 6, "dnf": False, "country": "ES", "team": "Alpha"},
                ],
            },
            priv_b,
            pub_b,
        )

        # Verify valid signatures
        assert verify_event_signature(ev1) is True
        assert verify_event_signature(ev2) is True

        # Reject tampered event
        tampered = dict(ev1)
        tampered["track"] = "FE1"
        assert verify_event_signature(tampered) is False

        # Unsigned event must be rejected by default (strict Ed25519), accepted only when opted in
        unsigned_body = {k: v for k, v in ev1.items() if k not in ("server_pubkey", "signature", "event_id")}
        unsigned_ev = dict(unsigned_body, event_id=compute_event_id(unsigned_body))
        assert verify_event_signature(unsigned_ev) is None

        conn = init_db(db_path)
        assert store_event(conn, ev1, "self-test") is True
        assert store_event(conn, ev2, "self-test") is True
        assert store_event(conn, tampered, "self-test") is False
        assert store_event(conn, unsigned_ev, "self-test") is False
        assert store_event(conn, ev2, "self-test", allowed_pubkeys={pub_a}) is False
        unsigned_legacy_db = init_db(os.path.join(tmp, "legacy_test.db"))
        assert store_event(unsigned_legacy_db, unsigned_ev, "self-test", require_signature=False) is True
        unsigned_legacy_db.close()

        events = load_events(conn)
        assert len(events) == 2

        global_res = compute_elo(events)
        srv_a_res = compute_elo(events, server_filter="Server A")
        srv_b_res = compute_elo(events, server_filter="Server B")

        g_map = {d["uname"]: d["elo"] for d in global_res["drivers"]}
        a_map = {d["uname"]: d["elo"] for d in srv_a_res["drivers"]}
        b_map = {d["uname"]: d["elo"] for d in srv_b_res["drivers"]}

        assert g_map["alice"] == 1516 and g_map["bob"] == 1509 and g_map["carol"] == 1475
        assert a_map == {"alice": 1516, "bob": 1484}
        assert b_map == {"bob": 1524, "carol": 1476}
        assert global_res["teams"][0]["name"] == "Beta" and global_res["teams"][0]["avg_elo"] == 1509.0
        assert global_res["nations"][0]["country"] == "GB" and global_res["nations"][0]["avg_elo"] == 1509.0

        # Extended Automated Trust & Anti-Sybil Tests
        def make_ev(srv_name, day_idx, minute_offset, drivers_pair):
            ts = f"2026-{(day_idx // 28) + 1:02d}-{(day_idx % 28) + 1:02d}T{minute_offset // 60:02d}:{minute_offset % 60:02d}:00Z"
            return {
                "event_id": f"{srv_name}-{day_idx}-{minute_offset}",
                "timestamp_utc": ts,
                "server_name": srv_name,
                "track": "BL1",
                "race_weight": 1.0,
                "results": [
                    {"uname": drivers_pair[0], "car": "XFG", "class": "TBO", "position": 1},
                    {"uname": drivers_pair[1], "car": "XFG", "class": "TBO", "position": 2},
                ],
            }

        # Test 1: Legitimate server progression (15/10/7 -> Verified 1, 50/25/30 -> Trusted 2)
        legit_15 = [make_ev("LegitSrv", i % 7, i * 15, (f"d{i % 10}", f"d{(i + 1) % 10}")) for i in range(15)]
        t_v = evaluate_server_trust(legit_15)["legitsrv"]
        assert t_v["trust_level"] == 1 and t_v["valid_races"] == 15 and t_v["unique_drivers"] == 10 and t_v["active_days"] == 7

        legit_50 = [make_ev("LegitSrv", i, (i % 5) * 15, (f"u{i % 25}", f"u{(i + 1) % 25}")) for i in range(50)]
        t_t = evaluate_server_trust(legit_50)["legitsrv"]
        assert t_t["trust_level"] == 2 and t_t["valid_races"] == 50 and t_t["unique_drivers"] == 25 and t_t["active_days"] == 50

        # Test 2: Sybil / 2-friend farming server (50 races across 35 days with only 2 unique drivers -> stays Probation 0)
        sybil_evs = [make_ev("SybilSrv", i, 10, ("friend1", "friend2")) for i in range(50)]
        assert evaluate_server_trust(sybil_evs)["sybilsrv"]["trust_level"] == 0

        # Test 3: Flooded server (10 races 10s apart -> auto-demoted to Probation 0)
        flood_evs = [
            {
                "event_id": f"flood-{i}",
                "timestamp_utc": f"2026-05-01T12:00:{i * 10:02d}Z" if i < 6 else f"2026-05-01T12:01:{(i - 6) * 10:02d}Z",
                "server_name": "FloodSrv",
                "track": "AS5",
                "race_weight": 1.0,
                "results": [{"uname": f"f{i}", "position": 1}, {"uname": f"f{i+20}", "position": 2}],
            }
            for i in range(10)
        ]
        t_f = evaluate_server_trust(flood_evs)["floodsrv"]
        assert t_f["trust_level"] == 0 and t_f["anomalies"] == 8

        # Test 4: Determinism check (shuffled order gives identical trust and ELO)
        reversed_50 = list(reversed(legit_50))
        assert evaluate_server_trust(legit_50) == evaluate_server_trust(reversed_50)
        assert compute_elo(legit_50)["drivers"] == compute_elo(reversed_50)["drivers"]

        # Test 5: Signed attestation bundle verification (valid vs tampered)
        att_payload = {"spec": SPEC_VERSION, "issuer_pubkey": pub_a, "validators": [{"id": 1}], "servers": [{"id": 7}]}
        raw_att = canonical_json(att_payload)
        bundle = {
            "issuer_pubkey": pub_a,
            "payload_sha256": hashlib.sha256(raw_att).hexdigest(),
            "signature": priv_a.sign(raw_att).hex(),
            "payload": att_payload,
        }
        assert verify_signed_attestation_bundle(bundle) is True
        tampered_bundle = dict(bundle, payload={"spec": SPEC_VERSION, "validators": [], "servers": []})
        assert verify_signed_attestation_bundle(tampered_bundle) is False

        # Test 6: Security bounds + SSRF redirect checks
        bad_weight_ev = sign_event(
            {
                "prev_event_id": "GENESIS",
                "timestamp_utc": "2026-12-12T14:00:00Z",
                "server_name": "SecSrv",
                "track": "BL1",
                "event_type": "standard",
                "race_weight": 999.0,
                "results": [{"uname": "alice", "car": "XFG", "position": 1}, {"uname": "bob", "car": "XFG", "position": 2}],
            },
            priv_a,
            pub_a,
        )
        assert store_event(conn, bad_weight_ev, "sec-test") is False

        future_ev = sign_event(
            {
                "prev_event_id": "GENESIS",
                "timestamp_utc": "2099-01-01T00:00:00Z",
                "server_name": "SecSrv",
                "track": "BL1",
                "event_type": "standard",
                "race_weight": 1.0,
                "results": [{"uname": "alice", "car": "XFG", "position": 1}, {"uname": "bob", "car": "XFG", "position": 2}],
            },
            priv_a,
            pub_a,
        )
        assert store_event(conn, future_ev, "sec-test") is False

        dup_driver_ev = sign_event(
            {
                "prev_event_id": "GENESIS",
                "timestamp_utc": "2026-12-12T14:10:00Z",
                "server_name": "SecSrv",
                "track": "BL1",
                "event_type": "standard",
                "race_weight": 1.0,
                "results": [{"uname": "alice", "car": "XFG", "position": 1}, {"uname": "ALICE", "car": "XFG", "position": 2}],
            },
            priv_a,
            pub_a,
        )
        assert store_event(conn, dup_driver_ev, "sec-test") is False

        huge_grid_ev = sign_event(
            {
                "prev_event_id": "GENESIS",
                "timestamp_utc": "2026-12-12T14:20:00Z",
                "server_name": "SecSrv",
                "track": "BL1",
                "event_type": "standard",
                "race_weight": 1.0,
                "results": [{"uname": f"drv{i}", "car": "XFG", "position": i + 1} for i in range(85)],
            },
            priv_a,
            pub_a,
        )
        assert store_event(conn, huge_grid_ev, "sec-test") is False

        assert is_public_http_url("http://127.0.0.1/x") is False
        assert is_public_http_url("http://[::ffff:127.0.0.1]/x") is False
        assert is_public_http_url("http://169.254.169.254/latest/meta-data") is False
        assert is_public_http_url("http://lfsrank.com", require_https=True) is False

        redir_handler = SafeRedirectHandler(require_https=True)
        dummy_req = urllib.request.Request("https://example.org/feed")
        for unsafe_target in (
            "http://127.0.0.1/admin",
            "http://169.254.169.254/latest/meta-data",
            "http://lfsrank.com/downgrade",
        ):
            blocked = False
            try:
                redir_handler.redirect_request(dummy_req, None, 302, "Found", {}, unsafe_target)
            except urllib.error.HTTPError:
                blocked = True
            assert blocked is True

        conn.close()
        print("SELF-TEST PASSED (ELO + 6 Automated Trust/Anti-Sybil/Signature/Security Checks):", {"global": g_map, "server_a": a_map, "server_b": b_map})


def serve_node(
    db_path: str,
    identity_path: str,
    port: int,
    peers: List[str],
    feeds: Optional[List[str]] = None,
    require_signature: bool = True,
) -> None:
    try:
        from aiohttp import web
        import asyncio
    except ImportError:
        print("ERROR: aiohttp is required for --serve mode (pip install aiohttp cryptography)", file=sys.stderr)
        sys.exit(1)

    priv, pub_hex = load_or_create_identity(identity_path)
    conn = init_db(db_path)

    async def handle_info(_request):
        cur = conn.cursor()
        ev_cnt = cur.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        att_cnt = cur.execute("SELECT COUNT(*) FROM attestations").fetchone()[0]
        return web.json_response(
            {
                "spec": SPEC_VERSION,
                "node": {"public_key": pub_hex, "status": "online"},
                "counts": {"events": ev_cnt, "attestations": att_cnt},
                "rating_engines": [RATING_ENGINE, "per-server"],
                "peers": peers,
            }
        )

    async def handle_events(request):
        after_id = int(request.query.get("after_id", 0))
        limit = max(1, min(200, int(request.query.get("limit", 50))))
        cur = conn.cursor()
        rows = cur.execute(
            """
            SELECT seq_id, event_id, prev_event_id, timestamp_utc, server_id,
                   server_name, server_pubkey, track, event_type, race_weight,
                   results_json, signature
            FROM events
            WHERE seq_id > ?
            ORDER BY seq_id ASC
            LIMIT ?
            """,
            (after_id, limit),
        ).fetchall()
        events = []
        next_id = after_id
        for r in rows:
            next_id = int(r["seq_id"])
            events.append(
                {
                    "spec": SPEC_VERSION,
                    "seq_id": next_id,
                    "event_id": r["event_id"],
                    "prev_event_id": r["prev_event_id"],
                    "timestamp_utc": r["timestamp_utc"],
                    "server_id": r["server_id"],
                    "server_name": r["server_name"],
                    "server_pubkey": r["server_pubkey"],
                    "track": r["track"],
                    "event_type": r["event_type"],
                    "race_weight": r["race_weight"],
                    "results": json.loads(r["results_json"]),
                    "signature": r["signature"],
                }
            )
        return web.json_response(
            {"spec": SPEC_VERSION, "after_id": after_id, "next_after_id": next_id, "has_more": len(events) == limit, "events": events}
        )

    async def handle_attestations(_request):
        rows = conn.execute("SELECT * FROM attestations ORDER BY kind, trust_level DESC, entity_id ASC").fetchall()
        return web.json_response({"spec": SPEC_VERSION, "attestations": [dict(r) for r in rows]})

    async def handle_global_ratings(_request):
        return web.json_response(compute_elo(load_events(conn), trust_map=load_trust_map(conn)))

    async def handle_server_ratings(request):
        srv = request.match_info["server"]
        return web.json_response(compute_elo(load_events(conn), server_filter=srv))

    async def handle_team_ratings(_request):
        res = compute_elo(load_events(conn), trust_map=load_trust_map(conn))
        return web.json_response({"engine": RATING_ENGINE, "teams": res["teams"]})

    async def handle_nation_ratings(_request):
        res = compute_elo(load_events(conn), trust_map=load_trust_map(conn))
        return web.json_response({"engine": RATING_ENGINE, "nations": res["nations"]})

    async def handle_computed_trust(_request):
        return web.json_response({"spec": SPEC_VERSION, "servers": evaluate_server_trust(load_events(conn))})

    async def sync_loop(_app):
        while True:
            for p in peers:
                try:
                    stats = sync_from_peer(conn, p, require_signature=require_signature)
                    logging.info("Synced peer %s: %s", p, stats)
                except Exception as exc:
                    logging.warning("Sync error for peer %s: %s", p, exc)
            for fd in (feeds or []):
                try:
                    stats = sync_from_feed(conn, fd, require_signature=require_signature)
                    logging.info("Synced feed %s: %s", fd, stats)
                except Exception as exc:
                    logging.warning("Sync error for feed %s: %s", fd, exc)
            await asyncio.sleep(60)

    async def on_startup(app):
        app["sync_task"] = asyncio.create_task(sync_loop(app))

    async def on_cleanup(app):
        app["sync_task"].cancel()
        conn.close()

    app = web.Application()
    app.router.add_get("/api/v1/federation/info", handle_info)
    app.router.add_get("/api/v1/federation/events", handle_events)
    app.router.add_get("/api/v1/federation/attestations", handle_attestations)
    app.router.add_get("/api/v1/ratings/global", handle_global_ratings)
    app.router.add_get("/api/v1/ratings/server/{server}", handle_server_ratings)
    app.router.add_get("/api/v1/ratings/teams", handle_team_ratings)
    app.router.add_get("/api/v1/ratings/nations", handle_nation_ratings)
    app.router.add_get("/api/v1/trust/computed", handle_computed_trust)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)

    logging.info("Starting Validator v1 (%s) on 0.0.0.0:%d", pub_hex[:16], port)
    web.run_app(app, host="0.0.0.0", port=port)


def main():
    parser = argparse.ArgumentParser(description="LFS-ORS v1 Federated Validator Node")
    parser.add_argument("--self-test", action="store_true", help="Run Ed25519 + deterministic ELO self-test")
    parser.add_argument("--sync-once", action="store_true", help="Sync from peers once and compute Global + Per-Server ELO")
    parser.add_argument("--serve", action="store_true", help="Run HTTP federation & rating server")
    parser.add_argument("--port", type=int, default=8081, help="HTTP port for --serve")
    parser.add_argument("--peers", nargs="*", default=None, help="Federation peer base URLs")
    parser.add_argument("--feeds", nargs="*", default=None, help="Self-signed publisher domains/URLs exposing /.well-known/lfs-ors.json")
    parser.add_argument("--allow-unsigned-legacy", action="store_true", help="Allow historical unsigned events without Ed25519 signature (disabled by default)")
    parser.add_argument("--db", default="federated_ledger.db", help="SQLite ledger file path")
    parser.add_argument("--identity", default="validator_identity.json", help="Ed25519 validator identity file")
    parser.add_argument("--zinc-api", default=None, help="Optional ZINC base API URL (e.g. https://lfspla.net/api/v1/zinc)")
    args = parser.parse_args()

    require_signature = not args.allow_unsigned_legacy
    feeds = list(args.feeds or [])
    peers = list(args.peers) if args.peers is not None else ([] if feeds else ["https://lfsrank.com"])

    if args.self_test:
        run_self_test()
        return

    if args.sync_once:
        priv, pub_hex = load_or_create_identity(args.identity)
        conn = init_db(args.db)
        for p in peers:
            stats = sync_from_peer(conn, p, require_signature=require_signature)
            print(f"Synced peer {p}: {stats}")
        for fd in feeds:
            stats = sync_from_feed(conn, fd, require_signature=require_signature)
            print(f"Synced feed {fd}: {stats}")

        if args.zinc_api:
            zinc_events = pull_zinc_races(args.zinc_api, priv, pub_hex)
            added = sum(1 for ev in zinc_events if store_event(conn, ev, args.zinc_api, require_signature=require_signature))
            print(f"Pulled {len(zinc_events)} ZINC races ({added} new)")

        events = load_events(conn)
        tmap = load_trust_map(conn)
        global_elo = compute_elo(events, trust_map=tmap)
        servers = sorted({e["server_name"] for e in events})
        per_server = {s: compute_elo(events, server_filter=s)["drivers"][:5] for s in servers}

        print(f"Total events in local ledger: {len(events)}")
        print("Global Top 5 (ors-elo/1.0):", json.dumps(global_elo["drivers"][:5], indent=2))
        print("Teams Top 5:", json.dumps(global_elo["teams"][:5], indent=2))
        print("Nations Top 5:", json.dumps(global_elo["nations"][:5], indent=2))
        print("Per-Server Top 5:", json.dumps(per_server, indent=2))
        conn.close()
        return

    if args.serve:
        serve_node(args.db, args.identity, args.port, peers, feeds=feeds, require_signature=require_signature)
        return

    parser.print_help()


if __name__ == "__main__":
    main()
