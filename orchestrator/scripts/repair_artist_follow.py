"""Preview or apply a reviewed historical artist follow repair to a stopped server's database."""

import argparse
import json
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.artist_follow_repair import (
    ArtistFollowRepair,
    FollowRepairConflict,
    apply_artist_follow_repair,
    preview_artist_follow_repair,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preview", metavar="FOLLOW_ID")
    mode.add_argument("--apply-reviewed", type=Path, metavar="REVIEW_JSON")
    args = parser.parse_args()

    try:
        path = args.database.resolve(strict=True)
        uri = path.as_uri() + ("?mode=ro" if args.preview is not None else "?mode=rw")
        connection = sqlite3.connect(uri, uri=True)
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            if args.preview is not None:
                connection.execute("PRAGMA query_only=ON")
                connection.execute("BEGIN")
                preview = preview_artist_follow_repair(connection, args.preview)
                print(json.dumps(asdict(preview), indent=2))
            else:
                with args.apply_reviewed.open(encoding="utf-8") as review:
                    plan = ArtistFollowRepair(**json.load(review))
                connection.execute("BEGIN IMMEDIATE")
                with connection:
                    apply_artist_follow_repair(connection, plan)
                print("Applied one reviewed artist follow repair.")
        finally:
            connection.close()
    except (
        FollowRepairConflict,
        OSError,
        sqlite3.Error,
        TypeError,
        json.JSONDecodeError,
    ) as error:
        print(f"Artist follow repair not applied: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
