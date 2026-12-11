"""
Where-to-Play utility module.

Analyses recent RPH event data (a rolling window, not the season) to classify Ontario Lorcana store events
as Regular or Semi-Regular, persists state to Google Sheets, and determines which
events are expected on a given date.

Grouping key:
  Each unique (store_id, day_of_week, floored_hour, format) combination is
  tracked independently. The floored hour groups events that start at slightly
  different times due to organizer edits (e.g. 7:00 PM and 7:30 PM both key
  as 7:00 PM). The displayed time is the most common raw time in the group.
  A ~ prefix is added when raw times vary within a group.

Classification rules (symmetric):
  Regular    — current consecutive streak >= WHERE_TO_PLAY_MIN_CONSECUTIVE_WEEKS
  Semi-Regular — has some history but streak < WHERE_TO_PLAY_MIN_CONSECUTIVE_WEEKS

State persistence:
  Classifications are read from and written back to the
  STORE_CLASSIFICATIONS_SHEET_NAME tab in BOT_DATABASE_SPREADSHEET_ID.
  This survives Fly.io restarts. The bootstrap script seeds this sheet
  using the last 2 weeks of RPH data.

Times:
  All event times are converted to America/Toronto (handles EST/EDT automatically).
"""

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import re

import season
from clients import gs as _gs, rph_api as _rph_api
from constants import (
    BOT_DATABASE_SPREADSHEET_ID,
    LEAGUE_SPREADSHEET_ID,
    ARCHIVE_SPREADSHEET_ID,
    STORE_CLASSIFICATIONS_RANGE_NAME,
    STORE_OVERRIDES_RANGE_NAME,
    BOT_STATE_RANGE_NAME,
    SEASONS_RANGE_NAME,
    WHERE_TO_PLAY_MIN_CONSECUTIVE_WEEKS,
    WHERE_TO_PLAY_WINDOW_WEEKS,
    STORE_DEBUG_SHEET_NAME,
    STORE_DEBUG_RANGE_NAME,
    ETB_APPROVALS_SHEET_NAME,
    ETB_APPROVALS_RANGE_NAME,
    RESULTS_SEED_ROWS,
)

_TZ_TORONTO = ZoneInfo("America/Toronto")

# ── Singletons ────────────────────────────────────────────────────────────────
#
# Imported from clients.py — see that module for the full explanation of why
# these are shared rather than constructed per-module.

_DAY_NAMES = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']


# ── Internal helpers ──────────────────────────────────────────────────────────

def _fetch_recent_events(reference_date: date) -> list:
    """Fetch Ontario Lorcana events for the WHERE_TO_PLAY_WINDOW_WEEKS weeks ending
    with the week containing reference_date (Monday → Sunday) from RPH.

    Independent of the season on purpose: the season window goes stale between a
    season's end and the next rollover, and empties #where-to-play (#4). Ending at
    the reference week also keeps the in-progress week out of the counts.

    Asks for inProgress as well as past. An organiser who never closes an event in
    RPH leaves it inProgress indefinitely (Game 3's Oct 27 2026 night, 9 players,
    still open 10 days later), and the default past-only filter dropped it. That
    missing week broke the store's streak and pushed it off #where-to-play.
    """
    ref_week   = _get_week_start(reference_date)
    first_week = ref_week - timedelta(weeks=WHERE_TO_PLAY_WINDOW_WEEKS - 1)
    last_day   = ref_week + timedelta(days=6)
    start_dt   = season._start_of_day_utc(first_week.isoformat())
    end_dt     = season._end_of_day_utc(last_day.isoformat())
    print(f"  → Fetching RPH events ({first_week} → {last_day})...")
    events = _rph_api.get_events(start_dt, end_dt, extra_params={
        'display_status':   None,
        'display_statuses': ['past', 'inProgress'],
    })
    print(f"  ✓ {len(events)} events fetched")
    return events


def _get_week_start(d: date) -> date:
    """Return the Monday of the week containing date d."""
    return d - timedelta(days=d.weekday())


def _parse_event_time_toronto(start_datetime: str) -> tuple[str, str, datetime | None]:
    """
    Parse an RPH start_datetime string and return two time representations
    in Toronto time (handles EST/EDT via zoneinfo):

      raw_time    — exact time string, e.g. '7:30 PM'
      floored_time — hour-floored time string, e.g. '7:00 PM'
      dt_toronto  — the full timezone-aware datetime in Toronto time

    The floored_time is used as the grouping key to merge events whose
    organizer adjusted the start time slightly week to week. The raw_time
    is collected across events so the most common value can be displayed.

    Returns ('', '', None) on parse failure.
    """
    try:
        dt_utc     = datetime.fromisoformat(start_datetime.replace('Z', '+00:00'))
        dt_toronto = dt_utc.astimezone(_TZ_TORONTO)
        raw_time     = dt_toronto.strftime('%I:%M %p').lstrip('0')
        floored      = dt_toronto.replace(minute=0, second=0, microsecond=0)
        floored_time = floored.strftime('%I:%M %p').lstrip('0')
        return raw_time, floored_time, dt_toronto
    except Exception:
        return '', '', None


def _build_event_type_map(events: list) -> dict:
    """
    Build a map keyed by (store_id, day_of_week, floored_hour, format).

    Events within the same store/day/format that start within the same clock
    hour are merged into one entry. This handles the common case where an
    organizer creates a new event with a slightly adjusted start time.

    Each entry accumulates:
      - week_starts:     the Monday dates on which this event type ran (for streaks)
      - raw_times:       all exact start times seen (to derive displayed time + variance)
      - event_ids:       RPH event IDs for all events in this group (for debug URLs)
      - week_raw_times:  {week_start_date: raw_time} — the start time for each specific week

    Returns:
        {
            (store_id, day_str, floored_time_str, format_str): {
                'store_id':      str,
                'store_name':    str,
                'day':           str,        # e.g. 'Saturday'
                'floored_time':  str,        # e.g. '7:00 PM' (key only)
                'raw_times':     [str, ...], # e.g. ['7:00 PM', '7:30 PM']
                'format':        str,        # e.g. 'Core Constructed'
                'week_starts':   {date, ...},
                'event_ids':     [int, ...],
                'week_raw_times': {date: str},
            }
        }
    """
    event_map = defaultdict(lambda: {
        'store_id':       '',
        'store_name':     '',
        'full_address':   '',
        'day':            '',
        'floored_time':   '',
        'raw_times':      [],
        'format':         '',
        'week_starts':    set(),
        'event_ids':      [],
        'week_raw_times': {},
    })

    for event in events:
        store_id     = event['store']['id']
        store_name   = event['store']['name']
        full_address = event['store'].get('full_address', '')
        format_str   = event['gameplay_format']['name']

        raw_time, floored_time, dt_toronto = _parse_event_time_toronto(event['start_datetime'])
        if not dt_toronto:
            continue
        event_date = dt_toronto.date()
        day_str    = _DAY_NAMES[event_date.weekday()]
        week_start = _get_week_start(event_date)

        key = (store_id, day_str, floored_time, format_str)
        event_map[key]['store_id']     = store_id
        event_map[key]['store_name']   = store_name
        event_map[key]['full_address'] = full_address
        event_map[key]['day']          = day_str
        event_map[key]['floored_time'] = floored_time
        event_map[key]['format']       = format_str
        event_map[key]['week_starts'].add(week_start)
        event_map[key]['event_ids'].append(event['id'])
        if raw_time:
            event_map[key]['raw_times'].append(raw_time)
            event_map[key]['week_raw_times'][week_start] = raw_time

    return event_map


def _display_time(raw_times: list) -> str:
    """
    Derive a display time from a list of raw event times.

    Returns the most common raw time, prefixed with '~' if there is variance
    (i.e. not all times in the group are identical). On a tie, picks the
    earliest time — better to show up early than late.

    Examples:
      ['7:00 PM', '7:00 PM']             -> '7:00 PM'
      ['7:00 PM', '7:30 PM']             -> '~7:00 PM'
      ['6:30 PM', '6:30 PM', '6:15 PM']  -> '~6:30 PM'
    """
    if not raw_times:
        return ''

    has_variance = len(set(raw_times)) > 1

    # Parse times for comparison — convert to 24h minutes-since-midnight
    def _to_minutes(t: str) -> int:
        try:
            dt = datetime.strptime(t.lstrip('~'), '%I:%M %p')
            return dt.hour * 60 + dt.minute
        except Exception:
            return 9999

    counts = Counter(raw_times)
    max_count = max(counts.values())
    # Among times with the highest count, pick the earliest
    candidates = [t for t, c in counts.items() if c == max_count]
    most_common = min(candidates, key=_to_minutes)

    return f"~{most_common}" if has_variance else most_common


def _parse_city(full_address: str) -> str:
    """
    Extract city from an RPH full_address string by anchoring on the
    2-letter province code (ON, QC, etc.) and taking the token before it.

    Handles edge cases seen in real RPH data:
      - "Canada" vs "CA" as country
      - No comma before postal code (e.g. "ON L6H 4L3")
      - Lowercase city names (e.g. "ottawa") — normalised with .title()
      - Extra unit/suite tokens before the city
      - Unusual street prefixes

    Examples:
      "55 Saint Clair Street, Chatham, ON, N7L 3H8, CA"           → "Chatham"
      "1700 Dundas Street, Unit 7, London, ON, N5W 3C9, CA"       → "London"
      "607 Somerset St W, Ottawa, ON K1R 6C6, Canada"             → "Ottawa"
      "1615 Orléans Boulevard, 108, ottawa, ON, K1C7E2, CA"       → "Ottawa"
      "1398 Danforth Avenue, Old Toronto, ON, M4J 1M9, CA"        → "Old Toronto"
    """
    if not full_address:
        return ''
    # Normalise "Canada" → "CA" so the split is consistent
    normalised = full_address.replace(', Canada', ', CA').replace(',Canada', ', CA')
    parts = [p.strip() for p in normalised.split(',')]
    for i, part in enumerate(parts):
        if re.match(r'^[A-Z]{2}(\s|$)', part) and i > 0:
            # Province found — city is the token immediately before it
            return parts[i - 1].title()
    return ''


def _parse_region(full_address: str) -> str:
    """
    Extract the province/state code from an RPH full_address, anchored the same way
    as _parse_city: the first 2-letter uppercase token after the street.

    Only the CCQ digest needs it. Its 600km radius spans Ontario, Quebec, New York,
    Michigan and Maryland, where a bare city name is not enough to place a store.

      "29 Boulevard du Curé-Labelle, Laval, QC, H7N 0G3, CA"  → "QC"
      "175, Rockaway Ave, Valley Stream, NY, 11580, US"       → "NY"
    """
    if not full_address:
        return ''
    normalised = full_address.replace(', Canada', ', CA').replace(',Canada', ', CA')
    parts = [p.strip() for p in normalised.split(',')]
    for i, part in enumerate(parts):
        if re.match(r'^[A-Z]{2}(\s|$)', part) and i > 0:
            return part[:2]
    return ''


def _compute_streaks(week_starts: set, reference_date: date) -> tuple[int, int]:
    """
    Compute streak metrics for an event type given its week-start dates.

    Args:
        week_starts:    Set of Monday dates on which this event type ran.
        reference_date: Evaluate streaks as of this date (typically today).

    Returns:
        (current_streak, current_miss_streak) where:
          current_streak      — consecutive weeks WITH events ending at reference_date
          current_miss_streak — consecutive weeks WITHOUT events ending at reference_date
    """
    if not week_starts:
        return 0, 0

    ref_week = _get_week_start(reference_date)
    min_week = min(week_starts)

    current_streak = 0
    check = ref_week
    while check in week_starts:
        current_streak += 1
        check -= timedelta(weeks=1)

    current_miss_streak = 0
    check = ref_week
    while check not in week_starts and check >= min_week:
        current_miss_streak += 1
        check -= timedelta(weeks=1)

    return current_streak, current_miss_streak


def _classify_event_types(event_map: dict, reference_date: date) -> dict:
    """
    Classify each (store, day, floored_hour, format) event type into:
      Regular      — ran both of the last 2 weeks (streak >= 2)
      Semi-Regular — ran at least once in the last 2 weeks AND at least
                     twice total in the window (active but inconsistent)

    Returns:
        {
            'regular':      [ {store_id, store_name, status, streak,
                               event_count, day, time, format}, ... ],
            'semi_regular': [ ... same shape ... ],
        }
    """
    regular      = []
    semi_regular = []

    ref_week      = _get_week_start(reference_date)
    prev_week     = ref_week - timedelta(weeks=1)

    for key, info in event_map.items():
        current_streak, miss_streak = _compute_streaks(info['week_starts'], reference_date)
        event_count  = len(info['week_starts'])
        display_time = _display_time(info['raw_times'])

        ran_recently = (ref_week in info['week_starts'] or prev_week in info['week_starts'])

        entry = {
            'store_id':     info['store_id'],
            'store_name':   info['store_name'],
            'city':         _parse_city(info['full_address']),
            'full_address': info['full_address'],
            'streak':       current_streak,
            'event_count':  event_count,
            'day':          info['day'],
            'time':         display_time,
            'format':       info['format'],
        }

        if current_streak >= WHERE_TO_PLAY_MIN_CONSECUTIVE_WEEKS:
            entry['status'] = 'Regular'
            regular.append(entry)
        elif ran_recently and event_count >= 2:
            entry['status'] = 'Semi-Regular'
            semi_regular.append(entry)

    def _sort_key(s):
        day_order = {d: i for i, d in enumerate(_DAY_NAMES)}
        try:
            dt = datetime.strptime(s['time'].lstrip('~'), '%I:%M %p')
            minutes = dt.hour * 60 + dt.minute
        except Exception:
            minutes = 9999
        return (day_order.get(s['day'], 99), minutes, s['store_name'])

    regular.sort(key=_sort_key)
    semi_regular.sort(key=_sort_key)

    return {'regular': regular, 'semi_regular': semi_regular}


# ── Sheet persistence ─────────────────────────────────────────────────────────

_SHEET_HEADER = ['store_id', 'store_name', 'city', 'status', 'day', 'time', 'format', 'override']


def _store_analysis_to_rows(store_analysis: dict) -> list:
    """Convert a store analysis dict to sheet rows (header + data)."""
    rows = [_SHEET_HEADER]
    for entry in store_analysis['regular'] + store_analysis['semi_regular']:
        rows.append([
            entry['store_id'],
            entry['store_name'],
            entry.get('city', ''),
            entry['status'],
            entry['day'],
            entry['time'],
            entry['format'],
            entry.get('override', ''),
        ])
    return rows


def _rows_to_store_analysis(rows: list) -> dict:
    """
    Convert sheet rows back into a store analysis dict.
    Expects a header row first; skips malformed rows.
    """
    regular      = []
    semi_regular = []

    for row in rows[1:]:  # skip header
        if len(row) < 7:  # override column is optional
            continue
        entry = {
            'store_id':   row[0],
            'store_name': row[1],
            'city':       row[2],
            'status':     row[3],
            'day':        row[4],
            'time':       row[5],
            'format':     row[6],
        }
        if row[3] == 'Regular':
            regular.append(entry)
        else:
            semi_regular.append(entry)

    return {'regular': regular, 'semi_regular': semi_regular}


def save_store_analysis(store_analysis: dict) -> None:
    """Write store classifications to the Google Sheet."""
    rows = _store_analysis_to_rows(store_analysis)
    _gs.update_values(
        BOT_DATABASE_SPREADSHEET_ID,
        STORE_CLASSIFICATIONS_RANGE_NAME,
        "USER_ENTERED",
        rows,
    )
    print(f"  ✓ Store classifications saved ({len(rows) - 1} event type(s))")


def load_store_analysis() -> dict | None:
    """
    Read store classifications from the Google Sheet.
    Returns None if the sheet is empty (not yet bootstrapped).
    """
    result = _gs.get_values(BOT_DATABASE_SPREADSHEET_ID, STORE_CLASSIFICATIONS_RANGE_NAME)
    rows   = result.get('values', [])
    if len(rows) <= 1:
        print(f"  ⚠ Store classifications sheet is empty — run bootstrap script first")
        return None
    analysis = _rows_to_store_analysis(rows)
    print(f"  ✓ Loaded {len(analysis['regular'])} regular, {len(analysis['semi_regular'])} semi-regular from sheet")
    return analysis


def get_gta_store_ids() -> set:
    """
    Return all store IDs from the Store Classifications sheet as strings.
    Used to filter RPH event history to GTA Lorcana stores only.
    This is the same store list used by the Where to Play feature.
    """
    result = _gs.get_values(BOT_DATABASE_SPREADSHEET_ID, STORE_CLASSIFICATIONS_RANGE_NAME)
    rows   = result.get('values', [])
    return {str(row[0]) for row in rows[1:] if row}  # skip header; col A is store_id


# ── Overrides ─────────────────────────────────────────────────────────────────

# ── Season calendar ───────────────────────────────────────────────────────────

_SEASON_ID_RE = re.compile(r'^S\d+$')

# Date formats accepted from the hand-edited Seasons tab. get_values returns
# FORMATTED_VALUE, so what comes back depends on the cell's number format: a cell
# left on the default format renders 2026-10-16 as "10/16/2026" or "Oct 16, 2026".
# D/M/YYYY is deliberately absent — 03/04/2026 is either March 4th or April 3rd and
# guessing wrong moves a season boundary silently, which is worse than a refused row.
_CALENDAR_DATE_FORMATS = ('%Y-%m-%d', '%m/%d/%Y', '%b %d, %Y', '%B %d, %Y')


def _parse_calendar_date(raw: str, field: str, season_id: str, problems: list) -> str | None:
    """
    Normalise one hand-entered date cell to an ISO 'YYYY-MM-DD' string, or None.

    Everything downstream expects ISO specifically: results.py compares an event's
    date to the season bounds as *strings* (see _fetch_single_event), which is only
    correct while both are ISO. Conversion therefore belongs here, not at the call
    sites. Unparseable values append a problem and return None.
    """
    raw = (raw or '').strip().lstrip("'")
    if not raw:
        return None
    for fmt in _CALENDAR_DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    problems.append(f"{season_id}: {field} {raw!r} is not a date the bot can read "
                    f"(use YYYY-MM-DD)")
    return None


def _is_missing_sheet(err: Exception) -> bool:
    """
    True if a Sheets error means the range's tab does not exist.

    Like _is_already_exists, this matches on message text because the API returns a
    bare 400 with no machine-readable reason — here 'Unable to parse range: X!A2:H'.
    """
    return 'unable to parse range' in str(err).lower()


def load_season_calendar() -> tuple[list[dict], list[str]]:
    """
    Read the Seasons tab. Returns (rows, problems), rows sorted oldest season first.

    Raises on a genuine Sheets read failure, so callers keep whatever calendar they
    already hold in memory. Returning [] on an outage would blank every season
    window at once, which also switches off the results pipeline's date
    eligibility checks.

    A *missing* tab is not a failure: it returns ([], [problem]) so the bot still
    starts and reports it, with every season window blank.

    Rows are dropped, never half-applied: a row with an unreadable date or a
    one-sided window is reported and skipped, because a season with a start and no
    end scores differently from one with neither.
    """
    problems: list[str] = []
    try:
        result = _gs.get_values(BOT_DATABASE_SPREADSHEET_ID, SEASONS_RANGE_NAME)
    except Exception as e:
        if _is_missing_sheet(e):
            return [], [f"Seasons tab not found in the Bot Database sheet ({e})"]
        raise

    rows: list[dict] = []
    seen: set[str] = set()
    for i, raw_row in enumerate(result.get('values', []), start=2):  # A2 is the first data row
        if not any(str(c).strip() for c in raw_row):
            continue  # blank spacer rows are normal in a hand-edited tab
        cells     = [str(c).strip() for c in raw_row] + [''] * (10 - len(raw_row))
        season_id = cells[0].lstrip("'")

        if not _SEASON_ID_RE.match(season_id):
            problems.append(f"row {i}: season {season_id!r} must look like S14 — row skipped")
            continue
        if season_id in seen:
            problems.append(f"row {i}: {season_id} is already defined above — row skipped")
            continue

        before = len(problems)
        row = {
            'season':           season_id,
            'set_name':         cells[1],
            'sheet_row':        i,
            'source':           'sheet',
            'prerelease_start': _parse_calendar_date(cells[2], 'prerelease start', season_id, problems),
            'prerelease_end':   _parse_calendar_date(cells[3], 'prerelease end',   season_id, problems),
            'season_start':     _parse_calendar_date(cells[4], 'season start',     season_id, problems),
            'season_end':       _parse_calendar_date(cells[5], 'season end',       season_id, problems),
            'set_champs_start': _parse_calendar_date(cells[6], 'set champs start', season_id, problems),
            'set_champs_end':   _parse_calendar_date(cells[7], 'set champs end',   season_id, problems),
        }
        if len(problems) > before:
            problems.append(f"{season_id}: row skipped because a date could not be read")
            continue

        # The invitational only feeds the #league-rules post, so an unreadable date
        # is reported and shown as TBA there — it never costs the row its windows.
        row['invitational_date']  = _parse_calendar_date(cells[8], 'invitational date',
                                                         season_id, problems)
        row['invitational_venue'] = cells[9]

        # A window is used whole or not at all, but one bad window never discards the
        # rest of the row: an unusable window is blanked and reported, and the other
        # two still work. Dropping the row instead would take a valid prerelease
        # window down with an unannounced Set Champs one.
        #
        # A season start with no end is legitimate, and the common case for the next
        # season: S14 had its start (Oct 16, its prerelease weekend) recorded weeks
        # before anyone knew when it would finish. It only has to be complete once
        # that season is current, which results.py enforces on the live path.
        def _blank(label: str, why: str, *keys: str) -> None:
            problems.append(f"{season_id}: {label} {why} — ignoring those dates")
            for k in keys:
                row[k] = None

        if row['season_end'] and not row['season_start']:
            _blank('season', 'has an end but no start', 'season_end')
        elif row['season_start'] and row['season_end'] and row['season_start'] > row['season_end']:
            _blank('season', f"ends ({row['season_end']}) before it starts ({row['season_start']})",
                   'season_start', 'season_end')

        for label, s_key, e_key in (('prerelease', 'prerelease_start', 'prerelease_end'),
                                    ('set champs', 'set_champs_start', 'set_champs_end')):
            start, end = row[s_key], row[e_key]
            if bool(start) != bool(end):
                _blank(label, 'has only one of its two dates', s_key, e_key)
            elif start and end and start > end:
                _blank(label, f"ends ({end}) before it starts ({start})", s_key, e_key)

        # No ordering is asserted across windows. The season window gates results
        # reporting and the Set Champs window only scopes the Set Champs digest, so
        # Set Champs may run entirely after the season (S14: season ends Dec 18,
        # Set Champs Jan 1). S14's prerelease also started the same day its season did.

        seen.add(season_id)
        rows.append(row)

    # Numeric sort so S9 sorts before S10, as roles.py does for role seasons.
    rows.sort(key=lambda r: int(r['season'][1:]))
    print(f"  ✓ Loaded {len(rows)} season(s) from the Seasons tab"
          + (f" ({len(problems)} problem(s))" if problems else ""))
    return rows, problems


def load_season_config() -> tuple[dict, list[dict], list[str]]:
    """
    Read Bot State and the Seasons calendar together — one executor call for the
    pair season.init() needs. Raises if either read fails outright.
    """
    state = load_bot_state(strict=True)
    calendar, problems = load_season_calendar()
    return state, calendar, problems


def _load_overrides() -> list:
    """
    Read manual overrides from the Overrides tab in BOT_DATABASE_SPREADSHEET_ID.

    Each row matches a classified entry by (store_id, day, time, format) and
    can force a new status, day, and/or time.

    Sheet columns:
      store_id | store_name | day | time | format | override_status | override_day | override_time | reason

    override_status: 'Regular', 'Semi-Regular', or 'Exclude'
    override_day:    replacement day (e.g. 'Tuesday') — leave blank to keep original
    override_time:   replacement time (e.g. '6:30 PM') — leave blank to keep original

    Returns a list of override dicts, or [] if the sheet is empty or missing.
    """
    try:
        result = _gs.get_values(BOT_DATABASE_SPREADSHEET_ID, STORE_OVERRIDES_RANGE_NAME)
        rows   = result.get('values', [])
        if len(rows) <= 1:
            return []
        overrides = []
        for row in rows[1:]:  # skip header
            if len(row) < 6:
                continue
            overrides.append({
                'store_id':        str(row[0]).strip(),
                'store_name':      row[1],
                'day':             row[2],
                'time':            row[3],
                'format':          row[4],
                'override_status': row[5],
                'override_day':    row[6].strip() if len(row) > 6 else '',
                'override_time':   row[7].strip() if len(row) > 7 else '',
                'reason':          row[8] if len(row) > 8 else '',
            })
        print(f"  ✓ Loaded {len(overrides)} override(s)")
        return overrides
    except Exception as e:
        print(f"  ⚠ Could not load overrides: {e}")
        return []


def _apply_overrides(analysis: dict, overrides: list, event_map: dict = None) -> dict:
    """
    Apply manual overrides to a store analysis dict.

    Matches on (store_id, day, time, format). For each match:
      - override_status 'Regular' / 'Semi-Regular': forces status, optionally replaces day/time
      - override_status 'Exclude': removes the entry entirely
      - override_status 'Add': injects a brand new entry using override_day/override_time
        (no match key needed — store_id, store_name, format, override_day, override_time, reason required)

    event_map is optional — if provided, city is looked up from RPH data for Add overrides
    whose store appears in the season data (e.g. stores with bad RPH event data).

    Returns a new analysis dict with overrides applied.
    """
    if not overrides:
        return analysis

    # Build store_id → city lookup from event_map for Add override city population
    store_city: dict[str, str] = {}
    if event_map:
        for (store_id, *_), info in event_map.items():
            city = _parse_city(info.get('full_address', ''))
            if city:
                store_city[str(store_id)] = city

    # Separate Add overrides from match-based overrides
    add_overrides   = [o for o in overrides if o['override_status'] == 'Add']
    match_overrides = {
        (o['store_id'], o['day'], o['time'], o['format']): o
        for o in overrides if o['override_status'] != 'Add'
    }

    def _key(entry):
        return (str(entry['store_id']), entry['day'], entry['time'], entry['format'])

    regular      = []
    semi_regular = []

    for entry in analysis['regular'] + analysis['semi_regular']:
        k = _key(entry)
        if k in match_overrides:
            ov = match_overrides[k]
            status = ov['override_status']
            print(f"  ↪ Override: {entry['store_name']} {entry['day']} {entry['time']} → {status}"
                  f"{' ' + ov['override_day'] if ov['override_day'] else ''}"
                  f"{' ' + ov['override_time'] if ov['override_time'] else ''}"
                  f" ({ov['reason']})")
            if status == 'Exclude':
                continue
            entry = {
                **entry,
                'status':   status,
                'day':      ov['override_day']  or entry['day'],
                'time':     ov['override_time'] or entry['time'],
                'override': ov['reason'] or 'overridden',
            }
            if status == 'Regular':
                regular.append(entry)
            else:
                semi_regular.append(entry)
        elif entry['status'] == 'Regular':
            regular.append(entry)
        else:
            semi_regular.append(entry)

    # Inject Add overrides as new entries
    for ov in add_overrides:
        if not ov['override_day'] or not ov['override_time']:
            print(f"  ⚠ Add override for {ov['store_name']} missing override_day or override_time — skipping")
            continue
        entry = {
            'store_id':   ov['store_id'],
            'store_name': ov['store_name'],
            'city':       store_city.get(str(ov['store_id']), ''),
            'status':     'Regular',
            'day':        ov['override_day'],
            'time':       ov['override_time'],
            'format':     ov['format'],
            'override':   ov['reason'] or 'manually added',
        }
        print(f"  ↪ Add override: {entry['store_name']} {entry['day']} {entry['time']} · {entry['format']} ({ov['reason']})")
        regular.append(entry)

    def _sort_key(s):
        day_order = {d: i for i, d in enumerate(_DAY_NAMES)}
        try:
            dt = datetime.strptime(s['time'].lstrip('~'), '%I:%M %p')
            minutes = dt.hour * 60 + dt.minute
        except Exception:
            minutes = 9999
        return (day_order.get(s['day'], 99), minutes, s['store_name'])

    regular.sort(key=_sort_key)
    semi_regular.sort(key=_sort_key)

    return {'regular': regular, 'semi_regular': semi_regular}


# ── Raw event map persistence ─────────────────────────────────────────────────


def save_debug_sheet(event_map: dict, analysis: dict, reference_date: date) -> None:
    """
    Write a human-readable debug sheet showing raw RPH classification and
    a calendar of the last 4 weeks. No overrides applied — this is pure
    algorithm output so you can see exactly why a store was classified the
    way it was before any manual intervention.

    Store Classifications is the post-override version of this data.

    Columns:
      store_name | day | floored_time | format | status | streak |
      <week_monday> | <week_monday> | <week_monday> | <week_monday> |
      event_ids

    Each week column shows the raw start time if the store ran that week,
    blank if they didn't. Gaps in streaks are immediately visible.
    Event IDs are rightmost for reference without cluttering the calendar.
    """
    try:
        # Build the 4 week column headers (oldest → newest)
        ref_week  = _get_week_start(reference_date)
        week_cols = [ref_week - timedelta(weeks=i) for i in range(3, -1, -1)]  # oldest first
        week_hdrs = [str(w) for w in week_cols]

        # Build status lookup from pre-override analysis
        status_lookup: dict[tuple, str] = {}
        for entry in analysis['regular']:
            k = (str(entry['store_id']), entry['day'], entry['time'], entry['format'])
            status_lookup[k] = 'Regular'
        for entry in analysis['semi_regular']:
            k = (str(entry['store_id']), entry['day'], entry['time'], entry['format'])
            status_lookup[k] = 'Semi-Regular'

        fixed_headers = ['store_id', 'store_name', 'city', 'full_address', 'day', 'floored_time', 'format', 'status', 'streak']
        header_row    = fixed_headers + week_hdrs + ['event_ids']

        rows = [header_row]

        for (store_id, day, floored_time, fmt), info in sorted(
            event_map.items(), key=lambda x: (x[1]['store_name'], x[0][1])
        ):
            display_time = _display_time(info['raw_times'])
            streak, _    = _compute_streaks(info['week_starts'], reference_date)
            city         = _parse_city(info['full_address'])

            status_key = (str(store_id), day, display_time, fmt)
            status     = status_lookup.get(status_key, '')

            # Week columns — raw start time if ran that week, blank if not
            week_times: list[str] = []
            for w in week_cols:
                if w in info['week_starts']:
                    week_raw = info.get('week_raw_times', {}).get(w)
                    week_times.append(week_raw if week_raw else display_time)
                else:
                    week_times.append('')

            # Event IDs rightmost — comma-separated for all events in this group
            event_ids = ', '.join(str(eid) for eid in sorted(info.get('event_ids', [])))

            rows.append([
                info['store_id'],
                info['store_name'],
                city,
                info['full_address'],
                day,
                floored_time,
                fmt,
                status,
                streak,
            ] + week_times + [event_ids])

        _gs.update_values(BOT_DATABASE_SPREADSHEET_ID, STORE_DEBUG_RANGE_NAME, "USER_ENTERED", rows)
        print(f"  ✓ Store Debug sheet updated ({len(rows) - 1} rows, weeks: {week_hdrs})")
    except Exception as e:
        print(f"  ⚠ Could not save debug sheet: {e}")


# ── Bot state persistence ─────────────────────────────────────────────────────

def load_bot_state(strict: bool = False) -> dict:
    """
    Read persistent bot state from the Bot State tab in BOT_DATABASE_SPREADSHEET_ID.
    Returns a dict of key -> value strings, or {} if the sheet is empty.

    strict: raise on a read failure instead of returning {}. Every caller that is
        about to *write* the state back must pass strict=True — see the read-then-
        write note in set_bot_state_key.

    # TODO: Replace Google Sheets bot state with a proper database (Postgres/SQLite)
    # when white-labelling. Sheets is fine for a single-server bot but won't scale
    # to concurrent multi-server writes.
    """
    try:
        result = _gs.get_values(BOT_DATABASE_SPREADSHEET_ID, BOT_STATE_RANGE_NAME)
        rows   = result.get('values', [])
        return {row[0]: row[1] for row in rows if len(row) >= 2}
    except Exception as e:
        if strict:
            raise
        print(f"  ⚠ Could not load bot state: {e}")
        return {}


def save_bot_state(state: dict) -> None:
    """
    Write persistent bot state to the Bot State tab in BOT_DATABASE_SPREADSHEET_ID.
    Clears the range first so deleted keys don't linger as stale rows.

    Refuses an empty dict. Because this clears before writing, saving {} wipes the
    tab — and the only way to arrive here with {} is a caller that read the state,
    got {} from a failed read, and believed the tab was empty. Emptying Bot State is
    never a real operation: the season pointer alone is always present.
    """
    if not state:
        print("  ⚠ Refusing to save empty bot state — would clear the tab")
        return
    try:
        _gs.clear_values(BOT_DATABASE_SPREADSHEET_ID, BOT_STATE_RANGE_NAME)
        rows = [[k, v] for k, v in state.items()]
        _gs.update_values(BOT_DATABASE_SPREADSHEET_ID, BOT_STATE_RANGE_NAME, "USER_ENTERED", rows)
    except Exception as e:
        print(f"  ⚠ Could not save bot state: {e}")


def set_bot_state_key(key: str, value: str) -> None:
    """
    Add or update a single key in bot state without overwriting other keys.

    Reads the whole tab and writes it back, so a read that fails *quietly* is a
    data-loss bug, not a missed update: load_bot_state() used to return {} on any
    Sheets error, and save_bot_state() clears the range before writing. One
    transient read error during a digest post would therefore rewrite the tab as a
    single row, dropping every message ID, event watch, recheck guard and the
    season pointer. strict=True makes the read raise instead; callers already log.
    """
    state = load_bot_state(strict=True)
    state[key] = value
    save_bot_state(state)


def delete_bot_state_key(key: str) -> None:
    """Remove a single key from bot state, silently ignoring if it doesn't exist."""
    state = load_bot_state(strict=True)
    if key in state:
        del state[key]
        save_bot_state(state)


# ── ETB Approvals ─────────────────────────────────────────────────────────────

def get_etb_approval(discord_id: str) -> dict | None:
    """
    Look up an ETB discount approval by Discord ID.
    Returns a dict with keys (discord_id, playhub_id, rph_username, email,
    approved_at, events_count) if found, or None if not approved.

    playhub_id is blank on rows written before it was recorded.
    """
    result = _gs.get_values(BOT_DATABASE_SPREADSHEET_ID, ETB_APPROVALS_RANGE_NAME)
    rows   = result.get('values', [])
    for row in rows:
        if row and row[0] == discord_id:
            return {
                'discord_id':   row[0] if len(row) > 0 else '',
                'playhub_id':   row[1] if len(row) > 1 else '',
                'rph_username': row[2] if len(row) > 2 else '',
                'email':        row[3] if len(row) > 3 else '',
                'approved_at':  row[4] if len(row) > 4 else '',
                'events_count': row[5] if len(row) > 5 else '',
            }
    return None


def append_etb_approval(
    discord_id:   str,
    playhub_id:   str,
    rph_username: str,
    email:        str,
    approved_at:  str,
    events_count: int,
) -> None:
    """Append a new ETB approval row. Raises on sheet error."""
    _gs.append_values(
        BOT_DATABASE_SPREADSHEET_ID,
        ETB_APPROVALS_RANGE_NAME,
        'USER_ENTERED',
        [[discord_id, str(playhub_id), rph_username, email,
          approved_at, str(events_count)]],
    )


def get_current_display_names() -> dict:
    """
    Map {playhub_id: current RPH display name} from this season's sheets.

    Standings first (appended in event order, so later rows are more recent),
    then the Leaderboard, which wins on any disagreement. Used by
    /tidy-registry to carry renames into registry column A for players whose
    row has not otherwise been touched by ID.

    Current season only — deliberately no archive lookup, so this never depends
    on how older tabs happen to be named. A player who has not competed this
    season keeps their existing name until they next appear.
    """
    names: dict[str, str] = {}
    for rng, id_col, name_col in (
        (season.STANDINGS_RANGE_NAME,   8, 3),
        (season.LEADERBOARD_RANGE_NAME, 1, 2),
    ):
        try:
            rows = _gs.get_values(LEAGUE_SPREADSHEET_ID, rng).get('values', [])
        except Exception as e:
            print(f"  ⚠ get_current_display_names: {rng} unreadable: {e}")
            continue
        for row in rows:
            if len(row) <= max(id_col, name_col):
                continue
            pid  = str(row[id_col]).strip()
            name = str(row[name_col]).strip()
            if pid.isdigit() and name:
                names[pid] = name
    return names


def lookup_player_standings(rph_username: str = None,
                            playhub_id: str = None) -> dict:
    """
    Resolve a player against the current season's Standings sheet.
    (Column D = Playhub Name, column I = Playhub ID.)

    Identity is the Playhub ID. Display names change mid-season and are not
    guaranteed unique, so a name is only ever used to *find* an ID — never to
    count events. Counting by name splits a renamed player's record across two
    names (under-count) and merges two players who share one (over-count).

    Pass playhub_id when it is already known, e.g. from the Player Registry;
    the name is then ignored entirely. Otherwise the name resolves to the set
    of distinct IDs that have competed under it.

    Returns:
      count         events for the resolved ID, 0 if unresolved
      playhub_id    the resolved ID, or None when the name matched 0 or 2+ IDs
      display_name  that ID's most recent name in standings, or None
      candidate_ids every ID the name matched — more than one means ambiguous,
                    and the caller must refuse rather than guess
    """
    result = _gs.get_values(LEAGUE_SPREADSHEET_ID, season.STANDINGS_RANGE_NAME)
    rows   = result.get('values', [])

    candidate_ids = set()
    if playhub_id:
        candidate_ids.add(str(playhub_id))
    elif rph_username:
        name = rph_username.strip().lower()
        for row in rows:
            if len(row) > 8 and row[3].strip().lower() == name and str(row[8]).strip():
                candidate_ids.add(str(row[8]).strip())

    resolved = next(iter(candidate_ids)) if len(candidate_ids) == 1 else None

    count        = 0
    display_name = None
    if resolved:
        for row in rows:
            if len(row) > 8 and str(row[8]).strip() == resolved:
                count += 1
                if len(row) > 3 and row[3].strip():
                    display_name = row[3].strip()   # last wins — most recent name

    return {
        'count':         count,
        'playhub_id':    resolved,
        'display_name':  display_name,
        'candidate_ids': candidate_ids,
    }


def _is_already_exists(e) -> bool:
    """
    True if an HttpError from addSheet means the tab is already there.

    Matched on the message text. addSheet returns a plain 400 for several
    unrelated problems, and the response carries no machine-readable reason —
    it reads `A sheet with the name "X" already exists.` An earlier version of
    this check looked for an `ALREADY_EXISTS` token that the API never sends, so
    every guard re-raised instead of skipping. Because the Ban List always
    exists after the first season, that made season rollover fail every time.
    """
    return getattr(e, 'status_code', None) == 400 and 'already exists' in str(e).lower()


def create_season_sheets(new_season: str) -> list[str]:
    """
    Create the standard season tabs in the League sheet (left-to-right:
    Leaderboard, Results, Standings, Events) plus Set Champs in the Bot Database
    sheet, for new_season.

    Freshly-created tabs are seeded with their column headers. Results and
    Leaderboard also get the spill/per-row formulas operators rely on (Results
    cols A/B auto-spill, C–P are dragged down; Leaderboard spills from B2).
    Standings and Events get header rows only — the results pipeline fills them.

    Skips any tab that already exists (see _is_already_exists)
    and does not re-seed those tabs. Returns list of tab titles that were created.
    """
    from googleapiclient.errors import HttpError as _HttpError

    # Left-to-right tab order when opening the sheet: Leaderboard first.
    league_titles = [
        f"{new_season} Leaderboard",
        f"{new_season} Results",
        f"{new_season} Standings",
        f"{new_season} Events",
    ]
    created = []
    for idx, title in enumerate(league_titles):
        try:
            _gs.add_sheet(LEAGUE_SPREADSHEET_ID, title, index=idx)
            created.append(title)
        except _HttpError as e:
            if _is_already_exists(e):
                print(f"  Sheet '{title}' already exists — skipping")
            else:
                raise

    # Seed headers + formulas into freshly-created Results and Leaderboard tabs.
    #
    # Everything keys on the Playhub ID (Standings col I), never the display name.
    # Name-keyed grouping merged two players who shared a name — Sheets' FILTER and
    # COUNTIF are case-insensitive, so "HABIBI" and "Habibi" each collected both
    # players' events — and split one player across a mid-season rename.
    #
    # A (Player ID) and B (Players) are single formulas that auto-spill. The per-row
    # formulas (C, M, N, O, P) are filled to RESULTS_SEED_ROWS so the operator never
    # has to drag them; a short fill silently leaves the last player with no Points.
    leaderboard_title = f"{new_season} Leaderboard"
    results_title     = f"{new_season} Results"
    seed_ranges: list[dict] = []

    std = f"'{new_season} Standings'"
    # Standings columns these formulas read — keep in step with the header row
    # seeded below, and with STANDINGS_RANGE_NAME in season.py:
    #   A Date | C Rank | D Players | H Points | I Playhub User ID
    # (E/F/G are Win/Loss/Draw and are not read by any formula.)
    #
    # Standings rows sorted newest-first, as {id, name} — VLOOKUP's first hit is
    # then the player's most recent name. The sort key is date*100000 + row so a
    # same-day rename resolves to the later-appended row; Standings is not written
    # in strict date order, so the date alone is not enough.
    newest_first = (f"SORT({{{std}!I2:I,{std}!D2:D}},"
                    f"ARRAYFORMULA({std}!A2:A*100000+ROW({std}!A2:A)),FALSE)")

    if results_title in created:
        seed_ranges.extend([
            {
                "range":  f"{results_title}!A1",
                "values": [[
                    "Player ID", "Players",
                    "1st", "2nd", "3rd", "4th", "5th", "6th", "7th", "8th", "9th", "10th",
                    "Points", "Events Attended",
                    "Last Event of top 10 results", "Report order of last counted event",
                ]],
            },
            {
                # Distinct Playhub IDs, ordered by their latest display name so the
                # sheet reads alphabetically. B is a lookup, so it follows A's order.
                "range":  f"{results_title}!A2",
                "values": [[
                    f"=LET(ids,SORT(UNIQUE(FILTER({std}!I2:I,LEN({std}!I2:I)))),"
                    f"tbl,{newest_first},"
                    f'SORT(ids,ARRAYFORMULA(IFERROR(VLOOKUP(ids,tbl,2,FALSE),"")),TRUE))'
                ]],
            },
            {
                "range":  f"{results_title}!B2",
                "values": [[
                    f"=ARRAYFORMULA(IF(LEN(A2:A),"
                    f"IFERROR(VLOOKUP(A2:A,{newest_first},2,FALSE),),))"
                ]],
            },
        ])
        # Per-row formulas. C spills across C:L (TRANSPOSE of up to 10 scores).
        # SORTN's sort_column must be 1 here — it indexes the *filtered* array,
        # not the source sheet. Pointing it past the array's width silently
        # disables the sort, which turned "best 10 results" into "first 10".
        for r in range(2, RESULTS_SEED_ROWS + 1):
            seed_ranges.extend([
                {
                    "range":  f"{results_title}!C{r}",
                    "values": [[
                        f"=IFERROR(TRANSPOSE(SORTN(FILTER({std}!H$2:H,"
                        f'{std}!I$2:I=$A{r}),10,0,1,FALSE)),"")'
                    ]],
                },
                {"range": f"{results_title}!M{r}",
                 "values": [[f'=IF($A{r}="","",SUM(C{r}:L{r}))']]},
                {"range": f"{results_title}!N{r}",
                 "values": [[f'=IF($A{r}="","",COUNTIF({std}!I$2:I,$A{r}))']]},
                {
                    # Tiebreakers, consumed by the Leaderboard sort. O is the date of
                    # the last of the 10 counted events; ties on score keep the earlier
                    # event, so a player who reached their total sooner wins the tie.
                    "range":  f"{results_title}!O{r}",
                    "values": [[
                        f'=IF($A{r}="","",IFERROR(MAX(INDEX(SORTN(FILTER('
                        f"{{{std}!H$2:H,{std}!A$2:A}},{std}!I$2:I=$A{r}),"
                        f'10,0,1,FALSE,2,TRUE),0,2)),""))'
                    ]],
                },
                {
                    # Standings row of that event — the published tiebreakers 2–4 in
                    # one key. Events are appended in the order they're reported, and
                    # each event's rows in RPH's rank order (points, then OMW), so a
                    # lower row means "store reported first" across stores and "finished
                    # higher" within one. MAX: of two events on the same day, the score
                    # was reached at the later one. Rank alone (the old key) let a 1st at
                    # a later-reported store beat the rules, and fell back to name order.
                    "range":  f"{results_title}!P{r}",
                    "values": [[
                        f'=IF($O{r}="","",LET(x,FILTER(ROW({std}!A$2:A),'
                        f"{std}!I$2:I=$A{r},{std}!A$2:A=$O{r}),"
                        f'IF(COUNT(x)=0,"",MAX(x))))'
                    ]],
                },
            ])

    if leaderboard_title in created:
        # Row 1 is a header row and the spill is anchored at B2, so /sync-roles
        # reads data from row 2 (range A2:E).
        # Layout: A=Rank, B=Player ID, C=Name, D=Points, E=Events Attended.
        seed_ranges.append({
            "range":  f"{leaderboard_title}!A1",
            "values": [["Rank", "Player ID", "Name", "Points", "Events Attended"]],
        })
        # Rank = sequential leaderboard position (1..N), auto-sized to the spill.
        # Keyed on Name (col C), which is always present — Player ID (col B) can be
        # blank if a lookup missed, which would break the numbering.
        seed_ranges.append({
            "range":  f"{leaderboard_title}!A2",
            "values": [["=ARRAYFORMULA(IF(LEN(C2:C),SEQUENCE(ROWS(C2:C)),\"\"))"]],
        })
        # Ban-filter by Player ID (Results col A vs Ban List col A) — RPH IDs are
        # stable, display names aren't. Sort by Points (col 13) with Last-Event/Report-order
        # tiebreakers (15, 16), keep ID/Name/Points/Events (cols 1,2,13,14).
        seed_ranges.append({
            "range":  f"{leaderboard_title}!B2",
            "values": [[
                f"=FILTER(SORT(FILTER('{new_season} Results'!A2:P,"
                f"(LEN('{new_season} Results'!B2:B)>0) * "
                f"ISERROR(MATCH('{new_season} Results'!A2:A, 'Ban List'!A2:A,0))),"
                f"13,FALSE,15,True,16,True),"
                f"{{1,1,0,0,0,0,0,0,0,0,0,0,1,1,0,0}})"
            ]],
        })

    # Standings and Events are written by the results pipeline; seed only their
    # column headers (row 1). Standings data starts at row 3 (A3:I), Events at
    # row 2 (A2:G) — see season.py range names.
    #
    # Win/Loss/Draw are three integer columns rather than one "W-L-D" string:
    # USER_ENTERED parses values as if typed, so "2-1-0" became the date serial
    # 36527 and the record was lost. Integers cannot be coerced that way.
    standings_title = f"{new_season} Standings"
    events_title    = f"{new_season} Events"
    if standings_title in created:
        seed_ranges.append({
            "range":  f"{standings_title}!A1",
            "values": [["Date", "Store", "Rank", "Players",
                        "Win", "Loss", "Draw", "Points", "Playhub User ID"]],
        })
    if events_title in created:
        seed_ranges.append({
            "range":  f"{events_title}!A1",
            "values": [["RPH Link", "Discord Thread ID", "Notes", "Date", "Store", "Format", "# Players"]],
        })

    # Ensure the persistent (non-season) Ban List tab exists — the Leaderboard
    # formula references it, so a missing tab would #REF the whole leaderboard.
    # Banned players are matched by Playhub ID (col A). Created empty if absent;
    # left untouched (content preserved) if it already exists.
    try:
        _gs.add_sheet(LEAGUE_SPREADSHEET_ID, "Ban List")
        seed_ranges.append({
            "range":  "Ban List!A1",
            "values": [["Playhub ID", "Player Name (reference)"]],
        })
    except _HttpError as e:
        if _is_already_exists(e):
            print("  Sheet 'Ban List' already exists — skipping")
        else:
            raise

    if seed_ranges:
        _gs.batch_update_values(LEAGUE_SPREADSHEET_ID, seed_ranges)

    # Results column O holds a date produced by MAX() over Standings dates, which
    # comes back as a bare serial — format it so the tab stays readable.
    if results_title in created:
        _gs.set_column_date_format(LEAGUE_SPREADSHEET_ID, results_title,
                                   column_index=14, num_rows=RESULTS_SEED_ROWS)

    set_champs_title = f"{new_season} Set Champs"
    try:
        _gs.add_sheet(BOT_DATABASE_SPREADSHEET_ID, set_champs_title)
        created.append(set_champs_title)
        # The daily refresh writes from A2 and never touches row 1, so the header
        # is seeded once here or the tab never gets one (S13's didn't).
        _gs.update_values(BOT_DATABASE_SPREADSHEET_ID, f"{set_champs_title}!A1",
                          "USER_ENTERED", [_EVENT_DIGEST_HEADER])
    except _HttpError as e:
        if _is_already_exists(e):
            print(f"  Sheet '{set_champs_title}' already exists — skipping")
        else:
            raise

    return created


def _archive_span(range_name: str) -> str:
    """
    Turn a season data range into the equivalent archive range, starting at row 1
    so the header is copied too.

      'S13 Results!A2:P'    -> 'A1:P'
      'S13 Standings!A3:G'  -> 'A1:G'

    Archiving previously hardcoded its own column letters, which drifted when
    columns were added: Leaderboard was copied A1:D after it grew an "Events
    Attended" column at E, and Results A1:O after it grew a column at P. Both
    were silently dropped. Deriving the span from the live range keeps them
    in step.
    """
    last_col = range_name.split('!', 1)[1].split(':')[1]
    return f"A1:{last_col}"


def archive_season_data(season_name: str) -> list[str]:
    """
    Copy all four season tabs from the League spreadsheet into the Archive spreadsheet.

    Reads A1:end from each League tab to capture headers + data, creates matching
    tabs in the Archive spreadsheet (skips if already existing), then writes the data.

    Returns a list of tab titles that were written.
    """
    from googleapiclient.errors import HttpError as _HttpError

    # Column spans are derived from the live season ranges rather than hardcoded,
    # so adding a column to a tab can't silently stop it being archived. Only the
    # column span is borrowed — the tab name comes from season_name, which may be
    # an older season than the one currently loaded.
    league_tabs = [
        (f"{season_name} Standings",   _archive_span(season.STANDINGS_RANGE_NAME)),
        (f"{season_name} Events",      _archive_span(season.EVENTS_RANGE_NAME)),
        (f"{season_name} Leaderboard", _archive_span(season.LEADERBOARD_RANGE_NAME)),
        (f"{season_name} Results",     _archive_span(season.RESULTS_RANGE_NAME)),
    ]
    # Who was invited and how they answered (#3). Optional: a season whose invites
    # went out by Google Form has no such tab. Its RSVP tab (names, pronouns,
    # emails) stays in the private Bot Database sheet and is never copied here.
    optional_tabs = {f"{season_name} Invitational"}
    league_tabs.append((f"{season_name} Invitational", "A1:L"))
    db_tabs = [
        (f"{season_name} Set Champs", _archive_span(season.SET_CHAMPS_EVENTS_RANGE_NAME)),
        # Same nine columns as Set Champs (_EVENT_DIGEST_HEADER). Optional: seasons
        # before S14 have no such tab, as the prerelease digest wrote no sheet then.
        (prerelease_sheet_name(season_name), _archive_span(season.SET_CHAMPS_EVENTS_RANGE_NAME)),
    ]
    optional_tabs.add(prerelease_sheet_name(season_name))

    archived = []
    for title, col_range in league_tabs:
        read_range = f"{title}!{col_range}"
        print(f"  → Reading {read_range} from League sheet...")
        try:
            result = _gs.get_values(LEAGUE_SPREADSHEET_ID, f"'{title}'!{col_range}")
        except _HttpError as e:
            if title in optional_tabs and _is_missing_sheet(e):
                print(f"  · {title} doesn't exist — skipping")
                continue
            raise
        rows   = result.get('values', [])

        if not rows:
            print(f"  ⚠ {title} is empty — skipping")
            continue

        try:
            _gs.add_sheet(ARCHIVE_SPREADSHEET_ID, title)
        except _HttpError as e:
            if _is_already_exists(e):
                print(f"  Archive tab '{title}' already exists — overwriting data")
            else:
                raise

        write_range = f"'{title}'!A1"
        # RAW for the invitational tab: USER_ENTERED rounds an 18-digit Discord ID
        # to a float and turns its ISO timestamps into dates
        mode = "RAW" if title in optional_tabs else "USER_ENTERED"
        _gs.update_values(ARCHIVE_SPREADSHEET_ID, write_range, mode, rows)
        print(f"  ✓ Archived '{title}' ({len(rows)} rows)")
        archived.append(title)

    for title, col_range in db_tabs:
        read_range = f"{title}!{col_range}"
        print(f"  → Reading {read_range} from Bot Database sheet...")
        try:
            result = _gs.get_values(BOT_DATABASE_SPREADSHEET_ID, read_range)
        except _HttpError as e:
            if title in optional_tabs and _is_missing_sheet(e):
                print(f"  · {title} doesn't exist — skipping")
                continue
            raise
        rows   = result.get('values', [])

        if not rows:
            print(f"  ⚠ {title} is empty — skipping")
            continue

        try:
            _gs.add_sheet(ARCHIVE_SPREADSHEET_ID, title)
        except _HttpError as e:
            if _is_already_exists(e):
                print(f"  Archive tab '{title}' already exists — overwriting data")
            else:
                raise

        write_range = f"{title}!A1"
        _gs.update_values(ARCHIVE_SPREADSHEET_ID, write_range, "USER_ENTERED", rows)
        print(f"  ✓ Archived '{title}' ({len(rows)} rows)")
        archived.append(title)

    return archived


# ── Public API ────────────────────────────────────────────────────────────────

def analyse_stores(reference_date: date = None) -> dict:
    """
    Run a fresh classification against the last WHERE_TO_PLAY_WINDOW_WEEKS
    weeks of RPH data, save the result to Google Sheets, and return it.

    Called every Sunday by the where_to_play_weekly task in bot.py.

    Args:
        reference_date: Evaluate streaks as of this date. Defaults to today.

    Returns:
        {'regular': [...], 'semi_regular': [...]}
    """
    if reference_date is None:
        reference_date = date.today()

    # Always evaluate streaks as of the last completed week so that
    # the current in-progress week is never counted against a streak.
    # Floor to the Monday of the current week; if today IS that Monday,
    # step back one more week since the current week hasn't completed.
    ref_week = _get_week_start(reference_date)
    if reference_date == ref_week:
        # Today is Monday — current week just started, use previous week
        reference_date = ref_week - timedelta(weeks=1)
    else:
        # Mid-week or Sunday — current week is in progress, use its Monday as ref
        reference_date = ref_week

    events         = _fetch_recent_events(reference_date)
    event_map      = _build_event_type_map(events)
    raw_analysis   = _classify_event_types(event_map, reference_date)

    save_debug_sheet(event_map, raw_analysis, reference_date)  # raw — before overrides

    overrides = _load_overrides()
    analysis  = _apply_overrides(raw_analysis, overrides, event_map)

    save_store_analysis(analysis)  # final — after overrides
    print(f"  ✓ {len(analysis['regular'])} regular, {len(analysis['semi_regular'])} semi-regular event type(s)")
    return analysis


def get_expected_stores_for_date(target_date: date, store_analysis: dict = None) -> list:
    """
    Return Regular event types expected to run on target_date based on their day.

    Loads from the Google Sheet if store_analysis is not provided.
    Falls back to a fresh RPH analysis if the sheet is empty.

    Args:
        target_date:    The date to check (typically today).
        store_analysis: Pre-loaded result of analyse_stores() or load_store_analysis().

    Returns:
        List of Regular event type dicts whose day matches target_date's weekday name.
    """
    if store_analysis is None:
        store_analysis = load_store_analysis()
    if store_analysis is None:
        print(f"  ⚠ No store classifications found — running fresh analysis")
        store_analysis = analyse_stores(reference_date=target_date)

    target_day_name = _DAY_NAMES[target_date.weekday()]
    expected = [
        e for e in store_analysis['regular']
        if e['day'] == target_day_name
    ]

    print(f"  ✓ {len(expected)} event type(s) expected on {target_day_name} ({target_date})")
    return expected


# ── Set Championships ─────────────────────────────────────────────────────────

_RPH_EVENT_BASE_URL     = "https://tcg.ravensburgerplay.com/events/"
# Set Champs are identified by two independent signals, matched as a union. Neither
# alone is complete:
#
#   - Phase text: the phase_name/phase_description RPH copies onto the event from the
#     event configuration template it was built from ("Participate in the preliminary
#     rounds for the Disney Lorcana Set Championships..."). Set-agnostic — it names no
#     set — and it is stored on the event, so it keeps resolving for past sets.
#     Misses stores that build a genuine Set Championship on a generic template, which
#     is common enough to matter: three S10 events and J&B's event 778116 all ran on
#     "Weekly Play (Constructed)". Only the name catches those.
#
#   - Event name: store-authored, so it drifts. Misses stores that mistitle a properly
#     templated event — one S13 store called theirs "Attack Of the Vine Store
#     Championship". Caught by the phase text instead.
#
# Never narrow the name match to the Set Champs window. A previous set's championships
# can run early in a new league season, well outside it: event 778116 is a real Set
# Championship on 2026-07-18, seven weeks before the S13 window opened on 09-04. It is
# on a generic template with no phase text, so the name is the only thing that rejects
# it — date-scoping that arm would let previous-set championships into league results.
#
# Do NOT resolve the event's *category* (the template's display name) through RPH's
# event-configuration-templates endpoint. That was tried and it does not hold: RPH
# dropped the "Attack of the Vine! Set Championship" template from the list two days
# into the S13 set champs window, while the window was still running, so the lookup
# silently returned nothing for every event. The phase text carries the same
# information without the lookup, and does not disappear.
#
# The keyword stays the loose "Set Champ": template wording drifts between
# "Set Championship" and "Set Champs", and the set name must never be part of the match.
_SET_CHAMPS_KEYWORD = "Set Champ"


def _set_champs_phase_text(event: dict) -> str:
    """Phase names and descriptions, which RPH copies onto the event from its template."""
    return ' '.join(
        f"{p.get('phase_name') or ''} {p.get('phase_description') or ''}"
        for p in (event.get('tournament_phases') or [])
    )


def is_set_champs_event(event: dict) -> bool:
    """True if the event's phase text *or* its store-authored name names a Set Championship."""
    keyword = _SET_CHAMPS_KEYWORD.lower()
    return (keyword in _set_champs_phase_text(event).lower()
            or keyword in (event.get('name') or '').lower())


def refresh_set_champs() -> tuple[int, list]:
    """
    Fetch Set Championship events from RPH and write them to the Set Champs sheet.

    Pulls all events in the SET_CHAMPS date window (including upcoming and
    in-progress), filters to Set Championships via is_set_champs_event(), and
    overwrites the sheet with the latest data.

    Called daily by event_digests_daily in bot.py. The window is the *current*
    season's, via season.set_champs_window(), because the sheet written here is
    named for CURRENT_SEASON.

    Returns the number of rows written.
    """
    override_params = {
        'display_status':   None,
        'display_statuses': ['past', 'inProgress', 'upcoming'],
    }

    window = season.set_champs_window()
    if not window:
        raise RuntimeError(f"{season.CURRENT_SEASON} has no Set Champs dates — "
                           f"fill them in on the Seasons tab.")
    start_dt, end_dt = window
    print(f"  → Fetching Set Championship events ({start_dt} → {end_dt})...")
    events = _rph_api.get_events(
        start_date_after=start_dt,
        start_date_before=end_dt,
        extra_params=override_params,
        require_started=False,
    )

    filtered  = [e for e in events if is_set_champs_event(e)]
    keyword   = _SET_CHAMPS_KEYWORD.lower()
    name_only = sum(1 for e in filtered
                    if keyword not in _set_champs_phase_text(e).lower())
    print(f"  ✓ {len(filtered)} set champs event(s) found (of {len(events)} total in window)")
    if name_only:
        print(f"    ⚠ {name_only} matched on the store's event name only — no Set Champs phase text")

    rows = _event_digest_rows(filtered)

    # Clear first: update_values only overwrites as many rows as it is given, so a
    # refresh with fewer events (a cancellation) would leave the old tail behind.
    _gs.clear_values(BOT_DATABASE_SPREADSHEET_ID, season.SET_CHAMPS_EVENTS_RANGE_NAME)
    _gs.update_values(BOT_DATABASE_SPREADSHEET_ID, season.SET_CHAMPS_EVENTS_RANGE_NAME, "USER_ENTERED", rows)
    print(f"  ✓ Set Champs sheet updated ({len(rows)} row(s))")
    return len(rows), rows


# Header for the Set Champs sheet's row 1; the rows below it come from _event_digest_rows.
_EVENT_DIGEST_HEADER = ["Date", "Time (Toronto)", "Store ID", "Store Name", "City",
                        "Player Cap", "Format", "Event Name", "RPH Link"]


def _event_digest_rows(events: list, with_region: bool = False) -> list:
    """
    Rows for a per-day event digest, sorted by date then time:
    Date | Time (Toronto) | Store ID | Store Name | City | Player Cap | Format | Event Name | RPH Link

    with_region: append the province/state to the city ("Laval, QC"). Column count is
        unchanged either way, because the Set Champs sheet writes these rows to a
        fixed A2:I range. Only the CCQ digest needs it — everything else is one metro.
    """
    rows = []
    for e in events:
        dt_utc     = datetime.fromisoformat(e['start_datetime'].replace('Z', '+00:00'))
        dt_toronto = dt_utc.astimezone(_TZ_TORONTO)
        address    = e['store'].get('full_address', '')
        city       = _parse_city(address)
        region     = _parse_region(address) if with_region else ''
        rows.append([
            dt_toronto.strftime('%Y-%m-%d'),
            dt_toronto.strftime('%I:%M %p').lstrip('0'),
            e['store']['id'],
            e['store']['name'],
            f"{city}, {region}" if city and region else (city or region),
            e.get('capacity', ''),
            e['gameplay_format']['name'],
            e.get('name', ''),
            _RPH_EVENT_BASE_URL + str(e['id']),
        ])
    # Sort on a real time, not the "%I:%M %p" string, which puts 10 AM before 9 AM
    rows.sort(key=lambda r: (r[0], datetime.strptime(r[1], '%I:%M %p').time()))
    return rows


# ── Prereleases ───────────────────────────────────────────────────────────────

# Prereleases are matched on the store-authored event name alone. Unlike Set Champs,
# the prerelease template copies no phase text onto the event (Hyperia City events
# carry a bare "Phase 1"), so the name is the only set-agnostic signal. The template
# UUID is different every set, and stores also build prereleases on the generic
# "Weekly Play (Sealed)" template (Face to Face, Hyperia City), so it is no use either.
#
# Stores write both "Prerelease" and "Pre-Release", so hyphens and spaces are dropped
# before matching.
#
# The fetch drops the league's format filter: prereleases are Sealed or Pack Rush,
# neither of which the league's Constructed + Draft filter lets through. Prereleases
# never score for the league — results.py rejects those formats on its own.
_PRERELEASE_KEYWORD = "prerelease"


def is_prerelease_event(event: dict) -> bool:
    """True if the store-authored event name names a prerelease."""
    name = (event.get('name') or '').lower().replace('-', '').replace(' ', '')
    return _PRERELEASE_KEYWORD in name


def prerelease_sheet_name(season_id: str) -> str:
    """The Bot Database tab holding a season's prerelease events."""
    return f"{season_id} Prerelease"


def _write_prerelease_sheet(season_id: str, rows: list) -> None:
    """
    Overwrite '<season> Prerelease' in the Bot Database with the header and rows.

    The tab is created here on first write, not by create_season_sheets: a prerelease
    is listed weeks before its season is rolled over to, so at that point none of the
    incoming season's tabs exist. The header is rewritten every time for the same
    reason the Set Champs one is seeded — a tab made by hand has none.
    """
    from googleapiclient.errors import HttpError as _HttpError

    title = prerelease_sheet_name(season_id)
    try:
        _gs.add_sheet(BOT_DATABASE_SPREADSHEET_ID, title)
    except _HttpError as e:
        if not _is_already_exists(e):
            raise
    # Clear first: update_values only overwrites as many rows as it is given, so a
    # refresh with fewer events (a cancellation) would leave the old tail behind.
    _gs.clear_values(BOT_DATABASE_SPREADSHEET_ID, f"'{title}'!A1:I")
    _gs.update_values(BOT_DATABASE_SPREADSHEET_ID, f"'{title}'!A1", "USER_ENTERED",
                      [_EVENT_DIGEST_HEADER] + rows)
    print(f"  ✓ {title} sheet updated ({len(rows)} row(s))")


def fetch_prereleases(season_id: str | None = None, write: bool = True) -> tuple[int, list]:
    """
    Fetch prerelease events for the open prerelease window, including upcoming and
    in-progress, as digest rows (see _event_digest_rows), and write them to that
    season's '<season> Prerelease' tab in the Bot Database.

    The window comes from season.prerelease_window() — the calendar row whose
    prerelease has not ended, which is normally the *incoming* season, not the one
    being scored. Called daily by event_digests_daily in bot.py.

    season_id: fetch that season's prerelease instead, even if it has ended. For
        backfilling a tab (scripts/rph_get_prerelease_events.py); the digest passes none.
    write: False to fetch without touching the sheet.

    The sheet is a record and nothing reads it back, so a failed write is logged and
    the rows are still returned — the Discord digest must not go stale over it.
    """
    window = season.prerelease_window(season_id=season_id)
    if not window:
        if season_id:
            raise RuntimeError(f"{season_id} has no prerelease dates — "
                               f"fill them in on the Seasons tab.")
        raise RuntimeError("No prerelease window is open — check the Seasons tab "
                           "(prerelease start/end for the incoming season).")
    start_dt, end_dt, set_name, season_id = window
    print(f"  → Fetching prerelease events for {season_id} "
          f"{set_name or '(no set name)'} ({start_dt} → {end_dt})...")
    events = _rph_api.get_events(
        start_date_after=start_dt,
        start_date_before=end_dt,
        extra_params={
            'display_status':      None,
            'display_statuses':    ['past', 'inProgress', 'upcoming'],
            'gameplay_format_ids': None,
        },
        require_started=False,
    )
    filtered = [e for e in events if is_prerelease_event(e)]
    print(f"  ✓ {len(filtered)} prerelease event(s) found (of {len(events)} total in window)")
    rows = _event_digest_rows(filtered)
    if write:
        try:
            _write_prerelease_sheet(season_id, rows)
        except Exception as e:
            print(f"  ⚠ Could not write {prerelease_sheet_name(season_id)}: {e} "
                  f"— digest rows returned anyway")
    return len(rows), rows

# ── CCQs ──────────────────────────────────────────────────────────────────────

# CCQs (Challenge Championship Qualifiers) are matched on two independent signals,
# union'd — the same shape as Set Champs, for different reasons, and without the arm
# that carries Set Champs detection:
#
#   - Phase text is EMPTY on CCQ events. Event 986442 ("Topdeck Hero Laval CCQ")
#     carries a bare "Phase 1"/"Phase 2" with no descriptions, so the arm
#     _set_champs_phase_text() relies on simply is not there. The template UUID has
#     to do that job instead.
#
#   - The event_configuration_template UUID, compared against a pinned literal. It
#     is deliberately NOT resolved to a template *name* through RPH's
#     event-configuration-templates endpoint: that lookup was added in 1510c31 and
#     removed in 39ef4f0, because RPH dropped the "Attack of the Vine! Set
#     Championship" template from that endpoint two days into the S13 Set Champs
#     window and the lookup silently returned nothing for every event. A name also
#     buys nothing here — "CCQ" carries no set name, so there is no pattern to match,
#     only identity, which the raw UUID settles with no extra request and no endpoint
#     that can vanish. It is a tuple so a rotated UUID is *added*: already-listed
#     events keep matching.
#
#     Because the template name carries no set, this UUID has a fair chance of
#     outliving the set — unlike the Set Champs templates, which are new every time.
#     If RPH does rotate it, nothing errors: the arm just stops contributing and the
#     digest degrades to name-only, losing any CCQ whose store did not title it "CCQ".
#     fetch_ccqs logs the per-arm counts so a zero is visible.
#
#   - The store-authored event name, with a left word boundary rather than a bare
#     substring. "ccq" is a three-letter token, far more collision-prone than
#     "prerelease" or "Set Champ", and this digest scans 373 miles across two
#     countries with no season window to bound a false positive.
_CCQ_TEMPLATE_IDS = ("bfb07b77-db0c-4a4f-adbe-f05e0ddf8a7a",)
_CCQ_NAME_RE      = re.compile(r'(?<![a-z])ccq', re.IGNORECASE)

# 600km. The league's own fetch stays at the num_miles=250 default in
# util/rph_api_utils.py: that default defines the store universe behind store
# classification, #where-to-play and results eligibility, so widening it there would
# silently pull Quebec and US stores into all three. Override per fetch, never there.
_CCQ_RADIUS_MILES = 373

# Six months ahead. CCQs have no season window — they are rare, scheduled far out
# (the first one found was five months away) and worth travelling to. A fixed day
# count keeps the fetch's cost predictable, and requirements.txt has no dateutil.
_CCQ_LOOKAHEAD_DAYS = 183


def is_ccq_event(event: dict) -> bool:
    """True if the event is built on the CCQ template, or its name says CCQ."""
    return (event.get('event_configuration_template') in _CCQ_TEMPLATE_IDS
            or bool(_CCQ_NAME_RE.search(event.get('name') or '')))


def _iter_upcoming_nearby(today: date, label: str):
    """
    Yield every upcoming or in-progress event within _CCQ_RADIUS_MILES over the next
    _CCQ_LOOKAHEAD_DAYS, in both countries. The wide, seasonless walk behind the CCQ
    and local-qualifier digests; each filters it with its own matcher.

    Streamed, not collected: this is the widest fetch the bot runs, with hundreds of
    pages' worth of events across two countries, and only the handful a digest
    matches is worth keeping in memory. The two digests run a minute apart, so the
    walk happens twice a day rather than holding one pass's events for both.
    """
    start_dt = season.rph_day_start(today.isoformat())
    end_dt   = season.rph_day_end((today + timedelta(days=_CCQ_LOOKAHEAD_DAYS)).isoformat())
    print(f"  → Fetching {label} ({today} → +{_CCQ_LOOKAHEAD_DAYS}d, {_CCQ_RADIUS_MILES} miles)...")
    yield from _rph_api.iter_events(
        start_date_after=start_dt,
        start_date_before=end_dt,
        extra_params={
            'display_status':   None,
            # Upcoming only. A past event is nobody's travel plan, and it keeps this
            # wide fetch to roughly a quarter of the events in the window.
            'display_statuses': ['upcoming', 'inProgress'],
            'num_miles':        _CCQ_RADIUS_MILES,
            # gameplay_format_ids is deliberately left at the league default
            # (Core + Infinity Constructed). Measured 2026-09-28 over this window:
            # 2,728 events / ~55 pages with the filter against 3,373 / ~68 without,
            # and every known CCQ and local qualifier is Constructed, so the filter
            # costs nothing today. It would hide one run in any other format —
            # re-check with KEEP_FORMAT_FILTER=False in scripts/rph_get_ccq_events.py
            # if one is ever reported missing.
        },
        require_started=False,
        countries=None,   # cross-border: Buffalo, Detroit and Syracuse are all inside 600km
    )


def fetch_ccqs(today: date | None = None) -> tuple[int, list]:
    """
    Fetch upcoming CCQs within _CCQ_RADIUS_MILES over the next _CCQ_LOOKAHEAD_DAYS,
    as digest rows (see _event_digest_rows). Nothing is written to a sheet.

    No season is involved: the window is a rolling lookahead from today. Called daily
    by event_digests_daily in bot.py.
    """
    today = today or datetime.now(_TZ_TORONTO).date()
    matched, scanned, by_template, by_name = [], 0, 0, 0
    for event in _iter_upcoming_nearby(today, "CCQs"):
        scanned += 1
        if not is_ccq_event(event):
            continue
        matched.append(event)
        if event.get('event_configuration_template') in _CCQ_TEMPLATE_IDS:
            by_template += 1
        else:
            by_name += 1

    print(f"  ✓ {len(matched)} CCQ event(s) found (of {scanned} scanned in window)")
    if matched and not by_template:
        print(f"    ⚠ none matched the CCQ template UUID — RPH may have rotated it; "
              f"check scripts/rph_get_ccq_events.py")
    if by_name:
        print(f"    ⚠ {by_name} matched on the store's event name only — no CCQ template")

    rows = _event_digest_rows(matched, with_region=True)
    return len(rows), rows


# ── Local qualifiers ──────────────────────────────────────────────────────────

# "Local Qualifier" / "LQ" is store wording, not an RPH category: every one found so
# far (Hyperia City, Dec 2026, all 51 of them at US stores) is a Set Championship on
# the Set Championship template, and only ~10 of the 51 say LQ in the name. This
# digest deliberately posts only those ~10. Matching the Set Champs signals too
# would turn it into a 600km Set Champs list, which is not what it is for, and
# #gta-set-championships already covers the league's own.
#
# Name only, on purpose. "LQ" must stand as a word (a bare substring would match
# inside other tokens across two countries with no season window to bound it), and
# "local" alone is never enough: "Locals Night" and store names like "The Local
# Game Store" are common. Same seasonless, 600km, both-countries fetch as CCQs, so
# an event that also meets the GTA Set Champs rules is posted in both channels —
# accepted, by design.
_LQ_NAME_RE = re.compile(r'\blq\b|\blocal[\s-]*qualifier', re.IGNORECASE)


def is_local_qualifier_event(event: dict) -> bool:
    """True if the store-authored event name says LQ or Local Qualifier."""
    return bool(_LQ_NAME_RE.search(event.get('name') or ''))


def fetch_local_qualifiers(today: date | None = None) -> tuple[int, list]:
    """
    Fetch upcoming local qualifiers (by name; see _LQ_NAME_RE) within
    _CCQ_RADIUS_MILES over the next _CCQ_LOOKAHEAD_DAYS, as digest rows. Nothing is
    written to a sheet. No season involved. Called daily by event_digests_daily.
    """
    today = today or datetime.now(_TZ_TORONTO).date()
    matched, scanned = [], 0
    for event in _iter_upcoming_nearby(today, "local qualifiers"):
        scanned += 1
        if is_local_qualifier_event(event):
            matched.append(event)

    print(f"  ✓ {len(matched)} local qualifier event(s) found (of {scanned} scanned in window)")
    rows = _event_digest_rows(matched, with_region=True)
    return len(rows), rows
