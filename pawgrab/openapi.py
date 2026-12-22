from __future__ import annotations

import sys

import orjson


def generate() -> dict:
    """Return the app's OpenAPI schema as a dict."""
    from pawgrab.main import app

    return app.openapi()


def main() -> None:
    sys.stdout.buffer.write(orjson.dumps(generate(), option=orjson.OPT_INDENT_2) + b"\n")


if __name__ == "__main__":
    main()
