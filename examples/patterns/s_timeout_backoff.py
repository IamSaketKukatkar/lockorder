"""SAFE PATTERN: opposite orders, second lock taken with a timeout and a retry."""

import threading

a = threading.RLock()
b = threading.RLock()
ROUNDS = 100


def both(first, second):
    done = 0
    while done < ROUNDS:
        with first:
            if second.acquire(timeout=0.05):
                try:
                    done += 1
                finally:
                    second.release()


def main():
    threads = [
        threading.Thread(target=both, args=(a, b)),
        threading.Thread(target=both, args=(b, a)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print("done")


if __name__ == "__main__":
    main()
