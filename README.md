# LFS Open Ranking System

![License](https://img.shields.io/badge/License-MIT-blue.svg)
![Version](https://img.shields.io/badge/Version-2.0.0-green.svg)

LFS Open Ranking System is an open, federated ELO and race-ledger platform for **Live for Speed (LFS)**. Every participating server keeps total freedom over its InSim and local rules, while sharing verifiable race results across independent server-owned validators.

## 🌟 Key Features
- **Two-Layer Decentralized Architecture ([SPEC_V1.md](SPEC_V1.md)):**
  - **Shared Event Ledger:** Servers sign neutral `RaceEvent v1` records with Ed25519; validators replicate them over HTTP (`GET /api/v1/federation/events`) into their own local DB (SQLite/MySQL/PostgreSQL).
  - **Per-Server Rating Freedom + Global ELO (`ors-elo/1.0`):** Every community can compute its own rating/points locally, while any validator deterministically computes the standard Global ELO across verified servers (with grid-size normalization, event weighting, and zero punitive inactivity decay).
- **OpenAPI 3.1 Reference Spec:** Interactive docs at **[lfsrank.com/api/docs](https://lfsrank.com/api/docs)** and schema in [`openapi.json`](openapi.json).
- **Flexible Integration:** Connect via **Pull Adapter** (for servers with an existing public REST API), **Push HTTP** (from any custom InSim in any language), or our optional Python **Reference Bot**.
- **Server-Owner Web of Trust:** Only registered LFS server owners can operate validator nodes, earning progressive trust weight over time.

## 📖 Documentation & Specs
- **[SPEC_V1.md](SPEC_V1.md)** — Reference Specification (`lfs-ors/1.0`, `RaceEvent v1`, `ors-elo/1.0`, 20-line quickstart)
- **[openapi.json](openapi.json)** / **[lfsrank.com/api/docs](https://lfsrank.com/api/docs)** — OpenAPI 3.1 contract
- **[validator-node/validator_v1.py](validator-node/validator_v1.py)** — Standalone federated Validator Node v1 (Python)
- **[docs.lfsrank.com](https://docs.lfsrank.com/)** — Guides & tutorials

---

## 🏗️ Architecture

The system is divided into two seamlessly integrated components:

### 1. Bot Client (Reference Implementation)
The `bot-client` folder provides a fully functional, lightweight Python daemon that runs alongside your LFS server. **This is just a base example.** You can use it as-is out of the box, fork and modify it to add your own custom InSim rules, or completely build your own bot in any language (Node.js, C#, etc.) as long as it transmits the correctly formatted and signed results to the Global API.

### 2. Web Portal & Global API
The user-facing platform. It calculates the global ELO ladder based on the data received from all verified bots. It also provides a secure dashboard where server owners can generate API Keys to seamlessly connect their bots to the network.

---

## 🚀 Getting Started (Connecting your Server)

Joining the global network is completely automated.

1. **Link your LFS Account:**
   Join any official LFS Open Ranking System server and type `!register` in the chat. You will receive an Auth Code. Go to [lfsrank.com](https://lfsrank.com/) and use the code to link your LFS username.

2. **Generate an API Key:**
   Once logged into the Web Portal, go to the **Servers** tab and click **"Add Server"**. Click **"Generate Key"** to receive a unique API Key for your server.
   *(Alternatively, you can join any official connected LFS server and type `!register server` in the chat to generate your API Key directly in-game).*

3. **Install the Bot:**
   ```bash
   git clone https://github.com/dgralf/lfs-open-ranking-system.git
   cd lfs-open-ranking-system/bot-client
   pip install -r requirements.txt
   ```

4. **Configure your Server:**
   Rename the `.env.example` file to `.env` (or create a new `.env` file) inside the `bot-client` directory, and paste your API Key and InSim details:
   ```env
   API_KEY=your_server_api_key_here
   INSIM_HOST=127.0.0.1
   INSIM_PORT=29999
   INSIM_ADMIN_PASS=your_lfs_admin_pass
   ```

5. **Connect the Bot to the Network:**
   Run the bot. It will automatically authenticate using your API Key and start syncing races with the global ladder!
   ```bash
   ./start_bot.sh
   # Or manually:
   # python3 system.py
   ```

## 🤝 Contributing
Since LFS Open Ranking System is fully open-source, you are free to fork the bot client to add custom commands or logic for your community, as long as it correctly communicates with the Global API.

## 📝 License
This project is released under the [MIT License](LICENSE). Copyright © 2025-2026 LFS Open Ranking System Team.
