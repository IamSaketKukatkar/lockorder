"""SAFE PATTERN: opposite orders, but the second lock is only ever *tried*.

If the try fails the thread lets go of the first lock and starts again, so no
thread ever waits while holding a lock. Hold-and-wait is broken: no deadlock.
"""

import threading

a = threading.Lock()
b = threading.Lock()
ROUNDS = 200


def both(first, second):
    done = 0
    while done < ROUNDS:
        with first:
            if second.acquire(blocking=False):
                try:
                    done += 1
                finally:
                    second.release()
        # first is released here; if the try failed we simply go round again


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
