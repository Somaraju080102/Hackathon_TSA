"""Create the handover draft at each shift end, without the web app running.

The web app already does this by itself while it is running. Use this script for
Windows Task Scheduler or cron, or to make a draft on demand. Nothing is saved to
Confluence: a person reviews the draft and clicks "Handover complete".

Run from the repo root:
  python scheduler.py          keep running, make a draft at each shift end
  python scheduler.py --once   make the draft for the current shift now, then exit

Shift times come from SHIFT_HOURS and SHIFT_TZ (see README), read from .env.
"""
import argparse
import logging
import sys
import threading

from dotenv import load_dotenv

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
load_dotenv()  # before the app imports: app.confluence reads its settings on import

from app import draft  # noqa: E402


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--once", action="store_true", help="make the draft for the current shift and exit")
    if p.parse_args().once:
        try:
            draft.auto_draft()
        except Exception as e:
            logging.error("FAILED: %s: %s", type(e).__name__, e)
            sys.exit(1)
        return
    logging.info("Waiting for the next shift end. Press Ctrl+C to stop.")
    try:
        draft.run_timer(threading.Event())
    except KeyboardInterrupt:
        logging.info("Stopped.")


if __name__ == "__main__":
    main()
