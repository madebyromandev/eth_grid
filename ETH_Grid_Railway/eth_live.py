"""Bybit spot ETH/BTC/SOL vs USDT. Python 3.9+. Local commands: check, run, deposit, status."""
import argparse
import os
import fcntl
import hashlib
import hmac
import json
import sqlite3
import time
import uuid
from decimal import Decimal as D, ROUND_CEILING
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

COINS = ("ETH", "BTC", "SOL")
STEP, TARGET, ORDER, KEEP = D(".03"), D(".03"), D(10), D(2)
SLIP = D(".0005")
DB = Path("/data/eth_live.sqlite")


def encode(x):
    return {"decimal": str(x)}


def decode(x):
    return D(x["decimal"]) if set(x) == {"decimal"} else x


def floor(x, unit):
    return (x // unit) * unit


class InsufficientFunds(Exception):
    pass


class API:
    def __init__(self, region, coin):
        self.coin = coin
        self.pair = {"category":"spot", "symbol":coin+"USDT"}
        self.host = "https://api.bybit." + region
        self.key = os.getenv("BYBIT_API_KEY", "").strip()
        self.secret = os.getenv("BYBIT_API_SECRET", "").strip().encode()
        if not self.key or not self.secret:
            raise ValueError("Пустой ключ")

    def call(self, path, params, private=True, post=False):
        data = json.dumps(params, separators=(",", ":")) if post else urlencode(params)
        headers = {"Content-Type": "application/json"}
        if private:
            stamp = str(int(time.time() * 1000))
            signature = hmac.new(self.secret, (stamp+self.key+"5000"+data).encode(),
                                 hashlib.sha256).hexdigest()
            headers.update({"X-BAPI-API-KEY": self.key, "X-BAPI-TIMESTAMP": stamp,
                            "X-BAPI-RECV-WINDOW": "5000", "X-BAPI-SIGN": signature})
        url = self.host + "/v5/" + path
        req = Request(url if post else url+"?"+data, data=data.encode() if post else None,
                      headers=headers)
        with urlopen(req, timeout=12) as response:
            result = json.load(response)
        if post and result["retCode"] == 170131:
            raise InsufficientFunds(result["retMsg"])
        if result["retCode"]:
            raise RuntimeError(f"Bybit {result['retCode']}: {result['retMsg']}")
        if not post and abs(time.time() - int(result["time"])/1000) > 30:
            raise ValueError("Проверьте часы Windows и свежесть данных")
        return result["result"]

    def free_usdt(self):
        quota = self.call("order/spot-borrow-check", dict(self.pair, side="Buy"))
        return D(quota["spotMaxTradeAmount"])

    def setup(self):
        info = self.call("user/query-api", {})
        perms = info["permissions"]
        if int(info["readOnly"]) or "SpotTrade" not in perms.get("Spot", []):
            raise ValueError("Нужно разрешение SpotTrade")
        if not info.get("userID"):
            raise ValueError("Не удалось проверить UID")
        self.owner = self.host + "/" + str(info["userID"])
        item = self.call("market/instruments-info", self.pair, False)["list"][0]
        if item["status"] != "Trading":
            raise ValueError(f"Торги {self.coin}USDT недоступны")
        self.unit = D(item["lotSizeFilter"]["basePrecision"])
        self.tick = D(item["priceFilter"]["tickSize"])
        self.minimum = D(item["lotSizeFilter"]["minOrderAmt"])
        self.fee = D(self.call("account/fee-rate", self.pair)["list"][0]["takerFeeRate"])
        if not 0 <= self.fee < D(".02") or self.minimum > ORDER:
            raise ValueError("Проверьте комиссию и минимальный размер заявки")

    def quote(self):
        ticker = self.call("market/tickers", self.pair, False)["list"][0]
        bid, ask = D(ticker["bid1Price"]), D(ticker["ask1Price"])
        if not 0 < bid <= ask:
            raise ValueError("Ошибка котировки")
        return bid, ask


def market_state():
    return dict(profit=D(0), lots=[], dust=D(0), anchor=None, previous=None, peak=None)


def initial():
    return dict(version=2, markets={c:market_state() for c in COINS},
                pending=None, owner=None, cursor=0)


def migrate(state):
    if state.get("version") == 2:
        return state
    if "version" in state:
        raise ValueError("Неизвестная версия базы")
    new = initial()
    new["markets"]["ETH"] = {k:state[k] for k in market_state()}
    new["owner"] = state["owner"]
    if state["pending"]:
        new["pending"] = dict(state["pending"], coin="ETH")
    return new


def transaction(db, action):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT data FROM wallet WHERE id=1").fetchone()
        state = migrate(json.loads(row[0], object_hook=decode)) if row else initial()
        result = action(state)
        updated = json.dumps(state, default=encode)
        if not row or updated != row[0]:
            db.execute("INSERT OR REPLACE INTO wallet VALUES(1,?)", (updated,))
    return result


def decide(s, api, bid, ask, free):
    prev = s["previous"]
    if free >= ORDER or prev is None or ask > prev:
        s["previous"] = ask
    sell_price = (bid*(1-SLIP)/api.tick).to_integral_value(rounding=ROUND_CEILING)*api.tick
    net = sell_price*(1-api.fee)
    lots = s["lots"]
    equity = s["profit"] + sum(floor(l["qty"], api.unit)*net - l["cost"] for l in lots)
    for lot in lots:
        qty = floor(lot["qty"], api.unit)
        if qty*sell_price < api.minimum:
            continue
        gain = qty*net-lot["cost"]  # conservatively charge all remaining cost
        target = sell_price >= lot["entry"]*(1+TARGET)
        covered = (sell_price <= lot["entry"]*(1-STEP)**3 and gain < 0
                   and s["profit"]+gain >= KEEP and equity >= KEEP)
        if target or covered:
            return "Sell", qty, sell_price, lot["id"], lot["level"]
    level = None
    if not lots:
        s["peak"] = max(s["peak"] or ask, ask)
        if s["anchor"] is None or ask <= s["peak"]*(1-STEP):
            level = 0
    elif prev is not None and ask < prev:
        occupied = {l["level"] for l in lots}
        price, index = s["anchor"], 0
        while price >= ask:
            if price < prev and index not in occupied:
                level = index
            price *= 1-STEP
            index += 1
    if level is not None and free >= ORDER:
        price = floor(ask*(1+SLIP), api.tick)
        qty = floor(ORDER / (price*(1+api.fee)), api.unit)
        if qty*price >= api.minimum:
            return "Buy", qty, price, None, level


def settle(state, order, api):
    p = state["pending"]
    if not p or p["link"] != order["orderLinkId"]:
        return
    if order["orderStatus"] not in ("Filled","Cancelled","Rejected","PartiallyFilledCanceled"):
        return
    if p["coin"] != api.coin or order["symbol"] != api.pair["symbol"]:
        raise ValueError("Несовпадение пары ордера")
    s = state["markets"][api.coin]
    qty = D(order.get("cumExecQty") or 0)
    if qty:
        value = D(order["cumExecValue"])
        fees = order["cumFeeDetail"]
        if not isinstance(fees, dict) or set(fees)-{api.coin,"USDT"}:
            raise ValueError("Неизвестная валюта комиссии. Требуется сверка исполнения.")
        base_fee, usdt = D(fees.get(api.coin,0)), D(fees.get("USDT",0))
        if p["side"] == "Buy":
            cost = value+usdt
            if not s["lots"]:
                s["anchor"] = value/qty
            s["lots"].append(dict(id=p["link"], level=p["level"], entry=value/qty,
                                  qty=qty-base_fee, cost=cost))
        else:
            lot = next(l for l in s["lots"] if l["id"] == p["lot"])
            sold = qty+base_fee
            if sold > lot["qty"]:
                raise ValueError(f"Количество {api.coin} требует сверки")
            cost = lot["cost"] * sold/lot["qty"]
            lot["qty"] -= sold
            lot["cost"] -= cost
            s["profit"] += value-usdt-cost
            if floor(lot["qty"],api.unit)*p["price"] < api.minimum:
                s["dust"] += lot["qty"]
                s["profit"] -= lot["cost"]
                s["lots"].remove(lot)
            if not s["lots"]:
                s["peak"] = value/qty
    state["pending"] = None
    print(order["orderStatus"], p["side"], qty, api.coin, p["link"], flush=True)


def cycle(db, markets):
    pending = transaction(db, lambda state: state["pending"])
    if pending:
        api = markets[pending["coin"]]
        params = dict(api.pair, orderLinkId=pending["link"])
        for endpoint in ("order/realtime", "order/history"):
            rows = api.call(endpoint, params)["list"]
            for row in rows:
                if row["orderLinkId"] == pending["link"]:
                    transaction(db, lambda state: settle(state, row, api))
                    return
        print("Ожидание сверки заявки", pending["link"], flush=True)
        return

    cursor = transaction(db, lambda state: state["cursor"])
    for offset in range(len(COINS)):
        index = (cursor + offset) % len(COINS)
        coin = COINS[index]
        api = markets[coin]
        free = api.free_usdt()
        bid, ask = api.quote()
        def prepare(state):
            if state["pending"]:
                return
            intent = decide(state["markets"][coin], api, bid, ask, free)
            if intent:
                side, qty, price, lot, level = intent
                state["pending"] = dict(link=uuid.uuid4().hex, coin=coin, side=side,
                                        qty=qty, price=price, level=level, lot=lot)
                state["cursor"] = (index + 1) % len(COINS)
                return state["pending"]
        p = transaction(db, prepare)
        if p:
            print("Отправка", p["side"], p["qty"], coin, p["link"], flush=True)
            try:
                api.call("order/create", dict(api.pair, side=p["side"], orderType="Limit",
                         timeInForce="IOC", qty=format(p["qty"],"f"), price=format(p["price"],"f"),
                         isLeverage=0, orderLinkId=p["link"]), post=True)
            except InsufficientFunds:
                # The exchange definitively rejected this request; no fills to reconcile.
                def rejected(state):
                    if state["pending"] and state["pending"]["link"] == p["link"]:
                        state["pending"] = None
                transaction(db, rejected)
                print("Недостаточно доступных средств для", coin, flush=True)
            return


def run(db, markets):
    heartbeat = 0
    while True:
        if time.monotonic() >= heartbeat:
            print("Бот работает | ETH/USDT BTC/USDT SOL/USDT", flush=True)
            heartbeat = time.monotonic() + 900
        cycle(db, markets)
        time.sleep(5)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command",choices=["run","status","check","deposit"])
    parser.add_argument("amount",type=D,nargs="?")
    parser.add_argument("--region",choices=["kz","com"],default=os.getenv("BYBIT_REGION", "kz"))
    args = parser.parse_args()
    if args.region not in ("kz","com"):
        raise ValueError("BYBIT_REGION должен быть kz или com")
    if os.getenv("RAILWAY_VOLUME_MOUNT_PATH") != "/data" or not DB.parent.is_dir():
        raise ValueError("Подключите Railway Volume в /data")
    if args.command == "run":
        # Keep handle open until main exits. The kernel releases it on process exit.
        lock = (DB.parent / "worker.lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    db = sqlite3.connect(DB,timeout=30)
    db.execute("CREATE TABLE IF NOT EXISTS wallet(id INTEGER PRIMARY KEY,data TEXT)")
    if args.command == "status":
        s = transaction(db,lambda s:s)
        for coin, market in s["markets"].items():
            print(coin, "Реализовано:", market["profit"], "USDT | Партий:", len(market["lots"]))
        print("Ожидает:", s["pending"])
        return
    if args.command == "deposit":
        print("Пополните USDT на едином торговом аккаунте. Бот учтёт их автоматически.")
        return
    markets = {coin:API(args.region, coin) for coin in COINS}
    for api in markets.values():
        api.setup()
    api = markets["ETH"]
    def verify(state):
        if state["owner"] not in (None, api.owner):
            raise ValueError("Эта база принадлежит другому аккаунту или региону")
        if args.command == "run":
            state["owner"] = api.owner
    transaction(db, verify)
    print("Доступно USDT:", api.free_usdt(), "| Размер покупки:", ORDER, flush=True)
    if args.command == "run":
        run(db, markets)


if __name__=="__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Остановлен. Состояние сохранено.")
    except Exception as exc:
        raise SystemExit(f"Остановлен: {exc}")
