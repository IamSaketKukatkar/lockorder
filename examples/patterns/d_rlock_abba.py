"""DEADLOCK PATTERN: AB/BA with RLocks. Re-entrant locks deadlock across threads too."""

import threading

ROUNDS = 200


class Cache:
    def __init__(self):
        self.lock = threading.RLock()
        self.data = {}


class Index:
    def __init__(self):
        self.lock = threading.RLock()
        self.keys = set()


cache = Cache()
index = Index()


def put(key, value):
    with cache.lock:
        cache.data[key] = value
        with index.lock:
            index.keys.add(key)


def rebuild():
    with index.lock:
        index.keys.clear()
        with cache.lock:
            index.keys.update(cache.data)


def main():
    def writer():
        for i in range(ROUNDS):
            put(i, i)

    def rebuilder():
        for _ in range(ROUNDS):
            rebuild()

    threads = [threading.Thread(target=writer), threading.Thread(target=rebuilder)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print("finished without deadlocking this time")


if __name__ == "__main__":
    main()
