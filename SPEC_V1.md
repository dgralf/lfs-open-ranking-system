# LFS Open Ranking System — Reference Specification (`lfs-ors/1.0`)

**Status:** Draft v1.0 (Stable Wire & Rating Contract)  
**Interactive OpenAPI Docs:** `https://lfsrank.com/api/docs`  
**OpenAPI 3.1 Schema:** `https://lfsrank.com/api/openapi.json`

---

## 1. Design Principles (ATProto-Style Two-Layer Decentralized Model)

LFS Open Ranking System separates **neutral, self-signed race history** from **indexing and rating formulas**, so any Live for Speed (LFS) portal, league, or server community can participate without central lock-in or extra validator infrastructure:

1. **Layer 1 — Self-Signed Append-Only Feeds (`/.well-known/lfs-ors.json` + `RaceEvent v1`)**
   - Communities with their own domain publish a static discovery document at `https://<domain>/.well-known/lfs-ors.json` listing their Ed25519 public key(s) and `feed_url`.
   - They expose a single read-only, append-only HTTP JSON feed (`GET <feed_url>?after=<cursor>&limit=100`) returning Ed25519-signed `RaceEvent v1` records.
   - **No validator node to run or monitor**, no hub-issued registration tokens required, and no central database lock-in.
   - Single LFS game servers without their own web domain can optionally publish via `POST /api/api_ingest.php` or the reference bot/launcher to an indexer such as `lfsrank.com`, which signs and exposes them on its own feed.

2. **Layer 2 — Independent Portals & Rating Engines (`ors-elo/1.0`, Glicko-2, TrueSkill, Safety Rating, Custom)**
   - Any portal or community indexer (`lfsrank.com` or any third-party community portal) chooses which `/.well-known/lfs-ors.json` feeds to index, how to weight or filter them (e.g. broad global board vs. clean-racing/league-only feeds), and which rating system to compute on top.
   - **`ors-elo/1.0`** provides a pure, deterministic baseline over verified `RaceEvent v1` records so multiple portals running it agree on identical numbers.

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
- **Algorithms & Strict Verification:** Ed25519 (32-byte private seed -> 64-hex raw public key; 64-byte detached signature -> 128-hex string) and SHA-256. Federated feeds and compliant crawlers **require valid Ed25519 signatures by default** (`unsigned` or tampered events are rejected; legacy unsigned archival imports require explicit `--allow-unsigned-legacy` opt-in).
- **Canonical signing target:** UTF-8 JSON with sorted keys and compact separators (`json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False)`) excluding `"signature"`, `"event_id"`, and pagination `"seq_id"` when computing `event_id = sha256(canonical_bytes)`, and excluding `"signature"` and `"seq_id"` when computing `"signature"`.
- **`event_type` & `race_weight`:**
  - `"unranked"` (`0.0`): Recorded in history/PBs without changing Global ELO (ideal for fun/novelty combos).
  - `"sprint"` (`0.5`): Short casual/pick-up sprints.
  - `"standard"` (`1.0`): Normal ranked races (default).
  - `"league"` (`1.5`): Scheduled championship/endurance events.
- **DNF convention:** `dnf: true` or `total_time_ms: 0` represents a Did Not Finish.
- **Optional driver metadata:** `country` (2-letter ISO-3166-1 alpha-2 code, e.g. `"ES"`) and `team` (team name/tag) are completely optional (`null` or omitted if a server does not track them). When present, portals/indexers can aggregate **Global Team** and **Global Nation** standings from the same `RaceEvent v1` feed.

---

## 3. Minimal Publisher Contract (`/.well-known/lfs-ors.json` + Append-Only Feed)

A community with an existing website/database does **not** need to run a validator daemon or modify its InSim. It only exposes **two read-only HTTP JSON endpoints**:

1. **Domain Discovery (`GET https://<domain>/.well-known/lfs-ors.json`):**
   ```json
   {
     "spec": "lfs-ors/1.0",
     "name": "Example LFS Community",
     "public_key": "<64-hex Ed25519 public key>",
     "public_keys": ["<64-hex Ed25519 public key>"],
     "feed_url": "https://example.org/api/lfs-ors/events"
   }
   ```
   Publishing this under `/.well-known/lfs-ors.json` binds the Ed25519 signing key(s) directly to the domain via DNS + TLS. Indexers reject any event whose `server_pubkey` is not listed there.

2. **Append-Only Event Feed (`GET <feed_url>?after=<cursor>&limit=100`):**
   ```json
   {
     "spec": "lfs-ors/1.0",
     "next_cursor": "280",
     "has_more": false,
     "events": [ /* signed RaceEvent v1 objects */ ]
   }
   ```
   - `after` may be an integer ID, timestamp, or opaque string cursor; portals store `next_cursor` and poll incrementally.

### Other Participation Modes
- **Single Game Server without a Website (`POST /api/api_ingest.php`):** Standalone server admins can redeem an invite token once (`redeem_server_token`) or use the Windows Host Launcher / `bot-client/` so an indexer such as `lfsrank.com` hosts and signs their race history.
- **Optional Full Validator / Indexer (`validator-node/validator_v1.py`):** Only needed if an operator wants to crawl multiple feeds/peers into a local SQLite ledger and serve ratings independently.

---

## 4. Federation HTTP Endpoints (`lfsrank.com` Reference Feed & Optional Peers)

`lfsrank.com` and reference validator nodes expose read-only JSON discovery and feed endpoints:

| Method | Path | Purpose |
| :--- | :--- | :--- |
| `GET` | `/.well-known/lfs-ors.json` | Publisher identity, active Ed25519 `public_key` / `public_keys[]`, `feed_url`, `info_url`, `attestations_url`. |
| `GET` | `/api/v1/federation/events?after=<cursor>&limit=100` | Paginated append-only `RaceEvent v1` feed (also accepts `?after_id=0` and optional `server_id` filter; returns `next_cursor`, `next_after_id`, `has_more`, `events[]`). |
| `GET` | `/api/v1/federation/info` | Indexer identity, Ed25519 public key, counts, supported rating engines (`ors-elo/1.0`, `per-server`). |
| `GET` | `/api/v1/federation/attestations` | Optional public trust/domain metadata and Ed25519-signed `signed_bundle`. Never exposes private keys, IPs, or API secrets. |

Live reference discovery on `lfsrank.com`: [`https://lfsrank.com/.well-known/lfs-ors.json`](https://lfsrank.com/.well-known/lfs-ors.json).

---

## 5. Provenance, Domain Trust & Portal Choice

- **What Ed25519 Signatures Prove:** A valid signature proves **domain/publisher accountability** (that `example.org` signed that race payload), not cryptographic proof from inside the LFS game engine that a race occurred. Without engine-signed MPRs or an upstream master data stream, provenance rests on publisher reputation and portal curation.
- **Portal Curatorial Freedom:** Every indexing portal is free to choose which domain feeds to crawl, which filters to apply (e.g. minimum human drivers, flood spacing, allowed combos/tiers), and how to weight them in its own leaderboards.
- **Optional Reference Trust Progression (`lfsrank.com` Hub Policy):**
  - **Level 0 — `Probation`** (`trust_weight = 0.25`): Newly added unverified source, or auto-demoted if anomaly ratio exceeds `25%` (`>= 4` races, races `< 60s` apart or `< 2` drivers).
  - **Level 1 — `Verified`** (`trust_weight = 0.75`): Domain ownership verified via `/.well-known/lfs-ors.json`, or `>= 15` valid races, `>= 10` distinct drivers, and `>= 7` active UTC days (`<= 15%` anomalies).
  - **Level 2 — `Trusted`** (`trust_weight = 1.00`): Curated / established (`>= 50` valid signed races, `>= 25` distinct drivers, `>= 30` active UTC days, `<= 10%` anomalies).
  - **Level 3 — `Founding`** (`trust_weight = 1.00`): Bootstrap feed (`lfsrank.com`).
- **External Attestation Layer (PubStat / Future Master Stream):** Indexers may cross-check events against LFSWorld PubStat snapshots or a future official LFS master data stream as an independent verification layer without changing the `RaceEvent v1` feed format.
- **Hub Opt-Out (`show_on_hub`):** Hosted servers on `lfsrank.com` may set `show_on_hub = false` to omit results from third-party hub boards while keeping federation feeds intact.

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

## 7. Minimal Publisher Quickstart (Python — Sign & Serve Your Own Feed)

```python
import hashlib, json
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization

priv = Ed25519PrivateKey.generate()  # Persist raw seed on your server!
pub_hex = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()

# 1. Serve statically at https://your-domain.example/.well-known/lfs-ors.json:
well_known = {
    "spec": "lfs-ors/1.0",
    "name": "My LFS Community",
    "public_key": pub_hex,
    "feed_url": "https://your-domain.example/api/lfs-ors/events",
}

# 2. Sign each finished race into a canonical RaceEvent v1 object:
def sign_race_event(ev: dict) -> dict:
    body = {k: v for k, v in ev.items() if k not in ("event_id", "signature", "seq_id")}
    body["spec"] = "lfs-ors/1.0"
    body["server_pubkey"] = pub_hex
    canon = lambda obj: json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    body["event_id"] = hashlib.sha256(canon(body)).hexdigest()
    body["signature"] = priv.sign(canon(body)).hex()
    return body
```

*(Single game servers without their own web domain can instead call `POST https://lfsrank.com/api/api_ingest.php` using `redeem_server_token` with `SRV_YOUR_TOKEN` and Ed25519 `X-Signature` headers.)*
