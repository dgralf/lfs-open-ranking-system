# Self-Signed Feeds & Optional Indexer Node (`lfs-ors/1.0`)

Communities with their own web domain only need to publish `/.well-known/lfs-ors.json` and a signed append-only event feed (see [`SPEC_V1.md`](../SPEC_V1.md)) — no validator node is required.

`validator_v1.py` is the reference **crawler / indexer / rating node** implementing `lfs-ors/1.0`:
- Discovers publisher keys and feed URLs via `https://<domain>/.well-known/lfs-ors.json` (`--feeds`) or validator peers (`--peers`)
- Enforces **strict Ed25519 signature verification by default** (use `--allow-unsigned-legacy` only to import unsigned historical archives)
- Stores events into SQLite (`federated_ledger.db`) and runs the deterministic `ors-elo/1.0` engine (Global ELO, Per-Server ELO, Team & Nation standings)

### Install
```bash
pip install -r requirements.txt
```

### Usage
```bash
# Run built-in cryptographic + strict signature + deterministic ELO self-test
python validator_v1.py --self-test

# Discover & crawl a self-signed feed via /.well-known/lfs-ors.json
python validator_v1.py --sync-once --feeds https://lfsrank.com

# Run HTTP federation & ratings server (default port 8081)
python validator_v1.py --serve --port 8081 --feeds https://lfsrank.com
```

## Legacy Files
`p2p_node.py` and `p2p_server.py` are legacy prototypes kept for backward compatibility. New deployments should use `validator_v1.py`.
