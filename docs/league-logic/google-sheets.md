# Google Sheets

## Spreadsheets

| Spreadsheet | Purpose |
|------------|---------|
| League Sheet | Standings, events, leaderboard, and Set Champs — one set of tabs per season |
| Bot Database Sheet | Store classifications, debug data, overrides, bot state, player registry, **season calendar** |
| Archive Sheet | Historical seasons (read-only after the season-close checklist archives a season) |

---

## League Sheet Tabs (per season)

Created by the season-close checklist's rollover. `Standings` and `Events` are written by the results pipeline;
`Results` and `Leaderboard` are formula-driven (seeded once, then dragged down by the operator).

| Tab | Columns | Notes |
|-----|---------|-------|
| `S## Standings` | date, store, rank, display_name, record, match_points, playhub_id | A–G; one row per player per event |
| `S## Results` | **Player ID**, Players, 1st…10th, Points, Events Attended, Last Event…, Report order… | A–P; Player ID (col A) `VLOOKUP`ed from Standings (display_name → playhub_id), mirroring the name spill in col B |
| `S## Leaderboard` | Rank, **Player ID**, Name, Points, Events Attended | A–E; row 1 = header, A auto-sequences (1..N) off the spill, B–E spill from a mask formula at `B2` |

> Recording Rare/Uncommon (season-close checklist) reads the Leaderboard by column position (`A2:E`) and matches players to the
> registry by **Player ID** (col B), falling back to Name only when the ID is blank — because RPH
> display names change over time but the Discord↔Playhub ID link is permanent.

**`S## Invitational`** — one season's Invitational invites, one row per invited Playhub ID:
`A Rank | B Playhub ID | C Name | D Discord ID | E Status | F Deadline | G Defers | H Responded |
I Invited | J Reminded | K Note | L Access removed`. Created by **Send invites** on the season-close
checklist; replacements are new rows below. Written row by row with `RAW`, so timestamps (ISO UTC)
and IDs stay text. Staff may hand-edit it, and the bot re-reads it on every click and every
watch pass. It is a tab of its own rather than columns on the Leaderboard, because the Leaderboard
re-sorts and typed cells beside it drift onto the wrong rows.

**`Ban List`** — a persistent (non-season) tab in the League sheet. Banned players are listed by
**Playhub ID in column A** (col B is a free-text name for reference). The Leaderboard formula
excludes any Results row whose Player ID matches `Ban List!A2:A`. Rollover recreates the
tab (empty) if it's ever missing, since a broken reference would `#REF!` the whole Leaderboard.

---

## Bot Database Sheet Tabs

| Tab | Columns | Written by |
|-----|---------|------------|
| `Store Classifications` | store_id, store_name, city, status, day, time, format, override | `analyse_stores()` every Sunday + `/wheretoplay` — post-override |
| `Store Debug` | store_id, store_name, city, full_address, day, floored_time, format, status, streak, week of \<date\> ×4, event_ids | `analyse_stores()` every run — pre-override, raw RPH data |
| `Overrides` | store_id, store_name, day, time, format, override_status, override_day, override_time, reason | Manual — never touched by bot |
| `Bot State` | key, value | Bot — see below |
| `Player Registry` | See [roles.md](roles.md) | Bot — player linking + role audit |
| `S## Set Champs` | Date, Time (Toronto), Store ID, Store Name, City, Player Cap, Format, Event Name, RPH Link | `refresh_set_champs()` daily — overwritten each run. Created at rollover. A record only: nothing reads it back. Archived at season close |
| `S## Prerelease` | Same nine columns | `fetch_prereleases()` daily while that season's prerelease window is open — overwritten each run, header included. Created on first write, because the incoming season's tabs don't exist yet when its prerelease is listed. A record only. Archived at season close when it exists. Backfill a closed window with `scripts/rph_get_prerelease_events.py S## --write` |
| `S## Invitational RSVP` | Rank, Status, Playhub ID, Playhub name, Name, Pronouns, Playhub email, Signed up for ETB discount, Updated | Bot — the Invitational RSVP form and `/invite-set` (#10). Accepted invitees first in rank order, for copying out; anyone who gave details and then withdrew below. Holds personal details, so it is here and never in the League or Archive sheet. Kept after the season, not deleted |

---

## Seasons Tab (Bot Database Sheet)

The league calendar: one row per set's cycle. **Hand-maintained — the bot only ever reads it.**
Data starts at `A2` (`Seasons!A2:J`).

| Col | Header | Example | Notes |
|-----|--------|---------|-------|
| A | Season | `S14` | Must match `^S\d+$`; the identity key |
| B | Set Name | `Hyperia City` | Header text for that set's prerelease digest |
| C | Prerelease Start | `2026-10-16` | Both or neither, with D |
| D | Prerelease End | `2026-10-22` | |
| E | Season Start | `2026-10-16` | A start with no end is fine for a future season |
| F | Season End | `2026-12-20` | Required once that season is current |
| G | Set Champs Start | `2026-12-04` | Both or neither, with H |
| H | Set Champs End | `2026-12-27` | May fall after the season end (S11 did) |
| I | Invitational Date | `2027-01-30` | #league-rules only; blank → "Date TBA". Time is fixed at 12:00 PM ET |
| J | Invitational Venue | `Enter The Battlefield Newmarket` | #league-rules only; blank → "Venue TBA". Never derived from the season number |

It is a table rather than flat Bot State keys because cycles overlap: S13's Set Champs ran
Sep 4-27 2026 while S14's prerelease was already scheduled for Oct 16-22. Stores list a
prerelease weeks before that season exists, so the prerelease digest follows **whichever row's
prerelease window has not ended** — normally the incoming season — while league scoring stays
pinned to `CURRENT_SEASON`.

Half-filled future rows are expected and load cleanly. A window with only one of its two dates,
or one that ends before it starts, is ignored *for that window only* and reported; the rest of
the row still works. A row whose season id or dates cannot be read is skipped entirely. Every
problem is posted to the mod channel at startup and listed by `/seasons`. An unreadable
invitational date is reported and shows as TBA; it never costs the row its windows.

**Format C2:I as `yyyy-mm-dd`** (Format → Number → Custom date) so what the bot reads back is
ISO. `M/D/YYYY` and `Mon D, YYYY` are also accepted; `D/M/YYYY` is refused on purpose, since
`03/04/2026` is unrecoverably ambiguous and a silently wrong season boundary is worse than a
refused row.

A missing tab is not fatal: the bot starts with every season window blank and warns. There is no
other source of dates — the flat Bot State date keys were removed after the S14 rollover.

---

## Bot State Keys

| Key | Value | Purpose |
|-----|-------|---------|
| `season` | `S11` | Current season identifier |
| `set_champs_msg_ids` / `prerelease_msg_ids` | `id\|id\|…` | Digest message IDs, header first, so the daily refresh edits in place |
| `wtp_msg_0` / `wtp_msg_1` / `wtp_msg_2` | Discord message ID | Persists `#where-to-play` message IDs across restarts so the bot edits in-place rather than reposting |
| `recheck:<thread_id>` | `1` | Crash-loop guard — set before a startup recheck attempt, cleared on success |
| `invitational:S##` | JSON: `channel_id`, `announced`, `roster_msg_id`, `sent`, `closed` | One season's Invitational invites — see `docs/discord-surface/invitational-invites.md`. The invitees themselves are in the League sheet's `S## Invitational` tab |

> When entering dates manually, prefix with `'` (e.g. `'2026-02-13`) to prevent Google Sheets from converting to a date serial number.

> **Tech debt:** Bot State in Google Sheets works fine for a single-server bot but won't scale to concurrent multi-server writes. When white-labelling, replace with a proper per-guild database (Postgres, SQLite, or Redis).
