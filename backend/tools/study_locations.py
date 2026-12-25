"""Read-only offline study of exact-delivery receipts. Run with python -m tools.study_locations."""
from argparse import ArgumentParser
from datetime import date
import json
import os


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--contract", required=True)
    parser.add_argument("--first", type=date.fromisoformat, required=True, help="First Monday ET")
    parser.add_argument("--last", type=date.fromisoformat, required=True, help="Last Friday ET")
    args = parser.parse_args()
    owner = os.environ.get("TOPSIGNAL_STUDY_OWNER")
    if not owner:
        parser.error("Set TOPSIGNAL_STUDY_OWNER to the local recording owner")
    from app.services.location_study import study
    result = study(owner,args.contract,args.first,args.last)
    print(json.dumps(result,indent=2,allow_nan=False))


if __name__ == "__main__":
    main()
