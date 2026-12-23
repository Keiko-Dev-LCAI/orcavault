"""
OrcaVault Relay Server — v3
One-click uploads for authorized wallets. Self-funding, self-sustaining.

Access tiers:
  - Owner wallet (OWNER_WALLET env var) : always free, no payment needed, forever
  - Paid wallets                         : pay once → unlimited relay forever
  - Everyone else                        : must pay before relay access is granted

Payment flow:
  1. User sends LCAI to the relay wallet address (amount = current_fee)
  2. User calls POST /api/register-payment with their address + tx hash
  3. Server verifies tx on-chain (to=relay wallet, value>=fee, from=user)
  4. Address added to paid list → relay access unlocked forever

Self-sustaining fee model:
  - Base fee: RELAY_FEE_LCAI (default 2.0 LCAI)
  - When relay balance drops below LOW_BALANCE_THRESHOLD, fee scales up automatically
  - Existing paid users are NEVER affected — only new signups pay the higher rate
  - Fee tiers (based on relay balance vs threshold):
      balance >= threshold      → base fee (2 LCAI)
      balance < threshold       → base fee × 2 (4 LCAI)
      balance < threshold / 2   → base fee × 5 (10 LCAI)
      balance < 1 LCAI          → new registrations paused (existing users still work)

Environment variables required:
  RELAY_PRIVATE_KEY        = private key of the relay wallet (funded with LCAI)
  V3_CONTRACT_ADDRESS      = deployed OrcaVaultV3 contract address
  OWNER_WALLET             = owner's wallet address (always free, no payment check)

Optional:
  RELAY_FEE_LCAI           = base fee in LCAI (default: 2.0)
  LOW_BALANCE_THRESHOLD    = LCAI balance that triggers fee scaling (default: 10.0)
  PAID_WALLETS_FILE        = path to persistent JSON file (default: /data/paid_wallets.json)
"""

import os, json, re, time, uuid, base64, threading, urllib.request, urllib.parse, concurrent.futures, queue, secrets, tempfile, shutil, subprocess
from flask import Flask, request, jsonify, send_file
from flask_cors import CORS
from web3 import Web3
from eth_account import Account
from eth_account.messages import encode_defunct

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = int(os.environ.get('MAX_CONTENT_LENGTH', str(64 * 1024 * 1024)))  # 64 MB (16 MB pieces + form)
# Scoped CORS — override with CORS_ORIGINS env (comma-separated)
_CORS_ORIGINS = [o.strip() for o in os.environ.get(
    "CORS_ORIGINS",
    "https://orcavault.win,https://lighttube.win,https://www.lighttube.win,https://lighttunes.win,https://orcamint.xyz,https://www.orcamint.xyz,http://localhost:5000,http://127.0.0.1:5000"
).split(",") if o.strip()]
CORS(app, origins=_CORS_ORIGINS)

# One file says which items may be handed out. A missing or damaged file approves nothing.
_NOT_IN_DEMO = 'This item is not part of the demo'
_CLOSED_TEXT = 'This is closed'
_VAULT_NEVER = frozenset({200003, 300001, 300002})
_OPEN_ENDPOINTS = frozenset({
    'health',
    'lighttube_stream_status',
    'lighttube_stream_media',
    'orcavault_stream_status',
    'orcavault_stream_media',
    'lighttube_get_thumb',
    'orcavault_get_thumb',
    'lighttunes_thumbnail',
    'lighttunes_get_views',
    'lighttunes_get_overrides',
    'lighttube_get_overrides',
    'lighttube_get_hidden',
    'lighttunes_get_hidden',
    'orcavault_get_hidden',
})


def uploads_closed():
    """Closed unless a deploy sets UPLOADS_CLOSED to something other than 1."""
    return os.environ.get('UPLOADS_CLOSED', '1') == '1'


def _approved_path():
    """Read the path on every check so a replaced file is seen at once."""
    return os.environ.get(
        'APPROVED_ITEMS_FILE',
        os.path.join(os.path.dirname(os.path.abspath(__file__)), 'approved_items.json'),
    )


def _approved_table():
    try:
        with open(_approved_path(), 'r', encoding='utf-8') as handle:
            data = json.load(handle)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    table = {}
    for kind, values in data.items():
        if not isinstance(values, list):
            return None
        clean = []
        for value in values:
            text = str(value).strip()
            if not text:
                return None
            clean.append(text)
        table[str(kind)] = set(clean)
    return table


def _floor_table():
    """Today's public hidden ids, beside this program. A missing file is not known."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'hidden_floor.json')
    if not os.path.isfile(path):
        return {}, False
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            data = json.load(handle)
    except Exception:
        return {}, False
    if not isinstance(data, dict):
        return {}, False
    return data, True


def _ids_of(table, ok, kind):
    """Ids for one floor key. A bad value is not known, and the file is left as it is."""
    if not ok:
        return [], False
    values = table.get(str(kind), [])
    if not isinstance(values, list):
        return [], False
    return [str(item) for item in values], True


def _saved_ids(path):
    """Ids in a saved list. A missing file is empty and known. A bad file is not known."""
    if not path or not os.path.isfile(path):
        return [], True
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            data = json.load(handle)
    except Exception:
        return [], False
    if not isinstance(data, list):
        return [], False
    return [str(item) for item in data], True


_REMOTE_GAP = 300
_remote_guard = threading.Lock()
_remote_state = {}
_remote_wait = []
_remote_busy = False


def _remote_ids(key, reader):
    """No token means there is no remote list.

    A visitor never waits for GitHub. The last good list is kept, one refresh
    runs at a time, and a failure waits the same five minutes as a success.
    """
    if not GITHUB_TOKEN:
        return [], True
    now = time.monotonic()
    with _remote_guard:
        state = _remote_state.get(key)
        if state is None:
            state = {'ids': [], 'ok': False, 'at': 0.0, 'queued': False}
            _remote_state[key] = state
        if (now - state['at']) >= _REMOTE_GAP and not state['queued']:
            state['queued'] = True
            _remote_wait.append((key, reader, state))
            _remote_kick()
        return list(state['ids']), bool(state['ok'])


def _remote_kick():
    """Start the single refresher. The caller already holds _remote_guard."""
    global _remote_busy
    if _remote_busy:
        return
    _remote_busy = True
    threading.Thread(target=_remote_worker, daemon=True).start()


def _remote_worker():
    """Refresh queued lists one at a time, off the visitor's request."""
    global _remote_busy
    while True:
        with _remote_guard:
            if not _remote_wait:
                _remote_busy = False
                return
            key, reader, state = _remote_wait.pop(0)
        data = None
        try:
            data = reader()
        except Exception:
            data = None
        with _remote_guard:
            if _remote_state.get(key) is not state:
                continue
            if isinstance(data, list):
                state['ids'] = [str(item) for item in data]
                state['ok'] = True
            else:
                state['ok'] = False
            state['at'] = time.monotonic()
            state['queued'] = False


def _remote_idle(timeout=2.0):
    """Wait until a test's background refresh has finished."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with _remote_guard:
            if not _remote_busy and not _remote_wait:
                return True
        time.sleep(0.01)
    return False


def _saved_map(path):
    """A saved map, as stored. A missing file is empty and known. A bad file is not known."""
    if not path or not os.path.isfile(path):
        return {}, True
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            data = json.load(handle)
    except Exception:
        return {}, False
    if not isinstance(data, dict):
        return {}, False
    return data, True


def _raw_blocked(value):
    """True when the text already contains a full closed archive number."""
    for part in re.split(r'\D+', str(value).strip()):
        if not part:
            continue
        try:
            if int(part) in _VAULT_NEVER:
                return True
        except ValueError:
            continue
    return False


def orcavault_item_number(value):
    """One archive number for a full id, v2-3, v3-1, or the item half of a pair."""
    text = str(value).strip()
    parts = [part for part in re.split(r'\D+', text) if part]
    for part in parts:
        try:
            number = int(part)
        except ValueError:
            continue
        if number in _VAULT_NEVER:
            return number
    match = re.fullmatch(r'v([23])-(\d+)', text, flags=re.IGNORECASE)
    if match:
        version = int(match.group(1))
        item = int(match.group(2))
        base = 200000 if version == 2 else 300000
        if item >= base:
            return item
        return base + item
    if not parts:
        return None
    try:
        return int(parts[-1])
    except ValueError:
        return None


def vault_number_is_blocked(value):
    """True when the value is one of the archive numbers that stay closed."""
    number = orcavault_item_number(value)
    return number in _VAULT_NEVER


def may_hand_out(kind, key):
    if str(kind) == 'orcavault':
        if vault_number_is_blocked(key):
            return False
    elif _raw_blocked(key):
        return False
    table = _approved_table()
    if not isinstance(table, dict):
        return False
    return str(key) in table.get(str(kind), set())


def demo_miss():
    return _NOT_IN_DEMO, 404


def _allowed(kind):
    table = _approved_table()
    if not isinstance(table, dict):
        return set()
    return table.get(str(kind), set())


def _filter_map(kind, raw):
    if not isinstance(raw, dict):
        return {}
    allowed = _allowed(kind)
    return {
        str(key): value for key, value in raw.items()
        if str(key) in allowed and not _raw_blocked(key)
    }


def _filter_ids(kind, values):
    allowed = _allowed(kind)
    return [
        value for value in values
        if str(value) in allowed and not _raw_blocked(value)
    ]


def _id_list(values):
    return sorted(set(str(item) for item in values))


def _with_closed_archives(values):
    """Saved ids, plus every closed archive number, however the saved row was written."""
    found = [str(item) for item in values]
    for item in list(found):
        if vault_number_is_blocked(item):
            number = orcavault_item_number(item)
            if number is not None:
                found.append(str(number))
    for number in _VAULT_NEVER:
        canonical = orcavault_item_number(number)
        found.append(str(canonical if canonical is not None else number))
    return found


@app.before_request
def _closed_unless_named():
    """One place, before the body is read. A route that is not named open stays closed."""
    if not uploads_closed():
        return None
    if request.url_rule is None:
        return None
    if request.endpoint in _OPEN_ENDPOINTS:
        return None
    return _CLOSED_TEXT, 410


# ─── Config ───────────────────────────────────────────────────────────────────

RPC_URL                  = "https://rpc.mainnet.lightchain.ai"
RELAY_PRIVATE_KEY        = os.environ.get("RELAY_PRIVATE_KEY", "")
V3_CONTRACT_ADDRESS      = os.environ.get("V3_CONTRACT_ADDRESS", "")
ORCAVAULT_V2_ADDRESS     = os.environ.get("ORCAVAULT_V2_ADDRESS", "0xc871C3eA5A9a6ca65A61D0415360c1F54FD4c499")
OWNER_WALLETS            = {w.strip().lower() for w in os.environ.get("OWNER_WALLET", "").split(",") if w.strip()}
BASE_FEE_LCAI            = float(os.environ.get("RELAY_FEE_LCAI", "2.0"))
LOW_BALANCE_THRESHOLD    = float(os.environ.get("LOW_BALANCE_THRESHOLD", "10.0"))
PAID_WALLETS_FILE        = os.environ.get("PAID_WALLETS_FILE", "/data/paid_wallets.json")
LIGHTTUBE_HIDDEN_FILE    = os.environ.get("LIGHTTUBE_HIDDEN_FILE", "/data/lighttube_hidden.json")
LIGHTTUBE_OVERRIDES_FILE = os.environ.get("LIGHTTUBE_OVERRIDES_FILE", "/data/lighttube_overrides.json")
ORCAVAULT_HIDDEN_FILE      = os.environ.get("ORCAVAULT_HIDDEN_FILE", "/data/orcavault_hidden.json")
ORCAVAULT_HIDDEN_VAULTS_FILE = os.environ.get("ORCAVAULT_HIDDEN_VAULTS_FILE", "/data/orcavault_hidden_vaults.json")
ORCAVAULT_VISIBILITY_FILE  = os.environ.get("ORCAVAULT_VISIBILITY_FILE", "/data/orcavault_visibility.json")
LIGHTTUBE_ADMIN_KEY      = os.environ.get("LIGHTTUBE_ADMIN_KEY", "")
# Comma-separated IDs that are ALWAYS hidden (survive redeploys without a volume)
LIGHTTUBE_HIDDEN_SEED    = {s.strip() for s in os.environ.get("LIGHTTUBE_HIDDEN_IDS", "").split(",") if s.strip()}
# Maintenance mode — set LIGHTTUBE_MAINTENANCE=true in Railway to block all uploads
LIGHTTUBE_MAINTENANCE    = os.environ.get("LIGHTTUBE_MAINTENANCE", "").lower() in ("true", "1", "yes")
# Permanently banned wallets — comma-separated, set BANNED_WALLETS in Railway
BANNED_WALLETS           = {w.strip().lower() for w in os.environ.get("BANNED_WALLETS", "").split(",") if w.strip()}
ORCAVAULT_HIDDEN_SEED    = {s.strip() for s in os.environ.get("ORCAVAULT_HIDDEN_IDS", "").split(",") if s.strip()}
LIGHTTUBE_V2_ADDRESS     = os.environ.get("LIGHTTUBE_V2_ADDRESS", "")
LIGHTTUBE_V3_ADDRESS     = os.environ.get("LIGHTTUBE_V3_ADDRESS", "")
LIGHTTUBE_THUMBS_DIR     = os.environ.get("LIGHTTUBE_THUMBS_DIR", "/data/lt_thumbs")
ORCAVAULT_THUMBS_DIR     = os.environ.get("ORCAVAULT_THUMBS_DIR", "/data/ov_thumbs")
LIGHTTUBE_REPAIR_CACHE_DIR = os.environ.get("LIGHTTUBE_REPAIR_CACHE_DIR", "/data/lt_repair_cache")
# LightTube upload fee — same $0.50 LCAI peg as LightTunes (GROK-TASK-lighttube-upload-fee)
LIGHTTUBE_FEE_USD        = float(os.environ.get("LIGHTTUBE_FEE_USD", "0.50"))
LIGHTTUBE_FEE_WALLET     = os.environ.get("LIGHTTUBE_FEE_WALLET", "").strip().lower()
LIGHTTUBE_USED_TX_FILE   = os.environ.get("LIGHTTUBE_USED_TX_FILE", "/data/lighttube_used_tx.json")
OV_REPAIR_CACHE_DIR        = os.environ.get("OV_REPAIR_CACHE_DIR", "/data/ov_repair_cache")
# ERC-8004 Validation Registry (Route C). Optional agent key enables best-effort
# post-upload validationRequest from the agent owner; relay responds as validator.
ERC8004_VALIDATION_REGISTRY = os.environ.get("ERC8004_VALIDATION_REGISTRY", "0x4F880C5b75102620f70CB010f8d776538a340b49")
ERC8004_AGENT_ID            = int(os.environ.get("ERC8004_AGENT_ID", "1"))
ORCAVAULT_AGENT_PRIVATE_KEY = os.environ.get("ORCAVAULT_AGENT_PRIVATE_KEY", "")
# ── USDC payment path (bridged synthetic ERC-20 via Hyperlane warp route) ─────
# OPTIONAL alternative rail to the native-LCAI paywall. Lets an Ethereum-side
# agent pay in bridged USDC held on Lightchain. Cleanly DISABLED (LCAI-only)
# until ORCAVAULT_USDC_TOKEN_ADDRESS is set — nothing breaks when it is empty.
# USDC on Lightchain is a SYNTHETIC ERC-20, so this path watches the token
# CONTRACT's Transfer event, NOT the native balance.
ORCAVAULT_USDC_TOKEN_ADDRESS = os.environ.get("ORCAVAULT_USDC_TOKEN_ADDRESS", "").strip()
ORCAVAULT_USDC_AMOUNT        = float(os.environ.get("ORCAVAULT_USDC_AMOUNT", "1.0"))   # required USDC per unlock
ORCAVAULT_USDC_DECIMALS      = int(os.environ.get("ORCAVAULT_USDC_DECIMALS", "6"))     # canonical USDC = 6
# keccak256("Transfer(address,address,uint256)")
_ERC20_TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
# ── KEIKO payment path (Filament ERC-20 on Lightchain) ───────────────────────
# OPTIONAL third rail. Enabled when KEIKO_RECEIVE_WALLET is set (public address).
# Users send KEIKO from their own wallet; we only verify the Transfer on-chain.
import keiko_pay  # stdlib verifier next to this server
KEIKO_RECEIVE_WALLET = os.environ.get("KEIKO_RECEIVE_WALLET", "").strip()
KEIKO_PRICE          = float(os.environ.get("KEIKO_PRICE", "200"))  # ~20% under 2 LCAI
_keiko_used = keiko_pay.UsedTxStore(
    os.environ.get("KEIKO_USED_TX_FILE", "/data/keiko_used_tx.json")
)
_lcai_unlock_used = keiko_pay.UsedTxStore(
    os.environ.get("LCAI_UNLOCK_USED_TX_FILE", "/data/lcai_unlock_used.json")
)
# ── ETH → LCAI-ERC20 Uniswap + official Hyperlane warp (native LCAI to relay) ─
ETH_RPC_URL     = os.environ.get("ETH_RPC_URL", "https://ethereum.publicnode.com").strip()
LCAI_WARP_ROUTE = os.environ.get("LCAI_WARP_ROUTE", "0x01f80bb8e78e79881E8Ec7832fB6C2c59f64e353").strip()
LCAI_ERC20_ETH  = os.environ.get("LCAI_ERC20_ETH", "0x9cA8530CA349c966Fe9ef903Df17a75B8A778927").strip()
ETH_PAY_ENABLED = os.environ.get("ETH_PAY_ENABLED", "1").strip().lower() not in ("", "0", "false")
_eth_used = keiko_pay.UsedTxStore(
    os.environ.get("ETH_USED_TX_FILE", "/data/eth_used_tx.json")
)
_eth_w3 = None
def get_eth_w3():
    global _eth_w3
    if _eth_w3 is None:
        _eth_w3 = Web3(Web3.HTTPProvider(ETH_RPC_URL))
    return _eth_w3
_TRANSFER_REMOTE_SEL = Web3.keccak(text="transferRemote(uint32,bytes32,uint256)")[:4]
LT_STREAM_CACHE_DIR      = os.environ.get("LT_STREAM_CACHE_DIR", "/data/lt_stream_cache")
OV_STREAM_CACHE_DIR      = os.environ.get("OV_STREAM_CACHE_DIR", "/data/ov_stream_cache")
GITHUB_TOKEN             = os.environ.get("GITHUB_TOKEN", "")
# ── AIVM (Lightchain decentralized inference) ────────────────────────────────
_AIVM_GATEWAY  = "https://chat-api.mainnet.lightchain.ai"
_AIVM_RELAY    = "wss://relay.mainnet.lightchain.ai/ws"
_AIVM_RPC      = "https://rpc.mainnet.lightchain.ai"
_AIVM_JOB_REG  = "0xfB15F90298e4CcD7106E76fFB5e520315cC42B0b"
_AIVM_JOB_FEE  = 20_000_000_000_000_000   # 0.02 LCAI in wei
_AIVM_CHAIN_ID = 9200
GITHUB_THUMB_REPO        = "Keiko-Dev-LCAI/lighttube"
GITHUB_THUMB_BRANCH      = "main"
# On-chain dataURI slice size. RPC hard limit ~128KB/tx; leave headroom for ABI wrapping.
CHUNK_SIZE               = int(os.environ.get("LT_CHUNK_SIZE", "115000"))  # was 90KB; larger = fewer txs
CHAIN_ID                 = 9200
CHUNK_BATCH_SIZE         = int(os.environ.get("CHUNK_BATCH_SIZE", "20"))  # parallel on-chain chunk txs per batch
# Lightchain RPC rejects txs whose gas*gasPrice exceeds this (default 1 LCAI).
LT_TX_FEE_CAP_WEI        = int(os.environ.get("LT_TX_FEE_CAP_WEI", str(10**18)))
# Fallback if estimate_gas fails. Must exceed Lightchain calldata floor (~4.6M for a
# full 115KB chunk after EIP-7623-style floor data gas). Old 3M cap rejected real videos.
LT_CHUNK_GAS_DEFAULT     = int(os.environ.get("LT_CHUNK_GAS_DEFAULT", "8000000"))
LT_CHUNK_GAS_MAX         = int(os.environ.get("LT_CHUNK_GAS_MAX", "12000000"))
# Original King Kong upload used 623214 wei gasPrice → ~0.0000014 LCAI/chunk.
# Do NOT use w3.eth.gas_price (500 gwei) — that's ~1 LCAI/chunk and wrong for Lightchain.
LT_CHUNK_GAS_PRICE_WEI   = int(os.environ.get("LT_CHUNK_GAS_PRICE_WEI", "1000000"))

# Global nonce lock — ensures only one relay job claims the relay wallet's nonce at a time.
# Prevents concurrent jobs from grabbing the same nonce and silently dropping chunks.
_nonce_lock = threading.Lock()
# Only one LightTube blockchain job (upload or repair) at a time on the relay wallet.
_relay_job_lock = threading.Lock()
_ACTIVE_LT_JOB_STATUSES = frozenset({'receiving', 'initializing', 'repairing', 'uploading', 'pending'})
# Only these hold the relay wallet/nonce. 'receiving' is HTTP piece ingest — must NOT
# block other users' upload-init (abandoned tabs used to freeze the promo for 30 min).
_LT_CHAIN_BUSY_STATUSES = frozenset({'initializing', 'repairing', 'uploading', 'pending'})
_LT_JOB_STALE_SECS      = int(os.environ.get('LT_JOB_STALE_SECS', '1800'))  # 30 min
_LT_RECEIVING_STALE_SECS = int(os.environ.get('LT_RECEIVING_STALE_SECS', '600'))  # 10 min
_STREAM_ERROR_RETRY_SECS = int(os.environ.get('STREAM_ERROR_RETRY_SECS', '1800'))  # 30 min
# Per-job locks so parallel upload-piece requests can seek/write safely
_lt_piece_locks = {}
_lt_piece_locks_guard = threading.Lock()


def _job_piece_lock(job_id):
    with _lt_piece_locks_guard:
        if job_id not in _lt_piece_locks:
            _lt_piece_locks[job_id] = threading.Lock()
        return _lt_piece_locks[job_id]

# Stream cache builds — assemble on-chain chunks to disk for HTTP Range playback.
_stream_builds      = {}
_stream_builds_lock = threading.Lock()
_STREAM_FETCH_BATCH = int(os.environ.get("STREAM_FETCH_BATCH", "20"))

# LightTubeV2 ABI (relay functions only)
LIGHTTUBE_V2_ABI = [
    {"inputs":[{"name":"uploader","type":"address"},{"name":"title","type":"string"},
               {"name":"description","type":"string"},{"name":"category","type":"string"},
               {"name":"totalChunks","type":"uint256"}],
     "name":"initVideoFor","outputs":[{"type":"uint256"}],
     "stateMutability":"nonpayable","type":"function"},
    {"inputs":[{"name":"videoId","type":"uint256"},{"name":"chunkIndex","type":"uint256"},
               {"name":"chunkData","type":"string"}],
     "name":"addVideoChunkFor","outputs":[],
     "stateMutability":"nonpayable","type":"function"},
    {"anonymous":False,"inputs":[
        {"indexed":True,"name":"videoId","type":"uint256"},
        {"indexed":True,"name":"uploader","type":"address"},
        {"indexed":False,"name":"title","type":"string"},
        {"indexed":False,"name":"description","type":"string"},
        {"indexed":False,"name":"category","type":"string"},
        {"indexed":False,"name":"totalChunks","type":"uint256"},
        {"indexed":False,"name":"timestamp","type":"uint256"}],
     "name":"VideoCreated","type":"event"},
    {"inputs":[{"name":"videoId","type":"uint256"},{"name":"title","type":"string"},
               {"name":"description","type":"string"},{"name":"category","type":"string"}],
     "name":"updateMetadata","outputs":[],
     "stateMutability":"nonpayable","type":"function"},
]

# In-memory upload job tracker  {jobId: {status, progress, total, videoId, error}}
lt_upload_jobs = {}
# OrcaVault job tracker — separate from LightTube (never write into lt_upload_jobs)
# {jobId: {status, progress, total, memoryId, error, phase, ...}}
ov_upload_jobs = {}

def current_fee_lcai(relay_balance: float) -> float:
    """
    Dynamic fee based on relay wallet balance.
    As balance drops, fee for NEW registrations climbs automatically.
    Existing paid users are never affected.
    """
    if relay_balance < 1.0:
        return None  # Paused — balance critically low, no new signups
    elif relay_balance < LOW_BALANCE_THRESHOLD / 2:
        return BASE_FEE_LCAI * 5   # e.g. 10 LCAI
    elif relay_balance < LOW_BALANCE_THRESHOLD:
        return BASE_FEE_LCAI * 2   # e.g. 4 LCAI
    else:
        return BASE_FEE_LCAI        # e.g. 2 LCAI (normal)

V3_ABI = [
    {
        "name": "initMemoryRelay",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "owner",       "type": "address"},
            {"name": "title",       "type": "string"},
            {"name": "description", "type": "string"},
            {"name": "mediaType",   "type": "string"},
            {"name": "totalChunks", "type": "uint256"},
            {"name": "template",    "type": "string"}
        ],
        "outputs": [{"name": "memoryId", "type": "uint256"}]
    },
    {
        "name": "addChunkRelay",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "memoryId",   "type": "uint256"},
            {"name": "chunkIndex", "type": "uint256"},
            {"name": "chunkData",  "type": "string"}
        ],
        "outputs": []
    }
]

# ─── Web3 setup ───────────────────────────────────────────────────────────────

w3 = Web3(Web3.HTTPProvider(RPC_URL))

# ─── Web3 connection pool ─────────────────────────────────────────────────────
# Must be >= _MAX_BATCH (25) to avoid pool-exhaustion timeouts when a full
# parallel batch borrows connections simultaneously.
_W3_POOL_SIZE = 30
_w3_pool: queue.Queue = queue.Queue()
for _i in range(_W3_POOL_SIZE):
    _w3_pool.put(Web3(Web3.HTTPProvider(RPC_URL)))

def _borrow_w3() -> Web3:
    """Get a Web3 connection from the pool. Blocks up to 90 s if all are busy."""
    return _w3_pool.get(timeout=90)

def _return_w3(conn: Web3) -> None:
    """Return a connection to the pool."""
    _w3_pool.put(conn)

def get_relay_account():
    return Account.from_key(RELAY_PRIVATE_KEY)

def get_contract():
    return w3.eth.contract(
        address=Web3.to_checksum_address(V3_CONTRACT_ADDRESS),
        abi=V3_ABI
    )

def send_tx(fn, relay_acct):
    """Sign and send a contract transaction, return receipt."""
    nonce = w3.eth.get_transaction_count(relay_acct.address)
    gas_price = w3.eth.gas_price
    tx = fn.build_transaction({
        'from':     relay_acct.address,
        'nonce':    nonce,
        'gasPrice': gas_price,
        'chainId':  CHAIN_ID,
    })
    tx['gas'] = int(w3.eth.estimate_gas(tx) * 1.2)
    signed = relay_acct.sign_transaction(tx)
    tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)
    return receipt, tx_hash.hex()

# ─── Paid wallet registry ─────────────────────────────────────────────────────

def load_paid_wallets():
    """Load paid wallet set from disk. Returns a set of lowercase addresses."""
    try:
        os.makedirs(os.path.dirname(PAID_WALLETS_FILE), exist_ok=True)
        with open(PAID_WALLETS_FILE, 'r') as f:
            return set(json.load(f))
    except Exception:
        return set()

def save_paid_wallets(wallets):
    """Persist paid wallet set to disk."""
    try:
        os.makedirs(os.path.dirname(PAID_WALLETS_FILE), exist_ok=True)
        with open(PAID_WALLETS_FILE, 'w') as f:
            json.dump(list(wallets), f)
    except Exception as e:
        print(f"Warning: could not save paid_wallets: {e}")

# ─── GitHub thumbnail storage ────────────────────────────────────────────────

def _github_read_json(path):
    """Read a JSON file from the lighttube GitHub repo. Returns parsed data or None on error."""
    if not GITHUB_TOKEN:
        return None
    api_url = f"https://api.github.com/repos/{GITHUB_THUMB_REPO}/contents/{path}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github.v3+json"}
    try:
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
            content = base64.b64decode(data["content"].replace("\n", "")).decode()
            return json.loads(content)
    except Exception:
        return None

def _github_write_json(path, data, message):
    """Write a JSON file to the lighttube GitHub repo. Creates or updates."""
    if not GITHUB_TOKEN:
        return False
    api_url = f"https://api.github.com/repos/{GITHUB_THUMB_REPO}/contents/{path}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github.v3+json", "Content-Type": "application/json"}
    sha = None
    try:
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as r:
            sha = json.loads(r.read()).get("sha")
    except Exception:
        pass
    content_b64 = base64.b64encode(json.dumps(data, indent=2).encode()).decode()
    body = {"message": message, "content": content_b64, "branch": GITHUB_THUMB_BRANCH}
    if sha:
        body["sha"] = sha
    try:
        req = urllib.request.Request(api_url, data=json.dumps(body).encode(), headers=headers, method="PUT")
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
        return True
    except Exception as e:
        print(f"Warning: could not write {path} to GitHub: {e}")
        return False

# ─── GitHub-backed moderation lists (survive all redeploys) ──────────────────

_perm_hidden_cache    = None   # set of permanently hidden video IDs
_banned_wallets_cache = None   # set of permanently banned wallet addresses

def get_permanent_hidden():
    """Return the GitHub-backed permanent hidden set. Loaded once per process startup."""
    global _perm_hidden_cache
    if _perm_hidden_cache is None:
        from_github = _github_read_json("moderation/permanent_hidden.json") or []
        _perm_hidden_cache = set(str(x) for x in from_github) | LIGHTTUBE_HIDDEN_SEED
    return _perm_hidden_cache

def add_permanent_hidden(video_id):
    """Mark a video as permanently hidden. Updates GitHub in background."""
    perm = get_permanent_hidden()
    perm.add(str(video_id))
    # Immediately add to temp hidden file too for fast effect
    hidden = load_hidden_videos()
    hidden.add(str(video_id))
    save_hidden_videos(hidden)
    # Persist to GitHub in background
    snapshot = list(perm)
    threading.Thread(
        target=_github_write_json,
        args=("moderation/permanent_hidden.json", snapshot, f"Permanently hide {video_id}"),
        daemon=True
    ).start()

def get_banned_wallets_gh():
    """Return the GitHub-backed banned wallet set. Loaded once per process startup."""
    global _banned_wallets_cache
    if _banned_wallets_cache is None:
        from_github = _github_read_json("moderation/banned_wallets.json") or []
        _banned_wallets_cache = set(w.lower() for w in from_github) | BANNED_WALLETS
    return _banned_wallets_cache

def add_banned_wallet_gh(wallet):
    """Permanently ban a wallet. Updates GitHub in background."""
    banned = get_banned_wallets_gh()
    banned.add(wallet.lower())
    snapshot = list(banned)
    threading.Thread(
        target=_github_write_json,
        args=("moderation/banned_wallets.json", snapshot, f"Ban wallet {wallet[:10]}"),
        daemon=True
    ).start()

def save_thumbnail_github(filename, data_b64):
    """Commit a thumbnail JPEG to the lighttube GitHub repo. Returns the raw URL."""
    if not GITHUB_TOKEN:
        raise Exception("GITHUB_TOKEN not configured")
    # Strip data URI prefix
    if ',' in data_b64:
        data_b64 = data_b64.split(',', 1)[1]
    path    = f"thumbs/{filename}"
    api_url = f"https://api.github.com/repos/{GITHUB_THUMB_REPO}/contents/{path}"
    headers = {
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept": "application/vnd.github.v3+json",
        "Content-Type": "application/json",
        "User-Agent": "orcavault-relay",
    }
    # Get existing SHA (needed for update)
    sha = None
    try:
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as r:
            sha = json.loads(r.read()).get("sha")
    except Exception:
        pass
    body = {"message": f"Thumbnail {filename}", "content": data_b64, "branch": GITHUB_THUMB_BRANCH}
    if sha:
        body["sha"] = sha
    req = urllib.request.Request(api_url, data=json.dumps(body).encode(), headers=headers, method="PUT")
    with urllib.request.urlopen(req, timeout=20) as r:
        result = json.loads(r.read())
        return f"https://raw.githubusercontent.com/{GITHUB_THUMB_REPO}/{GITHUB_THUMB_BRANCH}/thumbs/{filename}"


def _lt_thumb_exists(version, video_id):
    filename = f"{version}_{video_id}.jpg"
    disk = os.path.join(LIGHTTUBE_THUMBS_DIR, filename)
    if os.path.isfile(disk) and os.path.getsize(disk) > 500:
        return True
    url = f"https://raw.githubusercontent.com/{GITHUB_THUMB_REPO}/{GITHUB_THUMB_BRANCH}/thumbs/{filename}"
    try:
        req = urllib.request.Request(url, method='HEAD')
        with urllib.request.urlopen(req, timeout=8) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def _persist_lt_thumb_bytes(version, video_id, jpeg_bytes):
    """Same store as POST /api/lighttube/set-thumbnail: disk + GitHub thumbs/."""
    filename = f"{version}_{video_id}.jpg"
    os.makedirs(LIGHTTUBE_THUMBS_DIR, exist_ok=True)
    with open(os.path.join(LIGHTTUBE_THUMBS_DIR, filename), 'wb') as f:
        f.write(jpeg_bytes)
    if GITHUB_TOKEN:
        save_thumbnail_github(filename, base64.b64encode(jpeg_bytes).decode())


def _ffmpeg_frame_jpeg(src_path):
    """Grab a 320×180 JPEG from 1s (or t=0). None if ffmpeg missing / black / fail."""
    ffmpeg_bin = shutil.which('ffmpeg')
    if not ffmpeg_bin:
        try:
            import imageio_ffmpeg
            ffmpeg_bin = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ffmpeg_bin = None
    if not ffmpeg_bin:
        print('[lt-thumb] ffmpeg not on PATH')
        return None
    if not src_path or not os.path.isfile(src_path) or os.path.getsize(src_path) < 100:
        return None
    fd, out = tempfile.mkstemp(suffix='.jpg')
    os.close(fd)
    try:
        vf = 'scale=320:180:force_original_aspect_ratio=decrease,pad=320:180:(ow-iw)/2:(oh-ih)/2'
        for ss in ('00:00:01', '0'):
            cmd = [
                ffmpeg_bin, '-y', '-ss', ss, '-i', src_path,
                '-frames:v', '1', '-vf', vf, '-q:v', '4', out,
            ]
            r = subprocess.run(cmd, capture_output=True, timeout=45)
            if r.returncode != 0 or not os.path.isfile(out):
                continue
            size = os.path.getsize(out)
            if size < 2000:
                continue
            if ss == '00:00:01' and size < 5000:
                continue  # likely near-black first second
            with open(out, 'rb') as f:
                return f.read()
        if os.path.isfile(out) and os.path.getsize(out) > 500:
            with open(out, 'rb') as f:
                return f.read()
        return None
    except Exception as e:
        print(f'[lt-thumb] ffmpeg failed: {e}')
        return None
    finally:
        try:
            os.unlink(out)
        except Exception:
            pass


def _maybe_auto_thumb(version, video_id, src_path, client_supplied=False):
    """Best-effort server thumbnail when the browser didn't send one. Never raises."""
    if client_supplied:
        return
    try:
        if _lt_thumb_exists(version, video_id):
            return
        jpeg = _ffmpeg_frame_jpeg(src_path)
        if not jpeg:
            print(f'[lt-thumb] no frame for {version}-{video_id}')
            return
        _persist_lt_thumb_bytes(version, video_id, jpeg)
        print(f'[lt-thumb] auto {version}-{video_id} {len(jpeg)} bytes')
    except Exception as e:
        print(f'[lt-thumb] non-fatal {version}-{video_id}: {e}')

# ─── LightTube relay upload ───────────────────────────────────────────────────

def _mime_for_filename(fn):
    fn = (fn or 'video.mp4').lower()
    if fn.endswith('.mp4'):
        return 'video/mp4'
    if fn.endswith('.mov'):
        return 'video/quicktime'
    if fn.endswith('.webm'):
        return 'video/webm'
    if fn.endswith('.gif'):
        return 'image/gif'
    if fn.endswith('.jpg') or fn.endswith('.jpeg'):
        return 'image/jpeg'
    if fn.endswith('.png'):
        return 'image/png'
    if fn.endswith('.webp'):
        return 'image/webp'
    if fn.endswith('.mp3'):
        return 'audio/mpeg'
    if fn.endswith('.wav'):
        return 'audio/wav'
    if fn.endswith('.m4a'):
        return 'audio/mp4'
    if fn.endswith('.ogg'):
        return 'audio/ogg'
    if fn.endswith('.pdf'):
        return 'application/pdf'
    if fn.endswith('.txt'):
        return 'text/plain'
    return 'video/mp4'


def _stream_b64_to_file(raw_path, b64_path, read_size=3 * 1024 * 1024):
    """Base64-encode a large file to disk without holding the full payload in RAM."""
    read_size = max(read_size - (read_size % 3), 3)
    with open(raw_path, 'rb') as inf, open(b64_path, 'w', encoding='ascii') as outf:
        while True:
            block = inf.read(read_size)
            if not block:
                break
            outf.write(base64.b64encode(block).decode('ascii'))


def _data_uri_chunk_at(ci, prefix, b64_path, b64_len):
    """Return one on-chain data-URI chunk from prefix + streamed base64 file."""
    start = ci * CHUNK_SIZE
    end   = min(start + CHUNK_SIZE, len(prefix) + b64_len)
    if end <= start:
        return ''
    if end <= len(prefix):
        return prefix[start:end]
    if start >= len(prefix):
        with open(b64_path, 'r', encoding='ascii') as f:
            f.seek(start - len(prefix))
            return f.read(end - start)
    with open(b64_path, 'r', encoding='ascii') as f:
        return prefix[start:] + f.read(end - len(prefix))


def _repair_cache_path(video_id, file_size):
    os.makedirs(LIGHTTUBE_REPAIR_CACHE_DIR, exist_ok=True)
    return os.path.join(LIGHTTUBE_REPAIR_CACHE_DIR, f'v3_{video_id}_{file_size}.tmp')


def _ov_repair_cache_path(memory_id, file_size):
    os.makedirs(OV_REPAIR_CACHE_DIR, exist_ok=True)
    return os.path.join(OV_REPAIR_CACHE_DIR, f'v3_{memory_id}_{file_size}.tmp')


def _prune_stale_lt_jobs():
    """Mark long-idle in-memory jobs as cancelled so a new repair can start."""
    now = time.time()
    pruned = 0
    for job_id, job in list(lt_upload_jobs.items()):
        if job.get('status') not in _ACTIVE_LT_JOB_STATUSES:
            continue
        started = job.get('started_at', 0)
        limit = _LT_RECEIVING_STALE_SECS if job.get('status') == 'receiving' else _LT_JOB_STALE_SECS
        if started and (now - started) < limit:
            continue
        job['status'] = 'error'
        job['error']  = 'Job cancelled (stale — relay cleared lock so you can retry)'
        pruned += 1
        print(f"[relay] pruned stale job {job_id} (status was {job.get('status')})")
    return pruned


def _active_lt_job():
    """Return an in-flight LightTube upload/repair job, if any."""
    _prune_stale_lt_jobs()
    for job in lt_upload_jobs.values():
        if job.get('status') in _ACTIVE_LT_JOB_STATUSES:
            return job
    return None


def _active_lt_chain_job():
    """True only when a job is actually using the relay wallet (not HTTP receiving)."""
    _prune_stale_lt_jobs()
    for job in lt_upload_jobs.values():
        if job.get('status') in _LT_CHAIN_BUSY_STATUSES:
            return job
    return None


_ACTIVE_SONG_JOB_STATUSES = frozenset({'queued', 'initializing', 'uploading'})
_ACTIVE_OV_JOB_STATUSES   = frozenset({
    'receiving', 'initializing', 'repairing', 'uploading', 'pending', 'queued'
})
_OV_JOB_STALE_SECS = int(os.environ.get('OV_JOB_STALE_SECS', str(_LT_JOB_STALE_SECS)))


def _prune_stale_ov_jobs():
    """Mark long-idle OrcaVault jobs as cancelled so a new upload/repair can start."""
    now = time.time()
    pruned = 0
    for job_id, job in list(ov_upload_jobs.items()):
        if job.get('status') not in _ACTIVE_OV_JOB_STATUSES:
            continue
        started = job.get('started_at', 0)
        if started and (now - started) < _OV_JOB_STALE_SECS:
            continue
        job['status'] = 'error'
        job['error']  = 'Job cancelled (stale — relay cleared lock so you can retry)'
        pruned += 1
        print(f"[ov-relay] pruned stale job {job_id} (status was {job.get('status')})")
    return pruned


def _active_ov_job():
    """Return an in-flight OrcaVault upload/repair job, if any."""
    _prune_stale_ov_jobs()
    for job in ov_upload_jobs.values():
        if job.get('status') in _ACTIVE_OV_JOB_STATUSES:
            return job
    return None


def _active_song_job():
    """Return an in-flight LightTunes upload job, if any."""
    for job in lt_song_jobs.values():
        if job.get('status') in _ACTIVE_SONG_JOB_STATUSES:
            return job
    return None


def _relay_blockchain_busy():
    """True when any LightTube, LightTunes, or OrcaVault job is using the relay wallet."""
    return (
        _active_lt_chain_job() is not None
        or _active_song_job() is not None
        or _active_ov_job() is not None
    )


def _relay_busy_error():
    return jsonify({
        'error': 'Another upload is already running on the relay. '
                 'Please wait a few minutes and try again.',
        'busy': True,
    }), 409


def _cancel_all_lt_jobs(reason='Cancelled by admin'):
    """Force-clear all in-flight LightTube jobs from memory."""
    cancelled = 0
    for job_id, job in list(lt_upload_jobs.items()):
        if job.get('status') in _ACTIVE_LT_JOB_STATUSES:
            job['status'] = 'error'
            job['error']  = reason
            cancelled += 1
            print(f"[relay] cancelled job {job_id}")
    return cancelled


def _get_video_total_chunks_on_chain(w3, contract_address, video_id):
    """Read totalChunks from the VideoCreated event for a video."""
    addr        = Web3.to_checksum_address(contract_address)
    event_topic = '0x' + w3.keccak(text='VideoCreated(uint256,address,string,string,string,uint256,uint256)').hex()
    video_topic = '0x' + hex(video_id)[2:].zfill(64)
    logs = w3.eth.get_logs({
        'fromBlock': 0,
        'toBlock':   'latest',
        'address':   addr,
        'topics':    [event_topic, video_topic],
    })
    if not logs:
        raise Exception(f'Video {video_id} not found on-chain')
    data = logs[0]['data']
    if isinstance(data, str):
        data = bytes.fromhex(data[2:])
    from eth_abi import decode as abi_decode
    _title, _desc, _cat, total_chunks, _ts = abi_decode(
        ['string', 'string', 'string', 'uint256', 'uint256'], data
    )
    return int(total_chunks)


def _pending_relay_tx(w3, relay_acct, nonce):
    """Return the relay wallet's pending tx for a nonce, if the node exposes it."""
    try:
        block = w3.eth.get_block('pending', full_transactions=True)
        relay = relay_acct.address.lower()
        for tx in block.transactions:
            if tx['from'].lower() == relay and tx['nonce'] == nonce:
                return tx
    except Exception:
        pass
    return None


def _pending_tx_is_valid_chunk(w3, relay_acct, contract_address, tx, repair_video_id=None):
    """True if a pending tx is a valid addVideoChunkFor for the repair video."""
    if not tx or not tx.get('to'):
        return False
    if tx['to'].lower() != contract_address.lower():
        return False
    if not tx.get('input') or len(tx['input']) <= 10:
        return False
    try:
        ct = w3.eth.contract(
            address=Web3.to_checksum_address(contract_address),
            abi=LIGHTTUBE_V2_ABI,
        )
        _fn, params = ct.decode_function_input(tx['input'])
        if repair_video_id is not None and int(params['videoId']) != int(repair_video_id):
            return False
        ct.functions.addVideoChunkFor(
            params['videoId'], params['chunkIndex'], params['chunkData']
        ).call({'from': relay_acct.address})
        return True
    except Exception:
        return False


def _flush_stuck_relay_nonces(w3, relay_acct, max_cancel=400, repair_video_id=None, contract_address=None, job=None):
    """
    Clear only invalid/reverting pending relay txs. Valid repair chunk txs are
    left alone and waited out so we don't cancel good submissions.
    """
    confirmed = w3.eth.get_transaction_count(relay_acct.address, 'latest')
    pending   = w3.eth.get_transaction_count(relay_acct.address, 'pending')
    stuck     = pending - confirmed
    if stuck <= 0:
        return 0
    print(f"[relay] inspecting {stuck} pending mempool nonce(s) from {confirmed}…")
    cleared = 0
    waited  = 0
    gas_price = _cap_gas_price(21_000, _lcai_gas_price())
    for nonce in range(confirmed, min(pending, confirmed + max_cancel)):
        if job is not None:
            job['flush_progress'] = cleared + waited
            job['flush_total']    = stuck
        pending_tx = _pending_relay_tx(w3, relay_acct, nonce)
        if contract_address and _pending_tx_is_valid_chunk(
            w3, relay_acct, contract_address, pending_tx, repair_video_id
        ):
            # Pending chunk txs often never mine on this chain (stuck mempool).
            # Cancel and let repair resubmit sequentially — don't block 15 min each.
            print(f"[relay] nonce {nonce}: valid chunk stuck in mempool — cancelling to resubmit")
        try:
            tx = {
                'to':       relay_acct.address,
                'value':    0,
                'nonce':    nonce,
                'gas':      21_000,
                'gasPrice': gas_price,
                'chainId':  CHAIN_ID,
            }
            signed  = relay_acct.sign_transaction(tx)
            tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
            receipt = _wait_tx_receipt(w3, tx_hash, timeout=300)
            if receipt.get('status') == 1:
                cleared += 1
        except Exception as err:
            err_str = str(err).lower()
            if 'nonce too low' in err_str or 'already known' in err_str:
                cleared += 1
                continue
            print(f"[relay] flush nonce {nonce} failed: {err}")
            break
    print(f"[relay] flush done — cancelled {cleared}, waited {waited}")
    return cleared + waited


def _scan_video_chunk_indices(w3, contract_address, video_id):
    """
    Return the set of chunk indices already stored on-chain for a video.

    Uses adaptive block-range pagination: walks the chain in 50k-block pages,
    subdividing any page that fails or returns a dense burst of events (large
    uploads cluster in a narrow block window and crash single get_logs calls).
    """
    addr           = Web3.to_checksum_address(contract_address)
    event_topic    = '0x' + w3.keccak(text='VideoChunkStored(uint256,uint256,uint256,string)').hex()
    video_id_topic = '0x' + hex(video_id)[2:].zfill(64)
    latest_block   = w3.eth.block_number
    present_set    = set()
    MIN_SPAN       = 100    # smallest block window to attempt
    DENSE_LIMIT    = 800    # subdivide if a page returns this many logs

    def _scan_range(start, end, depth=0):
        if start > end:
            return
        span = end - start + 1
        try:
            logs = w3.eth.get_logs({
                'fromBlock': start,
                'toBlock':   end,
                'address':   addr,
                'topics':    [event_topic, video_id_topic],
            })
            for log in logs:
                present_set.add(int(log['topics'][2].hex(), 16))
            if len(logs) >= DENSE_LIMIT and span > MIN_SPAN:
                mid = start + span // 2
                print(f"[repair] scan blocks {start}-{end}: {len(logs)} logs — subdividing at {mid}")
                _scan_range(start, mid, depth + 1)
                _scan_range(mid + 1, end, depth + 1)
        except Exception as err:
            if span <= MIN_SPAN:
                print(f"[repair] scan blocks {start}-{end} failed at min span: {err}")
                return
            mid = start + span // 2
            print(f"[repair] scan blocks {start}-{end} failed ({err}) — splitting at {mid}")
            _scan_range(start, mid, depth + 1)
            _scan_range(mid + 1, end, depth + 1)

    SCAN_STEP = 50_000
    total_pages = (latest_block // SCAN_STEP) + 1
    page_num = 0
    print(f"[repair] video {video_id}: adaptive scan 0-{latest_block:,} ({total_pages} top-level pages)")
    for start in range(0, latest_block + 1, SCAN_STEP):
        end = min(start + SCAN_STEP - 1, latest_block)
        page_num += 1
        _scan_range(start, end)
        if page_num % 5 == 0 or end >= latest_block:
            print(f"[repair] scan page {page_num}/{total_pages} done — {len(present_set)} unique chunks so far")
    return present_set


def _lighttube_contract_for_version(version):
    if version == 'v3':
        addr = LIGHTTUBE_V3_ADDRESS or LIGHTTUBE_V2_ADDRESS
    elif version == 'v2':
        addr = LIGHTTUBE_V2_ADDRESS
    else:
        return None
    return addr if addr else None


_LT_VIDEOS_ABI = [{"inputs":[{"name":"","type":"uint256"}],"name":"videos","outputs":[
    {"name":"uploader","type":"address"},{"name":"totalChunks","type":"uint256"},{"name":"exists","type":"bool"}
],"stateMutability":"view","type":"function"}]


def _verify_lt_video_uploader(video_id, wallet, contract_version='v3'):
    """Return (ok, error_message). wallet must be lowercase checksummed compare."""
    contract_ver = (contract_version or 'v3').strip().lower()
    if contract_ver not in ('v2', 'v3'):
        return False, 'contractVersion must be v2 or v3'
    addr = _lighttube_contract_for_version(contract_ver)
    if not addr:
        return False, f'Contract {contract_ver} not configured'
    try:
        w3_local = Web3(Web3.HTTPProvider(RPC_URL))
        ct  = w3_local.eth.contract(address=Web3.to_checksum_address(addr), abi=_LT_VIDEOS_ABI)
        vid = ct.functions.videos(int(video_id)).call()
        if not vid[2]:
            return False, 'Video not found on chain'
        if vid[0].lower() != wallet.lower():
            return False, 'Not the video uploader — only the owner can repair this video'
        return True, None
    except Exception as e:
        return False, f'Chain verification failed: {e}'


def _stream_cache_key(version, video_id):
    return f"lighttube-{version}-{video_id}"


def _stream_paths(version, video_id):
    key  = _stream_cache_key(version, video_id)
    os.makedirs(LT_STREAM_CACHE_DIR, exist_ok=True)
    base = os.path.join(LT_STREAM_CACHE_DIR, key)
    return base + '.mp4', base + '.meta.json'


def _stream_load_meta(meta_path):
    try:
        with open(meta_path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def _stream_save_meta(meta_path, total_chunks, nbytes, mime):
    with open(meta_path, 'w', encoding='utf-8') as f:
        json.dump({
            'totalChunks': total_chunks,
            'bytes':       nbytes,
            'mime':        mime,
            'built_at':    int(time.time()),
        }, f)


def _stream_get_build(key):
    with _stream_builds_lock:
        return _stream_builds.get(key)


def _stream_set_build(key, **fields):
    with _stream_builds_lock:
        state = _stream_builds.setdefault(key, {})
        state.update(fields)


def _stream_media_path(out_path):
    """Finished file, or in-progress .building if it has bytes."""
    building = out_path + '.building'
    if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
        return out_path, True, os.path.getsize(out_path)
    if os.path.isfile(building) and os.path.getsize(building) > 0:
        return building, False, os.path.getsize(building)
    return None, False, 0


def _stream_status_payload(status, progress, total, mime, nbytes, **extra):
    total = int(total or 0)
    progress = int(progress or 0)
    return {
        'status':        status,
        'progress':      progress,
        'total':         total,
        'bytes':         int(nbytes or 0),
        'percent':       round(100 * progress / total) if total else 0,
        'partial':       status == 'building' and int(nbytes or 0) > 0,
        'firstTimeNote': 'One-time relay prep — replays are instant for everyone',
        'mime':          mime,
        **extra,
    }


def _fetch_lt_chunk_string(w3_conn, contract_address, video_id, chunk_index, from_block=0):
    """Fetch one VideoChunkStored payload for a chunk index (latest event wins)."""
    from eth_abi import decode as abi_decode
    addr        = Web3.to_checksum_address(contract_address)
    event_topic = '0x' + w3_conn.keccak(text='VideoChunkStored(uint256,uint256,uint256,string)').hex()
    video_topic = '0x' + hex(video_id)[2:].zfill(64)
    chunk_topic = '0x' + hex(chunk_index)[2:].zfill(64)
    logs = []
    try:
        logs = w3_conn.eth.get_logs({
            'fromBlock': from_block,
            'toBlock':   'latest',
            'address':   addr,
            'topics':    [event_topic, video_topic, chunk_topic],
        })
    except Exception:
        logs = []
    if not logs:
        try:
            latest = w3_conn.eth.block_number
            recent_from = max(from_block, latest - 500_000)
            if recent_from > from_block:
                logs = w3_conn.eth.get_logs({
                    'fromBlock': recent_from,
                    'toBlock':   'latest',
                    'address':   addr,
                    'topics':    [event_topic, video_topic, chunk_topic],
                })
        except Exception:
            logs = []
    if not logs:
        return None
    log  = logs[-1]
    data = log['data']
    if isinstance(data, str):
        data = bytes.fromhex(data[2:])
    _total, chunk_data = abi_decode(['uint256', 'string'], data)
    return chunk_data


def _append_chunk_string_to_file(outf, chunk_str, carry_holder):
    """Decode one on-chain data-URI chunk segment into outf (carry across boundaries)."""
    if not chunk_str:
        raise ValueError('empty chunk')
    b64raw = chunk_str.split(',', 1)[1] if ',' in chunk_str else chunk_str
    if not b64raw:
        raise ValueError('empty chunk payload')
    carry = carry_holder[0] + b64raw
    aligned_len = (len(carry) // 4) * 4
    carry_holder[0] = carry[aligned_len:]
    to_decode = carry[:aligned_len]
    if to_decode:
        outf.write(base64.b64decode(to_decode))


def _apply_faststart(file_path, label=''):
    """Move MP4 moov atom to front for mobile playback via ffmpeg -movflags +faststart.
    Non-fatal: if ffmpeg is missing or fails, the original file is left untouched."""
    fs_tmp = file_path + '.fs'
    try:
        result = subprocess.run(
            ['ffmpeg', '-i', file_path, '-movflags', '+faststart', '-c', 'copy', '-y', fs_tmp],
            capture_output=True, timeout=600
        )
        if result.returncode == 0 and os.path.isfile(fs_tmp) and os.path.getsize(fs_tmp) > 0:
            os.replace(fs_tmp, file_path)
            print(f"[faststart] {label}: moov atom moved to front ✓")
        else:
            err = result.stderr.decode(errors='replace')[:300] if result.stderr else 'unknown error'
            print(f"[faststart] {label}: ffmpeg non-zero exit (non-fatal) — {err}")
            try: os.remove(fs_tmp)
            except Exception: pass
    except FileNotFoundError:
        print(f"[faststart] {label}: ffmpeg not installed — skipping (add ffmpeg to nixpacks.toml)")
    except Exception as fe:
        print(f"[faststart] {label}: error (non-fatal) — {fe}")
        try: os.remove(fs_tmp)
        except Exception: pass


def _assemble_lighttube_stream(version, video_id):
    """Build cached MP4 from on-chain chunks — low RAM, batched RPC fetch."""
    key = _stream_cache_key(version, video_id)
    out_path, meta_path = _stream_paths(version, video_id)
    tmp_path = out_path + '.building'
    try:
        contract_address = _lighttube_contract_for_version(version)
        if not contract_address:
            raise Exception(f'LightTube {version} contract not configured on relay')
        w3_local     = Web3(Web3.HTTPProvider(RPC_URL))
        total_chunks = _get_video_total_chunks_on_chain(w3_local, contract_address, video_id)
        _stream_set_build(key, status='building', progress=0, total=total_chunks, error=None)

        mime_type = 'video/mp4'
        carry     = ['']
        fetched   = 0
        with open(tmp_path, 'wb') as outf:
            for start in range(0, total_chunks, _STREAM_FETCH_BATCH):
                end = min(start + _STREAM_FETCH_BATCH, total_chunks)
                batch_indices = list(range(start, end))
                with concurrent.futures.ThreadPoolExecutor(max_workers=_STREAM_FETCH_BATCH) as pool:
                    futures = {
                        ci: pool.submit(_fetch_lt_chunk_string, w3_local, contract_address, video_id, ci)
                        for ci in batch_indices
                    }
                    for ci in batch_indices:
                        chunk_str = futures[ci].result()
                        if not chunk_str:
                            raise Exception(f'Chunk {ci} missing on-chain for video {video_id}')
                        if ci == 0 and chunk_str.startswith('data:'):
                            m = chunk_str.split(';', 1)[0]
                            if m.startswith('data:'):
                                mime_type = m[5:] or mime_type
                        _append_chunk_string_to_file(outf, chunk_str, carry)
                        fetched += 1
                outf.flush()
                try:
                    nbytes_now = os.path.getsize(tmp_path)
                except Exception:
                    nbytes_now = 0
                _stream_set_build(key, progress=fetched, total=total_chunks, bytes=nbytes_now)
                if fetched % 500 == 0 or fetched == total_chunks:
                    print(f"[stream] {key}: assembled {fetched}/{total_chunks} chunks")
            if carry[0]:
                padded = carry[0] + '=' * ((4 - len(carry[0]) % 4) % 4)
                outf.write(base64.b64decode(padded))

        os.replace(tmp_path, out_path)
        # FastStart: move moov atom to front so mobile browsers can play without seeking to end
        if mime_type == 'video/mp4':
            _apply_faststart(out_path, key)
        nbytes = os.path.getsize(out_path)
        _stream_save_meta(meta_path, total_chunks, nbytes, mime_type)
        _stream_set_build(key, status='ready', progress=total_chunks, total=total_chunks, mime=mime_type, bytes=nbytes)
        print(f"[stream] {key}: ready ({nbytes:,} bytes)")
        # Mobile uploads often send no client thumbnail — grab a frame from the assembled file.
        try:
            ver = key.split('-')[1] if key.startswith('lighttube-') else 'v3'
            vid = key.split('-')[-1]
            _maybe_auto_thumb(ver, vid, out_path, client_supplied=False)
        except Exception as te:
            print(f"[lt-thumb] stream-ready hook failed (non-fatal): {te}")
    except Exception as e:
        try:
            if os.path.isfile(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        _stream_set_build(key, status='error', error=str(e), error_at=time.time())
        print(f"[stream] {key}: build failed — {e}")


def _ensure_stream_build_started(version, video_id):
    key = _stream_cache_key(version, video_id)
    out_path, meta_path = _stream_paths(version, video_id)
    if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
        meta = _stream_load_meta(meta_path) or {}
        _stream_set_build(key, status='ready', progress=meta.get('totalChunks', 0),
                          total=meta.get('totalChunks', 0), mime=meta.get('mime', 'video/mp4'),
                          bytes=meta.get('bytes', os.path.getsize(out_path)))
        return _stream_get_build(key)

    with _stream_builds_lock:
        state = _stream_builds.get(key)
        if state and state.get('status') in ('building', 'ready'):
            return state
        _stream_builds[key] = {'status': 'starting', 'progress': 0, 'total': 0, 'error': None}
        t = threading.Thread(target=_assemble_lighttube_stream, args=(version, video_id), daemon=True)
        t.start()
    return _stream_get_build(key)


def _orcavault_contract_for_version(version):
    if version == 'v3':
        return V3_CONTRACT_ADDRESS or None
    if version == 'v2':
        return ORCAVAULT_V2_ADDRESS or None
    return None


def _ov_stream_cache_key(version, memory_id):
    return f"orcavault-{version}-{memory_id}"


def _ov_stream_paths(version, memory_id):
    key  = _ov_stream_cache_key(version, memory_id)
    os.makedirs(OV_STREAM_CACHE_DIR, exist_ok=True)
    base = os.path.join(OV_STREAM_CACHE_DIR, key)
    return base + '.bin', base + '.meta.json'


def _ov_stream_save_meta(meta_path, total_chunks, nbytes, mime, mem_type=''):
    with open(meta_path, 'w', encoding='utf-8') as f:
        json.dump({
            'totalChunks': total_chunks,
            'bytes':       nbytes,
            'mime':        mime,
            'memType':     mem_type,
            'built_at':    int(time.time()),
        }, f)


def _get_ov_memory_created(w3_conn, contract_address, memory_id):
    """Read MemoryCreated for totalChunks + mediaType."""
    from eth_abi import decode as abi_decode
    addr        = Web3.to_checksum_address(contract_address)
    event_topic = '0x' + w3_conn.keccak(
        text='MemoryCreated(uint256,address,string,string,string,uint256,string,uint256)'
    ).hex()
    memory_topic = '0x' + hex(memory_id)[2:].zfill(64)
    logs = w3_conn.eth.get_logs({
        'fromBlock': 0,
        'toBlock':   'latest',
        'address':   addr,
        'topics':    [event_topic, memory_topic],
    })
    if not logs:
        raise Exception(f'OrcaVault memory {memory_id} not found on-chain')
    data = logs[0]['data']
    if isinstance(data, str):
        data = bytes.fromhex(data[2:])
    _title, _desc, media_type, total_chunks, _template, _ts = abi_decode(
        ['string', 'string', 'string', 'uint256', 'string', 'uint256'], data
    )
    return int(total_chunks), str(media_type)


def _fetch_ov_chunk_string(w3_conn, contract_address, memory_id, chunk_index, from_block=0):
    """Fetch one ChunkStored payload for a memory chunk index (latest event wins)."""
    from eth_abi import decode as abi_decode
    addr         = Web3.to_checksum_address(contract_address)
    event_topic  = '0x' + w3_conn.keccak(text='ChunkStored(uint256,uint256,uint256,string)').hex()
    memory_topic = '0x' + hex(memory_id)[2:].zfill(64)
    chunk_topic  = '0x' + hex(chunk_index)[2:].zfill(64)
    logs = []
    try:
        logs = w3_conn.eth.get_logs({
            'fromBlock': from_block,
            'toBlock':   'latest',
            'address':   addr,
            'topics':    [event_topic, memory_topic, chunk_topic],
        })
    except Exception:
        logs = []
    if not logs:
        try:
            latest = w3_conn.eth.block_number
            recent_from = max(from_block, latest - 500_000)
            if recent_from > from_block:
                logs = w3_conn.eth.get_logs({
                    'fromBlock': recent_from,
                    'toBlock':   'latest',
                    'address':   addr,
                    'topics':    [event_topic, memory_topic, chunk_topic],
                })
        except Exception:
            logs = []
    if not logs:
        return None
    log  = logs[-1]
    data = log['data']
    if isinstance(data, str):
        data = bytes.fromhex(data[2:])
    _total, chunk_data = abi_decode(['uint256', 'string'], data)
    return chunk_data


def _assemble_orcavault_stream(version, memory_id):
    """Build cached media file from on-chain OrcaVault chunks — low RAM, batched RPC."""
    key = _ov_stream_cache_key(version, memory_id)
    out_path, meta_path = _ov_stream_paths(version, memory_id)
    tmp_path = out_path + '.building'
    try:
        contract_address = _orcavault_contract_for_version(version)
        if not contract_address:
            raise Exception(f'OrcaVault {version} contract not configured on relay')
        w3_local = Web3(Web3.HTTPProvider(RPC_URL))
        total_chunks, mem_type = _get_ov_memory_created(w3_local, contract_address, memory_id)
        _stream_set_build(key, status='building', progress=0, total=total_chunks, error=None)

        mime_type = 'application/octet-stream'
        carry     = ['']
        fetched   = 0
        with open(tmp_path, 'wb') as outf:
            for start in range(0, total_chunks, _STREAM_FETCH_BATCH):
                end = min(start + _STREAM_FETCH_BATCH, total_chunks)
                batch_indices = list(range(start, end))
                with concurrent.futures.ThreadPoolExecutor(max_workers=_STREAM_FETCH_BATCH) as pool:
                    futures = {
                        ci: pool.submit(_fetch_ov_chunk_string, w3_local, contract_address, memory_id, ci)
                        for ci in batch_indices
                    }
                    for ci in batch_indices:
                        chunk_str = futures[ci].result()
                        if not chunk_str:
                            raise Exception(f'Chunk {ci} missing on-chain for memory {memory_id}')
                        if ci == 0 and chunk_str.startswith('data:'):
                            m = chunk_str.split(';', 1)[0]
                            if m.startswith('data:'):
                                mime_type = m[5:] or mime_type
                        _append_chunk_string_to_file(outf, chunk_str, carry)
                        fetched += 1
                outf.flush()
                try:
                    nbytes_now = os.path.getsize(tmp_path)
                except Exception:
                    nbytes_now = 0
                _stream_set_build(key, progress=fetched, total=total_chunks, bytes=nbytes_now)
                if fetched % 500 == 0 or fetched == total_chunks:
                    print(f"[ov-stream] {key}: assembled {fetched}/{total_chunks} chunks")
            if carry[0]:
                padded = carry[0] + '=' * ((4 - len(carry[0]) % 4) % 4)
                outf.write(base64.b64decode(padded))

        os.replace(tmp_path, out_path)
        # FastStart: move moov atom to front for mobile MP4 playback
        if mime_type == 'video/mp4':
            _apply_faststart(out_path, key)
        nbytes = os.path.getsize(out_path)
        _ov_stream_save_meta(meta_path, total_chunks, nbytes, mime_type, mem_type)
        _stream_set_build(key, status='ready', progress=total_chunks, total=total_chunks,
                          mime=mime_type, bytes=nbytes, memType=mem_type)
        print(f"[ov-stream] {key}: ready ({nbytes:,} bytes, {mime_type})")
    except Exception as e:
        try:
            if os.path.isfile(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        _stream_set_build(key, status='error', error=str(e))
        print(f"[ov-stream] {key}: build failed — {e}")


def _ensure_ov_stream_build_started(version, memory_id):
    key = _ov_stream_cache_key(version, memory_id)
    out_path, meta_path = _ov_stream_paths(version, memory_id)
    if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
        meta = _stream_load_meta(meta_path) or {}
        _stream_set_build(key, status='ready', progress=meta.get('totalChunks', 0),
                          total=meta.get('totalChunks', 0), mime=meta.get('mime', 'application/octet-stream'),
                          bytes=meta.get('bytes', os.path.getsize(out_path)),
                          memType=meta.get('memType', ''))
        return _stream_get_build(key)

    with _stream_builds_lock:
        state = _stream_builds.get(key)
        if state and state.get('status') in ('building', 'ready'):
            return state
        _stream_builds[key] = {'status': 'starting', 'progress': 0, 'total': 0, 'error': None}
        t = threading.Thread(target=_assemble_orcavault_stream, args=(version, memory_id), daemon=True)
        t.start()
    return _stream_get_build(key)


def _lcai_gas_price():
    """Fixed low gas price matching original LightTube uploads (fractions of a cent per chunk)."""
    return LT_CHUNK_GAS_PRICE_WEI


def _cap_gas_price(gas_limit, gas_price):
    """Keep gas_limit * gas_price under the chain's 1 LCAI tx-fee cap."""
    if gas_limit <= 0:
        return gas_price
    max_price = LT_TX_FEE_CAP_WEI // gas_limit
    return min(int(gas_price), max_price)


def _gas_with_buffer(est):
    """estimate × 1.25 + 50k, never below estimate, never above MAX."""
    buffered = int(est * 1.25) + 50_000
    return min(max(buffered, int(est) + 1), LT_CHUNK_GAS_MAX)


def _estimate_chunk_gas(w3_conn, contract, video_id, chunk_index, chunk_data, from_address):
    """Estimate gas for one addVideoChunkFor; must clear calldata floor (~4.6M)."""
    try:
        built = contract.functions.addVideoChunkFor(
            video_id, chunk_index, chunk_data
        ).build_transaction({
            'from': from_address,
            'nonce': w3_conn.eth.get_transaction_count(from_address, 'latest'),
            'gas': LT_CHUNK_GAS_MAX,  # envelope must exceed floor or estimate_gas itself reverts
            'gasPrice': _lcai_gas_price(),
            'chainId': CHAIN_ID,
        })
        est = w3_conn.eth.estimate_gas(built)
        return _gas_with_buffer(est)
    except Exception as e:
        print(f"[lt-gas] estimate failed, using default {LT_CHUNK_GAS_DEFAULT}: {e}")
        return LT_CHUNK_GAS_DEFAULT


def _wait_tx_receipt(w3_conn, tx_hash, timeout=900):
    """Poll for a transaction receipt; Lightchain can take several minutes per tx."""
    deadline = time.time() + timeout
    tx_hex   = tx_hash.hex() if hasattr(tx_hash, 'hex') else str(tx_hash)
    while time.time() < deadline:
        try:
            return w3_conn.eth.get_transaction_receipt(tx_hash)
        except Exception:
            pass
        try:
            return w3_conn.eth.wait_for_transaction_receipt(tx_hash, timeout=10)
        except Exception:
            time.sleep(5)
    raise Exception(f'Transaction {tx_hex} not in the chain after {timeout} seconds')


def _send_one_chunk_tx(video_id, chunk_index, chunk_data, nonce, gas_price, contract_address, receipt_timeout=900):
    """Send a single addVideoChunkFor transaction. Borrows a pooled Web3 connection."""
    w3t = _borrow_w3()
    try:
        ct         = w3t.eth.contract(address=Web3.to_checksum_address(contract_address), abi=LIGHTTUBE_V2_ABI)
        relay_acct = Account.from_key(RELAY_PRIVATE_KEY)
        gas_limit  = _estimate_chunk_gas(
            w3t, ct, video_id, chunk_index, chunk_data, relay_acct.address
        )
        gas_price  = _cap_gas_price(gas_limit, gas_price)
        tx = ct.functions.addVideoChunkFor(video_id, chunk_index, chunk_data).build_transaction({
            'from':     relay_acct.address,
            'nonce':    nonce,
            'gas':      gas_limit,
            'gasPrice': gas_price,
            'chainId':  CHAIN_ID,
        })
        signed  = relay_acct.sign_transaction(tx)
        tx_hash = w3t.eth.send_raw_transaction(signed.raw_transaction)
        return _wait_tx_receipt(w3t, tx_hash, timeout=receipt_timeout)
    finally:
        _return_w3(w3t)


def _do_lt_upload(job_id, user_wallet, title, description, category, data_uri, thumbnail_b64=None):
    """Background thread: chunk and store a video via LightTube relay functions (V3 preferred, V2 fallback)."""
    job = lt_upload_jobs[job_id]
    try:
        active_address = LIGHTTUBE_V3_ADDRESS or LIGHTTUBE_V2_ADDRESS
        if not active_address:
            raise Exception("No LightTube contract address configured (set LIGHTTUBE_V3_ADDRESS or LIGHTTUBE_V2_ADDRESS)")
        w3 = Web3(Web3.HTTPProvider(RPC_URL))
        relay_acct = Account.from_key(RELAY_PRIVATE_KEY)
        contract   = w3.eth.contract(
            address=Web3.to_checksum_address(active_address),
            abi=LIGHTTUBE_V2_ABI  # relay ABI identical for V2 and V3
        )
        chunks = [data_uri[i:i+CHUNK_SIZE] for i in range(0, len(data_uri), CHUNK_SIZE)]
        job['total'] = len(chunks)

        # ── initVideoFor ──────────────────────────────────────────────
        job['status'] = 'initializing'
        with _nonce_lock:
            nonce = w3.eth.get_transaction_count(relay_acct.address, 'pending')
            tx = contract.functions.initVideoFor(
                Web3.to_checksum_address(user_wallet), title, description, category, len(chunks)
            ).build_transaction({
                'from':     relay_acct.address,
                'nonce':    nonce,
                'gas':      LT_CHUNK_GAS_DEFAULT,
                'gasPrice': _lcai_gas_price(),
                'chainId':  CHAIN_ID,
            })
            try:
                tx['gas'] = _gas_with_buffer(w3.eth.estimate_gas(tx))
            except Exception:
                tx['gas'] = 500_000
            tx['gasPrice'] = _cap_gas_price(tx['gas'], _lcai_gas_price())
            signed  = w3.eth.account.sign_transaction(tx, RELAY_PRIVATE_KEY)
            tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
        receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)

        # Parse videoId from VideoCreated event
        ct_with_events = w3.eth.contract(
            address=Web3.to_checksum_address(active_address),
            abi=LIGHTTUBE_V2_ABI
        )
        logs    = ct_with_events.events.VideoCreated().process_receipt(receipt)
        video_id = int(logs[0]['args']['videoId'])
        job['videoId'] = video_id
        job['status']  = 'uploading'
        nonce += 1

        # Save thumbnail immediately after we know the videoId (non-fatal if it fails)
        if thumbnail_b64:
            try:
                prefix = "v3" if LIGHTTUBE_V3_ADDRESS else "v2"
                filename = f"{prefix}_{video_id}.jpg"
                if GITHUB_TOKEN:
                    save_thumbnail_github(filename, thumbnail_b64)
                else:
                    os.makedirs(LIGHTTUBE_THUMBS_DIR, exist_ok=True)
                    thumb_path = os.path.join(LIGHTTUBE_THUMBS_DIR, filename)
                    thumb_data = thumbnail_b64.split(',', 1)[1] if ',' in thumbnail_b64 else thumbnail_b64
                    with open(thumb_path, 'wb') as tf:
                        tf.write(base64.b64decode(thumb_data))
            except Exception as te:
                print(f"Thumbnail save failed (non-fatal): {te}")

        # ── addVideoChunkFor × N (adaptive parallel batches) ──────────────────
        _MAX_BATCH = 25   # never go above this
        _MIN_BATCH = 8    # never go below this
        batch_size = max(CHUNK_BATCH_SIZE, 20)  # start at 20 (or env var if higher)
        chunk_idx  = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=_MAX_BATCH) as pool:
            while chunk_idx < len(chunks):
                batch          = chunks[chunk_idx : chunk_idx + batch_size]
                gas_price      = int(w3.eth.gas_price * 1.2)  # 20% bump avoids underpricing
                future_map     = {}
                had_real_error = False

                # Fire all chunks in this batch simultaneously with pre-assigned nonces
                for j, chunk in enumerate(batch):
                    ci = chunk_idx + j
                    cn = nonce + j
                    f  = pool.submit(_send_one_chunk_tx, video_id, ci, chunk, cn, gas_price, active_address)
                    future_map[f] = (ci, cn, chunk)

                # Wait for all confirmations; retry any that failed
                for f in concurrent.futures.as_completed(future_map):
                    ci, cn, chunk = future_map[f]
                    try:
                        f.result()
                    except Exception as e:
                        err_str = str(e).lower()
                        if 'nonce too low' in err_str or 'already known' in err_str:
                            print(f"[WARNING] chunk {ci} got 'nonce too low' — may have been dropped by concurrent job. Marking as done.")
                        else:
                            had_real_error = True
                            # One retry with a fresh gas price
                            _send_one_chunk_tx(video_id, ci, chunk, cn, int(w3.eth.gas_price * 1.2), active_address)
                    job['progress'] += 1

                nonce     += len(batch)
                chunk_idx += len(batch)

                # Adaptive sizing: grow on clean batch, shrink on real errors
                if had_real_error:
                    batch_size = max(batch_size - 5, _MIN_BATCH)
                    print(f"[upload] batch error — backing off to {batch_size} chunks/batch")
                else:
                    batch_size = min(batch_size + 3, _MAX_BATCH)
                    print(f"[upload] clean batch — stepping up to {batch_size} chunks/batch")

        job['status'] = 'complete'
    except Exception as e:
        job['status'] = 'error'
        job['error']  = str(e)
        print(f"LightTube upload error [{job_id}]: {e}")


@app.route('/api/lighttube/upload', methods=['POST'])
def lighttube_upload():
    """
    Relay-upload a video to LightTubeV2 on behalf of a user wallet.
    Form fields: wallet, signature, title, description, category, timestamp
    File field:  video  (multipart/form-data)
    """
    # Maintenance mode — block all uploads
    if LIGHTTUBE_MAINTENANCE:
        return jsonify({'error': 'LightTube is temporarily offline for maintenance. Please check back soon.'}), 503

    wallet     = request.form.get('wallet', '').strip().lower()
    signature  = request.form.get('signature', '').strip()
    title      = request.form.get('title', '').strip()
    description= request.form.get('description', '').strip()
    category   = request.form.get('category', 'Other').strip()
    timestamp  = request.form.get('timestamp', '').strip()
    video_file = request.files.get('video')
    thumbnail  = request.form.get('thumbnail', '').strip() or None

    if not wallet or not signature or not title or not video_file:
        return jsonify({'error': 'Missing required fields'}), 400

    # Permanent wallet ban check — env var + GitHub-backed list
    if wallet in BANNED_WALLETS or wallet in get_banned_wallets_gh():
        return jsonify({'error': 'This wallet has been banned from LightTube.'}), 403

    # Verify wallet signature
    message = f"Upload to LightTube\nTitle: {title}\nWallet: {wallet}\nTimestamp: {timestamp}"
    try:
        msg       = encode_defunct(text=message)
        recovered = Account.recover_message(msg, signature=signature).lower()
        if recovered != wallet:
            return jsonify({'error': 'Signature does not match wallet'}), 401
        stale = _reject_stale_sig(timestamp, signature)
        if stale:
            return stale
    except Exception as e:
        return jsonify({'error': f'Signature error: {e}'}), 401

    # Build base64 data URI
    mime      = video_file.content_type or 'video/mp4'
    raw_bytes = video_file.read()
    data_uri  = f"data:{mime};base64,{base64.b64encode(raw_bytes).decode()}"

    # Launch background upload
    job_id = str(uuid.uuid4())
    lt_upload_jobs[job_id] = {
        'status': 'pending', 'progress': 0, 'total': 0, 'videoId': None, 'error': None
    }
    t = threading.Thread(target=_do_lt_upload,
                         args=(job_id, wallet, title, description, category, data_uri, thumbnail),
                         daemon=True)
    t.start()
    return jsonify({'jobId': job_id})


@app.route('/api/lighttube/upload-init', methods=['POST'])
def lighttube_upload_init():
    """
    Initialize a chunked upload session (for large files that would timeout as a single POST).
    JSON body: {wallet, signature, timestamp, title, description, category, totalPieces, fileName, thumbnail}
    Returns: {jobId}
    """
    if LIGHTTUBE_MAINTENANCE:
        return jsonify({'error': 'LightTube is temporarily offline for maintenance. Please check back soon.'}), 503

    # Support both JSON body (normal upload) and multipart/form-data (repair mode)
    data = request.get_json(force=True, silent=True) or {}
    form = request.form

    def _field(key, default=''):
        """Read from form data first, fall back to JSON body."""
        v = form.get(key) or data.get(key) or default
        return (v if isinstance(v, str) else str(v or default)).strip()

    wallet       = _field('wallet').lower()
    signature    = _field('signature')
    title        = _field('title')
    description  = _field('description')
    category     = _field('category', 'Other') or 'Other'
    timestamp    = _field('timestamp')
    total_pieces = int(form.get('totalPieces', data.get('totalPieces', 0)) or 0)
    file_name    = _field('fileName', 'video.mp4') or 'video.mp4'
    thumbnail    = _field('thumbnail') or None
    repair_video_id_str = _field('repairVideoId')
    repair_video_id = int(repair_video_id_str) if repair_video_id_str else None

    contract_version = (_field('contractVersion', 'v3') or 'v3').lower()

    if repair_video_id is not None:
        # Repair mode — admin OR on-chain uploader (wallet signature)
        admin_key = _field('adminKey')
        is_admin_repair = (
            LIGHTTUBE_ADMIN_KEY
            and admin_key
            and admin_key == LIGHTTUBE_ADMIN_KEY
        )
        if is_admin_repair:
            pass  # admin path — no wallet sig required
        else:
            if not wallet or not signature or not timestamp:
                return jsonify({'error': 'Connect wallet and sign to repair your video'}), 401
            if wallet in BANNED_WALLETS or wallet in get_banned_wallets_gh():
                return jsonify({'error': 'This wallet has been banned from LightTube.'}), 403
            message = (
                f"Repair LightTube video\nVideo ID: {repair_video_id}\n"
                f"Wallet: {wallet}\nTimestamp: {timestamp}"
            )
            try:
                msg       = encode_defunct(text=message)
                recovered = Account.recover_message(msg, signature=signature).lower()
                if recovered != wallet:
                    return jsonify({'error': 'Signature does not match wallet'}), 401
                stale = _reject_stale_sig(timestamp, signature)
                if stale:
                    return stale
            except Exception as e:
                return jsonify({'error': f'Signature error: {e}'}), 401
            ok, err = _verify_lt_video_uploader(repair_video_id, wallet, contract_version)
            if not ok:
                return jsonify({'error': err}), 403
        if not total_pieces:
            return jsonify({'error': 'totalPieces required'}), 400
        _prune_stale_lt_jobs()
        active = _active_lt_job()
        if active:
            return jsonify({
                'error': 'Another upload/repair is already running on the relay. '
                         'Wait for it to finish, or click Force Restart below.',
                'stuck': True,
            }), 409
    else:
        # Normal upload mode — validate wallet, title, and signature
        if not wallet or not signature or not title or not total_pieces:
            return jsonify({'error': 'Missing required fields'}), 400

        # Permanent wallet ban check — same as existing upload endpoint
        if wallet in BANNED_WALLETS or wallet in get_banned_wallets_gh():
            return jsonify({'error': 'This wallet has been banned from LightTube.'}), 403

        # Verify wallet signature — same message format as existing upload endpoint
        message = f"Upload to LightTube\nTitle: {title}\nWallet: {wallet}\nTimestamp: {timestamp}"
        try:
            msg       = encode_defunct(text=message)
            recovered = Account.recover_message(msg, signature=signature).lower()
            if recovered != wallet:
                return jsonify({'error': 'Signature does not match wallet'}), 401
            stale = _reject_stale_sig(timestamp, signature)
            if stale:
                return stale
        except Exception as e:
            return jsonify({'error': f'Signature error: {e}'}), 401

        # Busy before the fee, so a full relay does not record the payment.
        if _relay_blockchain_busy():
            return _relay_busy_error()

        # ── Fee verification (normal uploads only; repairs stay free) ──
        payment_tx = _field('paymentTxHash')
        fee_err = _verify_native_lcai_fee(
            wallet, payment_tx, LIGHTTUBE_FEE_USD, LIGHTTUBE_FEE_WALLET,
            _load_ltube_used_tx, _save_ltube_used_tx)
        if fee_err:
            return fee_err

    file_size = int(form.get('fileSize', data.get('fileSize', 0)) or 0)
    piece_size = int(form.get('pieceSize', data.get('pieceSize', 0)) or 0)
    if piece_size <= 0 and total_pieces > 0 and file_size > 0:
        piece_size = (file_size + total_pieces - 1) // total_pieces
    job_id    = str(uuid.uuid4())

    # Repair cache hit — skip 2 GB re-upload when Railway restarts mid-repair.
    if repair_video_id is not None and file_size > 0:
        cache_path = _repair_cache_path(repair_video_id, file_size)
        if os.path.isfile(cache_path) and os.path.getsize(cache_path) == file_size:
            lt_upload_jobs[job_id] = {
                'status':          'initializing',
                'progress':        0,
                'total':           0,
                'videoId':         None,
                'error':           None,
                'pieces_received': total_pieces,
                'total_pieces':    total_pieces,
                'tmp_path':        cache_path,
                'wallet':          wallet,
                'title':           title,
                'description':     description,
                'category':        category,
                'file_name':       file_name,
                'thumbnail':       thumbnail,
                'repair_video_id': repair_video_id,
                'contract_version': contract_version,
                'from_cache':      True,
                'started_at':      time.time(),
            }
            t = threading.Thread(target=_process_chunked_upload, args=(job_id,), daemon=True)
            t.start()
            print(f"[repair] job {job_id}: using cached file for video {repair_video_id} ({file_size} bytes)")
            return jsonify({'jobId': job_id, 'cached': True})

    # Create a temp file to receive the incoming pieces (pre-size if known for parallel seeks)
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix='.tmp')
    if file_size > 0:
        try:
            tmp.truncate(file_size)
        except Exception:
            pass
    tmp.close()

    lt_upload_jobs[job_id] = {
        'status':          'receiving',
        'progress':        0,
        'total':           0,
        'videoId':         None,
        'error':           None,
        'pieces_received': 0,
        'pieces_got':      set(),
        'total_pieces':    total_pieces,
        'piece_size':      piece_size,
        'tmp_path':        tmp.name,
        'wallet':          wallet,
        'title':           title,
        'description':     description,
        'category':        category,
        'file_name':       file_name,
        'thumbnail':       thumbnail,
        'repair_video_id': repair_video_id,
        'contract_version': contract_version,
        'file_size':       file_size,
        'started_at':      time.time(),
    }
    print(f"[lt-upload] init job={job_id} pieces={total_pieces} size={file_size} piece_size={piece_size}")
    return jsonify({'jobId': job_id})


@app.route('/api/lighttube/cancel-jobs', methods=['POST'])
def lighttube_cancel_jobs():
    """Admin: force-clear stuck in-memory upload/repair jobs so a new repair can start."""
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured on server'}), 500
    data = request.get_json(force=True, silent=True) or {}
    admin_key = (data.get('adminKey') or request.form.get('adminKey') or '').strip()
    if admin_key != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    n = _cancel_all_lt_jobs('Force-cancelled — safe to start repair again')
    return jsonify({'ok': True, 'cancelled': n})


@app.route('/api/lighttube/upload-piece', methods=['POST'])
def lighttube_upload_piece():
    """
    Write one binary piece into a chunked upload session (supports parallel pieces).
    Form fields: jobId (string), pieceIndex (int), piece (file/blob)
    Returns: {ok: true, piecesReceived: N}
    """
    job_id     = request.form.get('jobId', '').strip()
    piece_file = request.files.get('piece')
    try:
        piece_index = int(request.form.get('pieceIndex', -1))
    except (TypeError, ValueError):
        piece_index = -1

    if not job_id or not piece_file:
        return jsonify({'error': 'Missing jobId or piece'}), 400

    job = lt_upload_jobs.get(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404

    if job['status'] != 'receiving':
        return jsonify({'error': 'Job not in receiving state'}), 400

    data = piece_file.read()
    if not data:
        return jsonify({'error': 'Empty piece'}), 400

    lock = _job_piece_lock(job_id)
    with lock:
        got = job.setdefault('pieces_got', set())
        if piece_index in got:
            return jsonify({'ok': True, 'piecesReceived': len(got), 'duplicate': True})

        piece_size = int(job.get('piece_size') or 0)
        # Prefer seek-by-index for parallel uploads; fall back to append for old clients
        if piece_index >= 0 and piece_size > 0:
            with open(job['tmp_path'], 'r+b') as f:
                f.seek(piece_index * piece_size)
                f.write(data)
        elif piece_index >= 0 and job.get('file_size'):
            # Derive nominal piece size from fileSize / totalPieces
            tp = max(int(job.get('total_pieces') or 1), 1)
            ps = (int(job['file_size']) + tp - 1) // tp
            job['piece_size'] = ps
            with open(job['tmp_path'], 'r+b') as f:
                f.seek(piece_index * ps)
                f.write(data)
        else:
            with open(job['tmp_path'], 'ab') as f:
                f.write(data)

        got.add(piece_index if piece_index >= 0 else len(got))
        job['pieces_received'] = len(got)
        pieces_received = job['pieces_received']
        done = pieces_received >= job['total_pieces']

        print(f"[lt-upload] piece job={job_id} idx={piece_index} bytes={len(data)} got={pieces_received}/{job['total_pieces']}")
        if done:
            repair_vid = job.get('repair_video_id')
            if repair_vid is not None and not job.get('from_cache'):
                try:
                    fsize     = os.path.getsize(job['tmp_path'])
                    cache_dst = _repair_cache_path(repair_vid, fsize)
                    shutil.copy2(job['tmp_path'], cache_dst)
                    print(f"[repair] cached video {repair_vid} file ({fsize} bytes) → {cache_dst}")
                except Exception as err:
                    print(f"[repair] cache save failed: {err}")
            job['status'] = 'initializing'
            t = threading.Thread(target=_process_chunked_upload, args=(job_id,), daemon=True)
            t.start()

    return jsonify({'ok': True, 'piecesReceived': pieces_received})


def _process_chunked_upload(job_id):
    """
    Background thread: base64-encode the assembled temp file and submit it to the
    blockchain exactly the same way _do_lt_upload() does — same contract calls,
    same adaptive parallel batching, same thumbnail handling.
    """
    job      = lt_upload_jobs[job_id]
    tmp_path = job['tmp_path']
    try:
        repair_video_id = job.get('repair_video_id')
        if repair_video_id is not None:
            active_address = _lighttube_contract_for_version(job.get('contract_version', 'v3'))
        else:
            active_address = LIGHTTUBE_V3_ADDRESS or LIGHTTUBE_V2_ADDRESS
        if not active_address:
            raise Exception("No LightTube contract address configured (set LIGHTTUBE_V3_ADDRESS or LIGHTTUBE_V2_ADDRESS)")

        w3_local   = Web3(Web3.HTTPProvider(RPC_URL))
        relay_acct = Account.from_key(RELAY_PRIVATE_KEY)
        contract   = w3_local.eth.contract(
            address=Web3.to_checksum_address(active_address),
            abi=LIGHTTUBE_V2_ABI  # relay ABI is identical for V2 and V3
        )

        # ── REPAIR MODE: scan blockchain BEFORE loading 2 GB into RAM ────────
        if repair_video_id is not None:
            job['status'] = 'repairing'
            job['phase']  = 'scanning'
            print(f"[repair] job {job_id}: scanning blockchain before file encode…")
            try:
                present_set = _scan_video_chunk_indices(w3_local, active_address, repair_video_id)
            except Exception as e:
                raise Exception(f'Failed to query blockchain events: {e}')

            job['phase'] = 'encoding'
            print(f"[repair] job {job_id}: streaming base64 encode to disk (no 2 GB RAM load)…")
            mime     = _mime_for_filename(job.get('file_name'))
            prefix   = 'data:' + mime + ';base64,'
            b64_path = tmp_path + '.b64'
            _stream_b64_to_file(tmp_path, b64_path)
            b64_len      = os.path.getsize(b64_path)
            data_uri_len = len(prefix) + b64_len
            num_chunks   = (data_uri_len + CHUNK_SIZE - 1) // CHUNK_SIZE

            def _chunk_at(ci):
                return _data_uri_chunk_at(ci, prefix, b64_path, b64_len)

            chain_total = _get_video_total_chunks_on_chain(w3_local, active_address, repair_video_id)
            print(f"[repair] video {repair_video_id}: found {len(present_set)}/{num_chunks} chunks on-chain after adaptive scan (chain totalChunks={chain_total})")
            if num_chunks != chain_total:
                raise Exception(
                    f'File produces {num_chunks} chunks but video {repair_video_id} expects '
                    f'{chain_total} on-chain. Wrong file or wrong video ID?'
                )

            missing_indices = sorted(i for i in (set(range(num_chunks)) - present_set) if i < chain_total)
            job['total']         = len(missing_indices)
            job['missing_count'] = len(missing_indices)
            job['present_count'] = num_chunks - len(missing_indices)
            job['total_chunks']  = num_chunks
            job['videoId']       = repair_video_id

            if not missing_indices:
                job['status'] = 'complete'
                print(f"[repair] job {job_id}: all {num_chunks} chunks present — nothing to repair")
                try:
                    os.unlink(tmp_path)
                except Exception:
                    pass
                return

            print(f"[repair] job {job_id}: {len(missing_indices)} missing chunks for video {repair_video_id}")

            # Pre-flight: relay wallet must have enough LCAI for gas
            relay_bal_wei = w3_local.eth.get_balance(relay_acct.address)
            gas_price_est  = _lcai_gas_price()
            cost_per_chunk = LT_CHUNK_GAS_DEFAULT * gas_price_est
            total_cost_wei = cost_per_chunk * len(missing_indices)
            bal_lcai  = float(w3_local.from_wei(relay_bal_wei, 'ether'))
            need_lcai = float(w3_local.from_wei(total_cost_wei, 'ether'))
            affordable = relay_bal_wei // cost_per_chunk if cost_per_chunk else 0
            print(f"[repair] relay balance {bal_lcai:.4f} LCAI — need ~{need_lcai:.2f} LCAI for {len(missing_indices)} chunks (~{affordable} affordable)")
            if affordable < 1:
                raise Exception(
                    f'Relay wallet has only {bal_lcai:.4f} LCAI but repair needs ~{need_lcai:.2f} LCAI gas '
                    f'for {len(missing_indices)} chunks. Fund {relay_acct.address} with LCAI and retry.'
                )

            job['phase'] = 'uploading'
            _do_repair_upload(job_id, repair_video_id, _chunk_at, missing_indices, active_address)
            for path in (tmp_path, b64_path):
                try:
                    os.unlink(path)
                except Exception:
                    pass
            return

        # ── NORMAL UPLOAD MODE ────────────────────────────────────────────────
        with open(tmp_path, 'rb') as f:
            raw = f.read()
        fn = job.get('file_name', 'video.mp4').lower()
        if fn.endswith('.mp4'):
            mime = 'video/mp4'
        elif fn.endswith('.mov'):
            mime = 'video/quicktime'
        elif fn.endswith('.webm'):
            mime = 'video/webm'
        elif fn.endswith('.gif'):
            mime = 'image/gif'
        else:
            mime = 'video/mp4'
        data_uri = 'data:' + mime + ';base64,' + base64.b64encode(raw).decode('ascii')
        del raw
        chunks = [data_uri[i:i+CHUNK_SIZE] for i in range(0, len(data_uri), CHUNK_SIZE)]

        job['total']  = len(chunks)
        job['status'] = 'queued'

        # ── Blockchain phase — exclusive relay-wallet lock (one upload at a time) ──
        with _relay_job_lock:
            job['status'] = 'initializing'

            # ── initVideoFor ──────────────────────────────────────────────────
            user_wallet = job['wallet']
            title       = job['title']
            description = job['description']
            category    = job['category']
            with _nonce_lock:
                nonce = w3_local.eth.get_transaction_count(relay_acct.address, 'pending')
                tx = contract.functions.initVideoFor(
                    Web3.to_checksum_address(user_wallet), title, description, category, len(chunks)
                ).build_transaction({
                    'from':     relay_acct.address,
                    'nonce':    nonce,
                    'gas':      LT_CHUNK_GAS_DEFAULT,
                    'gasPrice': _lcai_gas_price(),
                    'chainId':  CHAIN_ID,
                })
                try:
                    tx['gas'] = _gas_with_buffer(w3_local.eth.estimate_gas(tx))
                except Exception:
                    tx['gas'] = 500_000
                tx['gasPrice'] = _cap_gas_price(tx['gas'], _lcai_gas_price())
                signed  = w3_local.eth.account.sign_transaction(tx, RELAY_PRIVATE_KEY)
                tx_hash = w3_local.eth.send_raw_transaction(signed.raw_transaction)
            receipt = w3_local.eth.wait_for_transaction_receipt(tx_hash, timeout=60)

            # Parse videoId from VideoCreated event
            ct_with_events = w3_local.eth.contract(
                address=Web3.to_checksum_address(active_address),
                abi=LIGHTTUBE_V2_ABI
            )
            logs     = ct_with_events.events.VideoCreated().process_receipt(receipt)
            video_id = int(logs[0]['args']['videoId'])
            job['videoId'] = video_id
            job['status']  = 'uploading'
            nonce += 1

            # Save thumbnail immediately after we have the videoId (non-fatal if it fails)
            thumbnail_b64 = job.get('thumbnail')
            if thumbnail_b64:
                try:
                    prefix   = "v3" if LIGHTTUBE_V3_ADDRESS else "v2"
                    filename = f"{prefix}_{video_id}.jpg"
                    if GITHUB_TOKEN:
                        save_thumbnail_github(filename, thumbnail_b64)
                    else:
                        os.makedirs(LIGHTTUBE_THUMBS_DIR, exist_ok=True)
                        thumb_path = os.path.join(LIGHTTUBE_THUMBS_DIR, filename)
                        thumb_data = thumbnail_b64.split(',', 1)[1] if ',' in thumbnail_b64 else thumbnail_b64
                        with open(thumb_path, 'wb') as tf:
                            tf.write(base64.b64decode(thumb_data))
                except Exception as te:
                    print(f"Thumbnail save failed (non-fatal): {te}")
            else:
                prefix = "v3" if LIGHTTUBE_V3_ADDRESS else "v2"
                _maybe_auto_thumb(prefix, video_id, tmp_path, client_supplied=False)

            # ── addVideoChunkFor × N (adaptive parallel batches) ────────────
            _MAX_BATCH = 25
            _MIN_BATCH = 8
            batch_size = max(CHUNK_BATCH_SIZE, 20)
            chunk_idx  = 0
            with concurrent.futures.ThreadPoolExecutor(max_workers=_MAX_BATCH) as pool:
                while chunk_idx < len(chunks):
                    batch          = chunks[chunk_idx : chunk_idx + batch_size]
                    gas_price      = _lcai_gas_price()
                    future_map     = {}
                    had_real_error = False

                    for j, chunk in enumerate(batch):
                        ci = chunk_idx + j
                        cn = nonce + j
                        f  = pool.submit(_send_one_chunk_tx, video_id, ci, chunk, cn, gas_price, active_address)
                        future_map[f] = (ci, cn, chunk)

                    for f in concurrent.futures.as_completed(future_map):
                        ci, cn, chunk = future_map[f]
                        try:
                            f.result()
                        except Exception as e:
                            err_str = str(e).lower()
                            if 'nonce too low' in err_str or 'already known' in err_str:
                                print(f"[WARNING] chunk {ci} got 'nonce too low' — retrying once.")
                                _send_one_chunk_tx(video_id, ci, chunk, cn, _lcai_gas_price(), active_address)
                            else:
                                had_real_error = True
                                _send_one_chunk_tx(video_id, ci, chunk, cn, _lcai_gas_price(), active_address)
                        job['progress'] += 1

                    nonce     += len(batch)
                    chunk_idx += len(batch)

                    if had_real_error:
                        batch_size = max(batch_size - 5, _MIN_BATCH)
                        print(f"[chunked-upload] batch error — backing off to {batch_size} chunks/batch")
                    else:
                        batch_size = min(batch_size + 3, _MAX_BATCH)
                        print(f"[chunked-upload] clean batch — stepping up to {batch_size} chunks/batch")

        job['status'] = 'complete'
        try:
            prefix = "v3" if LIGHTTUBE_V3_ADDRESS else "v2"
            vid = job.get('videoId')
            if vid is not None:
                _maybe_auto_thumb(prefix, vid, tmp_path, client_supplied=bool(job.get('thumbnail')))
        except Exception as te:
            print(f"[lt-thumb] complete hook failed (non-fatal): {te}")
        try:
            os.unlink(tmp_path)
        except Exception:
            pass

    except Exception as e:
        job['status'] = 'error'
        job['error']  = str(e)
        print(f"Chunked LightTube upload error [{job_id}]: {e}")
        try:
            os.unlink(tmp_path)
        except Exception:
            pass


def _do_repair_upload(job_id, video_id, chunk_source, missing_indices, active_address):
    """
    Background thread: submit only the missing chunks for a video repair job.
    chunk_source is either a list of chunk strings or a callable chunk_source(ci).
    """
    job = lt_upload_jobs[job_id]
    try:
        with _relay_job_lock:
            job['status']   = 'uploading'
            job['phase']    = 'uploading'
            job['repaired'] = 0
            job['failed']   = 0
            relay_acct = Account.from_key(RELAY_PRIVATE_KEY)
            w3_local   = Web3(Web3.HTTPProvider(RPC_URL))
            contract   = w3_local.eth.contract(
                address=Web3.to_checksum_address(active_address),
                abi=LIGHTTUBE_V2_ABI,
            )
            chain_total = _get_video_total_chunks_on_chain(w3_local, active_address, video_id)

            job['phase'] = 'flushing'
            flushed = _flush_stuck_relay_nonces(
                w3_local, relay_acct,
                repair_video_id=video_id,
                contract_address=active_address,
                job=job,
            )
            if flushed:
                print(f"[repair] job {job_id}: resolved {flushed} pending relay nonce(s) before upload")
            job['phase'] = 'uploading'

            def _get_chunk(ci):
                if callable(chunk_source):
                    return chunk_source(ci)
                return chunk_source[ci]

            for ci in missing_indices:
                if ci >= chain_total:
                    raise Exception(
                        f'Chunk {ci} is out of range for video {video_id} (totalChunks={chain_total}). '
                        f'Wrong video ID?'
                    )
                chunk_data = _get_chunk(ci)
                try:
                    contract.functions.addVideoChunkFor(video_id, ci, chunk_data).call(
                        {'from': relay_acct.address}
                    )
                except Exception as sim_err:
                    raise Exception(
                        f'Chunk {ci} would revert on-chain for video {video_id}: {sim_err}'
                    ) from sim_err

                with _nonce_lock:
                    # Use confirmed nonce — never stack txs in mempool when the chain is slow.
                    nonce     = w3_local.eth.get_transaction_count(relay_acct.address, 'latest')
                    gas_price = _lcai_gas_price()
                    receipt   = _send_one_chunk_tx(
                        video_id, ci, chunk_data, nonce, gas_price, active_address,
                        receipt_timeout=900,
                    )
                if receipt.get('status') != 1:
                    job['failed'] = job.get('failed', 0) + 1
                    raise Exception(f'Chunk {ci} transaction reverted on-chain')
                job['repaired'] = job.get('repaired', 0) + 1
                job['progress'] = job.get('progress', 0) + 1
                if job['progress'] % 25 == 0:
                    print(f"[repair] job {job_id}: {job['progress']}/{len(missing_indices)} chunks stored for video {video_id}")

            job['status'] = 'complete'
            print(f"[repair] job {job_id} complete — repaired {job['repaired']} chunks for video {video_id}")
    except Exception as e:
        job['status'] = 'error'
        job['error']  = str(e)
        print(f"Repair upload error [{job_id}]: {e}")



@app.route('/api/lighttube/upload-progress/<job_id>', methods=['GET'])
def lighttube_upload_progress(job_id):
    """Poll upload job status. Returns {status, progress, total, videoId, error}."""
    job = lt_upload_jobs.get(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    # Never jsonify the raw job: pieces_got is a set (TypeError → 500, bar looks stuck).
    got = job.get('pieces_got')
    return jsonify({
        'status':     job.get('status'),
        'progress':   job.get('progress', 0),
        'total':      job.get('total', 0),
        'videoId':    job.get('videoId'),
        'error':      job.get('error'),
        'piecesReceived': len(got) if isinstance(got, (set, list)) else job.get('pieces_received', 0),
        'totalPieces': job.get('total_pieces'),
    })


@app.route('/api/media/stream/lighttube/<version>/<int:video_id>/status', methods=['GET'])
def lighttube_stream_status(version, video_id):
    """Poll relay-side assembly of a LightTube video for HTTP Range streaming."""
    if not may_hand_out('lighttube', f'{version}-{video_id}'):
        return demo_miss()
    if version not in ('v2', 'v3'):
        return jsonify({'error': 'version must be v2 or v3'}), 400
    try:
        contract_address = _lighttube_contract_for_version(version)
        if not contract_address:
            return jsonify({'error': f'LightTube {version} not configured'}), 400

        key      = _stream_cache_key(version, video_id)
        build    = _stream_get_build(key)
        out_path, meta_path = _stream_paths(version, video_id)
        serve_path, complete, nbytes = _stream_media_path(out_path)

        if complete and serve_path:
            # File is assembled on disk. The in-memory build dict may be None here
            # (e.g. after a relay restart wiped the cache), so guard every build.get().
            meta = _stream_load_meta(meta_path) or {}
            total = int(meta.get('totalChunks') or (build or {}).get('total') or 0)
            if total <= 0:
                w3_local = Web3(Web3.HTTPProvider(RPC_URL))
                total = int(_get_video_total_chunks_on_chain(w3_local, contract_address, video_id))
            return jsonify(_stream_status_payload(
                'ready', total, total, meta.get('mime', 'video/mp4'), nbytes,
            ))

        if build and build.get('status') == 'error':
            err_at = float(build.get('error_at') or 0)
            if err_at and (time.time() - err_at) < _STREAM_ERROR_RETRY_SECS:
                return jsonify(_stream_status_payload(
                    'error', build.get('progress', 0), int(build.get('total') or 0),
                    build.get('mime', 'video/mp4'), build.get('bytes', nbytes),
                    error=build.get('error', 'Build failed'),
                )), 500
        if not build or build.get('status') not in ('building', 'ready', 'starting'):
            _ensure_stream_build_started(version, video_id)
            build = _stream_get_build(key) or {}

        total = int(build.get('total') or 0)
        if total <= 0:
            w3_local = Web3(Web3.HTTPProvider(RPC_URL))
            total = int(_get_video_total_chunks_on_chain(w3_local, contract_address, video_id))
            _stream_set_build(key, total=total)

        if build.get('status') == 'error':
            return jsonify(_stream_status_payload(
                'error', build.get('progress', 0), total,
                build.get('mime', 'video/mp4'), build.get('bytes', nbytes),
                error=build.get('error', 'Build failed'),
            )), 500

        if serve_path and not nbytes:
            nbytes = build.get('bytes', 0)
        return jsonify(_stream_status_payload(
            build.get('status', 'building'),
            build.get('progress', 0), total,
            build.get('mime', 'video/mp4'), nbytes or build.get('bytes', 0),
        ))
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/media/stream/lighttube/<version>/<int:video_id>', methods=['GET', 'HEAD'])
def lighttube_stream_media(version, video_id):
    """Stream assembled LightTube video with HTTP Range support (plain video src)."""
    if not may_hand_out('lighttube', f'{version}-{video_id}'):
        return demo_miss()
    if version not in ('v2', 'v3'):
        return jsonify({'error': 'version must be v2 or v3'}), 400
    try:
        out_path, meta_path = _stream_paths(version, video_id)
        serve_path, complete, nbytes = _stream_media_path(out_path)
        if not serve_path:
            contract_address = _lighttube_contract_for_version(version)
            if not contract_address:
                return jsonify({'error': f'LightTube {version} not configured'}), 400
            _ensure_stream_build_started(version, video_id)
            build = _stream_get_build(_stream_cache_key(version, video_id)) or {}
            total = int(build.get('total') or 0)
            if total <= 0:
                w3_local = Web3(Web3.HTTPProvider(RPC_URL))
                total = int(_get_video_total_chunks_on_chain(w3_local, contract_address, video_id))
            return jsonify(_stream_status_payload(
                build.get('status', 'building'), build.get('progress', 0), total,
                build.get('mime', 'video/mp4'), 0,
                error='Stream not ready yet',
            )), 503

        meta = (_stream_load_meta(meta_path) or {}) if complete else {}
        b    = _stream_get_build(_stream_cache_key(version, video_id)) or {}
        mime = meta.get('mime') or b.get('mime', 'video/mp4')
        return send_file(
            serve_path,
            mimetype=mime,
            conditional=True,
            download_name=f'lighttube-{version}-{video_id}.mp4',
        )
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/media/stream/orcavault/<version>/<int:memory_id>/status', methods=['GET'])
def orcavault_stream_status(version, memory_id):
    """Poll relay-side assembly of an OrcaVault chunked memory for HTTP Range streaming."""
    if not may_hand_out('orcavault', f'{version}-{memory_id}'):
        return demo_miss()
    if version not in ('v2', 'v3'):
        return jsonify({'error': 'version must be v2 or v3'}), 400
    try:
        contract_address = _orcavault_contract_for_version(version)
        if not contract_address:
            return jsonify({'error': f'OrcaVault {version} not configured'}), 400

        key      = _ov_stream_cache_key(version, memory_id)
        build    = _stream_get_build(key)
        out_path, meta_path = _ov_stream_paths(version, memory_id)
        serve_path, complete, nbytes = _stream_media_path(out_path)

        if complete and serve_path:
            # File is assembled on disk. The in-memory build dict may be None here
            # (e.g. after a relay restart wiped the cache), so guard every build.get().
            meta = _stream_load_meta(meta_path) or {}
            total = int(meta.get('totalChunks') or (build or {}).get('total') or 0)
            mem_type = meta.get('memType', (build or {}).get('memType', ''))
            if total <= 0:
                w3_local = Web3(Web3.HTTPProvider(RPC_URL))
                total, mem_type = _get_ov_memory_created(w3_local, contract_address, memory_id)
            return jsonify(_stream_status_payload(
                'ready', total, total, meta.get('mime', 'application/octet-stream'), nbytes,
                memType=mem_type or meta.get('memType', ''),
            ))

        if not build or build.get('status') not in ('building', 'ready', 'starting'):
            _ensure_ov_stream_build_started(version, memory_id)
            build = _stream_get_build(key) or {}

        total = int(build.get('total') or 0)
        mem_type = build.get('memType', '')
        if total <= 0:
            w3_local = Web3(Web3.HTTPProvider(RPC_URL))
            total, mem_type = _get_ov_memory_created(w3_local, contract_address, memory_id)
            _stream_set_build(key, total=total, memType=mem_type)

        if build.get('status') == 'error':
            return jsonify(_stream_status_payload(
                'error', build.get('progress', 0), total,
                build.get('mime', 'application/octet-stream'), build.get('bytes', nbytes),
                memType=mem_type or build.get('memType', ''),
                error=build.get('error', 'Build failed'),
            )), 500

        if serve_path and not nbytes:
            nbytes = build.get('bytes', 0)
        return jsonify(_stream_status_payload(
            build.get('status', 'building'),
            build.get('progress', 0), total,
            build.get('mime', 'application/octet-stream'), nbytes or build.get('bytes', 0),
            memType=mem_type or build.get('memType', ''),
        ))
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/media/stream/orcavault/<version>/<int:memory_id>', methods=['GET', 'HEAD'])
def orcavault_stream_media(version, memory_id):
    """Stream assembled OrcaVault memory with HTTP Range support (plain media src)."""
    if not may_hand_out('orcavault', f'{version}-{memory_id}'):
        return demo_miss()
    if version not in ('v2', 'v3'):
        return jsonify({'error': 'version must be v2 or v3'}), 400
    try:
        out_path, meta_path = _ov_stream_paths(version, memory_id)
        serve_path, complete, nbytes = _stream_media_path(out_path)
        if not serve_path:
            contract_address = _orcavault_contract_for_version(version)
            if not contract_address:
                return jsonify({'error': f'OrcaVault {version} not configured'}), 400
            _ensure_ov_stream_build_started(version, memory_id)
            build = _stream_get_build(_ov_stream_cache_key(version, memory_id)) or {}
            total = int(build.get('total') or 0)
            return jsonify(_stream_status_payload(
                build.get('status', 'building'), build.get('progress', 0), total,
                build.get('mime', 'application/octet-stream'), 0,
                error='Stream not ready yet',
            )), 503

        meta = (_stream_load_meta(meta_path) or {}) if complete else {}
        b    = _stream_get_build(_ov_stream_cache_key(version, memory_id)) or {}
        mime = meta.get('mime') or b.get('mime', 'application/octet-stream')
        return send_file(
            serve_path,
            mimetype=mime,
            conditional=True,
            download_name=f'orcavault-{version}-{memory_id}.bin',
        )
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ─── LightTube thumbnail endpoints ───────────────────────────────────────────

@app.route('/api/lighttube/thumb/<version>/<video_id>', methods=['GET'])
def lighttube_get_thumb(version, video_id):
    """Serve stored thumbnail for a LightTube video. version = v2 or v3."""
    if not may_hand_out('lighttube', f'{version}-{video_id}'):
        return demo_miss()
    if version not in ('v2', 'v3'):
        return '', 400
    thumb_path = os.path.join(LIGHTTUBE_THUMBS_DIR, f"{version}_{video_id}.jpg")
    if not os.path.exists(thumb_path):
        return '', 404
    return send_file(thumb_path, mimetype='image/jpeg')


@app.route('/api/lighttube/set-thumbnail', methods=['POST'])
def lighttube_set_thumbnail():
    """
    Allow a video uploader to set/update their video thumbnail.
    Body JSON: {videoId, contractVersion, wallet, signature, timestamp, thumbnail}
    thumbnail = base64 data URI (image/jpeg recommended, max ~200KB)
    """
    data           = request.get_json(force=True) or {}
    video_id       = str(data.get('videoId', '')).strip()
    contract_ver   = str(data.get('contractVersion', 'v3')).strip().lower()
    wallet         = (data.get('wallet', '') or '').strip().lower()
    signature      = (data.get('signature', '') or '').strip()
    timestamp      = (data.get('timestamp', '') or '').strip()
    thumbnail      = (data.get('thumbnail', '') or '').strip()

    if not all([video_id, wallet, signature, thumbnail]):
        return jsonify({'error': 'Missing required fields'}), 400
    if contract_ver not in ('v2', 'v3'):
        return jsonify({'error': 'contractVersion must be v2 or v3'}), 400

    # Verify wallet signature
    message = f"Set thumbnail for LightTube video {video_id}\nWallet: {wallet}\nTimestamp: {timestamp}"
    try:
        msg       = encode_defunct(text=message)
        recovered = Account.recover_message(msg, signature=signature).lower()
        if recovered != wallet:
            return jsonify({'error': 'Signature does not match wallet'}), 401
    except Exception as e:
        return jsonify({'error': f'Signature error: {e}'}), 401

    # Verify ownership on-chain
    VIDEOS_ABI = [{"inputs":[{"name":"","type":"uint256"}],"name":"videos","outputs":[
        {"name":"uploader","type":"address"},{"name":"totalChunks","type":"uint256"},{"name":"exists","type":"bool"}
    ],"stateMutability":"view","type":"function"}]
    try:
        w3_local = Web3(Web3.HTTPProvider(RPC_URL))
        addr = LIGHTTUBE_V3_ADDRESS if contract_ver == 'v3' else LIGHTTUBE_V2_ADDRESS
        if not addr:
            return jsonify({'error': f'Contract {contract_ver} not configured'}), 400
        ct   = w3_local.eth.contract(address=Web3.to_checksum_address(addr), abi=VIDEOS_ABI)
        vid  = ct.functions.videos(int(video_id)).call()
        if not vid[2]:
            return jsonify({'error': 'Video not found on chain'}), 404
        if vid[0].lower() != wallet:
            return jsonify({'error': 'Not the video uploader'}), 403
    except Exception as e:
        return jsonify({'error': f'Chain verification failed: {e}'}), 500

    # Save thumbnail (GitHub preferred, disk fallback)
    try:
        filename = f"{contract_ver}_{video_id}.jpg"
        if GITHUB_TOKEN:
            save_thumbnail_github(filename, thumbnail)
        else:
            os.makedirs(LIGHTTUBE_THUMBS_DIR, exist_ok=True)
            thumb_path = os.path.join(LIGHTTUBE_THUMBS_DIR, filename)
            thumb_data = thumbnail.split(',', 1)[1] if ',' in thumbnail else thumbnail
            with open(thumb_path, 'wb') as f:
                f.write(base64.b64decode(thumb_data))
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'error': f'Save failed: {e}'}), 500


# ─── Lightchain Archives (OrcaVault) thumbnail endpoints ─────────────────────

def _ov_thumb_filename(vault_id, item_idx):
    return f"{int(vault_id)}_{int(item_idx)}.jpg"


def save_ov_thumbnail_github(filename, data_b64):
    """Commit a memory thumbnail JPEG to the orcavault GitHub repo."""
    if not GITHUB_TOKEN:
        raise Exception("GITHUB_TOKEN not configured")
    if ',' in data_b64:
        data_b64 = data_b64.split(',', 1)[1]
    path    = f"thumbs/{filename}"
    api_url = f"https://api.github.com/repos/{ORCAVAULT_GITHUB_REPO}/contents/{path}"
    headers = {
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept": "application/vnd.github.v3+json",
        "Content-Type": "application/json",
    }
    sha = None
    try:
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as r:
            sha = json.loads(r.read()).get("sha")
    except Exception:
        pass
    body = {"message": f"Archive thumbnail {filename}", "content": data_b64, "branch": ORCAVAULT_GITHUB_BRANCH}
    if sha:
        body["sha"] = sha
    req = urllib.request.Request(api_url, data=json.dumps(body).encode(), headers=headers, method="PUT")
    with urllib.request.urlopen(req, timeout=20) as r:
        json.loads(r.read())
        return f"https://raw.githubusercontent.com/{ORCAVAULT_GITHUB_REPO}/{ORCAVAULT_GITHUB_BRANCH}/thumbs/{filename}"


class _ChainUnread(Exception):
    """The chain could not be read. Callers must change nothing."""


def _read_owner_logs(event, **kwargs):
    """Read one event log. A chain failure is not the same as 'no such memory'."""
    try:
        return event.get_logs(**kwargs)
    except Exception as exc:
        raise _ChainUnread() from exc


def _verify_orcavault_memory_owner(vault_id, item_idx, wallet):
    """Return True if wallet owns or created the memory.

    Raise _ChainUnread when the chain cannot be read. Return False when the
    memory is unknown or this wallet did not create it.
    """
    wallet = (wallet or '').strip().lower()
    item_idx = int(item_idx)
    vault_id = int(vault_id)
    w3_local = Web3(Web3.HTTPProvider(RPC_URL))
    VAULT_ABI = [{"inputs":[{"name":"","type":"uint256"}],"name":"vaults","outputs":[
        {"name":"owner","type":"address"},{"name":"name","type":"string"},{"name":"template","type":"string"},
        {"name":"description","type":"string"},{"name":"createdAt","type":"uint256"},{"name":"exists","type":"bool"}
    ],"stateMutability":"view","type":"function"}]
    MEMORY_CREATED_ABI = [{"anonymous":False,"inputs":[
        {"indexed":True,"name":"memoryId","type":"uint256"},{"indexed":True,"name":"owner","type":"address"},
        {"indexed":False,"name":"title","type":"string"},{"indexed":False,"name":"description","type":"string"},
        {"indexed":False,"name":"mediaType","type":"string"},{"indexed":False,"name":"totalChunks","type":"uint256"},
        {"indexed":False,"name":"template","type":"string"},{"indexed":False,"name":"timestamp","type":"uint256"}
    ],"name":"MemoryCreated","type":"event"}]
    MEMORY_ADDED_ABI = [{"anonymous":False,"inputs":[
        {"indexed":True,"name":"vaultId","type":"uint256"},{"indexed":True,"name":"itemIndex","type":"uint256"},
        {"indexed":True,"name":"addedBy","type":"address"},{"indexed":False,"name":"memType","type":"string"},
        {"indexed":False,"name":"title","type":"string"},{"indexed":False,"name":"caption","type":"string"},
        {"indexed":False,"name":"date","type":"string"},{"indexed":False,"name":"dataURI","type":"string"}
    ],"name":"MemoryAdded","type":"event"}]

    if item_idx >= 300000:
        memory_id = item_idx - 300000
        addr = V3_CONTRACT_ADDRESS
        if not addr:
            return False
        ct = w3_local.eth.contract(address=Web3.to_checksum_address(addr), abi=MEMORY_CREATED_ABI)
        logs = _read_owner_logs(
            ct.events.MemoryCreated(), from_block=0, argument_filters={'memoryId': memory_id})
        if not logs:
            return False
        return logs[-1]['args']['owner'].lower() == wallet

    if item_idx >= 200000:
        memory_id = item_idx - 200000
        addr = ORCAVAULT_V2_ADDRESS
        if not addr:
            return False
        ct = w3_local.eth.contract(address=Web3.to_checksum_address(addr), abi=MEMORY_CREATED_ABI)
        logs = _read_owner_logs(
            ct.events.MemoryCreated(), from_block=0, argument_filters={'memoryId': memory_id})
        if not logs:
            return False
        return logs[-1]['args']['owner'].lower() == wallet

    v1_addr = os.environ.get("ORCAVAULT_V1_ADDRESS", "0x2e7507aB9aF8bd706B1B28B5a7316ce5F17d3D4e")
    for addr in (v1_addr, ORCAVAULT_V2_ADDRESS):
        if not addr:
            continue
        ct = w3_local.eth.contract(address=Web3.to_checksum_address(addr), abi=MEMORY_ADDED_ABI)
        logs = _read_owner_logs(
            ct.events.MemoryAdded(),
            from_block=0,
            argument_filters={'vaultId': vault_id, 'itemIndex': item_idx},
        )
        if logs and logs[-1]['args']['addedBy'].lower() == wallet:
            return True
    try:
        ct = w3_local.eth.contract(address=Web3.to_checksum_address(v1_addr), abi=VAULT_ABI)
        vm = ct.functions.vaults(vault_id).call()
    except Exception as exc:
        raise _ChainUnread() from exc
    if vm[5] and vm[0].lower() == wallet:
        return True
    return False


@app.route('/api/orcavault/thumb/<int:vault_id>/<int:item_idx>', methods=['GET'])
def orcavault_get_thumb(vault_id, item_idx):
    """Serve stored thumbnail for a Lightchain Archives memory."""
    if not may_hand_out('orcavault', f'{vault_id}-{item_idx}'):
        return demo_miss()
    thumb_path = os.path.join(ORCAVAULT_THUMBS_DIR, _ov_thumb_filename(vault_id, item_idx))
    if not os.path.exists(thumb_path):
        return '', 404
    return send_file(thumb_path, mimetype='image/jpeg')


def _save_orcavault_thumb_file(vault_id, item_idx, thumbnail):
    filename = _ov_thumb_filename(vault_id, item_idx)
    if GITHUB_TOKEN:
        save_ov_thumbnail_github(filename, thumbnail)
    os.makedirs(ORCAVAULT_THUMBS_DIR, exist_ok=True)
    thumb_path = os.path.join(ORCAVAULT_THUMBS_DIR, filename)
    thumb_data = thumbnail.split(',', 1)[1] if ',' in thumbnail else thumbnail
    with open(thumb_path, 'wb') as f:
        f.write(base64.b64decode(thumb_data))
    return filename


@app.route('/api/orcavault/set-thumbnail', methods=['POST'])
def orcavault_set_thumbnail():
    """
    Allow a memory creator to set/update a public browse thumbnail.
    Body JSON: {vaultId, itemIdx|itemIdxs[], wallet, signature, timestamp, thumbnail}
    """
    data      = request.get_json(force=True) or {}
    vault_id  = data.get('vaultId')
    item_idx  = data.get('itemIdx')
    item_idxs = data.get('itemIdxs')
    wallet    = (data.get('wallet', '') or '').strip().lower()
    signature = (data.get('signature', '') or '').strip()
    timestamp = (data.get('timestamp', '') or '').strip()
    thumbnail = (data.get('thumbnail', '') or '').strip()
    admin_key = (data.get('adminKey', '') or '').strip()

    # Admin override: an admin (verified by shared admin key) may set a thumbnail
    # on ANY item without the original owner's signature. Used for legacy uploads
    # whose owning wallet is no longer in use.
    is_admin_req = bool(admin_key) and bool(LIGHTTUBE_ADMIN_KEY) and admin_key == LIGHTTUBE_ADMIN_KEY

    if item_idxs is not None:
        try:
            idx_list = sorted({int(x) for x in item_idxs})
        except (TypeError, ValueError):
            return jsonify({'error': 'itemIdxs must be a list of integers'}), 400
    elif item_idx is not None:
        idx_list = [int(item_idx)]
    else:
        idx_list = []

    if is_admin_req:
        # Admin path — only need the target items + thumbnail; skip signature/owner checks.
        if vault_id is None or not idx_list or not thumbnail:
            return jsonify({'error': 'Missing required fields'}), 400
    else:
        if admin_key and not is_admin_req:
            return jsonify({'error': 'Invalid admin key'}), 401

        if vault_id is None or not idx_list or not all([wallet, signature, thumbnail]):
            return jsonify({'error': 'Missing required fields'}), 400

        items_str = ','.join(str(i) for i in idx_list)
        if len(idx_list) == 1:
            message = (
                f"Set thumbnail for Lightchain Archives memory vault={vault_id} item={idx_list[0]}\n"
                f"Wallet: {wallet}\nTimestamp: {timestamp}"
            )
        else:
            message = (
                f"Set thumbnail for Lightchain Archives memory vault={vault_id} items={items_str}\n"
                f"Wallet: {wallet}\nTimestamp: {timestamp}"
            )
        try:
            msg       = encode_defunct(text=message)
            recovered = Account.recover_message(msg, signature=signature).lower()
            if recovered != wallet:
                return jsonify({'error': 'Signature does not match wallet'}), 401
        except Exception as e:
            return jsonify({'error': f'Signature error: {e}'}), 401

        for idx in idx_list:
            try:
                owns = _verify_orcavault_memory_owner(vault_id, idx, wallet)
            except _ChainUnread:
                return jsonify({'error': 'Chain cannot be read. Try again.'}), 503
            if not owns:
                return jsonify({'error': f'Not the memory creator or vault owner for item {idx}'}), 403

    try:
        saved = []
        for idx in idx_list:
            _save_orcavault_thumb_file(vault_id, idx, thumbnail)
            saved.append(f'/api/orcavault/thumb/{vault_id}/{idx}')
        return jsonify({'success': True, 'urls': saved, 'count': len(saved)})
    except Exception as e:
        return jsonify({'error': f'Save failed: {e}'}), 500


# ─── LightTube hidden video registry ─────────────────────────────────────────

def load_hidden_videos():
    """Load hidden video IDs — merged from three sources:
    1. Disk file  (fast, resets on redeploy if volume is lost)
    2. Env var seed (survives redeploys, set manually in Railway)
    3. GitHub permanent list (survives everything, set by admin moderation actions)
    """
    try:
        os.makedirs(os.path.dirname(LIGHTTUBE_HIDDEN_FILE), exist_ok=True)
        with open(LIGHTTUBE_HIDDEN_FILE, 'r') as f:
            from_disk = set(str(x) for x in json.load(f))
    except Exception:
        from_disk = set()
    return from_disk | LIGHTTUBE_HIDDEN_SEED | get_permanent_hidden()

def save_hidden_videos(hidden):
    """Persist hidden video IDs to disk."""
    try:
        os.makedirs(os.path.dirname(LIGHTTUBE_HIDDEN_FILE), exist_ok=True)
        with open(LIGHTTUBE_HIDDEN_FILE, 'w') as f:
            json.dump(list(hidden), f)
    except Exception as e:
        print(f"Warning: could not save hidden_videos: {e}")

def load_lt_overrides():
    """Load LightTube metadata overrides: {videoId: {title, description, category, ...}}"""
    try:
        with open(LIGHTTUBE_OVERRIDES_FILE, 'r') as f:
            return json.load(f)
    except Exception:
        return {}

def save_lt_overrides(overrides):
    try:
        os.makedirs(os.path.dirname(LIGHTTUBE_OVERRIDES_FILE), exist_ok=True)
        with open(LIGHTTUBE_OVERRIDES_FILE, 'w') as f:
            json.dump(overrides, f, indent=2)
    except Exception as e:
        print(f"Warning: could not save lt_overrides: {e}")

def load_orcavault_hidden():
    """Load hidden OrcaVault memory IDs from disk, merged with always-hidden seed."""
    try:
        os.makedirs(os.path.dirname(ORCAVAULT_HIDDEN_FILE), exist_ok=True)
        with open(ORCAVAULT_HIDDEN_FILE, 'r') as f:
            from_disk = set(str(x) for x in json.load(f))
    except Exception:
        from_disk = set()
    return from_disk | ORCAVAULT_HIDDEN_SEED

def save_orcavault_hidden(hidden):
    """Persist hidden OrcaVault memory IDs to disk."""
    try:
        os.makedirs(os.path.dirname(ORCAVAULT_HIDDEN_FILE), exist_ok=True)
        with open(ORCAVAULT_HIDDEN_FILE, 'w') as f:
            json.dump(list(hidden), f)
    except Exception as e:
        print(f"Warning: could not save orcavault_hidden: {e}")

def load_orcavault_hidden_vaults():
    """Load hidden OrcaVault archive (vault) IDs from disk."""
    try:
        os.makedirs(os.path.dirname(ORCAVAULT_HIDDEN_VAULTS_FILE), exist_ok=True)
        with open(ORCAVAULT_HIDDEN_VAULTS_FILE, 'r') as f:
            return set(str(x) for x in json.load(f))
    except Exception:
        return set()

def save_orcavault_hidden_vaults(hidden):
    """Persist hidden OrcaVault archive IDs to disk."""
    try:
        os.makedirs(os.path.dirname(ORCAVAULT_HIDDEN_VAULTS_FILE), exist_ok=True)
        with open(ORCAVAULT_HIDDEN_VAULTS_FILE, 'w') as f:
            json.dump(list(hidden), f)
    except Exception as e:
        print(f"Warning: could not save orcavault_hidden_vaults: {e}")

def load_orcavault_visibility():
    """Returns dict: { memoryIdx_str: { setter: wallet, visibility: 'public'|'private' } }"""
    try:
        with open(ORCAVAULT_VISIBILITY_FILE, 'r') as f:
            return json.load(f)
    except Exception:
        return {}

def save_orcavault_visibility(overrides):
    """Persist OrcaVault visibility overrides to disk."""
    try:
        os.makedirs(os.path.dirname(ORCAVAULT_VISIBILITY_FILE), exist_ok=True)
        with open(ORCAVAULT_VISIBILITY_FILE, 'w') as f:
            json.dump(overrides, f, indent=2)
    except Exception as e:
        print(f"Warning: could not save orcavault_visibility: {e}")

def has_relay_access(wallet_address: str) -> bool:
    """True if wallet is owner (free) or has paid."""
    addr = wallet_address.lower()
    if addr in OWNER_WALLETS:
        return True
    paid = load_paid_wallets()
    return addr in paid

# ─── Routes ───────────────────────────────────────────────────────────────────

@app.route('/health', methods=['GET'])
def health():
    relay        = get_relay_account()
    balance      = w3.eth.get_balance(relay.address)
    balance_lcai = float(w3.from_wei(balance, 'ether'))
    return jsonify({
        'status':              'ok',
        'relay_address':       relay.address,
        'relay_balance':       str(balance_lcai) + ' LCAI',
        'relay_fee_lcai':      current_fee_lcai(balance_lcai),
        'v3_contract':         V3_CONTRACT_ADDRESS,
        'lighttube_v3':        LIGHTTUBE_V3_ADDRESS or None,
        'lighttube_v2':        LIGHTTUBE_V2_ADDRESS or None,
        'lighttube_scan_fix':  'adaptive-50k-subdivide',
        'lighttube_repair_fix': 'lcai-penny-gas',
        'lighttube_stream':    'range-cache-v2-partial',
        'lighttube_stream_cache_dir': LT_STREAM_CACHE_DIR,
        'orcavault_stream':    'range-cache-v2-partial',
        'orcavault_stream_cache_dir': OV_STREAM_CACHE_DIR,
        'orcavault_v2':        ORCAVAULT_V2_ADDRESS or None,
        'lighttube_gas_price_wei': LT_CHUNK_GAS_PRICE_WEI,
        'chain_id':            CHAIN_ID,
    })

@app.route('/api/check-access', methods=['GET'])
def check_access():
    """
    Check if a wallet has relay access.
    Query param: ?wallet=0x...
    Returns: { access: true/false, tier: "owner"|"paid"|"none", fee_lcai: N, relay_wallet: "0x...", paused: bool }
    """
    wallet = request.args.get('wallet', '').strip()
    if not wallet:
        return jsonify({'error': 'wallet param required'}), 400

    try:
        wallet = Web3.to_checksum_address(wallet)
    except Exception:
        return jsonify({'error': 'Invalid wallet address'}), 400

    relay        = get_relay_account()
    balance_lcai = float(w3.from_wei(w3.eth.get_balance(relay.address), 'ether'))
    fee          = current_fee_lcai(balance_lcai)
    addr         = wallet.lower()

    if addr in OWNER_WALLETS:
        tier   = 'owner'
        access = True
    elif addr in load_paid_wallets():
        tier   = 'paid'
        access = True
    else:
        tier   = 'none'
        access = False

    return jsonify({
        'access':         access,
        'tier':           tier,
        'fee_lcai':       fee,          # None = new signups paused
        'paused':         fee is None,
        'relay_wallet':   relay.address,
        'relay_balance':  balance_lcai,
        # USDC alternative rail — present only when enabled (token address set).
        'usdc_enabled':   bool(ORCAVAULT_USDC_TOKEN_ADDRESS),
        'usdc_amount':    ORCAVAULT_USDC_AMOUNT if ORCAVAULT_USDC_TOKEN_ADDRESS else None,
        'usdc_token':     ORCAVAULT_USDC_TOKEN_ADDRESS or None,
        # KEIKO alternative rail — present only when receive wallet is set.
        'keiko_enabled':  bool(KEIKO_RECEIVE_WALLET),
        'keiko_amount':   KEIKO_PRICE if KEIKO_RECEIVE_WALLET else None,
        'keiko_token':    keiko_pay.KEIKO_TOKEN_ADDRESS if KEIKO_RECEIVE_WALLET else None,
        'keiko_receive':  KEIKO_RECEIVE_WALLET or None,
        'eth_enabled':    ETH_PAY_ENABLED,
    })

def _hx(x):
    """Normalize a web3 HexBytes / str topic-or-data value to a 0x-prefixed lowercase hex string."""
    h = x.hex() if hasattr(x, 'hex') else str(x)
    h = h.lower()
    return h if h.startswith('0x') else '0x' + h


def _verify_usdc_payment(tx_hash, wallet_address, relay_address):
    """
    Verify a bridged-USDC (synthetic ERC-20) payment as an ALTERNATIVE to the
    native-LCAI paywall. Returns (ok: bool, err: str|None).

    Watches the token CONTRACT's Transfer event (NOT native value): requires a
    Transfer of >= ORCAVAULT_USDC_AMOUNT USDC from the caller's wallet to the
    relay wallet, emitted by the configured USDC token contract.

    Cleanly disabled (ok=False) whenever ORCAVAULT_USDC_TOKEN_ADDRESS is unset.
    """
    if not ORCAVAULT_USDC_TOKEN_ADDRESS:
        return False, 'USDC payments are not enabled'
    try:
        token_addr = Web3.to_checksum_address(ORCAVAULT_USDC_TOKEN_ADDRESS)
    except Exception:
        return False, 'USDC token address is misconfigured'

    try:
        receipt = w3.eth.get_transaction_receipt(tx_hash)
    except Exception:
        return False, 'Transaction not found on chain — wait a moment and try again'
    if receipt is None:
        return False, 'Transaction not yet mined — wait a moment and try again'
    if receipt.get('status', 1) == 0:
        return False, 'Transaction failed on chain'

    need_units = int(round(ORCAVAULT_USDC_AMOUNT * (10 ** ORCAVAULT_USDC_DECIMALS)))
    want_from  = wallet_address.lower()
    want_to    = relay_address.lower()

    for log in receipt.get('logs', []):
        try:
            if Web3.to_checksum_address(log['address']) != token_addr:
                continue
            topics = log['topics']
            if len(topics) < 3:
                continue
            if _hx(topics[0]) != _ERC20_TRANSFER_TOPIC:
                continue
            from_addr = '0x' + _hx(topics[1])[-40:]
            to_addr   = '0x' + _hx(topics[2])[-40:]
            value     = int(_hx(log['data']), 16)
            if from_addr == want_from and to_addr == want_to and value >= need_units:
                return True, None
        except Exception:
            continue

    return False, (f"No USDC transfer of >= {ORCAVAULT_USDC_AMOUNT} USDC "
                   f"to the relay wallet was found in this transaction")


def _verify_eth_bridge(bridge_tx_hash, wallet_address, relay_address, fee_wei):
    """
    Verify an Ethereum-mainnet Hyperlane transferRemote that bridges LCAI-ERC20
    to native LCAI for the OrcaVault relay wallet. Returns (ok, err).
    """
    try:
        eth = get_eth_w3()
        tx = eth.eth.get_transaction(bridge_tx_hash)
        receipt = eth.eth.get_transaction_receipt(bridge_tx_hash)
    except Exception:
        return False, 'Ethereum transaction not found — wait a moment and try again'
    if tx is None or receipt is None:
        return False, 'Ethereum transaction not yet mined — wait a moment and try again'
    if receipt.get('status', 1) == 0:
        return False, 'Ethereum bridge transaction failed on chain'
    if (tx.get('from') or '').lower() != wallet_address.lower():
        return False, 'Bridge transaction was not sent from your wallet address'
    warp = Web3.to_checksum_address(LCAI_WARP_ROUTE)
    if not tx.get('to') or Web3.to_checksum_address(tx['to']) != warp:
        return False, 'Transaction was not sent to the official LCAI warp route'
    raw = tx.get('input') or tx.get('data') or b''
    if hasattr(raw, 'hex'):
        data_hex = raw.hex()
        if not data_hex.startswith('0x'):
            data_hex = '0x' + data_hex
    else:
        data_hex = str(raw)
        if not data_hex.startswith('0x'):
            data_hex = '0x' + data_hex
    data_hex = data_hex.lower()
    sel = '0x' + _TRANSFER_REMOTE_SEL.hex()
    if not data_hex.startswith(sel):
        return False, 'Not a transferRemote bridge call'
    payload = data_hex[10:]
    if len(payload) < 192:
        return False, 'Malformed transferRemote calldata'
    destination = int(payload[0:64], 16)
    recipient   = payload[64:128]
    amount      = int(payload[128:192], 16)
    if destination != 9200:
        return False, 'Bridge destination is not Lightchain (9200)'
    rec_addr = '0x' + recipient[-40:]
    if rec_addr != relay_address.lower():
        return False, 'Native LCAI is not being sent to the OrcaVault relay wallet'
    if amount < fee_wei:
        return False, f'Bridged amount too small: {amount} wei, required {fee_wei} wei'
    token = Web3.to_checksum_address(LCAI_ERC20_ETH)
    want_from = wallet_address.lower()
    want_to   = warp.lower()
    found = False
    for log in receipt.get('logs', []):
        try:
            if Web3.to_checksum_address(log['address']) != token:
                continue
            topics = log['topics']
            if len(topics) < 3:
                continue
            if _hx(topics[0]) != _ERC20_TRANSFER_TOPIC:
                continue
            from_addr = '0x' + _hx(topics[1])[-40:]
            to_addr   = '0x' + _hx(topics[2])[-40:]
            value     = int(_hx(log['data']), 16)
            if from_addr == want_from and to_addr == want_to and value == amount:
                found = True
                break
        except Exception:
            continue
    if not found:
        return False, 'No matching LCAI ERC-20 Transfer into the warp route in this transaction'
    return True, None


@app.route('/api/register-eth-payment', methods=['POST'])
def register_eth_payment():
    """
    Unlock relay access after a verified Ethereum-side Hyperlane bridge tx
    (ETH→LCAI swap already happened; this checks transferRemote to the relay).
    Body: { walletAddress, bridgeTxHash }  (swapTxHash / extras ignored).
    """
    if not ETH_PAY_ENABLED:
        return jsonify({'error': 'Ethereum payments are not enabled'}), 400
    body = request.get_json() or {}
    wallet_address = (body.get('walletAddress') or '').strip()
    tx_hash = (body.get('bridgeTxHash') or body.get('txHash') or '').strip()
    if not wallet_address or not tx_hash:
        return jsonify({'error': 'walletAddress and bridgeTxHash required'}), 400
    try:
        wallet_address = Web3.to_checksum_address(wallet_address)
    except Exception:
        return jsonify({'error': 'Invalid wallet address'}), 400
    if has_relay_access(wallet_address):
        return jsonify({
            'success': True,
            'message': 'Already has relay access',
            'tier': 'owner' if wallet_address.lower() in OWNER_WALLETS else 'paid',
            'paid_with': 'eth',
        })
    if _eth_used.seen(tx_hash):
        return jsonify({'error': 'This Ethereum payment has already been used'}), 400
    relay = get_relay_account()
    relay_balance = float(w3.from_wei(w3.eth.get_balance(relay.address), 'ether'))
    fee = current_fee_lcai(relay_balance)
    if fee is None:
        return jsonify({'error': 'New registrations temporarily paused — relay wallet is being refilled. Try again soon.'}), 503
    fee_wei = Web3.to_wei(fee, 'ether')
    ok, err = _verify_eth_bridge(tx_hash, wallet_address, relay.address, fee_wei)
    if not ok:
        return jsonify({'error': err or 'Ethereum payment could not be verified'}), 400
    _eth_used.add(tx_hash)
    paid = load_paid_wallets()
    paid.add(wallet_address.lower())
    save_paid_wallets(paid)
    return jsonify({
        'success': True,
        'message': f'Relay access unlocked for {wallet_address}',
        'tier': 'paid',
        'paid_with': 'eth',
    })


@app.route('/api/register-payment', methods=['POST'])
def register_payment():
    """
    Register a payment transaction to unlock relay access.
    Body: { walletAddress: "0x...", txHash: "0x..." }
    Verifies on-chain: tx.from == walletAddress, tx.to == relay wallet, tx.value >= fee
    """
    body = request.get_json()
    if not body:
        return jsonify({'error': 'No JSON body'}), 400

    wallet_address = body.get('walletAddress', '').strip()
    tx_hash        = body.get('txHash', '').strip()

    if not wallet_address or not tx_hash:
        return jsonify({'error': 'walletAddress and txHash required'}), 400

    try:
        wallet_address = Web3.to_checksum_address(wallet_address)
    except Exception:
        return jsonify({'error': 'Invalid wallet address'}), 400

    relay = get_relay_account()

    # Already has access?
    if has_relay_access(wallet_address):
        return jsonify({'success': True, 'message': 'Already has relay access', 'tier': 'owner' if wallet_address.lower() in OWNER_WALLETS else 'paid'})

    # ── Path 1: native-LCAI payment to the relay wallet (existing paywall) ──
    # Unchanged behaviour: tx.from == wallet, tx.to == relay, tx.value >= fee.
    lcai_ok  = False
    lcai_err = None
    try:
        tx = w3.eth.get_transaction(tx_hash)
    except Exception:
        tx = None

    if tx is None:
        lcai_err = 'Transaction not found on chain — wait a moment and try again'
    elif tx['from'].lower() != wallet_address.lower():
        lcai_err = 'Transaction was not sent from your wallet address'
    elif tx.get('to') and tx['to'].lower() == relay.address.lower():
        # Native transfer to the relay wallet. Grant only after a successful receipt.
        relay_balance = float(w3.from_wei(w3.eth.get_balance(relay.address), 'ether'))
        fee = current_fee_lcai(relay_balance)
        if fee is None:
            return jsonify({'error': 'New registrations temporarily paused — relay wallet is being refilled. Try again soon.'}), 503
        fee_wei = Web3.to_wei(fee, 'ether')
        if tx['value'] < fee_wei:
            paid_lcai = float(w3.from_wei(tx['value'], 'ether'))
            lcai_err = f"Payment too small: sent {paid_lcai:.4f} LCAI, required {fee} LCAI"
        elif _lcai_unlock_used.seen(tx_hash):
            lcai_err = 'This payment has already been used'
        else:
            try:
                receipt = w3.eth.get_transaction_receipt(tx_hash)
            except Exception:
                receipt = None
            status = receipt.get('status') if receipt else None
            if receipt is None:
                lcai_err = 'Transaction not yet mined — wait a moment and try again'
            elif status in (0, '0x0'):
                lcai_err = 'Transaction failed on chain'
            elif status in (1, '0x1'):
                lcai_ok = True
            else:
                lcai_err = 'Transaction is not confirmed yet'
    # else: not a native-to-relay tx — could be a USDC token transfer; fall through.

    # ── Path 2: bridged-USDC (synthetic ERC-20) payment — alternative rail ──
    # Only tried when the LCAI path did not succeed AND USDC is enabled.
    usdc_ok  = False
    usdc_err = None
    if not lcai_ok and ORCAVAULT_USDC_TOKEN_ADDRESS:
        usdc_ok, usdc_err = _verify_usdc_payment(tx_hash, wallet_address, relay.address)

    # ── Path 3: KEIKO ERC-20 payment — promo rail (~20% under LCAI) ──────────
    keiko_ok  = False
    keiko_err = None
    if not (lcai_ok or usdc_ok) and KEIKO_RECEIVE_WALLET:
        # Replay-protect per tx; access is still per-wallet once registered.
        if _keiko_used.seen(tx_hash):
            keiko_err = 'This KEIKO payment has already been used'
        else:
            keiko_ok, keiko_err = keiko_pay.verify_keiko_transfer(
                tx_hash, wallet_address, KEIKO_RECEIVE_WALLET, KEIKO_PRICE
            )
            if keiko_ok:
                _keiko_used.add(tx_hash)

    if not (lcai_ok or usdc_ok or keiko_ok):
        # Surface the most specific reason we have.
        msg = lcai_err or usdc_err or keiko_err or 'Payment could not be verified'
        return jsonify({'error': msg}), 400

    # All good — record the native payment, then register the wallet.
    if lcai_ok:
        _lcai_unlock_used.add(tx_hash)
    paid = load_paid_wallets()
    paid.add(wallet_address.lower())
    save_paid_wallets(paid)

    if keiko_ok and not lcai_ok and not usdc_ok:
        paid_with = 'keiko'
    elif usdc_ok and not lcai_ok:
        paid_with = 'usdc'
    else:
        paid_with = 'lcai'

    return jsonify({
        'success':   True,
        'message':   f"Relay access unlocked for {wallet_address}",
        'tier':      'paid',
        'paid_with': paid_with,
    })


# ─── OrcaVault job-based upload + repair (separate from LightTube) ────────────

def _scan_ov_chunk_indices(w3_conn, contract_address, memory_id):
    """
    Return the set of chunk indices already stored on-chain for an OrcaVault memory.
    Event: ChunkStored(uint256 indexed memoryId, uint256 indexed chunkIndex, uint256, string)
    """
    addr           = Web3.to_checksum_address(contract_address)
    event_topic    = '0x' + w3_conn.keccak(text='ChunkStored(uint256,uint256,uint256,string)').hex()
    memory_topic   = '0x' + hex(memory_id)[2:].zfill(64)
    latest_block   = w3_conn.eth.block_number
    present_set    = set()
    MIN_SPAN       = 100
    DENSE_LIMIT    = 800

    def _scan_range(start, end, depth=0):
        if start > end:
            return
        span = end - start + 1
        try:
            logs = w3_conn.eth.get_logs({
                'fromBlock': start,
                'toBlock':   end,
                'address':   addr,
                'topics':    [event_topic, memory_topic],
            })
            for log in logs:
                present_set.add(int(log['topics'][2].hex(), 16))
            if len(logs) >= DENSE_LIMIT and span > MIN_SPAN:
                mid = start + span // 2
                print(f"[ov-repair] scan blocks {start}-{end}: {len(logs)} logs — subdividing at {mid}")
                _scan_range(start, mid, depth + 1)
                _scan_range(mid + 1, end, depth + 1)
        except Exception as err:
            if span <= MIN_SPAN:
                print(f"[ov-repair] scan blocks {start}-{end} failed at min span: {err}")
                return
            mid = start + span // 2
            print(f"[ov-repair] scan blocks {start}-{end} failed ({err}) — splitting at {mid}")
            _scan_range(start, mid, depth + 1)
            _scan_range(mid + 1, end, depth + 1)

    SCAN_STEP = 50_000
    total_pages = (latest_block // SCAN_STEP) + 1
    page_num = 0
    print(f"[ov-repair] memory {memory_id}: adaptive scan 0-{latest_block:,} ({total_pages} top-level pages)")
    for start in range(0, latest_block + 1, SCAN_STEP):
        end = min(start + SCAN_STEP - 1, latest_block)
        page_num += 1
        _scan_range(start, end)
        if page_num % 5 == 0 or end >= latest_block:
            print(f"[ov-repair] scan page {page_num}/{total_pages} done — {len(present_set)} unique chunks so far")
    return present_set


def _estimate_ov_chunk_gas(w3_conn, contract, memory_id, chunk_index, chunk_data, from_address):
    """Estimate gas for one OrcaVault addChunkRelay; fall back to default."""
    try:
        built = contract.functions.addChunkRelay(
            memory_id, chunk_index, chunk_data
        ).build_transaction({
            'from': from_address,
            'nonce': w3_conn.eth.get_transaction_count(from_address, 'latest'),
            'gas': LT_CHUNK_GAS_MAX,
            'gasPrice': _lcai_gas_price(),
            'chainId': CHAIN_ID,
        })
        est = w3_conn.eth.estimate_gas(built)
        return _gas_with_buffer(est)
    except Exception:
        return LT_CHUNK_GAS_DEFAULT


def _send_one_ov_chunk_tx(memory_id, chunk_index, chunk_data, nonce, gas_price, contract_address, receipt_timeout=900):
    """Send a single addChunkRelay transaction. Borrows a pooled Web3 connection."""
    w3t = _borrow_w3()
    try:
        ct         = w3t.eth.contract(address=Web3.to_checksum_address(contract_address), abi=V3_ABI)
        relay_acct = Account.from_key(RELAY_PRIVATE_KEY)
        gas_limit  = _estimate_ov_chunk_gas(
            w3t, ct, memory_id, chunk_index, chunk_data, relay_acct.address
        )
        gas_price  = _cap_gas_price(gas_limit, gas_price)
        tx = ct.functions.addChunkRelay(memory_id, chunk_index, chunk_data).build_transaction({
            'from':     relay_acct.address,
            'nonce':    nonce,
            'gas':      gas_limit,
            'gasPrice': gas_price,
            'chainId':  CHAIN_ID,
        })
        signed  = relay_acct.sign_transaction(tx)
        tx_hash = w3t.eth.send_raw_transaction(signed.raw_transaction)
        return _wait_tx_receipt(w3t, tx_hash, timeout=receipt_timeout)
    finally:
        _return_w3(w3t)


def _parse_memory_id_from_receipt(w3_conn, receipt):
    """Extract memoryId from MemoryCreated event topics in an initMemoryRelay receipt."""
    MEMORY_CREATED_TOPIC = w3_conn.keccak(
        text="MemoryCreated(uint256,address,string,string,string,uint256,string,uint256)"
    ).hex()
    for log in receipt.logs:
        if len(log.topics) > 0 and log.topics[0].hex() == MEMORY_CREATED_TOPIC:
            return int(log.topics[1].hex(), 16)
    return None


@app.route('/api/orcavault/upload-init', methods=['POST'])
def orcavault_upload_init():
    """
    Initialize a chunked OrcaVault upload (or repair) session.
    Accepts JSON or multipart. Fields: ownerAddress|wallet, title, caption, memType,
    template, totalPieces, pieceSize, fileSize, fileName, signature, timestamp,
    and for repair: repairMemoryId (+ optional adminKey).
    """
    if not RELAY_PRIVATE_KEY or not V3_CONTRACT_ADDRESS:
        return jsonify({'error': 'Relay not configured'}), 500

    data = request.get_json(force=True, silent=True) or {}
    form = request.form

    def _field(key, default=''):
        v = form.get(key) or data.get(key) or default
        return (v if isinstance(v, str) else str(v or default)).strip()

    owner        = (_field('ownerAddress') or _field('wallet')).lower()
    signature    = _field('signature')
    title        = _field('title') or 'Untitled'
    caption      = _field('caption')
    mem_type     = _field('memType', 'video') or 'video'
    template     = _field('template')
    timestamp    = _field('timestamp')
    total_pieces = int(form.get('totalPieces', data.get('totalPieces', 0)) or 0)
    file_name    = _field('fileName', 'memory.bin') or 'memory.bin'
    repair_memory_id_str = _field('repairMemoryId')
    repair_memory_id = int(repair_memory_id_str) if repair_memory_id_str else None

    if repair_memory_id is not None:
        admin_key = _field('adminKey')
        is_admin_repair = (
            LIGHTTUBE_ADMIN_KEY
            and admin_key
            and admin_key == LIGHTTUBE_ADMIN_KEY
        )
        if is_admin_repair:
            pass
        else:
            if not owner or not signature or not timestamp:
                return jsonify({'error': 'Connect wallet and sign to repair your memory'}), 401
            message = (
                f"Repair OrcaVault memory\nMemory ID: {repair_memory_id}\n"
                f"Wallet: {owner}\nTimestamp: {timestamp}"
            )
            try:
                msg       = encode_defunct(text=message)
                recovered = Account.recover_message(msg, signature=signature).lower()
                if recovered != owner:
                    return jsonify({'error': 'Signature does not match wallet'}), 401
            except Exception as e:
                return jsonify({'error': f'Signature error: {e}'}), 401
            try:
                owns = _verify_orcavault_memory_owner(0, 300000 + repair_memory_id, owner)
            except _ChainUnread:
                return jsonify({'error': 'Chain cannot be read. Try again.'}), 503
            if not owns:
                return jsonify({'error': 'Wallet is not the on-chain owner of this memory'}), 403
        if not total_pieces:
            return jsonify({'error': 'totalPieces required'}), 400
        _prune_stale_ov_jobs()
        if _active_ov_job():
            return jsonify({
                'error': 'Another OrcaVault upload/repair is already running on the relay. '
                         'Wait for it to finish and try again.',
                'stuck': True,
            }), 409
        if _active_lt_job() is not None or _active_song_job() is not None:
            return _relay_busy_error()
    else:
        if not owner or not signature or not total_pieces:
            return jsonify({'error': 'Missing required fields'}), 400
        if not timestamp:
            return jsonify({'error': 'Missing signature — reconnect your wallet and try the upload again'}), 401
        message = (
            "OrcaVault one-click upload\n"
            f"Wallet: {owner}\n"
            f"Timestamp: {timestamp}"
        )
        try:
            msg       = encode_defunct(text=message)
            recovered = Account.recover_message(msg, signature=signature).lower()
            if recovered != owner:
                return jsonify({'error': 'Signature does not match wallet'}), 401
        except Exception as e:
            return jsonify({'error': f'Signature error: {e}'}), 401

        if not has_relay_access(owner):
            relay        = get_relay_account()
            balance_lcai = float(w3.from_wei(w3.eth.get_balance(relay.address), 'ether'))
            fee          = current_fee_lcai(balance_lcai)
            return jsonify({
                'error':        'No relay access',
                'message':      f"Send {fee} LCAI to {relay.address} to unlock one-click uploads, then call /api/register-payment",
                'relay_wallet': relay.address,
                'fee_lcai':     fee,
                'paused':       fee is None,
            }), 403

        if _relay_blockchain_busy():
            return _relay_busy_error()

    file_size  = int(form.get('fileSize', data.get('fileSize', 0)) or 0)
    piece_size = int(form.get('pieceSize', data.get('pieceSize', 0)) or 0)
    if piece_size <= 0 and total_pieces > 0 and file_size > 0:
        piece_size = (file_size + total_pieces - 1) // total_pieces
    job_id = str(uuid.uuid4())

    if repair_memory_id is not None and file_size > 0:
        cache_path = _ov_repair_cache_path(repair_memory_id, file_size)
        if os.path.isfile(cache_path) and os.path.getsize(cache_path) == file_size:
            ov_upload_jobs[job_id] = {
                'status':            'initializing',
                'progress':          0,
                'total':             0,
                'memoryId':          None,
                'error':             None,
                'pieces_received':   total_pieces,
                'total_pieces':      total_pieces,
                'tmp_path':          cache_path,
                'wallet':            owner,
                'title':             title,
                'caption':           caption,
                'mem_type':          mem_type,
                'template':          template,
                'file_name':         file_name,
                'repair_memory_id':  repair_memory_id,
                'from_cache':        True,
                'started_at':        time.time(),
            }
            t = threading.Thread(target=_process_ov_chunked_upload, args=(job_id,), daemon=True)
            t.start()
            print(f"[ov-repair] job {job_id}: using cached file for memory {repair_memory_id} ({file_size} bytes)")
            return jsonify({'jobId': job_id, 'cached': True})

    tmp = tempfile.NamedTemporaryFile(delete=False, suffix='.tmp')
    if file_size > 0:
        try:
            tmp.truncate(file_size)
        except Exception:
            pass
    tmp.close()

    ov_upload_jobs[job_id] = {
        'status':            'receiving',
        'progress':          0,
        'total':             0,
        'memoryId':          None,
        'error':             None,
        'pieces_received':   0,
        'pieces_got':        set(),
        'total_pieces':      total_pieces,
        'piece_size':        piece_size,
        'tmp_path':          tmp.name,
        'wallet':            owner,
        'title':             title,
        'caption':           caption,
        'mem_type':          mem_type,
        'template':          template,
        'file_name':         file_name,
        'repair_memory_id':  repair_memory_id,
        'file_size':         file_size,
        'started_at':        time.time(),
    }
    return jsonify({'jobId': job_id})


@app.route('/api/orcavault/upload-piece', methods=['POST'])
def orcavault_upload_piece():
    """
    Write one binary piece into an OrcaVault chunked upload session.
    Form fields: jobId, pieceIndex, piece (file/blob)
    """
    job_id     = request.form.get('jobId', '').strip()
    piece_file = request.files.get('piece')
    try:
        piece_index = int(request.form.get('pieceIndex', -1))
    except (TypeError, ValueError):
        piece_index = -1

    if not job_id or not piece_file:
        return jsonify({'error': 'Missing jobId or piece'}), 400

    job = ov_upload_jobs.get(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404

    if job['status'] != 'receiving':
        return jsonify({'error': 'Job not in receiving state'}), 400

    data = piece_file.read()
    if not data:
        return jsonify({'error': 'Empty piece'}), 400

    lock = _job_piece_lock(job_id)
    with lock:
        got = job.setdefault('pieces_got', set())
        if piece_index in got:
            return jsonify({'ok': True, 'piecesReceived': len(got), 'duplicate': True})

        piece_size = int(job.get('piece_size') or 0)
        if piece_index >= 0 and piece_size > 0:
            with open(job['tmp_path'], 'r+b') as f:
                f.seek(piece_index * piece_size)
                f.write(data)
        elif piece_index >= 0 and job.get('file_size'):
            tp = max(int(job.get('total_pieces') or 1), 1)
            ps = (int(job['file_size']) + tp - 1) // tp
            job['piece_size'] = ps
            with open(job['tmp_path'], 'r+b') as f:
                f.seek(piece_index * ps)
                f.write(data)
        else:
            with open(job['tmp_path'], 'ab') as f:
                f.write(data)

        got.add(piece_index if piece_index >= 0 else len(got))
        job['pieces_received'] = len(got)
        pieces_received = job['pieces_received']
        done = pieces_received >= job['total_pieces']

        if done:
            repair_mid = job.get('repair_memory_id')
            if repair_mid is not None and not job.get('from_cache'):
                try:
                    fsize     = os.path.getsize(job['tmp_path'])
                    cache_dst = _ov_repair_cache_path(repair_mid, fsize)
                    shutil.copy2(job['tmp_path'], cache_dst)
                    print(f"[ov-repair] cached memory {repair_mid} file ({fsize} bytes) → {cache_dst}")
                except Exception as err:
                    print(f"[ov-repair] cache save failed: {err}")
            job['status'] = 'initializing'
            t = threading.Thread(target=_process_ov_chunked_upload, args=(job_id,), daemon=True)
            t.start()

    return jsonify({'ok': True, 'piecesReceived': pieces_received})


def _process_ov_chunked_upload(job_id):
    """
    Background thread: encode assembled temp file and submit via OrcaVault V3
    initMemoryRelay + addChunkRelay (or repair missing ChunkStored indices).
    """
    job      = ov_upload_jobs[job_id]
    tmp_path = job['tmp_path']
    try:
        active_address = V3_CONTRACT_ADDRESS
        if not active_address:
            raise Exception("V3_CONTRACT_ADDRESS not configured")

        w3_local   = Web3(Web3.HTTPProvider(RPC_URL))
        relay_acct = Account.from_key(RELAY_PRIVATE_KEY)
        contract   = w3_local.eth.contract(
            address=Web3.to_checksum_address(active_address),
            abi=V3_ABI,
        )
        repair_memory_id = job.get('repair_memory_id')

        # ── REPAIR MODE ───────────────────────────────────────────────────────
        if repair_memory_id is not None:
            job['status'] = 'repairing'
            job['phase']  = 'scanning'
            print(f"[ov-repair] job {job_id}: scanning blockchain before file encode…")
            try:
                present_set = _scan_ov_chunk_indices(w3_local, active_address, repair_memory_id)
            except Exception as e:
                raise Exception(f'Failed to query blockchain events: {e}')

            job['phase'] = 'encoding'
            print(f"[ov-repair] job {job_id}: streaming base64 encode to disk…")
            mime     = _mime_for_filename(job.get('file_name'))
            prefix   = 'data:' + mime + ';base64,'
            b64_path = tmp_path + '.b64'
            _stream_b64_to_file(tmp_path, b64_path)
            b64_len      = os.path.getsize(b64_path)
            data_uri_len = len(prefix) + b64_len
            num_chunks   = (data_uri_len + CHUNK_SIZE - 1) // CHUNK_SIZE

            def _chunk_at(ci):
                return _data_uri_chunk_at(ci, prefix, b64_path, b64_len)

            chain_total, _mem_type = _get_ov_memory_created(w3_local, active_address, repair_memory_id)
            print(
                f"[ov-repair] memory {repair_memory_id}: found {len(present_set)}/{num_chunks} "
                f"chunks on-chain (chain totalChunks={chain_total})"
            )
            if num_chunks != chain_total:
                raise Exception(
                    f'File produces {num_chunks} chunks but memory {repair_memory_id} expects '
                    f'{chain_total} on-chain. Wrong file or wrong memory ID?'
                )

            missing_indices = sorted(i for i in (set(range(num_chunks)) - present_set) if i < chain_total)
            job['total']         = len(missing_indices)
            job['missing_count'] = len(missing_indices)
            job['present_count'] = num_chunks - len(missing_indices)
            job['total_chunks']  = num_chunks
            job['memoryId']      = repair_memory_id

            if not missing_indices:
                job['status'] = 'complete'
                print(f"[ov-repair] job {job_id}: all {num_chunks} chunks present — nothing to repair")
                try:
                    os.unlink(tmp_path)
                except Exception:
                    pass
                return

            print(f"[ov-repair] job {job_id}: {len(missing_indices)} missing chunks for memory {repair_memory_id}")

            relay_bal_wei = w3_local.eth.get_balance(relay_acct.address)
            gas_price_est  = _lcai_gas_price()
            cost_per_chunk = LT_CHUNK_GAS_DEFAULT * gas_price_est
            total_cost_wei = cost_per_chunk * len(missing_indices)
            bal_lcai  = float(w3_local.from_wei(relay_bal_wei, 'ether'))
            need_lcai = float(w3_local.from_wei(total_cost_wei, 'ether'))
            affordable = relay_bal_wei // cost_per_chunk if cost_per_chunk else 0
            print(
                f"[ov-repair] relay balance {bal_lcai:.4f} LCAI — need ~{need_lcai:.2f} LCAI "
                f"for {len(missing_indices)} chunks (~{affordable} affordable)"
            )
            if affordable < 1:
                raise Exception(
                    f'Relay wallet has only {bal_lcai:.4f} LCAI but repair needs ~{need_lcai:.2f} LCAI gas '
                    f'for {len(missing_indices)} chunks. Fund {relay_acct.address} with LCAI and retry.'
                )

            job['phase'] = 'uploading'
            _do_ov_repair_upload(job_id, repair_memory_id, _chunk_at, missing_indices, active_address)
            for path in (tmp_path, b64_path):
                try:
                    os.unlink(path)
                except Exception:
                    pass
            return

        # ── NORMAL UPLOAD MODE ────────────────────────────────────────────────
        with open(tmp_path, 'rb') as f:
            raw = f.read()
        mime = _mime_for_filename(job.get('file_name'))
        data_uri = 'data:' + mime + ';base64,' + base64.b64encode(raw).decode('ascii')
        del raw
        chunks = [data_uri[i:i + CHUNK_SIZE] for i in range(0, len(data_uri), CHUNK_SIZE)]

        job['total']  = len(chunks)
        job['status'] = 'queued'

        with _relay_job_lock:
            job['status'] = 'initializing'
            user_wallet = job['wallet']
            title       = job.get('title') or 'Untitled'
            caption     = job.get('caption') or ''
            mem_type    = job.get('mem_type') or 'video'
            template    = job.get('template') or ''
            init_gas    = _cap_gas_price(400_000, _lcai_gas_price())

            with _nonce_lock:
                nonce = w3_local.eth.get_transaction_count(relay_acct.address, 'pending')
                tx = contract.functions.initMemoryRelay(
                    Web3.to_checksum_address(user_wallet),
                    title, caption, mem_type, len(chunks), template,
                ).build_transaction({
                    'from':     relay_acct.address,
                    'nonce':    nonce,
                    'gas':      400_000,
                    'gasPrice': init_gas,
                    'chainId':  CHAIN_ID,
                })
                signed  = w3_local.eth.account.sign_transaction(tx, RELAY_PRIVATE_KEY)
                tx_hash = w3_local.eth.send_raw_transaction(signed.raw_transaction)
            receipt = w3_local.eth.wait_for_transaction_receipt(tx_hash, timeout=60)

            memory_id = _parse_memory_id_from_receipt(w3_local, receipt)
            if memory_id is None:
                raise Exception('Failed to get memoryId from initMemoryRelay')
            job['memoryId'] = memory_id
            job['status']   = 'uploading'
            nonce += 1

            _MAX_BATCH = 25
            _MIN_BATCH = 8
            batch_size = max(CHUNK_BATCH_SIZE, 20)
            chunk_idx  = 0
            with concurrent.futures.ThreadPoolExecutor(max_workers=_MAX_BATCH) as pool:
                while chunk_idx < len(chunks):
                    batch          = chunks[chunk_idx: chunk_idx + batch_size]
                    gas_price      = _lcai_gas_price()
                    future_map     = {}
                    had_real_error = False

                    for j, chunk in enumerate(batch):
                        ci = chunk_idx + j
                        cn = nonce + j
                        f  = pool.submit(
                            _send_one_ov_chunk_tx, memory_id, ci, chunk, cn, gas_price, active_address
                        )
                        future_map[f] = (ci, cn, chunk)

                    for f in concurrent.futures.as_completed(future_map):
                        ci, cn, chunk = future_map[f]
                        try:
                            f.result()
                        except Exception as e:
                            err_str = str(e).lower()
                            if 'nonce too low' in err_str or 'already known' in err_str:
                                print(f"[ov-upload] chunk {ci} got 'nonce too low' — retrying once.")
                                _send_one_ov_chunk_tx(
                                    memory_id, ci, chunk, cn, _lcai_gas_price(), active_address
                                )
                            else:
                                had_real_error = True
                                _send_one_ov_chunk_tx(
                                    memory_id, ci, chunk, cn, _lcai_gas_price(), active_address
                                )
                        job['progress'] += 1

                    nonce     += len(batch)
                    chunk_idx += len(batch)

                    if had_real_error:
                        batch_size = max(batch_size - 5, _MIN_BATCH)
                        print(f"[ov-chunked-upload] batch error — backing off to {batch_size} chunks/batch")
                    else:
                        batch_size = min(batch_size + 3, _MAX_BATCH)
                        print(f"[ov-chunked-upload] clean batch — stepping up to {batch_size} chunks/batch")

        job['status'] = 'complete'
        try:
            os.unlink(tmp_path)
        except Exception:
            pass

    except Exception as e:
        job['status'] = 'error'
        job['error']  = str(e)
        print(f"Chunked OrcaVault upload error [{job_id}]: {e}")
        try:
            os.unlink(tmp_path)
        except Exception:
            pass


def _do_ov_repair_upload(job_id, memory_id, chunk_source, missing_indices, active_address):
    """Submit only missing OrcaVault chunks via addChunkRelay."""
    job = ov_upload_jobs[job_id]
    try:
        with _relay_job_lock:
            job['status']   = 'uploading'
            job['phase']    = 'uploading'
            job['repaired'] = 0
            job['failed']   = 0
            relay_acct = Account.from_key(RELAY_PRIVATE_KEY)
            w3_local   = Web3(Web3.HTTPProvider(RPC_URL))
            contract   = w3_local.eth.contract(
                address=Web3.to_checksum_address(active_address),
                abi=V3_ABI,
            )
            chain_total, _ = _get_ov_memory_created(w3_local, active_address, memory_id)

            job['phase'] = 'flushing'
            flushed = _flush_stuck_relay_nonces(
                w3_local, relay_acct,
                repair_video_id=memory_id,
                contract_address=active_address,
                job=job,
            )
            if flushed:
                print(f"[ov-repair] job {job_id}: resolved {flushed} pending relay nonce(s) before upload")
            job['phase'] = 'uploading'

            def _get_chunk(ci):
                if callable(chunk_source):
                    return chunk_source(ci)
                return chunk_source[ci]

            for ci in missing_indices:
                if ci >= chain_total:
                    raise Exception(
                        f'Chunk {ci} is out of range for memory {memory_id} (totalChunks={chain_total}). '
                        f'Wrong memory ID?'
                    )
                chunk_data = _get_chunk(ci)
                try:
                    contract.functions.addChunkRelay(memory_id, ci, chunk_data).call(
                        {'from': relay_acct.address}
                    )
                except Exception as sim_err:
                    raise Exception(
                        f'Chunk {ci} would revert on-chain for memory {memory_id}: {sim_err}'
                    ) from sim_err

                with _nonce_lock:
                    nonce     = w3_local.eth.get_transaction_count(relay_acct.address, 'latest')
                    gas_price = _lcai_gas_price()
                    receipt   = _send_one_ov_chunk_tx(
                        memory_id, ci, chunk_data, nonce, gas_price, active_address,
                        receipt_timeout=900,
                    )
                if receipt.get('status') != 1:
                    job['failed'] = job.get('failed', 0) + 1
                    raise Exception(f'Chunk {ci} transaction reverted on-chain')
                job['repaired'] = job.get('repaired', 0) + 1
                job['progress'] = job.get('progress', 0) + 1
                if job['progress'] % 25 == 0:
                    print(
                        f"[ov-repair] job {job_id}: {job['progress']}/{len(missing_indices)} "
                        f"chunks stored for memory {memory_id}"
                    )

            job['status'] = 'complete'
            print(f"[ov-repair] job {job_id} complete — repaired {job['repaired']} chunks for memory {memory_id}")
    except Exception as e:
        job['status'] = 'error'
        job['error']  = str(e)
        print(f"OrcaVault repair upload error [{job_id}]: {e}")


@app.route('/api/orcavault/upload-progress/<job_id>', methods=['GET'])
def orcavault_upload_progress(job_id):
    """Poll OrcaVault upload job status. Returns status/progress/total/memoryId/error/phase."""
    job = ov_upload_jobs.get(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    # sets are not JSON-serializable — omit pieces_got from response
    out = {k: v for k, v in job.items() if k != 'pieces_got'}
    return jsonify(out)


_ERC8004_VALIDATION_ABI = [
    {
        "name": "validationRequest",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "validatorAddress", "type": "address"},
            {"name": "agentId", "type": "uint256"},
            {"name": "requestURI", "type": "string"},
            {"name": "requestHash", "type": "bytes32"},
        ],
        "outputs": [],
    },
    {
        "name": "validationResponse",
        "type": "function",
        "stateMutability": "nonpayable",
        "inputs": [
            {"name": "requestHash", "type": "bytes32"},
            {"name": "response", "type": "uint8"},
            {"name": "responseURI", "type": "string"},
            {"name": "responseHash", "type": "bytes32"},
            {"name": "tag", "type": "string"},
        ],
        "outputs": [],
    },
]


def _maybe_erc8004_validate_memory(memory_id, data_uri, mem_type):
    """
    Best-effort ERC-8004 ValidationRegistry write for a stored memory.
    Requires ORCAVAULT_AGENT_PRIVATE_KEY (agent owner requests; relay responds as validator).
    Never raises to the caller — validation must not break uploads.
    """
    try:
        if not ERC8004_VALIDATION_REGISTRY or not ORCAVAULT_AGENT_PRIVATE_KEY or not RELAY_PRIVATE_KEY:
            return
        # Decode content bytes from data URI for the content-hash check
        raw = data_uri
        if ',' in raw:
            raw = raw.split(',', 1)[1]
        try:
            content = base64.b64decode(raw)
        except Exception:
            content = data_uri.encode('utf-8', errors='ignore')
        content_hash = w3.keccak(content)
        payload = {
            'type': 'orcavault-content-hash-check-v1',
            'agentId': ERC8004_AGENT_ID,
            'memoryId': int(memory_id),
            'version': 'v3',
            'streamUrl': f'{os.environ.get("PUBLIC_RELAY_URL", "https://orcavault-production.up.railway.app").rstrip("/")}/api/media/stream/orcavault/v3/{int(memory_id)}',
            'contentHash': content_hash.hex(),
            'memType': mem_type,
            'bytes': len(content),
            'check': 'keccak256(decoded dataURI body) == contentHash',
        }
        import json as _json
        raw_payload = _json.dumps(payload, separators=(',', ':'), sort_keys=True).encode()
        request_hash = w3.keccak(raw_payload)
        # Off-chain URI: stream URL is enough for v1 (hash is committed in requestHash)
        request_uri = payload['streamUrl']
        agent_acct = Account.from_key(
            ORCAVAULT_AGENT_PRIVATE_KEY if ORCAVAULT_AGENT_PRIVATE_KEY.startswith('0x')
            else '0x' + ORCAVAULT_AGENT_PRIVATE_KEY
        )
        relay_acct = get_relay_account()
        # Reference contract forbids validatorAddress == msg.sender, so the agent
        # owner must submit the request naming the relay as validator.
        w3_local = Web3(Web3.HTTPProvider(RPC_URL))
        ct = w3_local.eth.contract(
            address=Web3.to_checksum_address(ERC8004_VALIDATION_REGISTRY),
            abi=_ERC8004_VALIDATION_ABI,
        )
        # Request
        with _nonce_lock:
            nonce = w3_local.eth.get_transaction_count(agent_acct.address, 'pending')
            tx = ct.functions.validationRequest(
                relay_acct.address, ERC8004_AGENT_ID, request_uri, request_hash
            ).build_transaction({
                'from': agent_acct.address,
                'nonce': nonce,
                'gas': 400_000,
                'gasPrice': _lcai_gas_price(),
                'chainId': CHAIN_ID,
            })
            signed = agent_acct.sign_transaction(tx)
            tx_hash = w3_local.eth.send_raw_transaction(signed.raw_transaction)
        w3_local.eth.wait_for_transaction_receipt(tx_hash, timeout=180)
        # Re-check hash (self-attested) then respond as relay validator
        if w3.keccak(content) != content_hash:
            score = 0
            tag = 'content-hash-mismatch'
        else:
            score = 100
            tag = 'content-hash-match'
        zero_hash = b'\x00' * 32
        with _nonce_lock:
            nonce = w3_local.eth.get_transaction_count(relay_acct.address, 'pending')
            tx = ct.functions.validationResponse(
                request_hash, score, request_uri, zero_hash, tag
            ).build_transaction({
                'from': relay_acct.address,
                'nonce': nonce,
                'gas': 300_000,
                'gasPrice': _lcai_gas_price(),
                'chainId': CHAIN_ID,
            })
            signed = relay_acct.sign_transaction(tx)
            tx_hash = w3_local.eth.send_raw_transaction(signed.raw_transaction)
        w3_local.eth.wait_for_transaction_receipt(tx_hash, timeout=180)
        print(f"[erc8004] validated memory {memory_id} score={score} requestHash={request_hash.hex()}")
    except Exception as e:
        print(f"[erc8004] validation skipped for memory {memory_id}: {e}")


@app.route('/api/relay-upload', methods=['POST'])
def relay_upload():
    """
    One-click upload: server submits all chunk transactions on behalf of the user.
    Requires relay access (owner wallet or paid 2 LCAI).

    Body (JSON):
      ownerAddress  : string   — user's wallet address
      title         : string
      caption       : string
      memType       : string   — "photo" | "video" | "audio" | "document"
      template      : string
      dataURI       : string   — full base64 data URI of the file

    Returns:
      { success: true, memoryId: N, totalChunks: N, txHashes: [...] }
    """
    if not RELAY_PRIVATE_KEY or not V3_CONTRACT_ADDRESS:
        return jsonify({'error': 'Relay not configured'}), 500

    body = request.get_json()
    if not body:
        return jsonify({'error': 'No JSON body'}), 400

    owner_address = body.get('ownerAddress', '').strip()
    title         = body.get('title', 'Untitled').strip()
    caption       = body.get('caption', '').strip()
    mem_type      = body.get('memType', 'video').strip()
    template      = body.get('template', '').strip()
    data_uri      = body.get('dataURI', '')
    signature     = (body.get('signature', '') or '').strip()
    timestamp     = str(body.get('timestamp', '') or '').strip()

    if not owner_address or not data_uri:
        return jsonify({'error': 'ownerAddress and dataURI are required'}), 400

    try:
        owner_address = Web3.to_checksum_address(owner_address)
    except Exception:
        return jsonify({'error': 'Invalid owner address'}), 400

    # ── Verify wallet ownership ───────────────────────────────────────────────
    # One off-chain signature proves the caller controls owner_address before the
    # relay spends gas uploading on their behalf. Message must match the client.
    if not signature or not timestamp:
        return jsonify({'error': 'Missing signature — reconnect your wallet and try the upload again'}), 401
    try:
        expected_message = (
            "OrcaVault one-click upload\n"
            f"Wallet: {owner_address.lower()}\n"
            f"Timestamp: {timestamp}"
        )
        recovered = Account.recover_message(
            encode_defunct(text=expected_message), signature=signature
        )
        if Web3.to_checksum_address(recovered) != owner_address:
            return jsonify({'error': 'Signature does not match wallet'}), 401
        stale = _reject_stale_sig(timestamp, signature)
        if stale:
            return stale
    except Exception as e:
        return jsonify({'error': f'Signature error: {e}'}), 401

    # ── Access check ──────────────────────────────────────────────────────────
    if not has_relay_access(owner_address):
        relay        = get_relay_account()
        balance_lcai = float(w3.from_wei(w3.eth.get_balance(relay.address), 'ether'))
        fee          = current_fee_lcai(balance_lcai)
        return jsonify({
            'error':        'No relay access',
            'message':      f"Send {fee} LCAI to {relay.address} to unlock one-click uploads, then call /api/register-payment",
            'relay_wallet': relay.address,
            'fee_lcai':     fee,
            'paused':       fee is None,
        }), 403

    # ── Upload ────────────────────────────────────────────────────────────────
    chunks       = [data_uri[i:i+CHUNK_SIZE] for i in range(0, len(data_uri), CHUNK_SIZE)]
    total_chunks = len(chunks)
    relay_acct   = get_relay_account()
    contract     = get_contract()
    tx_hashes    = []

    try:
        # 1. initMemoryRelay — get memoryId from receipt logs
        receipt, tx_hash = send_tx(
            contract.functions.initMemoryRelay(
                owner_address, title, caption, mem_type, total_chunks, template
            ),
            relay_acct
        )
        tx_hashes.append(tx_hash)

        # Parse memoryId from MemoryCreated event
        memory_id = None
        MEMORY_CREATED_TOPIC = w3.keccak(
            text="MemoryCreated(uint256,address,string,string,string,uint256,string,uint256)"
        ).hex()
        for log in receipt.logs:
            if len(log.topics) > 0 and log.topics[0].hex() == MEMORY_CREATED_TOPIC:
                memory_id = int(log.topics[1].hex(), 16)
                break

        if memory_id is None:
            return jsonify({'error': 'Failed to get memoryId from initMemoryRelay'}), 500

        # 2. addChunkRelay for each chunk
        for i, chunk_data in enumerate(chunks):
            receipt, tx_hash = send_tx(
                contract.functions.addChunkRelay(memory_id, i, chunk_data),
                relay_acct
            )
            tx_hashes.append(tx_hash)

        # Best-effort ERC-8004 validation (never blocks the user upload).
        try:
            threading.Thread(
                target=_maybe_erc8004_validate_memory,
                args=(memory_id, data_uri, mem_type),
                daemon=True,
            ).start()
        except Exception as _ve:
            print(f"[erc8004] validation spawn skipped: {_ve}")

        return jsonify({
            'success':     True,
            'memoryId':    memory_id,
            'totalChunks': total_chunks,
            'txHashes':    tx_hashes,
            'owner':       owner_address,
        })

    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/relay-status', methods=['GET'])
def relay_status():
    """Check relay wallet balance and paid wallet count."""
    relay = get_relay_account()
    balance_wei  = w3.eth.get_balance(relay.address)
    balance_lcai = float(w3.from_wei(balance_wei, 'ether'))
    paid_count   = len(load_paid_wallets())
    return jsonify({
        'address':      relay.address,
        'balance':      balance_lcai,
        'enough':       balance_lcai > 0.001,
        'paid_wallets': paid_count,
        'fee_lcai':     BASE_FEE_LCAI,
    })

@app.route('/api/lighttube/hidden', methods=['GET'])
def lighttube_get_hidden():
    """Public hidden ids. Always 200. complete is false when any part could not be read."""
    saved, saved_ok = _saved_ids(LIGHTTUBE_HIDDEN_FILE)
    remote, remote_ok = _remote_ids(
        GITHUB_THUMB_REPO + ':moderation/permanent_hidden.json',
        lambda: _github_read_json('moderation/permanent_hidden.json'))
    table, table_ok = _floor_table()
    floor, floor_ok = _ids_of(table, table_ok, 'lighttube')
    hidden = saved + remote + list(LIGHTTUBE_HIDDEN_SEED) + floor
    return jsonify({
        'hidden': _id_list(hidden),
        'complete': bool(saved_ok and remote_ok and floor_ok),
    })

@app.route('/api/lighttube/hide', methods=['POST'])
def lighttube_hide():
    """
    Admin endpoint — hide a video from the LightTube feed.
    Body: { videoId: "N", adminKey: "secret" }
    """
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured on server'}), 500
    body = request.get_json()
    if not body:
        return jsonify({'error': 'No JSON body'}), 400
    video_id = body.get('videoId')
    admin_key = body.get('adminKey', '')
    if admin_key != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    if video_id is None:
        return jsonify({'error': 'videoId required'}), 400
    hidden = load_hidden_videos()
    hidden.add(str(video_id))
    save_hidden_videos(hidden)
    return jsonify({'success': True, 'hidden_count': len(hidden)})

@app.route('/api/lighttube/unhide', methods=['POST'])
def lighttube_unhide():
    """
    Admin endpoint — restore a hidden video to the LightTube feed.
    Body: { videoId: "N", adminKey: "secret" }
    """
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured on server'}), 500
    body = request.get_json()
    if not body:
        return jsonify({'error': 'No JSON body'}), 400
    video_id = body.get('videoId')
    admin_key = body.get('adminKey', '')
    if admin_key != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    if video_id is None:
        return jsonify({'error': 'videoId required'}), 400
    hidden = load_hidden_videos()
    hidden.discard(str(video_id))
    save_hidden_videos(hidden)
    return jsonify({'success': True, 'hidden_count': len(hidden)})

@app.route('/api/lighttube/permanent-remove', methods=['POST'])
def lighttube_permanent_remove():
    """
    Admin — permanently remove a video. Writes to GitHub so it survives all future redeploys.
    Cannot be restored via the UI (use Railway env var LIGHTTUBE_HIDDEN_IDS to manually override).
    Body: { videoId: "v3-2", adminKey: "secret" }
    """
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured on server'}), 500
    body = request.get_json()
    if not body:
        return jsonify({'error': 'No JSON body'}), 400
    if body.get('adminKey') != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    video_id = body.get('videoId')
    if not video_id:
        return jsonify({'error': 'videoId required'}), 400
    add_permanent_hidden(str(video_id))
    print(f"[MODERATION] Permanently removed video {video_id}")
    return jsonify({'success': True, 'message': f'Video {video_id} permanently removed and written to GitHub'})

@app.route('/api/lighttube/ban-wallet', methods=['POST'])
def lighttube_ban_wallet():
    """
    Admin — permanently ban a wallet from uploading + optionally permanently remove their video.
    Ban list written to GitHub — survives all future redeploys.
    Body: { wallet: "0x...", videoId: "v3-2" (optional), adminKey: "secret" }
    """
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured on server'}), 500
    body = request.get_json()
    if not body:
        return jsonify({'error': 'No JSON body'}), 400
    if body.get('adminKey') != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    wallet   = body.get('wallet', '').strip().lower()
    video_id = body.get('videoId')
    if not wallet:
        return jsonify({'error': 'wallet required'}), 400
    add_banned_wallet_gh(wallet)
    if video_id:
        add_permanent_hidden(str(video_id))
    print(f"[MODERATION] Banned wallet {wallet[:10]}... video={video_id or 'none'}")
    return jsonify({
        'success': True,
        'message': f'Wallet banned forever. Video {"permanently removed" if video_id else "not changed"}.'
    })

@app.route('/api/lighttube/moderation-lists', methods=['GET'])
def lighttube_moderation_lists():
    """
    Admin — return permanent hidden IDs and banned wallets. Admin key required.
    """
    admin_key = request.args.get('adminKey', '')
    if not LIGHTTUBE_ADMIN_KEY or admin_key != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    return jsonify({
        'permanent_hidden': list(get_permanent_hidden()),
        'banned_wallets':   list(get_banned_wallets_gh()),
    })

# ─── OrcaMint moderation (GitHub-backed, survives all redeploys) ──────────────

ORCAMINT_GITHUB_REPO   = "Keiko-Dev-LCAI/orcamint"
ORCAMINT_GITHUB_BRANCH = "main"
ORCAMINT_FEE_USD       = float(os.environ.get("ORCAMINT_FEE_USD", "0.50"))
ORCAMINT_FEE_WALLET    = os.environ.get("ORCAMINT_FEE_WALLET", "").strip().lower()
ORCAMINT_USED_TX_FILE  = os.environ.get("ORCAMINT_USED_TX_FILE", "/data/orcamint_used_tx.json")

_om_perm_hidden_cache    = None   # set of permanently hidden token IDs
_om_banned_wallets_cache = None   # set of permanently banned wallet addresses

def _github_read_json_repo(repo, branch, path):
    """Read a JSON file from any GitHub repo. Returns parsed data or None on error."""
    if not GITHUB_TOKEN:
        return None
    api_url = f"https://api.github.com/repos/{repo}/contents/{path}?ref={branch}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github.v3+json"}
    try:
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
            content = base64.b64decode(data["content"].replace("\n", "")).decode()
            return json.loads(content)
    except Exception:
        return None

def _github_write_json_repo(repo, branch, path, data, message):
    """Write a JSON file to any GitHub repo. Creates or updates."""
    if not GITHUB_TOKEN:
        return False
    api_url = f"https://api.github.com/repos/{repo}/contents/{path}"
    headers = {"Authorization": f"token {GITHUB_TOKEN}", "Accept": "application/vnd.github.v3+json", "Content-Type": "application/json"}
    sha = None
    try:
        req = urllib.request.Request(f"{api_url}?ref={branch}", headers=headers)
        with urllib.request.urlopen(req, timeout=10) as r:
            sha = json.loads(r.read()).get("sha")
    except Exception:
        pass
    content_b64 = base64.b64encode(json.dumps(data, indent=2).encode()).decode()
    body = {"message": message, "content": content_b64, "branch": branch}
    if sha:
        body["sha"] = sha
    try:
        req = urllib.request.Request(api_url, data=json.dumps(body).encode(), headers=headers, method="PUT")
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
        return True
    except Exception as e:
        print(f"Warning: could not write {path} to {repo}: {e}")
        return False

def get_om_permanent_hidden():
    """Return OrcaMint permanent hidden set. Loaded once per process startup."""
    global _om_perm_hidden_cache
    if _om_perm_hidden_cache is None:
        from_github = _github_read_json_repo(ORCAMINT_GITHUB_REPO, ORCAMINT_GITHUB_BRANCH, "moderation/permanent_hidden.json") or []
        _om_perm_hidden_cache = set(str(x) for x in from_github)
    return _om_perm_hidden_cache

def add_om_permanent_hidden(token_id):
    """Permanently hide an OrcaMint NFT by token ID. Writes to GitHub in background."""
    perm = get_om_permanent_hidden()
    perm.add(str(token_id))
    snapshot = list(perm)
    threading.Thread(
        target=_github_write_json_repo,
        args=(ORCAMINT_GITHUB_REPO, ORCAMINT_GITHUB_BRANCH, "moderation/permanent_hidden.json", snapshot, f"Permanently hide token {token_id}"),
        daemon=True
    ).start()

def get_om_banned_wallets():
    """Return OrcaMint banned wallets set. Loaded once per process startup."""
    global _om_banned_wallets_cache
    if _om_banned_wallets_cache is None:
        from_github = _github_read_json_repo(ORCAMINT_GITHUB_REPO, ORCAMINT_GITHUB_BRANCH, "moderation/banned_wallets.json") or []
        _om_banned_wallets_cache = set(w.lower() for w in from_github)
    return _om_banned_wallets_cache

def add_om_banned_wallet(wallet):
    """Permanently ban a wallet from OrcaMint. Writes to GitHub in background."""
    banned = get_om_banned_wallets()
    banned.add(wallet.lower())
    snapshot = list(banned)
    threading.Thread(
        target=_github_write_json_repo,
        args=(ORCAMINT_GITHUB_REPO, ORCAMINT_GITHUB_BRANCH, "moderation/banned_wallets.json", snapshot, f"Ban wallet {wallet[:10]}"),
        daemon=True
    ).start()

@app.route('/api/orcamint/permanent-remove', methods=['POST'])
def orcamint_permanent_remove():
    """
    Admin — permanently remove an OrcaMint NFT. Writes to GitHub so it survives all future redeploys.
    Body: { tokenId: "5", adminKey: "secret" }
    """
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured on server'}), 500
    body = request.get_json()
    if not body:
        return jsonify({'error': 'No JSON body'}), 400
    if body.get('adminKey') != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    token_id = body.get('tokenId')
    if token_id is None:
        return jsonify({'error': 'tokenId required'}), 400
    add_om_permanent_hidden(str(token_id))
    print(f"[ORCAMINT MOD] Permanently removed token {token_id}")
    return jsonify({'success': True, 'message': f'Token {token_id} permanently removed and written to GitHub'})

@app.route('/api/orcamint/ban-wallet', methods=['POST'])
def orcamint_ban_wallet():
    """
    Admin — permanently ban a wallet + optionally permanently remove their token.
    Body: { wallet: "0x...", tokenId: "5" (optional), adminKey: "secret" }
    """
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured on server'}), 500
    body = request.get_json()
    if not body:
        return jsonify({'error': 'No JSON body'}), 400
    if body.get('adminKey') != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    wallet   = body.get('wallet', '').strip().lower()
    token_id = body.get('tokenId')
    if not wallet:
        return jsonify({'error': 'wallet required'}), 400
    add_om_banned_wallet(wallet)
    if token_id is not None:
        add_om_permanent_hidden(str(token_id))
    print(f"[ORCAMINT MOD] Banned wallet {wallet[:10]}... token={token_id or 'none'}")
    return jsonify({
        'success': True,
        'message': f'Wallet banned forever. Token {"permanently removed" if token_id is not None else "not changed"}.'
    })

@app.route('/api/orcamint/moderation-lists', methods=['GET'])
def orcamint_moderation_lists():
    """Admin — return permanent hidden token IDs and banned wallets. Admin key required."""
    admin_key = request.args.get('adminKey', '')
    if not LIGHTTUBE_ADMIN_KEY or admin_key != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    return jsonify({
        'permanent_hidden': list(get_om_permanent_hidden()),
        'banned_wallets':   list(get_om_banned_wallets()),
    })

@app.route('/api/lighttube/update-metadata', methods=['POST'])
def lighttube_update_metadata():
    """
    Admin endpoint — update title/description/category for a relay-uploaded video.
    The relay wallet was the uploader on-chain, so it can sign the updateMetadata tx.
    Body: { videoId: 4, title: "...", description: "...", category: "...", adminKey: "secret" }
    """
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured on server'}), 500
    if not LIGHTTUBE_V3_ADDRESS:
        return jsonify({'error': 'V3 contract address not configured'}), 500
    if not RELAY_PRIVATE_KEY:
        return jsonify({'error': 'Relay key not configured'}), 500
    body = request.get_json()
    if not body:
        return jsonify({'error': 'No JSON body'}), 400
    if body.get('adminKey', '') != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    video_id   = body.get('videoId')
    title      = body.get('title', '')
    desc       = body.get('description', '')
    category   = body.get('category', '')
    if video_id is None:
        return jsonify({'error': 'videoId required'}), 400
    try:
        relay_acct = Account.from_key(RELAY_PRIVATE_KEY)
        ct = w3.eth.contract(
            address=Web3.to_checksum_address(LIGHTTUBE_V3_ADDRESS),
            abi=LIGHTTUBE_V2_ABI
        )
        nonce     = w3.eth.get_transaction_count(relay_acct.address)
        gas_price = int(w3.eth.gas_price * 1.2)
        tx = ct.functions.updateMetadata(int(video_id), title, desc, category).build_transaction({
            'from': relay_acct.address, 'nonce': nonce,
            'gas': 500_000, 'gasPrice': gas_price, 'chainId': CHAIN_ID,
        })
        signed  = relay_acct.sign_transaction(tx)
        tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
        receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)
        return jsonify({'success': True, 'txHash': tx_hash.hex(), 'status': receipt.status})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/lighttube/overrides', methods=['GET'])
def lighttube_get_overrides():
    """Public — returns metadata overrides so frontend can apply them over on-chain data."""
    return jsonify(_filter_map('lighttube', load_lt_overrides()))

@app.route('/api/lighttube/set-override', methods=['POST'])
def lighttube_set_override():
    """Admin — set a metadata override for a video. Merges with existing on-chain data client-side.
    Body: { videoId: "v3-4", title: "...", description: "...", category: "...", adminKey: "..." }
    Any field can be omitted — only provided fields are overridden.
    """
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured'}), 500
    body = request.get_json()
    if not body or body.get('adminKey', '') != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    vid = str(body.get('videoId', ''))
    if not vid:
        return jsonify({'error': 'videoId required'}), 400
    overrides = load_lt_overrides()
    entry = overrides.get(vid, {})
    for field in ('title', 'description', 'category', 'uploader'):
        if field in body:
            entry[field] = body[field]
    overrides[vid] = entry
    save_lt_overrides(overrides)
    return jsonify({'success': True, 'videoId': vid, 'override': entry})

# ─── OrcaVault hidden memory registry ────────────────────────────────────────

@app.route('/api/orcavault/hidden', methods=['GET'])
def orcavault_get_hidden():
    """Public hidden ids. Always 200, and never shorter than today's floor.

    complete is false when any part could not be read. The saved visibility map
    is returned as stored.
    """
    saved, saved_ok = _saved_ids(ORCAVAULT_HIDDEN_FILE)
    table, table_ok = _floor_table()
    floor, floor_ok = _ids_of(table, table_ok, 'orcavault')
    hidden = _with_closed_archives(saved + list(ORCAVAULT_HIDDEN_SEED) + floor)
    remote, remote_ok = _remote_ids(
        ORCAVAULT_GITHUB_REPO + ':moderation/perm_removed.json',
        lambda: _github_read_json_repo(
            ORCAVAULT_GITHUB_REPO, ORCAVAULT_GITHUB_BRANCH,
            'moderation/perm_removed.json'))
    perm = _with_closed_archives(remote)
    vaults, vaults_ok = _saved_ids(ORCAVAULT_HIDDEN_VAULTS_FILE)
    vault_floor, vault_floor_ok = _ids_of(table, table_ok, 'orcavault_vaults')
    visible, visible_ok = _saved_map(ORCAVAULT_VISIBILITY_FILE)
    banned, banned_ok = _remote_ids(
        ORCAVAULT_GITHUB_REPO + ':moderation/banned_wallets.json',
        lambda: _github_read_json_repo(
            ORCAVAULT_GITHUB_REPO, ORCAVAULT_GITHUB_BRANCH,
            'moderation/banned_wallets.json'))
    complete = all((
        saved_ok, floor_ok, remote_ok, vaults_ok, vault_floor_ok, visible_ok, banned_ok,
    ))
    return jsonify({
        'hidden': _id_list(hidden),
        'perm_removed': _id_list(perm),
        'banned_wallets': [item.lower() for item in banned],
        'visibility_overrides': visible,
        'hidden_vaults': _id_list(vaults + vault_floor),
        'complete': complete,
    })


@app.route('/api/orcavault/hide-vault', methods=['POST'])
def orcavault_hide_vault():
    """
    Hide an archive (vault) from My Archives / app lists.
    Body: { vaultId, adminKey } OR owner-signed
      { vaultId, wallet, signature, timestamp, message }.
    Message must be:
      Hide OrcaVault archive
      Vault ID: {id}
      Wallet: {wallet}
      Timestamp: {timestamp}
    """
    body = request.get_json(force=True, silent=True) or {}
    vault_id = body.get('vaultId')
    if vault_id is None or str(vault_id).strip() == '':
        return jsonify({'error': 'vaultId required'}), 400
    vault_id = str(vault_id).strip()

    admin_key = (body.get('adminKey') or '').strip()
    is_admin = bool(LIGHTTUBE_ADMIN_KEY) and admin_key and admin_key == LIGHTTUBE_ADMIN_KEY

    if not is_admin:
        wallet = (body.get('wallet') or '').strip().lower()
        signature = (body.get('signature') or '').strip()
        timestamp = str(body.get('timestamp') or '').strip()
        # Prefer the exact message the client signed (same pattern as creator-delete /
        # set-visibility). Fall back to reconstructing it if message is omitted.
        message = (body.get('message') or '').strip() or (
            f"Hide OrcaVault archive\nVault ID: {vault_id}\n"
            f"Wallet: {wallet}\nTimestamp: {timestamp}"
        )
        if not wallet or not signature:
            return jsonify({'error': 'wallet signature required (or adminKey)'}), 401
        # Soft-validate the signed text so a random signature can't hide arbitrary vaults
        if f"Vault ID: {vault_id}" not in message or f"Wallet: {wallet}" not in message:
            return jsonify({'error': 'Signed message does not match vault/wallet'}), 401
        try:
            # Match creator-delete: recover against the message that was actually signed
            recovered = Account.recover_message(
                encode_defunct(text=message), signature=signature
            ).lower()
            if recovered != wallet:
                return jsonify({
                    'error': 'Signature does not match wallet',
                    'recovered': recovered[:10] + '…',
                }), 401
        except Exception as e:
            return jsonify({'error': f'Signature error: {e}'}), 401
        # Owner check: VaultCreated owner on V1 or V2
        try:
            w3_local = Web3(Web3.HTTPProvider(RPC_URL))
            owner_ok = False
            v1_addr = os.environ.get("ORCAVAULT_V1_ADDRESS", "0x2e7507aB9aF8bd706B1B28B5a7316ce5F17d3D4e")
            VAULT_ABI = [{"inputs":[{"name":"","type":"uint256"}],"name":"vaults","outputs":[
                {"name":"owner","type":"address"},{"name":"name","type":"string"},{"name":"template","type":"string"},
                {"name":"description","type":"string"},{"name":"createdAt","type":"uint256"},{"name":"exists","type":"bool"}
            ],"stateMutability":"view","type":"function"}]
            for addr in (v1_addr, ORCAVAULT_V2_ADDRESS):
                if not addr:
                    continue
                try:
                    ct = w3_local.eth.contract(address=Web3.to_checksum_address(addr), abi=VAULT_ABI)
                    vm = ct.functions.vaults(int(vault_id)).call()
                    if vm[5] and vm[0].lower() == wallet:
                        owner_ok = True
                        break
                except Exception:
                    continue
            if not owner_ok:
                return jsonify({'error': 'Wallet is not the archive owner'}), 403
        except Exception as e:
            return jsonify({'error': f'Owner check failed: {e}'}), 500

    hidden = load_orcavault_hidden_vaults()
    hidden.add(vault_id)
    save_orcavault_hidden_vaults(hidden)
    print(f"[ORCAVAULT MOD] Hidden vault {vault_id}")
    return jsonify({'success': True, 'hidden_vaults': len(hidden)})


@app.route('/api/orcavault/unhide-vault', methods=['POST'])
def orcavault_unhide_vault():
    """Admin restore a hidden archive. Body: { vaultId, adminKey }."""
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured on server'}), 500
    body = request.get_json(force=True, silent=True) or {}
    if body.get('adminKey') != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    vault_id = body.get('vaultId')
    if vault_id is None:
        return jsonify({'error': 'vaultId required'}), 400
    if vault_number_is_blocked(vault_id):
        return _CLOSED_TEXT, 410
    hidden = load_orcavault_hidden_vaults()
    hidden.discard(str(vault_id))
    save_orcavault_hidden_vaults(hidden)
    return jsonify({'success': True, 'hidden_vaults': len(hidden)})

@app.route('/api/orcavault/hide', methods=['POST'])
def orcavault_hide():
    """Admin endpoint — hide a memory from OrcaVault.
    Body: { memoryId: "N", adminKey: "secret" }"""
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured on server'}), 500
    body = request.get_json()
    if not body:
        return jsonify({'error': 'No JSON body'}), 400
    memory_id = body.get('memoryId')
    admin_key = body.get('adminKey', '')
    if admin_key != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    if memory_id is None:
        return jsonify({'error': 'memoryId required'}), 400
    hidden = load_orcavault_hidden()
    hidden.add(str(memory_id))
    save_orcavault_hidden(hidden)
    return jsonify({'success': True, 'hidden_count': len(hidden)})

@app.route('/api/orcavault/unhide', methods=['POST'])
def orcavault_unhide():
    """Admin endpoint — restore a hidden memory to OrcaVault.
    Body: { memoryId: "N", adminKey: "secret" }"""
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured on server'}), 500
    body = request.get_json()
    if not body:
        return jsonify({'error': 'No JSON body'}), 400
    memory_id = body.get('memoryId')
    admin_key = body.get('adminKey', '')
    if admin_key != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    if memory_id is None:
        return jsonify({'error': 'memoryId required'}), 400
    if vault_number_is_blocked(memory_id):
        return _CLOSED_TEXT, 410
    hidden = load_orcavault_hidden()
    hidden.discard(str(memory_id))
    save_orcavault_hidden(hidden)
    return jsonify({'success': True, 'hidden_count': len(hidden)})

@app.route('/api/orcavault/report', methods=['POST'])
def orcavault_report():
    """Anyone can report a memory. Stores report for admin review."""
    body = request.get_json() or {}
    memory_id = body.get('memoryId', 'unknown')
    vault_id  = body.get('vaultId', 'unknown')
    reason    = body.get('reason', 'No reason given')
    reporter  = body.get('reporter', 'anonymous')
    report_entry = {
        'memoryId': memory_id,
        'vaultId':  vault_id,
        'reason':   reason,
        'reporter': reporter,
        'timestamp': time.time(),
    }
    # Append to reports file
    reports_file = os.environ.get("ORCAVAULT_REPORTS_FILE", "/data/orcavault_reports.json")
    try:
        try:
            with open(reports_file, 'r') as f:
                reports = json.load(f)
        except Exception:
            reports = []
        reports.append(report_entry)
        with open(reports_file, 'w') as f:
            json.dump(reports, f, indent=2)
    except Exception as e:
        print(f"Warning: could not save report: {e}")
    print(f"OrcaVault report: vault={vault_id} memory={memory_id} reason={reason} reporter={reporter}")
    return jsonify({'success': True})

_DELETE_MESSAGE = re.compile(r'^Delete memory (\d+) from OrcaVault$')
_VISIBILITY_MESSAGE = re.compile(r'^Set OrcaVault memory (\d+) visibility to (public|private)$')


def _whole_memory_number(value):
    """A memory number is digits only, with no extra characters and no leading zero."""
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip()
    if not text.isdigit():
        return None
    number = int(text)
    if str(number) != text:
        return None
    return number


def _guard_orcavault_owner_action(body, wallet, signature, message, memory_value, visibility=None):
    """Check the signed sentence and the chain owner before anything is saved.

    Returns a Flask response when the change must not happen, or None.
    """
    number = _whole_memory_number(memory_value)
    if number is None or not wallet or not signature or not message:
        return jsonify({'error': 'Unknown memory'}), 403
    try:
        recovered = Account.recover_message(encode_defunct(text=message), signature=signature)
    except Exception:
        return jsonify({'error': 'Signature verification failed'}), 401
    if recovered.lower() != wallet:
        return jsonify({'error': 'Signature mismatch — could not verify wallet ownership'}), 401
    text = message.strip()
    if visibility is None:
        match = _DELETE_MESSAGE.fullmatch(text)
        if not match or int(match.group(1)) != number:
            return jsonify({'error': 'Signed text does not match this delete'}), 403
    else:
        match = _VISIBILITY_MESSAGE.fullmatch(text)
        if not match or int(match.group(1)) != number or match.group(2) != visibility:
            return jsonify({'error': 'Signed text does not match this visibility change'}), 403
    # Numbers below 200000 are only unique inside one archive. The saved
    # lists still store the number alone, so an archive id in the request
    # is not enough. Row 2 puts the archive into the signed text and the lists.
    if number < 200000:
        return jsonify({'error': 'Unknown memory'}), 403
    vault_id = 0
    try:
        owns = _verify_orcavault_memory_owner(vault_id, number, wallet)
    except _ChainUnread:
        return jsonify({'error': 'Chain cannot be read. Try again.'}), 503
    if not owns:
        return jsonify({'error': 'Not the memory owner'}), 403
    return None


@app.route('/api/orcavault/creator-delete', methods=['POST'])
def orcavault_creator_delete():
    """Creator self-delete. The signer must own this memory, and the signed text must name it.
    Body: { memoryId, wallet, signature, message, vaultId? }"""
    body = request.get_json()
    if not body:
        return jsonify({'error': 'No JSON body'}), 400
    memory_id = body.get('memoryId')
    wallet_addr = body.get('wallet', '').strip().lower()
    signature = body.get('signature', '')
    message = body.get('message', '')
    if not memory_id or not wallet_addr or not signature or not message:
        return jsonify({'error': 'memoryId, wallet, signature, and message are required'}), 400
    refused = _guard_orcavault_owner_action(body, wallet_addr, signature, message, memory_id)
    if refused:
        return refused
    hidden = load_orcavault_hidden()
    hidden.add(str(_whole_memory_number(memory_id)))
    save_orcavault_hidden(hidden)
    return jsonify({'success': True})

@app.route('/api/orcavault/set-visibility', methods=['POST'])
def orcavault_set_visibility():
    """Owner sets public or private for their own memory.
    Body: { memoryIdx, wallet, signature, message, visibility, vaultId? }"""
    body = request.get_json()
    if not body:
        return jsonify({'error': 'No JSON body'}), 400
    memory_idx = body.get('memoryIdx')
    wallet_addr = body.get('wallet', '').strip().lower()
    signature = body.get('signature', '')
    message = body.get('message', '')
    visibility = body.get('visibility', '')
    if not memory_idx or not wallet_addr or not signature or not message:
        return jsonify({'error': 'memoryIdx, wallet, signature, and message are required'}), 400
    if visibility not in ('public', 'private'):
        return jsonify({'error': 'visibility must be "public" or "private"'}), 400
    refused = _guard_orcavault_owner_action(
        body, wallet_addr, signature, message, memory_idx, visibility=visibility)
    if refused:
        return refused
    number = _whole_memory_number(memory_idx)
    overrides = load_orcavault_visibility()
    overrides[str(number)] = {'setter': wallet_addr, 'visibility': visibility}
    save_orcavault_visibility(overrides)
    print(f"OrcaVault visibility: memory={number} visibility={visibility}")
    return jsonify({'success': True, 'memoryIdx': str(number), 'visibility': visibility})

# ─── OrcaVault 3-level moderation (GitHub-backed, survives all redeploys) ──────

ORCAVAULT_GITHUB_REPO   = "Keiko-Dev-LCAI/orcavault"
ORCAVAULT_GITHUB_BRANCH = "main"

_ov_perm_hidden_cache    = None
_ov_banned_wallets_cache = None

def get_ov_permanent_hidden():
    """Return OrcaVault permanently removed memory IDs. Loaded once per process startup."""
    global _ov_perm_hidden_cache
    if _ov_perm_hidden_cache is None:
        from_github = _github_read_json_repo(ORCAVAULT_GITHUB_REPO, ORCAVAULT_GITHUB_BRANCH, "moderation/perm_removed.json") or []
        _ov_perm_hidden_cache = set(str(x) for x in from_github)
    return _ov_perm_hidden_cache

def add_ov_permanent_hidden(memory_id):
    """Permanently remove an OrcaVault memory. Writes to GitHub in background."""
    perm = get_ov_permanent_hidden()
    perm.add(str(memory_id))
    snapshot = list(perm)
    threading.Thread(
        target=_github_write_json_repo,
        args=(ORCAVAULT_GITHUB_REPO, ORCAVAULT_GITHUB_BRANCH, "moderation/perm_removed.json", snapshot, f"Permanently remove memory {memory_id}"),
        daemon=True
    ).start()

def get_ov_banned_wallets():
    """Return OrcaVault permanently banned wallet addresses. Loaded once per process startup."""
    global _ov_banned_wallets_cache
    if _ov_banned_wallets_cache is None:
        from_github = _github_read_json_repo(ORCAVAULT_GITHUB_REPO, ORCAVAULT_GITHUB_BRANCH, "moderation/banned_wallets.json") or []
        _ov_banned_wallets_cache = set(w.lower() for w in from_github)
    return _ov_banned_wallets_cache

def add_ov_banned_wallet(wallet):
    """Permanently ban a wallet from OrcaVault. Writes to GitHub in background."""
    banned = get_ov_banned_wallets()
    banned.add(wallet.lower())
    snapshot = list(banned)
    threading.Thread(
        target=_github_write_json_repo,
        args=(ORCAVAULT_GITHUB_REPO, ORCAVAULT_GITHUB_BRANCH, "moderation/banned_wallets.json", snapshot, f"Ban wallet {wallet[:10]}"),
        daemon=True
    ).start()

@app.route('/api/orcavault/perm-remove', methods=['POST'])
def orcavault_perm_remove():
    """Admin — permanently remove an OrcaVault memory. GitHub-backed, survives all redeploys.
    Body: { memoryId: "N", adminKey: "secret" }"""
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured on server'}), 500
    body = request.get_json()
    if not body:
        return jsonify({'error': 'No JSON body'}), 400
    if body.get('adminKey') != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    memory_id = body.get('memoryId')
    if memory_id is None:
        return jsonify({'error': 'memoryId required'}), 400
    add_ov_permanent_hidden(str(memory_id))
    # Also add to temp hidden so it disappears immediately (before GitHub write completes)
    hidden = load_orcavault_hidden()
    hidden.add(str(memory_id))
    save_orcavault_hidden(hidden)
    print(f"[ORCAVAULT MOD] Permanently removed memory {memory_id}")
    return jsonify({'success': True, 'message': f'Memory {memory_id} permanently removed'})

@app.route('/api/orcavault/ban-wallet', methods=['POST'])
def orcavault_ban_wallet():
    """Admin — permanently ban a wallet + optionally permanently remove their memory.
    Body: { wallet: '0x...', memoryId: 'N' (optional), adminKey: 'secret' }"""
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured on server'}), 500
    body = request.get_json()
    if not body:
        return jsonify({'error': 'No JSON body'}), 400
    if body.get('adminKey') != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    wallet_addr = body.get('wallet', '').strip().lower()
    memory_id   = body.get('memoryId')
    if not wallet_addr:
        return jsonify({'error': 'wallet required'}), 400
    add_ov_banned_wallet(wallet_addr)
    if memory_id is not None:
        add_ov_permanent_hidden(str(memory_id))
        hidden = load_orcavault_hidden()
        hidden.add(str(memory_id))
        save_orcavault_hidden(hidden)
    print(f"[ORCAVAULT MOD] Banned wallet {wallet_addr[:10]}... memory={memory_id or 'none'}")
    return jsonify({
        'success': True,
        'message': f'Wallet banned forever. Memory {"permanently removed" if memory_id is not None else "not changed"}.'
    })

@app.route('/api/orcavault/moderation-lists', methods=['GET'])
def orcavault_moderation_lists():
    """Admin — return permanent removed IDs and banned wallets. Admin key required."""
    admin_key = request.args.get('adminKey', '')
    if not LIGHTTUBE_ADMIN_KEY or admin_key != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    return jsonify({
        'temp_hidden':    list(load_orcavault_hidden()),
        'perm_removed':   list(get_ov_permanent_hidden()),
        'banned_wallets': list(get_ov_banned_wallets()),
    })

# ═══════════════════════════════════════════════════════════════════════════════
#  LIGHTTUNES
# ═══════════════════════════════════════════════════════════════════════════════

LIGHTTUNES_V1_ADDRESS    = os.environ.get("LIGHTTUNES_V1_ADDRESS", "")
LIGHTTUNES_HIDDEN_FILE   = os.environ.get("LIGHTTUNES_HIDDEN_FILE", "/data/lighttunes_hidden.json")
LIGHTTUNES_OVERRIDES_FILE= os.environ.get("LIGHTTUNES_OVERRIDES_FILE", "/data/lighttunes_overrides.json")
LIGHTTUNES_HIDDEN_SEED   = {s.strip() for s in os.environ.get("LIGHTTUNES_HIDDEN_IDS", "").split(",") if s.strip()}
LIGHTTUNES_GITHUB_REPO   = "Keiko-Dev-LCAI/lighttunes"
LIGHTTUNES_GITHUB_BRANCH = "main"
LIGHTTUNES_THUMBS_DIR    = os.environ.get("LIGHTTUNES_THUMBS_DIR", "/data/lt_thumbs2")
LIGHTTUNES_FEE_USD       = float(os.environ.get("LIGHTTUNES_FEE_USD", "0.50"))
LIGHTTUNES_FEE_WALLET    = os.environ.get("LIGHTTUNES_FEE_WALLET", "").strip().lower()
LIGHTTUNES_USED_TX_FILE  = os.environ.get("LIGHTTUNES_USED_TX_FILE", "/data/lighttunes_used_tx.json")
LIGHTTUNES_VIEWS_FILE    = os.environ.get("LIGHTTUNES_VIEWS_FILE", "/data/lighttunes_views.json")
_lt_views_lock           = threading.Lock()

# ─── LCAI price feed (cached 5 min) ─────────────────────────────────────────
_lt_price_cache = {'price': None, 'ts': 0}

def _get_lcai_price_usd():
    """Fetch LCAI/USD price. Tries CoinGecko then DexScreener; caches 5 min."""
    global _lt_price_cache
    import urllib.request as _ur
    if time.time() - _lt_price_cache['ts'] < 300 and _lt_price_cache['price']:
        return _lt_price_cache['price']
    for cg_id in ('lightchain-ai', 'lightchain'):
        try:
            req = _ur.Request(
                f'https://api.coingecko.com/api/v3/simple/price?ids={cg_id}&vs_currencies=usd',
                headers={'Accept': 'application/json', 'User-Agent': 'LightTunes/1.0'})
            with _ur.urlopen(req, timeout=8) as r:
                data = json.loads(r.read())
            price = data.get(cg_id, {}).get('usd')
            if price and float(price) > 0:
                _lt_price_cache = {'price': float(price), 'ts': time.time()}
                return float(price)
        except Exception:
            pass
    try:
        req = _ur.Request('https://api.dexscreener.com/latest/dex/search?q=LCAI',
                          headers={'Accept': 'application/json', 'User-Agent': 'LightTunes/1.0'})
        with _ur.urlopen(req, timeout=8) as r:
            data = json.loads(r.read())
        for pair in data.get('pairs', []):
            if pair.get('baseToken', {}).get('symbol', '').upper() == 'LCAI':
                price = float(pair.get('priceUsd', 0))
                if price > 0:
                    _lt_price_cache = {'price': price, 'ts': time.time()}
                    return price
    except Exception:
        pass
    if _lt_price_cache['price']:
        return _lt_price_cache['price']
    return 0.004  # last-resort fallback

# ─── Used-tx tracking (prevents replay attacks) ──────────────────────────────
def _load_used_tx():
    try:
        with open(LIGHTTUNES_USED_TX_FILE) as f:
            return set(json.load(f))
    except Exception:
        return set()

def _save_used_tx(hashes: set):
    try:
        os.makedirs(os.path.dirname(LIGHTTUNES_USED_TX_FILE), exist_ok=True)
        with open(LIGHTTUNES_USED_TX_FILE, 'w') as f:
            json.dump(list(hashes), f)
    except Exception as e:
        print(f"Warning: could not save used_tx: {e}")

def _load_ltube_used_tx():
    try:
        with open(LIGHTTUBE_USED_TX_FILE) as f:
            return set(json.load(f))
    except Exception:
        return set()

def _save_ltube_used_tx(hashes: set):
    try:
        os.makedirs(os.path.dirname(LIGHTTUBE_USED_TX_FILE), exist_ok=True)
        with open(LIGHTTUBE_USED_TX_FILE, 'w') as f:
            json.dump(list(hashes), f)
    except Exception as e:
        print(f"Warning: could not save lighttube used_tx: {e}")

def _load_om_used_tx():
    try:
        with open(ORCAMINT_USED_TX_FILE) as f:
            return set(json.load(f))
    except Exception:
        return set()

def _save_om_used_tx(hashes: set):
    try:
        os.makedirs(os.path.dirname(ORCAMINT_USED_TX_FILE), exist_ok=True)
        with open(ORCAMINT_USED_TX_FILE, 'w') as f:
            json.dump(list(hashes), f)
    except Exception as e:
        print(f"Warning: could not save orcamint used_tx: {e}")

_SIG_MAX_AGE = 600
_spent_sigs = set()
_spent_sigs_lock = threading.Lock()
_describe_hits = {}
_describe_lock = threading.Lock()


def _fresh_timestamp(raw, max_age=_SIG_MAX_AGE):
    """Unix seconds or milliseconds. None when missing or outside 10 minutes."""
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if n > 10_000_000_000:
        n = n // 1000
    if n <= 0 or abs(time.time() - n) > max_age:
        return None
    return n


def _use_sig_once(signature):
    sig = (signature or "").strip().lower()
    if not sig:
        return False
    with _spent_sigs_lock:
        if sig in _spent_sigs:
            return False
        _spent_sigs.add(sig)
        if len(_spent_sigs) > 8000:
            _spent_sigs.clear()
            _spent_sigs.add(sig)
        return True


def _reject_stale_sig(timestamp, signature):
    if _fresh_timestamp(timestamp) is None:
        return jsonify({'error': 'That signature expired. Sign again.'}), 401
    if not _use_sig_once(signature):
        return jsonify({'error': 'That signature was already used.'}), 401
    return None


def _describe_limited(wallet):
    now = time.time()
    ip = (request.headers.get("CF-Connecting-IP") or "").strip()
    if not ip:
        last = ""
        for hop in (request.headers.get("X-Forwarded-For") or "").split(","):
            hop = hop.strip()
            if hop:
                last = hop
        ip = last or (request.remote_addr or "0")
    with _describe_lock:
        for key, limit in ((f"w:{wallet}", 12), (f"ip:{ip}", 24)):
            hits = [t for t in _describe_hits.get(key, []) if now - t < 86400]
            if len(hits) >= limit:
                _describe_hits[key] = hits
                return True
            hits.append(now)
            _describe_hits[key] = hits
    return False


def _verify_native_lcai_fee(wallet, payment_tx, fee_usd, fee_wallet, load_used, save_used):
    """LightTunes-style native LCAI fee. Returns (response, status) on failure, else None."""
    wallet = (wallet or '').lower()
    payment_tx = (payment_tx or '').strip()
    if fee_usd <= 0:
        return None
    if wallet in OWNER_WALLETS:
        return None
    if not fee_wallet:
        return jsonify({'error': 'Upload fee not configured — contact admin'}), 503
    if not payment_tx:
        return jsonify({'error': 'Upload fee required — paymentTxHash missing'}), 402
    used = load_used()
    if payment_tx.lower() in used:
        return jsonify({'error': 'This payment transaction has already been used'}), 400
    try:
        tx = w3.eth.get_transaction(payment_tx)
    except Exception:
        return jsonify({'error': 'Payment transaction not found on chain — wait a moment and retry'}), 404
    if tx['from'].lower() != wallet:
        return jsonify({'error': 'Payment was not sent from your wallet'}), 400
    if (tx.get('to') or '').lower() != fee_wallet.lower():
        return jsonify({'error': 'Payment was not sent to the correct fee wallet'}), 400
    price = _get_lcai_price_usd()
    required = Web3.to_wei(fee_usd / price * 0.90, 'ether')  # 10% slippage tolerance
    if tx['value'] < required:
        paid = float(w3.from_wei(tx['value'], 'ether'))
        needed = round(fee_usd / price, 2)
        return jsonify({'error': f'Payment too small: sent {paid:.4f} LCAI, required ~{needed} LCAI'}), 400
    used.add(payment_tx.lower())
    save_used(used)
    return None

# ─── LightTunesV1 ABI (relay functions only) ──────────────────────────────────
LIGHTTUNES_ABI = [
    {"inputs":[{"name":"uploader","type":"address"},{"name":"title","type":"string"},
               {"name":"artist","type":"string"},{"name":"genre","type":"string"},
               {"name":"description","type":"string"},{"name":"isPublic","type":"bool"},
               {"name":"totalChunks","type":"uint256"}],
     "name":"initSongFor","outputs":[{"name":"","type":"uint256"}],
     "stateMutability":"nonpayable","type":"function"},
    {"inputs":[{"name":"songId","type":"uint256"},{"name":"chunkIndex","type":"uint256"},
               {"name":"chunkData","type":"string"}],
     "name":"addSongChunkFor","outputs":[],
     "stateMutability":"nonpayable","type":"function"},
    {"inputs":[{"name":"relay","type":"address"}],
     "name":"setRelayWallet","outputs":[],"stateMutability":"nonpayable","type":"function"},
    {"anonymous":False,"inputs":[
        {"indexed":True,"name":"songId","type":"uint256"},
        {"indexed":True,"name":"uploader","type":"address"},
        {"indexed":False,"name":"title","type":"string"},
        {"indexed":False,"name":"artist","type":"string"},
        {"indexed":False,"name":"genre","type":"string"},
        {"indexed":False,"name":"description","type":"string"},
        {"indexed":False,"name":"isPublic","type":"bool"},
        {"indexed":False,"name":"totalChunks","type":"uint256"},
        {"indexed":False,"name":"timestamp","type":"uint256"}],
     "name":"SongCreated","type":"event"},
    {"anonymous":False,"inputs":[
        {"indexed":True,"name":"songId","type":"uint256"},
        {"indexed":True,"name":"chunkIndex","type":"uint256"},
        {"indexed":False,"name":"totalChunks","type":"uint256"},
        {"indexed":False,"name":"chunkData","type":"string"}],
     "name":"SongChunkStored","type":"event"},
    {"anonymous":False,"inputs":[
        {"indexed":True,"name":"songId","type":"uint256"},
        {"indexed":True,"name":"uploader","type":"address"},
        {"indexed":False,"name":"title","type":"string"},
        {"indexed":False,"name":"artist","type":"string"},
        {"indexed":False,"name":"genre","type":"string"},
        {"indexed":False,"name":"description","type":"string"},
        {"indexed":False,"name":"isPublic","type":"bool"},
        {"indexed":False,"name":"timestamp","type":"uint256"}],
     "name":"SongMetadataUpdated","type":"event"},
]

# ─── LightTunes in-memory job tracker ─────────────────────────────────────────
lt_song_jobs = {}   # {jobId: {status, progress, total, songId, error}}

# ─── LightTunes permanent hidden (GitHub-backed) ──────────────────────────────
_lt_perm_hidden_cache    = None
_lt_banned_wallets_cache = None

def get_lt_permanent_hidden():
    global _lt_perm_hidden_cache
    if _lt_perm_hidden_cache is None:
        _lt_perm_hidden_cache = set(str(x) for x in (_github_read_json_repo(LIGHTTUNES_GITHUB_REPO, LIGHTTUNES_GITHUB_BRANCH, "moderation/permanent_hidden.json") or []))
    return _lt_perm_hidden_cache

def add_lt_permanent_hidden(song_id):
    perm = get_lt_permanent_hidden()
    perm.add(str(song_id))
    snapshot = sorted(perm)
    threading.Thread(target=_github_write_json_repo,
        args=(LIGHTTUNES_GITHUB_REPO, LIGHTTUNES_GITHUB_BRANCH,
              "moderation/permanent_hidden.json", snapshot, f"Permanently hide {song_id}"),
        daemon=True).start()

def get_lt_banned_wallets():
    global _lt_banned_wallets_cache
    if _lt_banned_wallets_cache is None:
        _lt_banned_wallets_cache = set(str(x).lower() for x in (_github_read_json_repo(LIGHTTUNES_GITHUB_REPO, LIGHTTUNES_GITHUB_BRANCH, "moderation/banned_wallets.json") or []))
    return _lt_banned_wallets_cache

def add_lt_banned_wallet(wallet):
    bans = get_lt_banned_wallets()
    bans.add(wallet.lower())
    snapshot = sorted(bans)
    threading.Thread(target=_github_write_json_repo,
        args=(LIGHTTUNES_GITHUB_REPO, LIGHTTUNES_GITHUB_BRANCH,
              "moderation/banned_wallets.json", snapshot, f"Ban wallet {wallet[:10]}"),
        daemon=True).start()

# ─── LightTunes hidden file helpers ───────────────────────────────────────────
def load_lt_hidden():
    try:
        os.makedirs(os.path.dirname(LIGHTTUNES_HIDDEN_FILE), exist_ok=True)
        with open(LIGHTTUNES_HIDDEN_FILE, 'r') as f:
            from_disk = set(str(x) for x in json.load(f))
    except Exception:
        from_disk = set()
    return from_disk | LIGHTTUNES_HIDDEN_SEED | get_lt_permanent_hidden()

def save_lt_hidden(hidden):
    try:
        os.makedirs(os.path.dirname(LIGHTTUNES_HIDDEN_FILE), exist_ok=True)
        with open(LIGHTTUNES_HIDDEN_FILE, 'w') as f:
            json.dump(sorted(hidden), f)
    except Exception as e:
        print(f"Warning: could not save lt_hidden: {e}")

def load_tune_overrides():
    try:
        with open(LIGHTTUNES_OVERRIDES_FILE, 'r') as f:
            return json.load(f)
    except Exception:
        return {}

def save_tune_overrides(overrides):
    try:
        os.makedirs(os.path.dirname(LIGHTTUNES_OVERRIDES_FILE), exist_ok=True)
        with open(LIGHTTUNES_OVERRIDES_FILE, 'w') as f:
            json.dump(overrides, f, indent=2)
    except Exception as e:
        print(f"Warning: could not save tune overrides: {e}")

def _lt_view_key(song_id):
    key = str(song_id).replace('v1-', '').strip()
    return key if key.isdigit() else None

def load_lt_views():
    try:
        os.makedirs(os.path.dirname(LIGHTTUNES_VIEWS_FILE), exist_ok=True)
        with open(LIGHTTUNES_VIEWS_FILE, 'r') as f:
            raw = json.load(f)
            return {str(k): int(v) for k, v in raw.items()}
    except Exception:
        return {}

def save_lt_views(views):
    try:
        os.makedirs(os.path.dirname(LIGHTTUNES_VIEWS_FILE), exist_ok=True)
        with open(LIGHTTUNES_VIEWS_FILE, 'w') as f:
            json.dump(views, f)
    except Exception as e:
        print(f"Warning: could not save lt_views: {e}")

def increment_lt_view(song_id):
    key = _lt_view_key(song_id)
    if not key:
        return None
    with _lt_views_lock:
        views = load_lt_views()
        views[key] = views.get(key, 0) + 1
        save_lt_views(views)
        return views[key]

# ─── LightTunes chunk upload helpers ──────────────────────────────────────────
def _send_one_lt_chunk_tx(song_id, chunk_index, chunk_data, nonce, gas_price, contract_address):
    w3t = _borrow_w3()
    try:
        ct  = w3t.eth.contract(address=Web3.to_checksum_address(contract_address), abi=LIGHTTUNES_ABI)
        relay_acct = Account.from_key(RELAY_PRIVATE_KEY)
        tx = ct.functions.addSongChunkFor(song_id, chunk_index, chunk_data).build_transaction({
            'from': relay_acct.address, 'nonce': nonce, 'gas': 12_000_000,
            'gasPrice': gas_price, 'chainId': CHAIN_ID,
        })
        signed  = relay_acct.sign_transaction(tx)
        tx_hash = w3t.eth.send_raw_transaction(signed.raw_transaction)
        return w3t.eth.wait_for_transaction_receipt(tx_hash, timeout=180)
    finally:
        _return_w3(w3t)

def _lt_album_slug(album_name):
    s = (album_name or '').lower()
    out, prev_dash = [], False
    for ch in s:
        if ch.isalnum():
            out.append(ch)
            prev_dash = False
        elif not prev_dash:
            out.append('-')
            prev_dash = True
    slug = ''.join(out).strip('-')
    return slug[:40] if slug else 'album'


def _lt_album_thumb_filename(wallet, album_name):
    w = wallet.lower().replace('0x', '')
    return f"album_{w}_{_lt_album_slug(album_name)}.jpg"


def _save_lighttunes_github_thumb(relative_path, data_b64):
    """Commit a JPEG to the LightTunes GitHub repo under thumbs/."""
    if not GITHUB_TOKEN:
        raise Exception("GITHUB_TOKEN not configured")
    b64_content = data_b64.split(',', 1)[1] if ',' in data_b64 else data_b64
    path = f"thumbs/{relative_path}"
    api_url = f"https://api.github.com/repos/{LIGHTTUNES_GITHUB_REPO}/contents/{path}"
    headers = {
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept":        "application/vnd.github.v3+json",
        "Content-Type":  "application/json",
    }
    sha = None
    try:
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as r:
            sha = json.loads(r.read()).get("sha")
    except Exception:
        pass
    body = {"message": f"LightTunes thumb {relative_path}", "content": b64_content, "branch": LIGHTTUNES_GITHUB_BRANCH}
    if sha:
        body["sha"] = sha
    req = urllib.request.Request(api_url, data=json.dumps(body).encode(), headers=headers, method="PUT")
    with urllib.request.urlopen(req, timeout=20) as r:
        r.read()


def _do_lighttunes_upload(job_id, user_wallet, title, artist, genre, description, is_public, data_uri, thumbnail_b64=None, album_cover_b64=None, album_name=None):
    """Background thread: chunk and store a song via LightTunes relay."""
    job = lt_song_jobs[job_id]
    try:
        if not LIGHTTUNES_V1_ADDRESS:
            raise Exception("LIGHTTUNES_V1_ADDRESS not configured in Railway")
        w3 = Web3(Web3.HTTPProvider(RPC_URL))
        relay_acct = Account.from_key(RELAY_PRIVATE_KEY)
        contract   = w3.eth.contract(address=Web3.to_checksum_address(LIGHTTUNES_V1_ADDRESS), abi=LIGHTTUNES_ABI)
        chunks = [data_uri[i:i+CHUNK_SIZE] for i in range(0, len(data_uri), CHUNK_SIZE)]
        job['total'] = len(chunks)

        with _relay_job_lock:
            # ── initSongFor ───────────────────────────────────────────────────
            job['status'] = 'initializing'
            nonce = w3.eth.get_transaction_count(relay_acct.address, 'pending')
            init_gas = _cap_gas_price(500_000, _lcai_gas_price())
            tx = contract.functions.initSongFor(
                Web3.to_checksum_address(user_wallet), title, artist, genre, description, is_public, len(chunks)
            ).build_transaction({'from': relay_acct.address, 'nonce': nonce, 'gas': 500_000,
                                  'gasPrice': init_gas, 'chainId': CHAIN_ID})
            signed  = relay_acct.sign_transaction(tx)
            tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
            receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)
            song_id_raw = contract.events.SongCreated().process_receipt(receipt)
            song_id = int(song_id_raw[0]['args']['songId']) if song_id_raw else None
            if song_id is None:
                raise Exception("Could not determine songId from initSongFor receipt")
            job['songId'] = song_id
            nonce += 1

            # ── Save song thumbnail to GitHub (LightTunes repo) ──────────────
            if thumbnail_b64:
                try:
                    _save_lighttunes_github_thumb(f"v1_{song_id}.jpg", thumbnail_b64)
                    print(f"LightTunes thumbnail saved: v1_{song_id}.jpg")
                except Exception as te:
                    print(f"LightTunes thumbnail save failed: {te}")

            # ── Save album cover (same release name) ─────────────────────────
            if album_cover_b64 and album_name:
                try:
                    afn = _lt_album_thumb_filename(user_wallet, album_name)
                    _save_lighttunes_github_thumb(afn, album_cover_b64)
                    print(f"LightTunes album cover saved: {afn}")
                except Exception as ae:
                    print(f"LightTunes album cover save failed: {ae}")

            # ── addSongChunkFor × N ───────────────────────────────────────────
            _MAX_BATCH = 25
            _MIN_BATCH = 8
            job['status'] = 'uploading'
            batch_size = max(CHUNK_BATCH_SIZE, 15)
            chunk_idx  = 0
            with concurrent.futures.ThreadPoolExecutor(max_workers=_MAX_BATCH) as pool:
                while chunk_idx < len(chunks):
                    batch      = chunks[chunk_idx : chunk_idx + batch_size]
                    gas_price  = _lcai_gas_price()
                    future_map = {}
                    had_real_error = False
                    for j, chunk in enumerate(batch):
                        ci = chunk_idx + j
                        cn = nonce + j
                        f  = pool.submit(_send_one_lt_chunk_tx, song_id, ci, chunk, cn, gas_price, LIGHTTUNES_V1_ADDRESS)
                        future_map[f] = (ci, cn, chunk)
                    for f in concurrent.futures.as_completed(future_map):
                        ci, cn, chunk = future_map[f]
                        try:
                            f.result()
                        except Exception as e:
                            err_str = str(e).lower()
                            if 'nonce too low' in err_str or 'already known' in err_str:
                                _send_one_lt_chunk_tx(song_id, ci, chunk, cn, _lcai_gas_price(), LIGHTTUNES_V1_ADDRESS)
                            else:
                                had_real_error = True
                                _send_one_lt_chunk_tx(song_id, ci, chunk, cn, _lcai_gas_price(), LIGHTTUNES_V1_ADDRESS)
                        job['progress'] += 1
                    nonce     += len(batch)
                    chunk_idx += len(batch)
                    if had_real_error:
                        batch_size = max(batch_size - 5, _MIN_BATCH)
                    else:
                        batch_size = min(batch_size + 3, _MAX_BATCH)

        job['status'] = 'complete'
        print(f"LightTunes upload complete [{job_id}]: songId={song_id}, chunks={len(chunks)}")
    except Exception as e:
        print(f"LightTunes upload error [{job_id}]: {e}")
        job['status'] = 'error'
        job['error']  = str(e) or repr(e)

# ─── LightTunes API endpoints ─────────────────────────────────────────────────

@app.route('/api/lighttunes/fee', methods=['GET'])
def lighttunes_fee():
    """Return current upload fee in LCAI and USD."""
    price = _get_lcai_price_usd()
    # LIGHTTUNES_FEE_USD=0 (Railway env) = promo free upload; restore 0.50 on Oct 1.
    if LIGHTTUNES_FEE_USD <= 0:
        fee_lcai = 0.0
    else:
        fee_lcai = round(LIGHTTUNES_FEE_USD / price, 2) if price > 0 else None
    return jsonify({
        'fee_usd':    LIGHTTUNES_FEE_USD,
        'fee_lcai':   fee_lcai,
        'lcai_price': price,
        'fee_wallet': LIGHTTUNES_FEE_WALLET,
        'busy':       _relay_blockchain_busy(),
    })

@app.route('/api/lighttube/fee', methods=['GET'])
def lighttube_fee():
    """Return current LightTube upload fee in LCAI and USD (same peg as LightTunes)."""
    price = _get_lcai_price_usd()
    if LIGHTTUBE_FEE_USD <= 0:
        fee_lcai = 0.0
    else:
        fee_lcai = round(LIGHTTUBE_FEE_USD / price, 2) if price > 0 else None
    return jsonify({
        'fee_usd':    LIGHTTUBE_FEE_USD,
        'fee_lcai':   fee_lcai,
        'lcai_price': price,
        'fee_wallet': LIGHTTUBE_FEE_WALLET,
        'busy':       _relay_blockchain_busy(),
    })

@app.route('/api/orcamint/fee', methods=['GET'])
def orcamint_fee():
    """Return current OrcaMint mint fee in LCAI and USD (live $0.50 peg)."""
    price = _get_lcai_price_usd()
    if ORCAMINT_FEE_USD <= 0:
        fee_lcai = 0.0
    else:
        fee_lcai = round(ORCAMINT_FEE_USD / price, 2) if price > 0 else None
    return jsonify({
        'fee_usd':    ORCAMINT_FEE_USD,
        'fee_lcai':   fee_lcai,
        'lcai_price': price,
        'fee_wallet': ORCAMINT_FEE_WALLET,
    })

@app.route('/api/orcamint/record', methods=['POST'])
def orcamint_record():
    """Verify $0.50 LCAI mint fee before the frontend calls contract mint()."""
    body = request.get_json(silent=True) or {}
    wallet = (body.get('wallet') or '').strip().lower()
    payment_tx = (body.get('paymentTxHash') or '').strip()
    if not wallet:
        return jsonify({'error': 'wallet required'}), 400
    fee_err = _verify_native_lcai_fee(
        wallet, payment_tx, ORCAMINT_FEE_USD, ORCAMINT_FEE_WALLET,
        _load_om_used_tx, _save_om_used_tx)
    if fee_err:
        return fee_err
    return jsonify({'ok': True})

@app.route('/api/lighttunes/upload', methods=['POST'])
def lighttunes_upload():
    """Relay upload endpoint for LightTunes songs."""
    if not RELAY_PRIVATE_KEY:
        return jsonify({'error': 'Relay not configured'}), 500
    if LIGHTTUBE_MAINTENANCE:
        return jsonify({'error': 'LightTunes is in maintenance mode'}), 503
    if _relay_blockchain_busy():
        return _relay_busy_error()

    user_wallet   = request.form.get('wallet', '').strip()
    signature     = request.form.get('signature', '').strip()
    title         = request.form.get('title', '').strip() or 'Untitled'
    artist        = request.form.get('artist', '').strip()
    genre         = request.form.get('genre', '').strip() or 'Other'
    description   = request.form.get('description', '').strip()
    is_public     = request.form.get('isPublic', 'true').lower() in ('true', '1', 'yes')
    thumbnail_b64 = request.form.get('thumbnail', '')
    album_cover_b64 = request.form.get('albumCover', '')
    album_name_form = request.form.get('albumName', '').strip()
    payment_tx    = request.form.get('paymentTxHash', '').strip()

    if not user_wallet:
        return jsonify({'error': 'wallet required'}), 400

    # Verify wallet signature. The timestamp stops a captured signature
    # from authorizing later uploads.
    timestamp = request.form.get('timestamp', '').strip()
    try:
        msg = encode_defunct(
            text=f"LightTunes upload: {user_wallet.lower()}\nTimestamp: {timestamp}")
        recovered = Account.recover_message(msg, signature=signature)
        if recovered.lower() != user_wallet.lower():
            return jsonify({'error': 'Signature verification failed'}), 401
        stale = _reject_stale_sig(timestamp, signature)
        if stale:
            return stale
    except Exception as e:
        return jsonify({'error': f'Signature error: {e}'}), 401

    # Check banned wallet
    if user_wallet.lower() in get_lt_banned_wallets():
        return jsonify({'error': 'Wallet is banned from LightTunes'}), 403

    # ── Fee verification (skip when promo fee is 0, and for owner wallets) ──
    # Oct 1 revert: set Railway LIGHTTUNES_FEE_USD back to 0.50 (this skip stays valid).
    record_fee = False
    if LIGHTTUNES_FEE_USD <= 0:
        payment_tx = ''  # free upload — do not require a fee tx
    elif user_wallet.lower() not in OWNER_WALLETS:
        if not LIGHTTUNES_FEE_WALLET:
            return jsonify({'error': 'Upload fee not configured — contact admin'}), 503
        if not payment_tx:
            return jsonify({'error': 'Upload fee required — paymentTxHash missing'}), 402

        # Check tx hasn't been used before
        used = _load_used_tx()
        if payment_tx.lower() in used:
            return jsonify({'error': 'This payment transaction has already been used'}), 400

        # Verify on-chain
        try:
            tx = w3.eth.get_transaction(payment_tx)
        except Exception:
            return jsonify({'error': 'Payment transaction not found on chain — wait a moment and retry'}), 404

        if tx['from'].lower() != user_wallet.lower():
            return jsonify({'error': 'Payment was not sent from your wallet'}), 400
        if tx.get('to', '').lower() != LIGHTTUNES_FEE_WALLET.lower():
            return jsonify({'error': 'Payment was not sent to the correct fee wallet'}), 400

        price    = _get_lcai_price_usd()
        required = Web3.to_wei(LIGHTTUNES_FEE_USD / price * 0.90, 'ether')  # 10% slippage tolerance
        if tx['value'] < required:
            paid = float(w3.from_wei(tx['value'], 'ether'))
            needed = round(LIGHTTUNES_FEE_USD / price, 2)
            return jsonify({'error': f'Payment too small: sent {paid:.4f} LCAI, required ~{needed} LCAI'}), 400
        record_fee = True

    # Read audio file
    audio_file = request.files.get('audio')
    if not audio_file:
        return jsonify({'error': 'audio file required'}), 400

    import base64 as _b64
    audio_bytes = audio_file.read()
    mime_type   = audio_file.content_type or 'audio/mpeg'
    data_uri    = f"data:{mime_type};base64," + _b64.b64encode(audio_bytes).decode()

    if _relay_blockchain_busy():
        return _relay_busy_error()

    if record_fee:
        used = _load_used_tx()
        if payment_tx.lower() in used:
            return jsonify({'error': 'This payment transaction has already been used'}), 400
        used.add(payment_tx.lower())
        _save_used_tx(used)

    job_id = str(uuid.uuid4())[:8]
    lt_song_jobs[job_id] = {'status': 'queued', 'progress': 0, 'total': 0, 'songId': None, 'error': None}
    threading.Thread(target=_do_lighttunes_upload, daemon=True,
        args=(job_id, user_wallet, title, artist, genre, description, is_public, data_uri, thumbnail_b64, album_cover_b64, album_name_form)).start()
    return jsonify({'jobId': job_id})


@app.route('/api/lighttunes/set-album-cover', methods=['POST'])
def lighttunes_set_album_cover():
    """Uploader sets or updates cover art for an album collection."""
    data      = request.get_json(force=True) or {}
    wallet    = (data.get('wallet', '') or '').strip().lower()
    album     = (data.get('album', '') or '').strip()
    signature = (data.get('signature', '') or '').strip()
    timestamp = str(data.get('timestamp', '') or '').strip()
    thumbnail = (data.get('thumbnail', '') or '').strip()

    if not all([wallet, album, signature, thumbnail]):
        return jsonify({'error': 'Missing required fields'}), 400
    if len(album) > 80:
        return jsonify({'error': 'Album name too long'}), 400

    message = f"LightTunes album cover: {album}\nWallet: {wallet}\nTimestamp: {timestamp}"
    try:
        msg       = encode_defunct(text=message)
        recovered = Account.recover_message(msg, signature=signature).lower()
        if recovered != wallet:
            return jsonify({'error': 'Signature does not match wallet'}), 401
    except Exception as e:
        return jsonify({'error': f'Signature error: {e}'}), 401

    if wallet in get_lt_banned_wallets():
        return jsonify({'error': 'Wallet is banned from LightTunes'}), 403

    try:
        filename = _lt_album_thumb_filename(wallet, album)
        _save_lighttunes_github_thumb(filename, thumbnail)
        return jsonify({'success': True, 'filename': filename})
    except Exception as e:
        return jsonify({'error': f'Save failed: {e}'}), 500


@app.route('/api/lighttunes/set-song-thumbnail', methods=['POST'])
def lighttunes_set_song_thumbnail():
    """Uploader sets or updates the cover thumbnail for one of their own songs."""
    data      = request.get_json(force=True) or {}
    wallet    = (data.get('wallet', '') or '').strip().lower()
    song_id   = str(data.get('songId', '') or '').strip()
    signature = (data.get('signature', '') or '').strip()
    timestamp = str(data.get('timestamp', '') or '').strip()
    thumbnail = (data.get('thumbnail', '') or '').strip()

    if not all([wallet, song_id, signature, thumbnail]):
        return jsonify({'error': 'Missing required fields'}), 400
    if not song_id.isdigit():
        return jsonify({'error': 'Invalid songId'}), 400

    message = f"LightTunes song thumbnail: {song_id}\nWallet: {wallet}\nTimestamp: {timestamp}"
    try:
        msg       = encode_defunct(text=message)
        recovered = Account.recover_message(msg, signature=signature).lower()
        if recovered != wallet:
            return jsonify({'error': 'Signature does not match wallet'}), 401
    except Exception as e:
        return jsonify({'error': f'Signature error: {e}'}), 401

    if wallet in get_lt_banned_wallets():
        return jsonify({'error': 'Wallet is banned from LightTunes'}), 403

    # Verify on-chain that this wallet actually uploaded the song
    try:
        if not LIGHTTUNES_V1_ADDRESS:
            return jsonify({'error': 'LIGHTTUNES_V1_ADDRESS not configured'}), 400
        w3_local = Web3(Web3.HTTPProvider(RPC_URL))
        contract = w3_local.eth.contract(
            address=Web3.to_checksum_address(LIGHTTUNES_V1_ADDRESS), abi=LIGHTTUNES_ABI)
        logs = contract.events.SongCreated().get_logs(
            from_block=0, argument_filters={'songId': int(song_id)})
        if not logs:
            return jsonify({'error': 'Song not found on chain'}), 404
        uploader = logs[0]['args']['uploader'].lower()
        if uploader != wallet:
            return jsonify({'error': 'Not the song uploader'}), 403
    except Exception as e:
        return jsonify({'error': f'Chain verification failed: {e}'}), 500

    try:
        _save_lighttunes_github_thumb(f"v1_{song_id}.jpg", thumbnail)
        return jsonify({'success': True, 'filename': f"v1_{song_id}.jpg"})
    except Exception as e:
        return jsonify({'error': f'Save failed: {e}'}), 500


@app.route('/api/lighttunes/upload-progress/<job_id>', methods=['GET'])
def lighttunes_upload_progress(job_id):
    job = lt_song_jobs.get(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    return jsonify(job)

def _tune_keep(raw):
    """Keep song maps whose number is approved. v1- prefixes count as the same song."""
    if not isinstance(raw, dict):
        return {}
    kept = {}
    for key, value in raw.items():
        song = _lt_view_key(key)
        if song and may_hand_out('lighttunes', song):
            kept[song] = value
    return kept


@app.route('/api/lighttunes/views', methods=['GET'])
def lighttunes_get_views():
    """Public play counts per song (finished listens on public tracks)."""
    return jsonify({'views': _tune_keep(load_lt_views())})

@app.route('/api/lighttunes/view', methods=['POST'])
def lighttunes_record_view():
    """Increment view count when a public song is played to completion."""
    body = request.get_json(silent=True) or {}
    song_id = body.get('songId')
    if song_id is None:
        return jsonify({'error': 'songId required'}), 400
    count = increment_lt_view(song_id)
    if count is None:
        return jsonify({'error': 'invalid songId'}), 400
    return jsonify({'success': True, 'songId': int(_lt_view_key(song_id)), 'views': count})

@app.route('/api/lighttunes/hidden', methods=['GET'])
def lighttunes_get_hidden():
    """Public hidden ids. Always 200. complete is false when any part could not be read."""
    saved, saved_ok = _saved_ids(LIGHTTUNES_HIDDEN_FILE)
    remote, remote_ok = _remote_ids(
        LIGHTTUNES_GITHUB_REPO + ':moderation/permanent_hidden.json',
        lambda: _github_read_json_repo(
            LIGHTTUNES_GITHUB_REPO, LIGHTTUNES_GITHUB_BRANCH,
            'moderation/permanent_hidden.json'))
    table, table_ok = _floor_table()
    floor, floor_ok = _ids_of(table, table_ok, 'lighttunes')
    hidden = saved + remote + list(LIGHTTUNES_HIDDEN_SEED) + floor
    return jsonify({
        'hidden': _id_list(hidden),
        'complete': bool(saved_ok and remote_ok and floor_ok),
    })

@app.route('/api/lighttunes/hide', methods=['POST'])
def lighttunes_hide():
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured'}), 500
    body = request.get_json()
    if not body or body.get('adminKey', '') != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    song_id = body.get('songId')
    if song_id is None:
        return jsonify({'error': 'songId required'}), 400
    hidden = load_lt_hidden()
    hidden.add(str(song_id))
    save_lt_hidden(hidden)
    return jsonify({'success': True})

@app.route('/api/lighttunes/unhide', methods=['POST'])
def lighttunes_unhide():
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured'}), 500
    body = request.get_json()
    if not body or body.get('adminKey', '') != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    song_id = body.get('songId')
    if song_id is None:
        return jsonify({'error': 'songId required'}), 400
    hidden = load_lt_hidden()
    hidden.discard(str(song_id))
    save_lt_hidden(hidden)
    return jsonify({'success': True})

@app.route('/api/lighttunes/permanent-remove', methods=['POST'])
def lighttunes_permanent_remove():
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured'}), 500
    body = request.get_json()
    if not body or body.get('adminKey', '') != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    song_id = str(body.get('songId', ''))
    if not song_id:
        return jsonify({'error': 'songId required'}), 400
    add_lt_permanent_hidden(song_id)
    hidden = load_lt_hidden()
    hidden.add(song_id)
    save_lt_hidden(hidden)
    return jsonify({'success': True, 'message': f'Song {song_id} permanently removed and written to GitHub'})

@app.route('/api/lighttunes/ban-wallet', methods=['POST'])
def lighttunes_ban_wallet():
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured'}), 500
    body = request.get_json()
    if not body or body.get('adminKey', '') != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    wallet  = body.get('wallet', '').strip()
    song_id = str(body.get('songId', '')) if body.get('songId') else None
    if not wallet:
        return jsonify({'error': 'wallet required'}), 400
    add_lt_banned_wallet(wallet)
    if song_id:
        add_lt_permanent_hidden(song_id)
        hidden = load_lt_hidden()
        hidden.add(song_id)
        save_lt_hidden(hidden)
    return jsonify({'success': True, 'message': f'Wallet banned. Song {"removed" if song_id else "unchanged"}.'})

@app.route('/api/lighttunes/moderation-lists', methods=['GET'])
def lighttunes_moderation_lists():
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured'}), 500
    if request.args.get('adminKey', '') != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    return jsonify({
        'permanent_hidden': list(get_lt_permanent_hidden()),
        'banned_wallets':   list(get_lt_banned_wallets()),
    })

@app.route('/api/lighttunes/overrides', methods=['GET'])
def lighttunes_get_overrides():
    return jsonify(_tune_keep(load_tune_overrides()))

@app.route('/api/lighttunes/set-override', methods=['POST'])
def lighttunes_set_override():
    if not LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Admin not configured'}), 500
    body = request.get_json()
    if not body or body.get('adminKey', '') != LIGHTTUBE_ADMIN_KEY:
        return jsonify({'error': 'Unauthorized'}), 401
    sid = str(body.get('songId', ''))
    if not sid:
        return jsonify({'error': 'songId required'}), 400
    overrides = load_tune_overrides()
    entry = overrides.get(sid, {})
    for field in ('title', 'artist', 'genre', 'description', 'uploader'):
        if field in body:
            entry[field] = body[field]
    if 'forceExplicit' in body:
        entry['forceExplicit'] = bool(body['forceExplicit'])
    overrides[sid] = entry
    save_tune_overrides(overrides)
    return jsonify({'success': True, 'songId': sid, 'override': entry})

@app.route('/api/lighttunes/thumbnail/<path:filename>', methods=['GET'])
def lighttunes_thumbnail(filename):
    """Serve a song picture only when that song is approved."""
    song = None
    if (
        isinstance(filename, str)
        and filename == os.path.basename(filename)
        and filename.startswith('v1_')
        and filename.endswith('.jpg')
    ):
        song = _lt_view_key(filename[3:-4])
    if not song or not may_hand_out('lighttunes', song):
        return demo_miss()
    thumb_path = os.path.join(LIGHTTUNES_THUMBS_DIR, f'v1_{song}.jpg')
    if os.path.exists(thumb_path):
        return send_file(thumb_path, mimetype='image/jpeg')
    return demo_miss()

# ─── end LightTunes ───────────────────────────────────────────────────────────

# ─── AIVM Client ──────────────────────────────────────────────────────────────

_AIVM_ABI = [
    {
        "name": "createSession", "type": "function", "stateMutability": "payable",
        "inputs": [
            {"name": "paramsHash",      "type": "bytes32"},
            {"name": "worker",          "type": "address"},
            {"name": "encWorkerKey",    "type": "bytes"},
            {"name": "ephemeralPubKey", "type": "bytes"},
            {"name": "initState",       "type": "bytes"},
            {"name": "expiry",          "type": "uint256"},
        ],
        "outputs": [{"name": "sessionId", "type": "uint256"}],
    },
    {
        "name": "submitJob", "type": "function", "stateMutability": "payable",
        "inputs": [
            {"name": "sessionId",  "type": "uint256"},
            {"name": "promptHash", "type": "bytes32"},
        ],
        "outputs": [{"name": "jobId", "type": "uint256"}],
    },
    {
        "anonymous": False, "name": "SessionCreated", "type": "event",
        "inputs": [
            {"indexed": True,  "name": "sessionId",      "type": "uint256"},
            {"indexed": True,  "name": "user",            "type": "address"},
            {"indexed": True,  "name": "paramsHash",      "type": "bytes32"},
            {"indexed": False, "name": "worker",          "type": "address"},
            {"indexed": False, "name": "encWorkerKey",    "type": "bytes"},
            {"indexed": False, "name": "ephemeralPubKey", "type": "bytes"},
        ],
    },
    {
        "anonymous": False, "name": "JobSubmitted", "type": "event",
        "inputs": [
            {"indexed": True,  "name": "jobId",     "type": "uint256"},
            {"indexed": True,  "name": "sessionId", "type": "uint256"},
            {"indexed": False, "name": "worker",    "type": "address"},
        ],
    },
    {
        "anonymous": False, "name": "JobCompleted", "type": "event",
        "inputs": [
            {"indexed": True,  "name": "jobId",         "type": "uint256"},
            {"indexed": True,  "name": "worker",         "type": "address"},
            {"indexed": False, "name": "responseHash",   "type": "bytes32"},
            {"indexed": False, "name": "ciphertextHash", "type": "bytes32"},
        ],
    },
]


def _aivm_decode_pubkey(s):
    """Accept hex (with/without 0x) or base64; return 65-byte uncompressed P-256 point."""
    if isinstance(s, (bytes, bytearray)):
        return bytes(s)
    s = s.strip()
    if s.startswith('0x') or s.startswith('0X'):
        b = bytes.fromhex(s[2:])
    elif len(s) == 130 and all(c in '0123456789abcdefABCDEF' for c in s):
        b = bytes.fromhex(s)
    else:
        b = base64.b64decode(s)
    if len(b) != 65:
        raise ValueError(f"pubkey decode: expected 65 bytes, got {len(b)}")
    return b


def _aivm_ecdh_wrap(session_key: bytes, peer_pub_bytes: bytes) -> bytes:
    """ECDH-wrap session_key for peer P-256 pubkey. Returns ephemPub(65)||nonce(12)||ct||tag(16)."""
    from cryptography.hazmat.primitives.asymmetric.ec import (
        generate_private_key, ECDH, EllipticCurvePublicNumbers, SECP256R1
    )
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.backends import default_backend

    x = int.from_bytes(peer_pub_bytes[1:33], 'big')
    y = int.from_bytes(peer_pub_bytes[33:65], 'big')
    peer_pub = EllipticCurvePublicNumbers(x, y, SECP256R1()).public_key(default_backend())

    ephem_priv = generate_private_key(SECP256R1(), default_backend())
    shared = ephem_priv.exchange(ECDH(), peer_pub)

    pub_nums = ephem_priv.public_key().public_numbers()
    ephem_pub_bytes = (b'\x04' +
                       pub_nums.x.to_bytes(32, 'big') +
                       pub_nums.y.to_bytes(32, 'big'))

    nonce  = secrets.token_bytes(12)
    ct_tag = AESGCM(shared).encrypt(nonce, session_key, None)
    return ephem_pub_bytes + nonce + ct_tag


def _aivm_aes_encrypt(key: bytes, plaintext: bytes) -> bytes:
    """AES-256-GCM encrypt. Returns nonce(12) || ct || tag(16)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = secrets.token_bytes(12)
    return nonce + AESGCM(key).encrypt(nonce, plaintext, None)


def _aivm_aes_decrypt(key: bytes, blob: bytes) -> bytes:
    """AES-256-GCM decrypt nonce(12) || ct || tag(16)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if len(blob) < 28:
        raise ValueError("ciphertext too short")
    return AESGCM(key).decrypt(blob[:12], blob[12:], None)


class AIVMClient:
    """
    Runs LLM inference through the Lightchain decentralized worker network.
    Cost: ~0.022 LCAI per inference (0.02 worker fee + ~0.002 gas).
    Uses RELAY_PRIVATE_KEY wallet (already funded for uploads).
    """

    def __init__(self, private_key: str):
        import requests as _req
        from web3 import Web3
        from eth_account import Account

        self._req      = _req
        self._w3       = Web3(Web3.HTTPProvider(_AIVM_RPC))
        self._account  = Account.from_key(private_key)
        self._registry = self._w3.eth.contract(
            address=Web3.to_checksum_address(_AIVM_JOB_REG),
            abi=_AIVM_ABI,
        )
        self._jwt     = None
        self._jwt_exp = 0
        print(f"  [AIVM] relay wallet: {self._account.address}")

    def _get_jwt(self) -> str:
        from eth_account.messages import encode_defunct
        if self._jwt and time.time() < self._jwt_exp - 30:
            return self._jwt
        req = self._req
        r = req.get(
            f"{_AIVM_GATEWAY}/api/auth/challenge",
            params={"address": self._account.address}, timeout=15,
        )
        r.raise_for_status()
        message = r.json()["message"]
        sig = self._account.sign_message(encode_defunct(text=message))
        r2 = req.post(
            f"{_AIVM_GATEWAY}/api/auth/verify",
            json={"message": message, "signature": "0x" + sig.signature.hex()},
            timeout=15,
        )
        r2.raise_for_status()
        v = r2.json()
        self._jwt = v["token"]
        exp_str = v["expiresAt"][:19].replace("T", " ")
        self._jwt_exp = time.mktime(time.strptime(exp_str, "%Y-%m-%d %H:%M:%S"))
        return self._jwt

    def _auth_headers(self):
        return {
            "Authorization": f"Bearer {self._get_jwt()}",
            "Accept":        "application/json",
            "Content-Type":  "application/json",
        }

    def run_inference(self, prompt: str, timeout_secs: int = 360) -> str:
        import aivm_client as _aivm_sortition
        return _aivm_sortition.infer(prompt, timeout=timeout_secs)
        import websocket as _ws
        from web3 import Web3

        req = self._req
        print(f"  [AIVM] starting inference ({len(prompt)} chars)")

        # 1-2. Auth + pick model
        r = req.get(f"{_AIVM_GATEWAY}/api/models", timeout=15)
        r.raise_for_status()
        models = r.json().get("models", [])
        model  = next((m for m in models if m["name"] == "llama3-8b"), models[0] if models else None)
        if not model:
            raise RuntimeError("No models available from AIVM gateway")
        model_id = model["id"]
        print(f"  [AIVM] model: {model['name']} id={model_id[:10]}…")

        # 3. Select worker
        r = req.post(
            f"{_AIVM_GATEWAY}/api/sessions/select",
            json={"modelId": model_id},
            headers=self._auth_headers(), timeout=15,
        )
        r.raise_for_status()
        sel = r.json()
        print(f"  [AIVM] worker: {sel['worker']}")

        # 4-5. Session key + ECDH wrap
        session_key  = secrets.token_bytes(32)
        enc_worker   = _aivm_ecdh_wrap(session_key, _aivm_decode_pubkey(sel["workerEncryptionKey"]))
        enc_disputer = _aivm_ecdh_wrap(session_key, _aivm_decode_pubkey(sel["disputerEncryptionKey"]))

        # 6. Prepare
        r = req.post(
            f"{_AIVM_GATEWAY}/api/sessions/prepare",
            json={
                "modelId":        model_id,
                "encWorkerKey":   base64.b64encode(enc_worker).decode(),
                "encDisputerKey": base64.b64encode(enc_disputer).decode(),
            },
            headers=self._auth_headers(), timeout=15,
        )
        r.raise_for_status()
        prep = r.json()

        # 7. createSession on-chain
        params_hash = bytes.fromhex(model_id[2:].zfill(64) if model_id[:2].lower() == "0x" else model_id.zfill(64))
        sig_bytes   = bytes.fromhex(prep["signature"][2:] if prep["signature"][:2].lower() == "0x" else prep["signature"])

        gas_price = self._w3.eth.gas_price
        nonce_val = self._w3.eth.get_transaction_count(self._account.address)

        tx = self._registry.functions.createSession(
            params_hash,
            Web3.to_checksum_address(prep["worker"]),
            enc_worker,
            enc_disputer,
            sig_bytes,
            prep["expiry"],
        ).build_transaction({
            "from":     self._account.address,
            "nonce":    nonce_val,
            "gas":      1_000_000,
            "gasPrice": gas_price,
            "value":    0,
            "chainId":  _AIVM_CHAIN_ID,
        })
        signed  = self._account.sign_transaction(tx)
        tx_hash = self._w3.eth.send_raw_transaction(signed.raw_transaction)
        print(f"  [AIVM] createSession tx: {tx_hash.hex()}")
        receipt1 = self._w3.eth.wait_for_transaction_receipt(tx_hash, timeout=90)
        if receipt1.status != 1:
            raise RuntimeError("createSession reverted on-chain")

        session_id = None
        for log in receipt1.logs:
            try:
                evt = self._registry.events.SessionCreated().process_log(log)
                session_id = evt["args"]["sessionId"]
                break
            except Exception:
                pass
        if session_id is None:
            raise RuntimeError("SessionCreated event not found in receipt")
        print(f"  [AIVM] sessionId: {session_id}")

        # 8. Open relay WebSocket
        relay_token = None
        deadline = time.time() + 30
        while time.time() < deadline:
            r = req.get(
                f"{_AIVM_GATEWAY}/api/sessions/{session_id}/token",
                headers=self._auth_headers(), timeout=10,
            )
            if r.status_code == 200:
                d = r.json()
                if d.get("token"):
                    relay_token = d["token"]
                    break
            time.sleep(1)
        if not relay_token:
            raise RuntimeError("Relay token not ready within 30s")

        chunks   = []
        ws_ready = threading.Event()
        ws_err   = [None]

        def _on_message(ws_obj, message):
            try:
                frame = json.loads(message)
                payload = frame.get("payload")
                if not payload:
                    return
                blob = base64.b64decode(payload)
                try:
                    pt = _aivm_aes_decrypt(session_key, blob)
                    chunks.append(pt.decode("utf-8", errors="replace"))
                except Exception:
                    pass
            except Exception:
                pass

        def _on_open(ws_obj):
            ws_ready.set()

        def _on_error(ws_obj, err):
            ws_err[0] = err
            ws_ready.set()

        ws = _ws.WebSocketApp(
            f"{_AIVM_RELAY}?token={urllib.parse.quote(relay_token)}",
            on_message=_on_message,
            on_open=_on_open,
            on_error=_on_error,
        )
        ws_thread = threading.Thread(target=ws.run_forever, daemon=True)
        ws_thread.start()
        ws_ready.wait(timeout=15)
        if ws_err[0]:
            raise RuntimeError(f"WebSocket failed: {ws_err[0]}")
        print("  [AIVM] relay connected")

        # 9. Encrypt prompt + upload blob
        cipher = _aivm_aes_encrypt(session_key, prompt.encode("utf-8"))
        r = req.post(
            f"{_AIVM_GATEWAY}/api/blobs",
            json={"data": base64.b64encode(cipher).decode()},
            headers=self._auth_headers(), timeout=15,
        )
        r.raise_for_status()
        blob_hashes = r.json().get("blobHashes", [])
        if not blob_hashes:
            raise RuntimeError("No blob hash returned from gateway")
        _bh = blob_hashes[0]
        prompt_hash = bytes.fromhex(_bh[2:].zfill(64) if _bh[:2].lower() == "0x" else _bh.zfill(64))

        # 10. submitJob (pay 0.02 LCAI)
        nonce_val2 = self._w3.eth.get_transaction_count(self._account.address)
        tx2 = self._registry.functions.submitJob(
            session_id,
            prompt_hash,
        ).build_transaction({
            "from":     self._account.address,
            "nonce":    nonce_val2,
            "gas":      500_000,
            "gasPrice": gas_price,
            "value":    _AIVM_JOB_FEE,
            "chainId":  _AIVM_CHAIN_ID,
        })
        signed2  = self._account.sign_transaction(tx2)
        tx_hash2 = self._w3.eth.send_raw_transaction(signed2.raw_transaction)
        print(f"  [AIVM] submitJob tx: {tx_hash2.hex()}")
        receipt2 = self._w3.eth.wait_for_transaction_receipt(tx_hash2, timeout=90)
        if receipt2.status != 1:
            raise RuntimeError("submitJob reverted — check LCAI balance")

        job_id = None
        for log in receipt2.logs:
            try:
                evt = self._registry.events.JobSubmitted().process_log(log)
                job_id = evt["args"]["jobId"]
                break
            except Exception:
                pass
        if job_id is None:
            raise RuntimeError("JobSubmitted event not found in receipt")
        print(f"  [AIVM] jobId: {job_id}")

        # 11. Poll for JobCompleted
        job_completed_topic = "0x" + Web3.keccak(
            text="JobCompleted(uint256,address,bytes32,bytes32)"
        ).hex()
        job_id_topic = "0x" + hex(job_id)[2:].zfill(64)

        done     = False
        deadline = time.time() + timeout_secs
        while time.time() < deadline and not done:
            time.sleep(5)
            try:
                head = self._w3.eth.block_number
                logs = self._w3.eth.get_logs({
                    "address":   Web3.to_checksum_address(_AIVM_JOB_REG),
                    "fromBlock": receipt2.blockNumber,
                    "toBlock":   head,
                    "topics":    [job_completed_topic, job_id_topic],
                })
                if logs:
                    done = True
                    print(f"  [AIVM] JobCompleted! worker: {logs[0].get('address')}")
            except Exception as e:
                print(f"  [AIVM] log poll error (retrying): {e}")

        time.sleep(4)
        ws.close()

        result = "".join(chunks)
        if result:
            print(f"  [AIVM] inference done (relay data), {len(result)} chars")
            return result

        if not done:
            raise RuntimeError(f"Timeout after {timeout_secs}s waiting for JobCompleted")

        print(f"  [AIVM] inference done, {len(result)} chars received")
        return result


_aivm_relay_client = None
_aivm_relay_lock   = threading.Lock()


def _get_relay_aivm_client():
    """Return AIVMClient singleton using RELAY_PRIVATE_KEY, or None if not configured."""
    global _aivm_relay_client
    pk = RELAY_PRIVATE_KEY.strip()
    if not pk:
        return None
    with _aivm_relay_lock:
        if _aivm_relay_client is None:
            try:
                _aivm_relay_client = AIVMClient(pk)
            except Exception as e:
                print(f"  [AIVM] Failed to init relay client: {e}")
                return None
    return _aivm_relay_client


# ─── AI Description Generator ─────────────────────────────────────────────────

def call_aivm_describe(prompt):
    """Call Lightchain AIVM to generate a short description."""
    client = _get_relay_aivm_client()
    if not client:
        raise ValueError("RELAY_PRIVATE_KEY not configured — AIVM unavailable")
    return client.run_inference(prompt)


@app.route('/api/describe-upload', methods=['POST'])
def describe_upload():
    """AI description only after a wallet signature and the upload fee.

    The fee is the same native LCAI payment the upload routes already use.
    A zero promo fee still requires the signature. AIVM is not called until
    both checks pass.
    """
    data = request.get_json() or {}
    title = (data.get('title') or '').strip()
    category = (data.get('category') or '').strip()[:80]
    media_type = (data.get('type') or 'video').strip().lower()
    wallet = (data.get('wallet') or '').strip().lower()
    signature = (data.get('signature') or '').strip()
    timestamp = str(data.get('timestamp') or '').strip()
    payment_tx = (data.get('paymentTxHash') or '').strip()
    if not title:
        return jsonify({'error': 'Title is required'}), 400
    if len(title) > 200:
        return jsonify({'error': 'Title is too long'}), 413
    if not wallet or not signature:
        return jsonify({'error': 'A wallet signature is required.'}), 401
    message = (
        f"OrcaVault describe\nWallet: {wallet}\nTitle: {title}\nTimestamp: {timestamp}"
    )
    try:
        recovered = Account.recover_message(
            encode_defunct(text=message), signature=signature).lower()
    except Exception:
        return jsonify({'error': 'A wallet signature is required.'}), 401
    if recovered != wallet:
        return jsonify({'error': 'A wallet signature is required.'}), 401
    stale = _reject_stale_sig(timestamp, signature)
    if stale:
        return stale
    if media_type == 'audio':
        fee_err = _verify_native_lcai_fee(
            wallet, payment_tx, LIGHTTUNES_FEE_USD, LIGHTTUNES_FEE_WALLET,
            _load_used_tx, _save_used_tx)
    else:
        fee_err = _verify_native_lcai_fee(
            wallet, payment_tx, LIGHTTUBE_FEE_USD, LIGHTTUBE_FEE_WALLET,
            _load_ltube_used_tx, _save_ltube_used_tx)
    if fee_err:
        return fee_err
    if _describe_limited(wallet):
        return jsonify({'error': 'Too many descriptions today. Try again tomorrow.'}), 429
    if media_type == 'audio':
        prompt = (
            f"Write a 2-sentence description for a song called '{title}'"
            f" in the {category} genre. Be descriptive and engaging."
            f" Keep it under 100 words. Return only the description, no quotes or extra text."
        )
    else:
        prompt = (
            f"Write a 2-sentence description for a video called '{title}'"
            f" in the {category} category. Be descriptive and engaging."
            f" Keep it under 100 words. Return only the description, no quotes or extra text."
        )
    try:
        description = call_aivm_describe(prompt)
        return jsonify({'description': description})
    except Exception as e:
        return jsonify({'error': str(e)[:200]}), 500

# ─── end AI Description Generator ─────────────────────────────────────────────

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 8190))
    app.run(host='0.0.0.0', port=port)
