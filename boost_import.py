"""Admin helper for the boost shop catalogue. Run on the server; it reads BOOST_API_KEY and DATABASE_PATH from bot.env.

  python3 boost_import.py --list [text]   every provider service: id | category | name | USD per 1000 | min-max
  python3 boost_import.py <file>          add the services in <file>, one `id|label` per line (label optional)
"""
import os
import sqlite3
import sys

ENV_FILE = "/opt/adeleai/bot.env"


def load_env(path=ENV_FILE):
    try:
        lines = open(path, encoding="utf-8").read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key, value.strip().strip('"').strip("'"))


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    load_env()
    import boost
    if argv[0] == "--list":
        needle = " ".join(argv[1:]).lower()
        for ident, s in sorted(boost.provider_services(force=True).items()):
            if needle in f"{s['name']} {s['category']}".lower():
                print(f"{ident} | {s['category']} | {s['name']} | {s['rate']} | {s['min']}-{s['max']}")
        return 0
    db = sqlite3.connect(os.environ.get("DATABASE_PATH", "adeleai.sqlite3"), timeout=10)
    db.execute("PRAGMA journal_mode=WAL")
    import access
    access.init_db(db)
    added, problems = boost.import_services(db, open(argv[0], encoding="utf-8").read().splitlines())
    print(f"{added} services added or updated.")
    print("\n".join(problems))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
