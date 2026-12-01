"""Create or verify a SQLite backup. Never overwrites an existing destination."""
import argparse
import sqlite3
from contextlib import closing
from pathlib import Path


def backup(source: Path, destination: Path) -> None:
    if not source.is_file() or source.resolve() == destination.resolve():
        raise ValueError("Нужна существующая база и отдельный путь резервной копии.")
    # Reserve destination atomically, with owner-only permissions.
    with destination.open("xb"):
        destination.chmod(0o600)
    try:
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(destination)) as dst:
                src.backup(dst)
                result = dst.execute("PRAGMA integrity_check").fetchall()
                if result != [("ok",)]:
                    raise ValueError("Проверка целостности резервной копии не пройдена.")
    except Exception:
        destination.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    backup(args.source, args.destination)
    print("Резервная копия создана, integrity_check: ok")
