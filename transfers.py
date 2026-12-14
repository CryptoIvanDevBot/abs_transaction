"""Sequential ETH circulation through twenty EOAs on Abstract Mainnet."""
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
COUNT = 20


def eth(value):
    return f"{Web3.from_wei(value, 'ether')} ETH"


def fee_limit(w3, sender, recipient, value):
    gas = w3.eth.estimate_gas({"from": sender, "to": recipient, "value": value})
    return (gas * 120 + 99) // 100, (w3.eth.gas_price * 125 + 99) // 100


def load_wallets(w3, path):
    with path.open(encoding="utf-8-sig") as file:
        rows = json.load(file)
    if not isinstance(rows, list) or len(rows) < COUNT:
        raise ValueError("JSON должен содержать массив из минимум 20 записей")
    wallets = []
    for position, row in enumerate(rows[:COUNT], 1):
        try:
            account = w3.eth.account.from_key(row["private_key"])
            address = Web3.to_checksum_address(row["address"])
        except (ValueError, KeyError, TypeError):
            raise ValueError(f"Проверь address и private_key в записи {position}") from None
        if account.address != address:
            raise ValueError(f"Ключ не соответствует адресу в записи {position}")
        wallets.append(account)
    return wallets


def plan(w3, workers, step):
    i = step % COUNT
    sender = workers[i].address
    recipient = workers[(i + 1) % COUNT].address
    balance = w3.eth.get_balance(sender)
    gas, price = fee_limit(w3, sender, recipient, 1)
    fee = gas * price
    value = COUNT * (1 + fee) if i == 0 else balance - fee
    if value < 1 or balance < value + fee:
        raise ValueError(f"Шаг {step + 1}: на {sender} доступно {eth(balance)}, "
                         f"требуется минимум {eth((COUNT * (1 + fee) if i == 0 else 1) + fee)}")
    print(f"Круг {step // COUNT + 1}, {i + 1} → {(i + 1) % COUNT + 1}, "
          f"перевод {value} wei, комиссия до {fee} wei", flush=True)
    return recipient, value, gas, price


def reserve(db, w3, label, account, recipient, value, gas, price):
    address = account.address
    if w3.eth.get_balance(address, "pending") < value + gas * price:
        raise ValueError(f"Недостаточно ETH на {address}")
    nonce = w3.eth.get_transaction_count(address, "pending")
    if nonce != w3.eth.get_transaction_count(address, "latest"):
        raise ValueError(f"Есть ожидающая транзакция на {address}")
    signed = account.sign_transaction(dict(chainId=CHAIN, nonce=nonce, to=recipient,
                                          value=value, gas=gas, type=2,
                                          maxPriorityFeePerGas=0, maxFeePerGas=price))
    with db:
        db.execute("INSERT INTO tx VALUES (?, ?, ?, ?, 'ready')",
                   (label, address, bytes(signed.raw_transaction), Web3.to_hex(signed.hash)))


def submit(db, w3, label):
    raw, txid = db.execute("SELECT raw,hash FROM tx WHERE label=?", (label,)).fetchone()
    try:
        w3.eth.get_transaction(txid)
    except TransactionNotFound:
        actual = w3.eth.send_raw_transaction(raw)
        if Web3.to_hex(actual) != txid:
            raise RuntimeError("RPC вернул другой хеш")
    print(label, txid, flush=True)
    return txid


def confirm(db, w3, label):
    txid = submit(db, w3, label)
    receipt = w3.eth.wait_for_transaction_receipt(txid, timeout=180, poll_latency=1)
    if receipt.status != 1:
        raise RuntimeError(f"Неуспешная транзакция {txid}. Проверь квитанцию.")
    block = w3.eth.get_block(receipt.blockNumber)
    print(f"Блок {receipt.blockNumber}, timestamp {block.timestamp}, "
          f"комиссия {receipt.gasUsed * receipt.effectiveGasPrice} wei", flush=True)
    with db:
        db.execute("UPDATE tx SET state='done' WHERE label=?", (label,))


def circulate(db, w3, workers, preview):
    completed = db.execute("SELECT COUNT(*) FROM tx WHERE state='done'").fetchone()[0]
    step = completed
    while True:
        label = f"ring/{step + 1}"
        existing = db.execute("SELECT hash FROM tx WHERE label=?", (label,)).fetchone()
        if existing:
            print("Сохранённый перевод", label, existing[0], flush=True)
        else:
            args = plan(w3, workers, step)
            if not preview:
                reserve(db, w3, label, workers[step % COUNT], *args)
        if preview:
            return
        started = time.monotonic()
        confirm(db, w3, label)
        time.sleep(max(0, 1 - (time.monotonic() - started)))
        step += 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["plan", "run"])
    args = parser.parse_args()
    load_dotenv(ROOT / ".env", encoding="utf-8-sig")
    w3 = Web3(Web3.HTTPProvider(os.environ["ABS_RPC"], request_kwargs={"timeout": 12},
                                exception_retry_configuration=None))
    if w3.eth.chain_id != CHAIN:
        raise ValueError("Нужна сеть Abstract Mainnet, chain ID 2741")
    workers = load_wallets(w3, ROOT / os.getenv("WALLETS_JSON", "wallets.json"))
    addresses = [a.address for a in workers]
    if len(set(addresses)) != COUNT:
        raise ValueError("Рабочие адреса должны быть уникальны")
    if any(w3.eth.get_code(a) for a in addresses):
        raise ValueError("Ожидаются рабочие EOA без кода")
    state = ROOT / "state"
    state.mkdir(exist_ok=True)
    with closing(sqlite3.connect(state / "lock.db", timeout=0)) as lock, closing(sqlite3.connect(state / "ring.db")) as db:
        lock.execute("BEGIN EXCLUSIVE")
        db.execute("CREATE TABLE IF NOT EXISTS tx(label TEXT PRIMARY KEY, sender TEXT, raw BLOB, hash TEXT, state TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS config(id INTEGER PRIMARY KEY, wallet_order TEXT)")
        fingerprint = hashlib.sha256(json.dumps(addresses).encode()).hexdigest()
        with db:
            db.execute("INSERT OR IGNORE INTO config VALUES(1,?)", (fingerprint,))
        if db.execute("SELECT wallet_order FROM config").fetchone()[0] != fingerprint:
            raise ValueError("Список кошельков изменился. Проверь каталог state.")
        circulate(db, w3, workers, preview=args.mode == "plan")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Остановлено. Следующий запуск продолжит круг.")
