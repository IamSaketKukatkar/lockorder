"""SAFE PATTERN: a Lock used as a signal and released by a different thread.

The main thread takes ``started`` and then takes it *again* to wait until the
worker releases it. That looks like a thread deadlocking on itself, but the
second acquire returns as soon as the worker hands the lock over. Afterwards
the main thread must not be treated as still holding the first acquisition.
"""

import threading

started = threading.Lock()
work = threading.Lock()
audit = threading.Lock()
ROUNDS = 50


def worker():
    with work:
        with audit:
            pass
    started.release()  # released by a thread that never acquired it


def main():
    for _ in range(ROUNDS):
        started.acquire()
        t = threading.Thread(target=worker)
        t.start()
        started.acquire()  # blocks until the worker releases it
        started.release()
        t.join()
        with work:
            with audit:
                pass
    print("done")


if __name__ == "__main__":
    main()
