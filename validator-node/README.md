# Federated Validator Node (`lfs-ors/1.0`)

Only **registered LFS server owners** can operate a validator node (see [`SPEC_V1.md`](../SPEC_V1.md)).

## Current Reference Implementation: `validator_v1.py`

`validator_v1.py` implements the `lfs-ors/1.0` specification:
- Local Ed25519 keypair persistence (`validator_identity.json`)
- Peer-to-peer HTTP replication (`/api/v1/federation/info`, `/events`, `/attestations`) into SQLite (`federated_ledger.db`)
- Deterministic `ors-elo/1.0` engine supporting both **Global ELO** and **Per-Server ELO**
- Optional read-only external REST pull helper (`--zinc-api`)

### Install
```bash
pip install -r requirements.txt
```

### Usage
```bash
# Run built-in cryptographic + deterministic ELO self-test
python validator_v1.py --self-test

# Sync once from Genesis / peers and compute Global + Per-Server ELO
python validator_v1.py --sync-once --peers https://lfsrank.com

# Run HTTP federation & ratings server (default port 8081)
python validator_v1.py --serve --port 8081 --peers https://lfsrank.com
```

## Legacy Files
`p2p_node.py` and `p2p_server.py` are legacy prototypes kept for backward compatibility. New deployments should use `validator_v1.py`.
