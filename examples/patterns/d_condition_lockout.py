"""DEADLOCK PATTERN: Condition misuse (nested monitor lockout).

The consumer waits on the condition while still holding ``state_lock``.
wait() only releases the condition's own lock, so the producer, which takes
``state_lock`` first, can never get in to call notify().

It only hangs if the consumer gets there before the producer. When the
producer wins the race the item is already there and nothing waits.
"""

import threading

state_lock = threading.Lock()
ready = threading.Condition()
items = []


def producer():
    with state_lock:
        with ready:
            items.append("job")
            ready.notify_all()


def consumer():
    with state_lock:
        with ready:
            ready.wait_for(lambda: items)
            items.pop()


def main():
    threads = [threading.Thread(target=producer), threading.Thread(target=consumer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print("finished without deadlocking this time")


if __name__ == "__main__":
    main()
