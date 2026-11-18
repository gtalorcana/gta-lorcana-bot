"""
Print a season's prerelease events from RPH, and optionally write them to its
'<season> Prerelease' tab in the Bot Database.

The bot writes that tab itself on every daily prerelease refresh, but only while the
window is open. Use this to backfill a season whose window has already closed (S14's
tab was created after its prerelease week), or to check what the digest would post.

The fetch and the match are stores.fetch_prereleases() — the same code the bot runs,
not a copy.

Usage:
    python scripts/rph_get_prerelease_events.py S14            # print only
    python scripts/rph_get_prerelease_events.py S14 --write    # print, then overwrite the tab

With no season, the open prerelease window is used (normally the incoming season's).
"""

import os
import sys

# Allow running from project root or scripts/
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import season
import stores


if __name__ == '__main__':
    args      = [a for a in sys.argv[1:] if not a.startswith('--')]
    write     = '--write' in sys.argv[1:]
    season_id = args[0] if args else None

    state, calendar, problems = stores.load_season_config()
    season.init(state, calendar)

    count, rows = stores.fetch_prereleases(season_id=season_id, write=False)

    print(f"\n  {'#':<4} {'Date':<12} {'Time':<10} {'Cap':<5} {'Format':<18} {'Store':<35} {'City':<18} Event")
    print(f"  {'-'*4} {'-'*12} {'-'*10} {'-'*5} {'-'*18} {'-'*35} {'-'*18} {'-'*30}")
    for i, row in enumerate(rows, 1):
        print(f"  {i:<4} {row[0]:<12} {row[1]:<10} {str(row[5]):<5} {row[6]:<18} "
              f"{row[3]:<35} {row[4]:<18} {row[7]}")
    print(f"\n  {count} row(s).")

    if write:
        resolved = season.prerelease_window(season_id=season_id)[3]
        stores._write_prerelease_sheet(resolved, rows)
    else:
        print("  Not written — pass --write to overwrite the tab.")
