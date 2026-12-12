# LFS Open Ranking System — Reference Specification (`lfs-ors/1.0`)

**Status:** Draft v1.0 (Stable Wire & Rating Contract)  
**Interactive OpenAPI Docs:** `https://lfsrank.com/api/docs`  
**OpenAPI 3.1 Schema:** `https://lfsrank.com/api/openapi.json`

---

## 1. Design Principles (Two-Layer Decentralized Model)

LFS Open Ranking System separates **neutral race history** from **rating formulas** so that any Live for Speed (LFS) community can participate without giving up control of its InSim, rules, or local ranking system:

1. **Layer 1 — Decentralized Event Ledger (`RaceEvent v1`)**
   - Participating servers (or their validators) publish immutable, Ed25519-signed `RaceEvent v1` JSON records.
   - Server-owned **Validator Nodes** replicate events peer-to-peer over HTTP (`GET /api/v1/federation/*`) and store a full, locally verifiable copy (SQLite, MySQL, or PostgreSQL).
   - There is **no central database lock-in** and **no cryptocurrency/mining/PoW**: if any single portal goes offline, every validator retains the complete verifiable history.

2. **Layer 2 — Rating Engines (Per-Server Freedom + Global Standard)**
   - **Per-Server Rating (100% Free):** Every community keeps full freedom over its own rules and local ranking (e.g., Safety Rating + Points, league standings, custom K-factor, or a server-scoped ELO computed over its own events).
   - **Global Standard ELO (`ors-elo/1.0`):** A pure, deterministic function over all verified `RaceEvent v1` records from trusted servers. Because it is deterministic, any validator in any language computes the **exact same Global ELO** (overall and per car class), and future rating versions (e.g. Glicko-2) can be replayed cleanly from the same signed event log.

---

## 2. Canonical `RaceEvent v1` Schema & Signing

```json
{
  "spec": "lfs-ors/1.0",
  "event_id": "<64-hex sha256 of canonical payload>",
  "prev_event_id": "<previous event_id from this server or GENESIS>",
  "timestamp_utc": "2026-12-12T17:30:00Z",
  "server_pubkey": "<64-hex raw Ed25519 public key>",
  "server_name": "My LFS Server",
  "track": "BL1",
  "event_type": "standard",
  "race_weight": 1.0,
  "results": [
    {
      "uname": "driver1",
      "car": "XFG",
      "class": "TBO",
      "start_pos": 2,
      "position": 1,
      "total_time_ms": 412340,
      "best_lap_ms": 81205,
      "laps": 5,
      "dnf": false,
      "country": "ES",
      "team": "Team Name"
    }
  ],
  "signature": "<128-hex detached Ed25519 signature>"
}
```

### Field Notes
- **Algorithms:** Ed25519 (32-byte private seed -> 64-hex raw public key; 64-byte detached signature -> 128-hex string) and SHA-256.
- **Canonical signing target:** UTF-8 JSON with sorted keys and compact separators (`json.dumps(payload, sort_keys=True, separators=(',', ':'))`) excluding `"signature"` and `"event_id"` when computing `event_id = sha256(canonical_bytes)`. When posting directly to `/api/api_ingest.php`, `X-Signature` signs the exact raw HTTP request body bytes.
- **`event_type` & `race_weight`:**
  - `"unranked"` (`0.0`): Recorded in history/PBs without changing Global ELO (ideal for fun/novelty combos).
  - `"sprint"` (`0.5`): Short casual/pick-up sprints.
  - `"standard"` (`1.0`): Normal ranked races (default).
  - `"league"` (`1.5`): Scheduled championship/endurance events.
- **DNF convention:** `dnf: true` or `total_time_ms: 0` represents a Did Not Finish.
- **Optional driver metadata:** `country` (2-letter ISO-3166-1 alpha-2 code, e.g. `"ES"`) and `team` (team name/tag) are completely optional (`null` or omitted if a server does not track them). When present, validators automatically aggregate **Global Team** and **Global Nation** standings from the same `RaceEvent v1` feed.

---

## 3. Flexible Ingestion Modes (Zero-Friction Onboarding)

Servers can join the network in whichever way fits their stack:

1. **Pull Adapter (Zero Code on Server Side):**
   - For communities that already expose a public REST API (such as ZINC's `/api/v1/zinc/races`), a validator periodically fetches confirmed races, filters out excluded/unranked combos, normalizes them into `RaceEvent v1`, and signs/replicates them with the community's permission.
2. **Push HTTP (`POST /api/api_ingest.php`):**
   - Custom InSim backends (Python, C#, TypeScript, Go, PHP) keep their private key locally, redeem an invite token once (`redeem_server_token`), and push signed JSON results (`process_race_results`).
3. **Optional Reference Bot (`bot-client/`):**
   - Turnkey Python InSim daemon for server owners who want out-of-the-box race/voting/stats automation.

---

## 4. Federation HTTP Endpoints (Symmetric Across All Validators)

Every validator exposes read-only JSON endpoints under `/api/v1/federation/`:

| Method | Path | Purpose |
| :--- | :--- | :--- |
| `GET` | `/api/v1/federation/info` | Validator identity, Ed25519 public key, `endpoint_url`, trust tier, event/server/validator counts, supported rating engines (`ors-elo/1.0`, `per-server`). |
| `GET` | `/api/v1/federation/events?after_id=0&limit=50` | Paginated `RaceEvent v1` feed ordered by `seq_id ASC` (`limit` 1..200, optional `server_id` filter). |
| `GET` | `/api/v1/federation/attestations` | Public validator & server trust metadata (`trust_level`, `trust_score`, `trust_weight`, `public_key`, `endpoint_url`, `domain_verified`, `show_on_hub`, plus optional Ed25519 `signed_bundle`). Never exposes private keys, IPs, or API secrets. |

---

## 5. Web of Trust & Automatic Deterministic Trust Progression

- **Server-Owner Gate:** Only registered LFS server owners may operate a Validator Node (linked to at least one owned server). No host renaming or static IP addresses are required.
- **Bidirectional Peer Sync (`endpoint_url`):** Registered validators may publish an optional HTTPS `endpoint_url` so the Genesis node and peer validators both pull `/api/v1/federation/events` every 60 seconds with SSRF protection and Ed25519 verification.
- **Deterministic Trust Rules (Computed Identically by Every Validator):**
  - **Level 0 — `Probation`** (`trust_weight = 0.25`): Instant entry upon registering a server public key. Auto-demoted back to Level 0 if race anomaly/flood ratio exceeds `25%` (`>= 4` races, races `< 60s` apart or `< 2` drivers).
  - **Level 1 — `Verified`** (`trust_weight = 0.75`): Reached automatically when a server accumulates `>= 15` valid signed races, `>= 10` distinct drivers, and `>= 7` active UTC days (`<= 15%` anomalies), **or** verifies domain ownership via `https://<domain>/.well-known/lfs-ors.json` (`{"public_key": "<64-hex>"}`).
  - **Level 2 — `Trusted`** (`trust_weight = 1.00`): Reached automatically at `>= 50` valid signed races, `>= 25` distinct drivers, and `>= 30` active UTC days (`<= 10%` anomalies).
  - **Level 3 — `Official / Founding`** (`trust_weight = 1.00`): Bootstrap genesis anchor (`lfsrank.com`, publishing Ed25519 `signed_bundle` attestations) and founding independent validators.
- **Hub Opt-Out (`show_on_hub`):** Any server may keep full federation participation while setting `show_on_hub = false` to omit its results from third-party hub portals like `lfsrank.com`.
- **Optional PubStat Shadow Audit:** Operators may supply an LFSWorld `LFS_PUBSTAT_IDK` key to cross-check live `hosts` snapshots against recent events in shadow mode without renaming hosts or storing IPs.

---

## 6. Deterministic Rating Engine (`ors-elo/1.0` & Per-Server ELO)

Any compliant validator calculates identical ratings by executing these exact steps:

1. **Ordering:** Sort eligible events strictly by `(timestamp_utc ASC, event_id ASC)`.
2. **Scope:**
   - **Global ELO:** Include all verified events where `race_weight > 0` and server `trust_weight > 0`.
   - **Per-Server ELO:** Run the exact same function filtered to one `server_name` / `server_pubkey` (with `trust_weight = 1.0` locally).
   - **Per-Class ELO:** Filter results within each race by `car` / `class`.
3. **Initial Rating:** Every driver starts at `1500`.
4. **Pairwise Grid-Normalized Update (per race with `N >= 2` drivers in the same class):**
   - Effective K-factor:
     $$K_{\text{eff}} = \frac{32.0}{\max(1, N - 1)} \times \text{race\_weight} \times \text{trust\_weight}$$
   - For each pair $(i, j)$ with $i < j$ in the same class and pre-race ratings $R_i, R_j$:
     - Expected score: $E_i = \frac{1}{1 + 10^{(R_j - R_i)/400}}$, $E_j = 1 - E_i$
     - Actual score $S_i$: `1.0` if `position_i < position_j`, `0.0` if `position_i > position_j`, `0.5` on tie.
     - Accumulate $\Delta_i \mathrel{+}= K_{\text{eff}} (S_i - E_i)$ and $\Delta_j \mathrel{+}= K_{\text{eff}} (S_j - E_j)$.
   - Apply per race using Python's IEEE-754 round-half-to-even `round(delta)` (or integer rounding of `R_i + delta_i` at the end of each race).
5. **No Punitive Inactivity Decay:** Inactive drivers never lose ELO points; portals store `last_race_utc` so leaderboards can optionally filter by recent activity (e.g. active within 30/90 days).

### Team & Nation Standings
- Each driver's latest non-empty `country` (uppercase ISO-2) and `team` seen in `RaceEvent v1` entries determine their affiliation.
- **Global Team** and **Global Nation** tables group active drivers (with >= 1 race) and rank groups deterministically by `(avg_elo DESC, total_wins DESC, drivers DESC, name ASC)`.

---

## 7. 20-Line Python Quickstart (Local Keygen + Signed Push)

```python
import json, urllib.request
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization

priv = Ed25519PrivateKey.generate()  # Save priv.private_bytes_raw() locally!
pub_hex = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()

def post(payload, sign=False):
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if sign:
        headers.update({"X-API-KEY": pub_hex, "X-Signature": priv.sign(raw).hex()})
    req = urllib.request.Request("https://lfsrank.com/api/api_ingest.php", data=raw, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))

# 1. Bind local public key once using your SRV_ invite token from lfsrank.com/servers.php
print(post({"action": "redeem_server_token", "token": "SRV_YOUR_TOKEN", "new_key": pub_hex}))
# 2. Send Ed25519-signed requests (private key never leaves your server)
print(post({"action": "ping"}, sign=True))
```
