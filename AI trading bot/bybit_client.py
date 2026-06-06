"""
Bybit v5 API client – testnet-first, HMAC-SHA256 authenticated.

Usage:
    from bybit_client import BybitClient
    client = BybitClient.from_env()          # reads .env, testnet by default
    print(client.get_balance())
"""
from __future__ import annotations

import hashlib
import hmac
import json
import random
import os
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from dotenv import load_dotenv
from urllib3.util.retry import Retry

load_dotenv()


class BybitClient:
    TESTNET_URL = "https://api-testnet.bybit.com"
    LIVE_URL = "https://api.bybit.com"
    RECV_WINDOW = "5000"
    _TRANSIENT_RETCODES = {10000, 10002, 10006, 10016, 10019}

    def __init__(self, api_key: str, api_secret: str, testnet: bool = True) -> None:
        self._api_key = api_key
        self._api_secret = api_secret
        self._base_url = self.TESTNET_URL if testnet else self.LIVE_URL
        self.testnet = testnet
        self._session = self._build_session()

    @classmethod
    def from_env(cls, testnet: bool = True) -> "BybitClient":
        api_key = os.getenv("BYBIT_API_KEY", "")
        api_secret = os.getenv("BYBIT_API_SECRET", "")
        if not api_key or not api_secret:
            raise ValueError(
                "BYBIT_API_KEY and BYBIT_API_SECRET must be set in your .env file."
            )
        return cls(api_key=api_key, api_secret=api_secret, testnet=testnet)

    # ------------------------------------------------------------------ auth

    @staticmethod
    def _build_session() -> requests.Session:
        # Retryer transportnivå-feil og vanlige transient HTTP-feil (429/5xx).
        retry_kwargs: dict[str, Any] = {
            "total": 4,
            "connect": 4,
            "read": 4,
            "backoff_factor": 0.4,
            "status_forcelist": (429, 500, 502, 503, 504),
            "allowed_methods": frozenset(["GET", "POST"]),
            "raise_on_status": False,
        }
        retry_cfg = Retry(**retry_kwargs)
        adapter = HTTPAdapter(max_retries=retry_cfg, pool_connections=20, pool_maxsize=20)
        session = requests.Session()
        session.mount("https://", adapter)
        return session

    def _sign(self, timestamp: str, payload: str) -> str:
        raw = timestamp + self._api_key + self.RECV_WINDOW + payload
        return hmac.new(
            self._api_secret.encode("utf-8"),
            raw.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def _headers(self, timestamp: str, signature: str) -> dict[str, str]:
        return {
            "X-BAPI-API-KEY": self._api_key,
            "X-BAPI-SIGN": signature,
            "X-BAPI-SIGN-TYPE": "2",
            "X-BAPI-TIMESTAMP": timestamp,
            "X-BAPI-RECV-WINDOW": self.RECV_WINDOW,
            "Content-Type": "application/json",
        }

    # ---------------------------------------------------------------- HTTP

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict:
        max_attempts = 4
        last_error: Exception | None = None

        for attempt in range(1, max_attempts + 1):
            params = params or {}
            timestamp = str(int(time.time() * 1000))
            payload_to_sign = ""
            request_kwargs: dict[str, Any] = {
                "timeout": 10,
            }

            if method == "GET":
                payload_to_sign = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
                request_kwargs["params"] = params
            else:
                payload_to_sign = json.dumps(body or {}, separators=(",", ":"))
                request_kwargs["data"] = payload_to_sign

            sig = self._sign(timestamp, payload_to_sign)
            request_kwargs["headers"] = self._headers(timestamp, sig)

            try:
                resp = self._session.request(method, self._base_url + path, **request_kwargs)
                resp.raise_for_status()
                data = resp.json()
            except (requests.RequestException, ValueError) as exc:
                last_error = exc
                if attempt == max_attempts:
                    break
                # Jitter unngår at alle retries treffer samtidig ved kort Bybit-hikke.
                time.sleep((0.5 * attempt) + random.uniform(0.05, 0.25))
                continue

            ret_code = int(data.get("retCode", 0) or 0)
            if ret_code == 0:
                return data

            if ret_code in self._TRANSIENT_RETCODES and attempt < max_attempts:
                time.sleep((0.6 * attempt) + random.uniform(0.05, 0.25))
                continue

            raise RuntimeError(f"Bybit error {ret_code}: {data.get('retMsg')}")

        raise RuntimeError(f"Bybit request failed after retries: {last_error}")

    def _get(self, path: str, params: dict[str, str] | None = None) -> dict:
        params = params or {}
        return self._request("GET", path, params=params)

    def _post(self, path: str, body: dict) -> dict:
        return self._request("POST", path, body=body)

    # ---------------------------------------------------------- account

    def get_balance(self, account_type: str = "UNIFIED") -> dict:
        """Return wallet balance for the given account type."""
        return self._get("/v5/account/wallet-balance", {"accountType": account_type})

    def get_positions(
        self, category: str = "linear", symbol: str | None = None
    ) -> dict:
        """Return open positions. category='linear' = USDT perpetuals."""
        params: dict[str, str] = {"category": category}
        if symbol:
            params["symbol"] = symbol
        elif category == "linear":
            params["settleCoin"] = "USDT"
        elif category == "inverse":
            params["settleCoin"] = "BTC"
        return self._get("/v5/position/list", params)

    def get_order_history(
        self, category: str = "linear", limit: int = 5
    ) -> dict:
        """Return the last N closed or cancelled orders."""
        return self._get(
            "/v5/order/history",
            {"category": category, "limit": str(limit)},
        )

    def get_instrument_info(self, symbol: str, category: str = "linear") -> dict:
        """Return instrument metadata such as qty step and min notional."""
        data = self._get(
            "/v5/market/instruments-info",
            {"category": category, "symbol": symbol},
        )
        items = data.get("result", {}).get("list", [])
        if not items:
            raise RuntimeError(f"Fant ikke instrument-info for {symbol} ({category})")
        return items[0]

    # ---------------------------------------------------------- trading

    def set_leverage(
        self,
        symbol: str,
        leverage: int,
        category: str = "linear",
    ) -> dict:
        """Set both buy and sell leverage for a symbol."""
        lev = str(leverage)
        try:
            return self._post(
                "/v5/position/set-leverage",
                {
                    "category": category,
                    "symbol": symbol,
                    "buyLeverage": lev,
                    "sellLeverage": lev,
                },
            )
        except RuntimeError as exc:
            if "110043" in str(exc):
                return {"retCode": 110043, "retMsg": "leverage not modified"}
            raise

    def place_order(
        self,
        symbol: str,
        side: str,
        qty: str,
        price: str | None = None,
        order_type: str = "Market",
        category: str = "linear",
        stop_loss: str | None = None,
        take_profit: str | None = None,
        sl_trigger_by: str = "LastPrice",
        tp_trigger_by: str = "LastPrice",
    ) -> dict:
        """
        Place a USDT perpetual order.

        side: "Buy" (long) or "Sell" (short)
        qty: base asset quantity (e.g. "0.001" for 0.001 BTC)
        price: Limit price for Limit orders
        stop_loss / take_profit: absolute price as string, or None
        """
        body: dict[str, Any] = {
            "category": category,
            "symbol": symbol,
            "side": side,
            "orderType": order_type,
            "qty": qty,
            "timeInForce": "IOC" if order_type == "Market" else "GTC",
        }
        if price is not None:
            body["price"] = price
        if stop_loss:
            body["stopLoss"] = stop_loss
            body["slTriggerBy"] = sl_trigger_by
        if take_profit:
            body["takeProfit"] = take_profit
            body["tpTriggerBy"] = tp_trigger_by
        return self._post("/v5/order/create", body)

    def cancel_order(
        self, symbol: str, order_id: str, category: str = "linear"
    ) -> dict:
        return self._post(
            "/v5/order/cancel",
            {"category": category, "symbol": symbol, "orderId": order_id},
        )

    def set_trading_stop(
        self,
        symbol: str,
        category: str = "linear",
        stop_loss: str | None = None,
        take_profit: str | None = None,
        trailing_stop: str | None = None,
        position_idx: int = 0,
    ) -> dict:
        """Update stop loss, take profit or trailing stop for a position."""
        body: dict[str, Any] = {
            "category": category,
            "symbol": symbol,
            "positionIdx": position_idx,
        }
        if stop_loss is not None:
            body["stopLoss"] = stop_loss
        if take_profit is not None:
            body["takeProfit"] = take_profit
        if trailing_stop is not None:
            body["trailingStop"] = trailing_stop
            
        return self._post("/v5/position/trading-stop", body)

    def close_all_positions(
        self,
        category: str = "linear",
        symbol: str | None = None,
    ) -> list[dict]:
        """Close all open positions with market orders."""
        resp = self.get_positions(category=category, symbol=symbol)
        results = []
        for pos in resp.get("result", {}).get("list", []):
            size = pos.get("size", "0")
            if float(size) == 0:
                continue
            close_side = "Sell" if pos["side"] == "Buy" else "Buy"
            result = self.place_order(
                symbol=pos["symbol"],
                side=close_side,
                qty=size,
                order_type="Market",
                category=category,
            )
            results.append(result)
        return results

    # ---------------------------------------------------------- spot

    def get_ticker(self, symbol: str, category: str = "spot") -> dict:
        """Henter live ticker (lastPrice, bid, ask) for et symbol."""
        return self._get("/v5/market/tickers", {"category": category, "symbol": symbol})

    def get_spot_balance(self) -> list[dict]:
        """Return spot coins with non-zero balance."""
        data = self._get("/v5/account/wallet-balance", {"accountType": "UNIFIED"})
        coins = data.get("result", {}).get("list", [{}])[0].get("coin", [])
        return [
            {
                "coin": c["coin"],
                "walletBalance": c["walletBalance"],
                "usdValue": c.get("usdValue", "0"),
            }
            for c in coins
            if float(c.get("walletBalance", 0)) > 0
        ]

    def spot_sell(self, coin: str, qty: str) -> dict:
        """
        Sell a spot coin for USDT using a market order.
        coin: e.g. 'HYPE'  ->  symbol becomes 'HYYPEUSDT'
        qty: quantity in base asset (e.g. '1.0')
        """
        symbol = f"{coin.upper()}USDT"
        return self._post(
            "/v5/order/create",
            {
                "category": "spot",
                "symbol": symbol,
                "side": "Sell",
                "orderType": "Market",
                "qty": qty,
                "timeInForce": "IOC",
                "marketUnit": "baseCoin",
            },
        )
