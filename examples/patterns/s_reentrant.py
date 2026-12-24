"""SAFE PATTERN: re-entrant locking. A thread re-takes an RLock it already holds.

``save`` holds registry (RLock), takes journal, then calls ``lookup`` which
takes registry again. That second acquire cannot block (same owner), so it is
not a "journal -> registry" ordering, even though it looks like one.
"""

import threading

registry = threading.RLock()
journal = threading.Lock()
ROUNDS = 200
log = []


def lookup(key):
    with registry:
        return key


def save(key):
    with registry:
        with journal:
            log.append(lookup(key))


def recurse(depth):
    with registry:
        if depth:
            recurse(depth - 1)


def worker():
    for i in range(ROUNDS):
        save(i)
        recurse(5)


def main():
    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print("done")


if __name__ == "__main__":
    main()
