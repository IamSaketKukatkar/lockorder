"""DEADLOCK PATTERN: dining philosophers. Everyone picks up the left fork first."""

import threading

SEATS = 5
MEALS = 100
forks = [threading.Lock() for _ in range(SEATS)]


def philosopher(i):
    left = forks[i]
    right = forks[(i + 1) % SEATS]
    for _ in range(MEALS):
        with left:
            with right:
                pass  # eat


def main():
    threads = [threading.Thread(target=philosopher, args=(i,)) for i in range(SEATS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print("finished without deadlocking this time")


if __name__ == "__main__":
    main()
