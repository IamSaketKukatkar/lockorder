"""DEADLOCK PATTERN: AB/BA. One thread takes A then B, the other B then A."""

import threading

a = threading.Lock()
b = threading.Lock()
ROUNDS = 200


def forward():
    for _ in range(ROUNDS):
        with a:
            with b:
                pass


def backward():
    for _ in range(ROUNDS):
        with b:
            with a:
                pass


def main():
    threads = [threading.Thread(target=forward), threading.Thread(target=backward)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print("finished without deadlocking this time")


if __name__ == "__main__":
    main()
