#!/usr/bin/env python3
# blockscout-shim: answers the parts of the blockscout v2 api that sure's
# Provider::Blockscout calls, so sure keeps working without eth.blockscout.com.
#
#   GET /api/v2/addresses/{addr}                          eth_getBalance from the node
#   GET /api/v2/addresses/{addr}/token-balances           balanceOf from the node, per token in TOKENS
#   GET /api/v2/addresses/{addr}/transactions             etherscan txlist
#   GET /api/v2/addresses/{addr}/token-transfers          etherscan getLogs, per token in TOKENS
#
# token transfers come from erc-20 Transfer logs rather than etherscan's tokentx,
# because sure ids a transfer as "<tx hash>_<log index>" and tokentx has no log
# index: ids built without it would differ from the ones already stored and every
# past transfer would be imported again.
#
# any upstream failure is a 502 (429 for rate limits, which sure retries), never an
# empty or zero answer, so sure fails the sync instead of overwriting real data.
#
# env:
#   RPC_URL            ethereum json-rpc endpoint (default: publicnode)
#   TOKENS             json list of {"address","symbol","name","decimals"}
#   ETHERSCAN_API_KEY  etherscan v2 key, needed for the history endpoints
#   PORT               listen port (default 8080)

import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RPC_URL = os.environ.get("RPC_URL", "https://ethereum-rpc.publicnode.com")
PORT = int(os.environ.get("PORT", "8080"))
TOKENS = json.loads(os.environ.get("TOKENS", "[]"))
ETHERSCAN_API_KEY = os.environ.get("ETHERSCAN_API_KEY", "")
ETHERSCAN_URL = "https://api.etherscan.io/v2/api"
CHAIN_ID = "1"

# etherscan caps page * offset at 10000, sure reads at most 10 pages
PAGE_SIZE = 1000
# etherscan free tier allows 3 calls/s
ETHERSCAN_INTERVAL = 0.4

ADDRESS = r"0x[0-9a-fA-F]{40}"
SUMMARY_PATH = re.compile(rf"^/api/v2/addresses/({ADDRESS})$")
TOKEN_BALANCES_PATH = re.compile(rf"^/api/v2/addresses/({ADDRESS})/token-balances$")
TRANSACTIONS_PATH = re.compile(rf"^/api/v2/addresses/({ADDRESS})/transactions$")
TOKEN_TRANSFERS_PATH = re.compile(rf"^/api/v2/addresses/({ADDRESS})/token-transfers$")

BALANCE_OF = "0x70a08231"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


class UpstreamError(Exception):
    pass


class RateLimited(UpstreamError):
    pass


def http_json(url, body=None):
    headers = {"user-agent": "blockscout-shim"}
    if body is not None:
        headers["content-type"] = "application/json"
        body = json.dumps(body).encode()
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.load(resp)
    except Exception as e:
        raise UpstreamError(f"{url.split('?')[0]}: {e}") from e


# --- node ---


def rpc_int(method, params):
    payload = http_json(
        RPC_URL, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    )
    result = payload.get("result")
    # "0x" means the call returned nothing (not a token contract), which is not a balance
    if (
        "error" in payload
        or not isinstance(result, str)
        or not result.startswith("0x")
        or len(result) < 3
    ):
        raise UpstreamError(f"{method}: {payload.get('error') or repr(result)}")
    return int(result, 16)


def native_balance(address):
    return rpc_int("eth_getBalance", [address, "latest"])


def token_balance(token, address):
    return rpc_int(
        "eth_call",
        [{"to": token, "data": BALANCE_OF + address[2:].rjust(64, "0")}, "latest"],
    )


# --- etherscan ---

_etherscan_lock = threading.Lock()
_etherscan_last = 0.0


def etherscan(params):
    global _etherscan_last
    if not ETHERSCAN_API_KEY:
        raise UpstreamError("ETHERSCAN_API_KEY is not set")

    query = urllib.parse.urlencode(
        {"chainid": CHAIN_ID, **params, "apikey": ETHERSCAN_API_KEY}
    )
    with _etherscan_lock:
        wait = ETHERSCAN_INTERVAL - (time.monotonic() - _etherscan_last)
        if wait > 0:
            time.sleep(wait)
        _etherscan_last = time.monotonic()
    payload = http_json(f"{ETHERSCAN_URL}?{query}")

    if payload.get("status") == "1":
        return payload["result"]
    message, result = str(payload.get("message", "")), payload.get("result")
    # txlist says "No transactions found", getLogs says "No records found"
    if (
        re.search(r"no (transactions|records) found", message, re.IGNORECASE)
        and result == []
    ):
        return []
    if "rate limit" in f"{message} {result}".lower():
        raise RateLimited(str(result))
    raise UpstreamError(f"etherscan {params.get('action')}: {message} {result}")


def iso(unix_seconds):
    return datetime.fromtimestamp(int(unix_seconds), tz=UTC).strftime(
        "%Y-%m-%dT%H:%M:%S.000000Z"
    )


def page_of(query):
    try:
        return max(1, int(urllib.parse.parse_qs(query).get("page", ["1"])[0]))
    except ValueError:
        return 1


def paged(items, page):
    # blockscout shape: items plus the cursor sure sends back as query params
    next_params = (
        {"page": page + 1}
        if len(items) == PAGE_SIZE and (page + 1) * PAGE_SIZE <= 10000
        else None
    )
    return {"items": items, "next_page_params": next_params}


def etherscan_page(action, address, page):
    return etherscan(
        {
            "module": "account",
            "action": action,
            "address": address,
            "startblock": "0",
            "endblock": "latest",
            "page": str(page),
            "offset": str(PAGE_SIZE),
            "sort": "desc",
        }
    )


def transactions(address, page):
    rows = etherscan_page("txlist", address, page)
    items = [
        {
            "hash": tx["hash"],
            "value": tx["value"],
            "from": {"hash": tx["from"].lower()},
            "to": {"hash": tx["to"].lower()} if tx.get("to") else None,
            "timestamp": iso(tx["timeStamp"]),
        }
        for tx in rows
        # a reverted transaction moved no value
        if tx.get("isError") == "0"
    ]
    # paginate on the raw page size, not on what survived the filter
    return {"items": items, "next_page_params": paged(rows, page)["next_page_params"]}


def transfer_logs(token, topic, address):
    # every Transfer log of token with address in the given topic slot (1 = from, 2 = to)
    logs = []
    for page in range(1, 11):
        rows = etherscan(
            {
                "module": "logs",
                "action": "getLogs",
                "address": token,
                "fromBlock": "0",
                "toBlock": "latest",
                "topic0": TRANSFER_TOPIC,
                f"topic0_{topic}_opr": "and",
                f"topic{topic}": "0x" + address[2:].rjust(64, "0"),
                "page": str(page),
                "offset": str(PAGE_SIZE),
            }
        )
        logs.extend(rows)
        if len(rows) < PAGE_SIZE:
            return logs
    # sure must not treat a capped read as the full history
    raise UpstreamError(
        f"more than {10 * PAGE_SIZE} transfer logs for {address} on {token}"
    )


def token_transfers(address, page):
    # everything is returned on the first page; sure stops when there is no cursor
    if page > 1:
        return {"items": [], "next_page_params": None}

    items = {}
    for token in TOKENS:
        contract = token["address"].lower()
        for topic in (1, 2):
            for log in transfer_logs(contract, topic, address):
                topics = log.get("topics") or []
                # erc-721 Transfer carries the token id as a 4th topic; erc-20 has 3
                if len(topics) != 3:
                    continue
                log_index = int(log["logIndex"], 16)
                # a transfer to itself shows up in both queries
                items[(log["transactionHash"], log_index)] = {
                    "transaction_hash": log["transactionHash"],
                    "log_index": log_index,
                    "from": {"hash": "0x" + topics[1][-40:].lower()},
                    "to": {"hash": "0x" + topics[2][-40:].lower()},
                    "timestamp": iso(int(log["timeStamp"], 16)),
                    "token": {
                        "address_hash": contract,
                        "type": "ERC-20",
                        "symbol": token["symbol"],
                        "name": token.get("name", token["symbol"]),
                        "decimals": str(token["decimals"]),
                    },
                    "total": {
                        "value": str(int(log.get("data") or "0x0", 16)),
                        "decimals": str(token["decimals"]),
                    },
                }
    ordered = sorted(items.values(), key=lambda t: t["timestamp"], reverse=True)
    return {"items": ordered, "next_page_params": None}


def summary(address):
    return {
        "hash": address,
        "coin_balance": str(native_balance(address)),
        # the flags only drive wallet detection when linking; claiming activity is safe
        "has_tokens": bool(TOKENS),
        "has_token_transfers": bool(TOKENS),
        "has_logs": False,
    }


def token_balances(address):
    entries = []
    for token in TOKENS:
        contract = token["address"].lower()
        entries.append(
            {
                "token": {
                    "address_hash": contract,
                    "type": "ERC-20",
                    "symbol": token["symbol"],
                    "name": token.get("name", token["symbol"]),
                    "decimals": str(token["decimals"]),
                    "circulating_market_cap": None,
                    "exchange_rate": None,
                },
                "value": str(token_balance(contract, address)),
            }
        )
    return entries


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path, _, query = self.path.partition("?")
        try:
            if path == "/healthz":
                return self.send_json(200, {"ok": True})
            if m := SUMMARY_PATH.match(path):
                return self.send_json(200, summary(m.group(1).lower()))
            if m := TOKEN_BALANCES_PATH.match(path):
                return self.send_json(200, token_balances(m.group(1).lower()))
            if m := TRANSACTIONS_PATH.match(path):
                return self.send_json(
                    200, transactions(m.group(1).lower(), page_of(query))
                )
            if m := TOKEN_TRANSFERS_PATH.match(path):
                return self.send_json(
                    200, token_transfers(m.group(1).lower(), page_of(query))
                )
            return self.send_json(404, {"message": "not found"})
        except RateLimited as e:
            print(f"rate limited on {path}: {e}", file=sys.stderr, flush=True)
            return self.send_json(429, {"message": str(e)})
        except UpstreamError as e:
            print(f"upstream error on {path}: {e}", file=sys.stderr, flush=True)
            return self.send_json(502, {"message": str(e)})

    def send_json(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # parameter named as in the base class, so the override stays compatible
    def log_message(self, format, *args):
        # the request line can carry nothing secret, but keep the key out of logs regardless
        print(
            f"{self.address_string()} {format % args}".replace(
                ETHERSCAN_API_KEY or "\0", "***"
            ),
            flush=True,
        )


if __name__ == "__main__":
    print(
        f"blockscout-shim on :{PORT}, rpc={RPC_URL}, tokens={[t['symbol'] for t in TOKENS]}, "
        f"etherscan={'set' if ETHERSCAN_API_KEY else 'missing'}",
        flush=True,
    )
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
