"""DEADLOCK PATTERN: three locks, three threads: A->B, B->C, C->A."""

import threading

a = threading.Lock()
b = threading.Lock()
c = threading.Lock()
ROUNDS = 200


def nest(first, second):
    for _ in range(ROUNDS):
        with first:
            with second:
                pass


def main():
    threads = [
        threading.Thread(target=nest, args=(a, b)),
        threading.Thread(target=nest, args=(b, c)),
        threading.Thread(target=nest, args=(c, a)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print("finished without deadlocking this time")


if __name__ == "__main__":
    main()
