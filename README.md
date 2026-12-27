# PES ID API (`pes_api`)

Hybrid HTTP + ADB/MuMu API for generating and managing `jp.konami.pesam` (`.dat`) accounts, built from analyzing:
- `pes/` (`online_user_id_data.dat` schema, MuMu/ADB `SaveData/AUTH/` lifecycle)
- `api-meoz/lgrgs_api/` (mitmproxy capture, APK endpoint extraction, headless HTTP client, session persistence)

## Quick Start

### 1. Start REST API Server
```bat
run_api.bat
```
Or:
```bash
python -m pes_api serve --host 127.0.0.1 --port 8000
```
Swagger UI: `http://127.0.0.1:8000/docs`

### 2. Create PES IDs via CLI
```bash
# Auto mode (uses headless HTTP if protocol.json is ready, else ADB/MuMu)
python -m pes_api create-id --count 1 --sync-input

# List connected ADB/MuMu devices
python -m pes_api devices --connect --check-dat

# List .dat accounts in pes/input-id/
python -m pes_api accounts --source pes-input --limit 20
```

### 3. Capture Live Konami Protocol (to enable headless `mode=http`)
```bash
python -m pes_api capture --duration 120 --route proxy
python -m pes_api import-capture --flows pes_api/_captures/<timestamp>/flows.jsonl
```

## REST Endpoints
- `GET /health` — Server status and whether `protocol.json` is ready for headless HTTP
- `GET /devices` — List connected ADB/MuMu devices
- `GET /accounts?source=accounts|pes-input` — List `.dat` accounts
- `GET /accounts/{user_code}` — Inspect single `.dat` account
- `POST /ids/create` — Create `count` PES IDs (`mode`: `auto` | `adb` | `http`, `sync_to_pes_input`: `bool`)
- `POST /ids/push` — Push a `.dat` account to a device's `SaveData/AUTH/online_user_id_data.dat`
- `POST /capture/import` — Import `flows.jsonl` into `pes_api/protocol.json`
