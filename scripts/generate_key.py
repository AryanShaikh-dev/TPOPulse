"""Generate a cryptographically secure random key for ADMIN_API_KEY."""

import argparse
import secrets
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate a secure random ADMIN_API_KEY.")
    parser.add_argument(
        "--bytes",
        type=int,
        default=32,
        help="Number of random bytes before URL-safe base64 encoding (default: 32).",
    )
    args = parser.parse_args(argv)
    if args.bytes < 16:
        print("Error: --bytes must be at least 16.", file=sys.stderr)
        return 2
    print(secrets.token_urlsafe(args.bytes))
    return 0


if __name__ == "__main__":
    sys.exit(main())

