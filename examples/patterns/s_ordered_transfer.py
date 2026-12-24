"""SAFE PATTERN: the fix for the transfer bug. Always lock the lower id first."""

import threading

TRANSFERS = 200


class Account:
    def __init__(self, ident, balance):
        self.ident = ident
        self.balance = balance
        self.lock = threading.Lock()


def transfer(src, dst, amount):
    first, second = (src, dst) if src.ident < dst.ident else (dst, src)
    with first.lock:
        with second.lock:
            src.balance -= amount
            dst.balance += amount


def worker(src, dst):
    for _ in range(TRANSFERS):
        transfer(src, dst, 1)


def main():
    alice, bob = Account(1, 1000), Account(2, 1000)
    threads = [
        threading.Thread(target=worker, args=(alice, bob)),
        threading.Thread(target=worker, args=(bob, alice)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert alice.balance + bob.balance == 2000
    print("done")


if __name__ == "__main__":
    main()
