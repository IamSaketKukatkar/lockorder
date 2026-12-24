"""SAFE PATTERN: every thread takes A before B. No inversion."""

import threading

a = threading.Lock()
b = threading.Lock()
c = threading.RLock()
ROUNDS = 200


def worker():
    for _ in range(ROUNDS):
        with a:
            with b:
                with c:
                    pass
        with a:
            with c:
                pass
        with b:
            with c:
                pass


def main():
    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print("done")


if __name__ == "__main__":
    main()
