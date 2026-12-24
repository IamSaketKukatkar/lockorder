"""SAFE PATTERN: A/B are taken in both orders, but always under one gate lock.

The gate makes the two critical sections mutually exclusive, so the threads
can never each hold one of A and B. A plain cycle check would flag this.
"""

import threading

gate = threading.Lock()
a = threading.Lock()
b = threading.Lock()
ROUNDS = 200


def forward():
    for _ in range(ROUNDS):
        with gate:
            with a:
                with b:
                    pass


def backward():
    for _ in range(ROUNDS):
        with gate:
            with b:
                with a:
                    pass


def main():
    threads = [threading.Thread(target=forward), threading.Thread(target=backward)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print("done")


if __name__ == "__main__":
    main()
