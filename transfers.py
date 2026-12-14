"""One funding EOA and twenty worker EOAs on Abstract Mainnet."""
import argparse
import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from dotenv import load_dotenv
from web3 import Web3
from web3.exceptions import TransactionNotFound

ROOT = Path(__file__).resolve().parent
CHAIN = 2741
ROUNDS = 10
COUNT = 20


def eth(value):
    return f"{Web3.from_wei(value, 'ether')} ETH"


def fee_limit(w3, sender, recipient, value):
    gas = w3.eth.estimate_gas({"from": sender, "to": recipient, "value": value})
    return (gas * 120 + 99) // 100, (w3.eth.gas_price * 125 + 99) // 100


def reserve(db, w3, label, account, recipient, value, gas, price):
    address = account.address
    if w3.eth.get_balance(address, "pending") < value + gas * price:
        raise ValueError(f"Недостаточно ETH на {address}")
    nonce = w3.eth.get_transaction_count(address, "pending")
    signed = account.sign_transaction(dict(chainId=CHAIN, nonce=nonce, to=recipient,
                                          value=value, gas=gas, type=2,
                                          maxPriorityFeePerGas=0, maxFeePerGas=price))
    with db:
        db.execute("INSERT INTO tx VALUES (?, ?, ?, ?, 'ready')",
                   (label, address, bytes(signed.raw_transaction), Web3.to_hex(signed.hash)))


def submit(db, w3, label):
    raw, txid, state = db.execute("SELECT raw,hash,state FROM tx WHERE label=?", (label,)).fetchone()
    if state == "ready":
        try:
            w3.eth.get_transaction(txid)
        except TransactionNotFound:
            actual = w3.eth.send_raw_transaction(raw)
            if Web3.to_hex(actual) != txid:
                raise RuntimeError("RPC вернул другой хеш")
        with db:
            db.execute("UPDATE tx SET state='sent' WHERE label=?", (label,))
        print(label, txid, flush=True)
    return txid


def confirm(db, w3, label):
    txid = submit(db, w3, label)
    receipt = w3.eth.wait_for_transaction_receipt(txid, timeout=180, poll_latency=1)
    if receipt.status != 1:
        raise RuntimeError(f"Неуспешная транзакция {txid}. Проверь квитанцию.")
    with db:
        db.execute("UPDATE tx SET state='done' WHERE label=?", (label,))


def funding(db, w3, source, workers, send):
    for (label,) in db.execute("SELECT label FROM tx WHERE label LIKE 'fund/%' AND state!='done'").fetchall():
        if not send:
            raise ValueError("Есть незавершённое пополнение. Используй fund --send для сверки.")
        confirm(db, w3, label)
    total = 0
    plan = []
    for i, worker in enumerate(workers):
        # A funded EOA simulates the same plain ETH transfer even for empty workers.
        dest = workers[(i + 1) % COUNT].address
        gas, price = fee_limit(w3, source.address, dest, 1)
        target = ROUNDS * (1 + gas * price)
        balance = w3.eth.get_balance(worker.address)
        deficit = max(0, target - balance)
        print(worker.address, "цель", eth(target), "пополнить", eth(deficit))
        if deficit:
            gas, price = fee_limit(w3, source.address, worker.address, deficit)
            total += deficit + gas * price
            plan.append((worker.address, deficit, gas, price))
    print("Требуется с комиссиями до", eth(total), flush=True)
    if send and total > w3.eth.get_balance(source.address, "pending"):
        raise ValueError("Недостаточно ETH на источнике")
    if send:
        for address, deficit, gas, price in plan:
            label = f"fund/{address}/{time.time_ns()}"
            reserve(db, w3, label, source, address, deficit, gas, price)
            confirm(db, w3, label)


def transfers(db, w3, workers):
    last = None
    for step in range(COUNT * ROUNDS):
        i = step % COUNT
        label = f"run/{step + 1:03}"
        row = db.execute("SELECT state FROM tx WHERE label=?", (label,)).fetchone()
        if row and row[0] != "ready":
            continue
        if not row:
            # Resolve the prior nonce before spending again from the same worker.
            if step >= COUNT:
                confirm(db, w3, f"run/{step - COUNT + 1:03}")
            address = workers[(i + 1) % COUNT].address
            gas, price = fee_limit(w3, workers[i].address, address, 1)
            reserve(db, w3, label, workers[i], address, 1, gas, price)
        if last is not None:
            time.sleep(max(0, last + 1 - time.monotonic()))
        submit(db, w3, label)
        last = time.monotonic()
    for (label,) in db.execute("SELECT label FROM tx WHERE label LIKE 'run/%' AND state!='done'").fetchall():
        confirm(db, w3, label)
    print("Подтверждены 200 переводов.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["fund", "run"])
    parser.add_argument("--send", action="store_true", help="отправить пополнения")
    args = parser.parse_args()
    load_dotenv(ROOT / ".env", encoding="utf-8-sig")
    w3 = Web3(Web3.HTTPProvider(os.environ["ABS_RPC"], request_kwargs={"timeout": 12},
                                exception_retry_configuration=None))
    if w3.eth.chain_id != CHAIN:
        raise ValueError("Нужна сеть Abstract Mainnet, chain ID 2741")
    workers = [w3.eth.account.from_key(os.environ[f"WORKER_KEY_{i:02}"]) for i in range(1, COUNT + 1)]
    addresses = [a.address for a in workers]
    if len(set(addresses)) != COUNT:
        raise ValueError("Рабочие адреса должны быть уникальны")
    if any(w3.eth.get_code(a) for a in addresses):
        raise ValueError("Ожидаются рабочие EOA без кода")
    state = ROOT / "state"
    state.mkdir(exist_ok=True)
    with closing(sqlite3.connect(state / "lock.db", timeout=0)) as lock, closing(sqlite3.connect(state / "session.db")) as db:
        lock.execute("BEGIN EXCLUSIVE")
        db.execute("CREATE TABLE IF NOT EXISTS tx(label TEXT PRIMARY KEY, sender TEXT, raw BLOB, hash TEXT, state TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS config(id INTEGER PRIMARY KEY, wallet_order TEXT)")
        fingerprint = hashlib.sha256(json.dumps(addresses).encode()).hexdigest()
        with db:
            db.execute("INSERT OR IGNORE INTO config VALUES(1,?)", (fingerprint,))
        if db.execute("SELECT wallet_order FROM config").fetchone()[0] != fingerprint:
            raise ValueError("Список кошельков изменился. Проверь каталог state.")
        if args.mode == "fund":
            source = w3.eth.account.from_key(os.environ["FUNDER_KEY"])
            if source.address in addresses or w3.eth.get_code(source.address):
                raise ValueError("Источник должен быть отдельным EOA")
            funding(db, w3, source, workers, args.send)
        else:
            transfers(db, w3, workers)


if __name__ == "__main__":
    main()
