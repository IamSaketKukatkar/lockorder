"""SAFE PATTERN: producer/consumer done properly with Condition, Queue and Event."""

import queue
import threading

ITEMS = 200
cond = threading.Condition()
buffer = []
results = queue.Queue()
finished = threading.Event()
stats_lock = threading.Lock()
stats = {"consumed": 0}


def producer():
    for i in range(ITEMS):
        with cond:
            buffer.append(i)
            cond.notify()
    with cond:
        buffer.append(None)
        cond.notify()


def consumer():
    while True:
        with cond:
            cond.wait_for(lambda: buffer)
            item = buffer.pop(0)
        if item is None:
            break
        with stats_lock:
            stats["consumed"] += 1
        results.put(item)
    finished.set()


def main():
    threads = [threading.Thread(target=consumer), threading.Thread(target=producer)]
    for t in threads:
        t.start()
    finished.wait()
    for t in threads:
        t.join()
    assert stats["consumed"] == ITEMS and results.qsize() == ITEMS
    print("done")


if __name__ == "__main__":
    main()
