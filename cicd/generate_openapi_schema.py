#!/usr/bin/env python3
import argparse
import json

from api.api import init_api

from flatten_nullable_anyof import flatten_nullable_anyof


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Print the API's OpenAPI schema.")
    parser.add_argument(
        "--flatten-nullable-anyof",
        action="store_true",
        help=(
            "Collapse nullable anyOf schemas into their non-null branch. The "
            "TypeScript generator needs this and nothing else does; the result is "
            "lossy, because an optional field comes out indistinguishable from a "
            "required one."
        ),
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    app = init_api(collect_metrics=False)
    schema = app.openapi()
    if args.flatten_nullable_anyof:
        schema = flatten_nullable_anyof(schema)
    print(json.dumps(schema))


if __name__ == "__main__":
    main()
