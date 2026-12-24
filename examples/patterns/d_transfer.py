"""DEADLOCK PATTERN: transfer(a, b) locks a then b; transfer(b, a) locks b then a."""

import threading

TRANSFERS = 200


class Account:
    def __init__(self, balance):
        self.balance = balance
        self.lock = threading.Lock()


def transfer(src, dst, amount):
    with src.lock:
        with dst.lock:
            src.balance -= amount
            dst.balance += amount


def worker(src, dst):
    for _ in range(TRANSFERS):
        transfer(src, dst, 1)


def main():
    alice, bob = Account(1000), Account(1000)
    threads = [
        threading.Thread(target=worker, args=(alice, bob)),
        threading.Thread(target=worker, args=(bob, alice)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert alice.balance + bob.balance == 2000
    print("finished without deadlocking this time")


if __name__ == "__main__":
    main()
