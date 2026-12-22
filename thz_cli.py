#!/usr/bin/env python3
"""Wrapper so the protocol CLI runs straight from the repo checkout."""

from thzprotocol.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
