"""Vercel entry point: every request is routed here (see vercel.json).

Serves the same pages and JSON as `python -m fah web`, reading from the Postgres
database in $DATABASE_URL, plus /api/collect, which the 10-minute scheduler calls to
fetch a new house-110 snapshot (at most one round per 5 minutes).
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fah.web import make_handler  # noqa: E402

DATABASE_URL = os.environ.get("DATABASE_URL") or os.environ.get("FAH_DB", "")
HOUSE = int((os.environ.get("FAH_HOUSES") or "110").split(",")[0])


class handler(make_handler(DATABASE_URL, HOUSE, collect_endpoint=True)):  # noqa: N801 (Vercel's name)
    pass
