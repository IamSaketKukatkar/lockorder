"""DEADLOCK PATTERN: two binary semaphores used as mutexes in opposite orders."""

import threading

printer = threading.Semaphore(1)
scanner = threading.Semaphore(1)
ROUNDS = 200


def copy_job():
    for _ in range(ROUNDS):
        with scanner:
            with printer:
                pass


def fax_job():
    for _ in range(ROUNDS):
        with printer:
            with scanner:
                pass


def main():
    threads = [threading.Thread(target=copy_job), threading.Thread(target=fax_job)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print("finished without deadlocking this time")


if __name__ == "__main__":
    main()
