"""
Create the copilot_route_events table (Copilot router decisions + cost per request).

The app also creates it on startup via Base.metadata.create_all; this script lets
you create it ahead of a deploy. Idempotent.
Run: cd backend && python scripts/create_copilot_route_events_table.py
"""
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db.database import engine
from app.models.copilot_route_event import CopilotRouteEvent


def migrate():
    try:
        CopilotRouteEvent.__table__.create(bind=engine, checkfirst=True)
        print("  copilot_route_events table ready")
    except Exception as ex:
        print(f"  Warning: {ex}")
    print("Migration complete: copilot_route_events")


if __name__ == "__main__":
    migrate()
