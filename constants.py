import os
from dotenv import load_dotenv
load_dotenv()

# Bot Secrets
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN")
WORKER_URL        = os.getenv("WORKER_URL")
WORKER_SECRET     = os.getenv("WORKER_SECRET")
# Copy #announcements posts to gtalorcana.ca. Off while we see whether anyone misses it
# (issue #7); the handlers stay so turning it back on is this one line.
WEBSITE_SYNC_ENABLED = os.getenv("WEBSITE_SYNC_ENABLED", "0") == "1"

# Discord IDs
DISCORD_GUILD_ID = os.getenv("DISCORD_GUILD_ID", "1253915141716578314")

RESULTS_REPORTING_CHANNEL_URL = "https://discord.com/channels/" + DISCORD_GUILD_ID +"/"
MOD_CHANNEL_ID        = int(os.getenv("MOD_CHANNEL_ID",        1565203400856043570))
SET_CHAMPS_CHANNEL_ID = int(os.getenv("SET_CHAMPS_CHANNEL_ID", 1422319248218525727))
PRERELEASE_CHANNEL_ID = int(os.getenv("PRERELEASE_CHANNEL_ID", 1550875788084125696))
CCQ_CHANNEL_ID        = int(os.getenv("CCQ_CHANNEL_ID",        1554217109918064801))
LOCAL_QUALIFIER_CHANNEL_ID = int(os.getenv("LOCAL_QUALIFIER_CHANNEL_ID", 1580833183249727558))
# #season-manager — the season-close checklist and the prompts it triggers
SEASON_CLOSE_CHANNEL_ID = int(os.getenv("SEASON_CLOSE_CHANNEL_ID", 1557615130769096724))
# #etb-discount — the bot-posted how-to message with the apply button
ETB_DISCOUNT_CHANNEL_ID = int(os.getenv("ETB_DISCOUNT_CHANNEL_ID", 1255205802944233483))
# #league-rules — the bot-owned FAQ / season / tiebreakers posts, refreshed at rollover
LEAGUE_RULES_CHANNEL_ID = int(os.getenv("LEAGUE_RULES_CHANNEL_ID", 1253923057828102175))
# The league category — each season's `#s##-top-32-invites` channel is created here
INVITE_CATEGORY_ID = int(os.getenv("INVITE_CATEGORY_ID", 1253915141716578315))
# The staff role (Enchanted: Ryan, Kris, Alex) — sees every invites channel. By ID, so a
# rename can't silently drop staff off the channel.
STAFF_ROLE_ID = int(os.getenv("STAFF_ROLE_ID", 1346139045624811631))

# Invitational invites (invitational.py). Hours throughout. For a test run only, set in the
# environment: INVITE_TIME_SCALE=minutes (every hour becomes a minute), INVITE_SIZE (fewer
# spots, so a decline reaches a replacement), INVITE_TEST_CHANNEL_ID (use that channel instead
# of creating one; staff notes go there too) and INVITE_SPREADSHEET_ID (read `S## Leaderboard`
# and write `S## Invitational` in that sheet instead of the public League sheet).
INVITE_SIZE               = int(os.getenv("INVITE_SIZE", 32))
INVITE_TEST_CHANNEL_ID    = int(os.getenv("INVITE_TEST_CHANNEL_ID", 0))
INVITE_DEADLINE_HOURS     = 48
INVITE_DEFER_HOURS        = 24   # each Defer press
INVITE_MAX_DEFERS         = 3
INVITE_REMINDER_HOURS     = 24   # one DM once a pending invite has this long left
INVITE_ACCESS_GRACE_HOURS = 24   # a decliner keeps the channel this long, so staff can undo
INVITE_LOOP_MINUTES       = 5
INVITE_LAST_CALL_HOUR_ET  = 21   # no deadline runs past 9 PM ET the night before
INVITE_TIME_SCALE         = os.getenv("INVITE_TIME_SCALE", "").strip().lower()

# Hour (ET) at which event_digests_daily refreshes each digest, one per minute
# thereafter in _DIGESTS order. Overridable so a dev can fire the loop without
# waiting for 7 AM.
DIGEST_HOUR_ET = int(os.getenv("DIGEST_HOUR_ET", 7))

CHANNELS = {
    "announcements": 1256090387978784778,
    "results_reporting": 1253943193519784028,
    "where_to_play": 1479988278164852746
}

# League rarity role IDs — override via .env for local testing
COMMON_ROLE_ID     = int(os.getenv("COMMON_ROLE_ID",     1347683977040891966))
UNCOMMON_ROLE_ID   = int(os.getenv("UNCOMMON_ROLE_ID",   1347683778318827656))
RARE_ROLE_ID       = int(os.getenv("RARE_ROLE_ID",       1347683773256568964))
SUPER_RARE_ROLE_ID = int(os.getenv("SUPER_RARE_ROLE_ID", 1347683770815479819))
LEGENDARY_ROLE_ID  = int(os.getenv("LEGENDARY_ROLE_ID",  1347683767367503953))

# Ping role granted alongside Common; members untick it in Channels & Roles (an Onboarding answer)
LEAGUE_NEWS_ROLE_ID = int(os.getenv("LEAGUE_NEWS_ROLE_ID", 1569168573975371941))

# All accounts authorised to run admin/mod bot commands: the GTA Lorcana account, then Ryan's own
ADMIN_USER_IDS = [904550642213875723, 361716209324130305]
# Who players are told to message, and who the bot DMs, about bot issues — Ryan's personal account
BOT_CONTACT_USER_ID = 361716209324130305

# Where-to-Play settings
WHERE_TO_PLAY_POST_DAY        = 6   # Sunday (0=Mon … 6=Sun)
WHERE_TO_PLAY_POST_HOUR_ET    = int(os.getenv("WHERE_TO_PLAY_POST_HOUR_ET", 23))  # 11PM ET Sunday
WHERE_TO_PLAY_MIN_CONSECUTIVE_WEEKS    = 2   # weeks in a row to become Regular
# Rolling RPH lookback for store classification, ending at the reference week.
# Deliberately not the season window: between a season's end and the next
# rollover that window holds no recent events, and every store decays (#4).
WHERE_TO_PLAY_WINDOW_WEEKS             = 8

# The league's catchment: Toronto and a 250-mile radius. One definition for the
# RPH store/event searches (store classification, #where-to-play) and for results
# eligibility, which measures each submitted event's store against it.
LEAGUE_CENTRE_LAT   = 43.653226
LEAGUE_CENTRE_LON   = -79.3831843
LEAGUE_RADIUS_MILES = 250

# Regex to validate RPH event URLs submitted in results threads
EVENTS_URL_RE = r'https://tcg.ravensburgerplay.com/events/[0-9]+'
RPH_GAME_STORES_URL = "https://api.cloudflare.ravensburgerplay.com/hydraproxy/api/v2/game-stores/?"
RPH_EVENTS_URL      = "https://api.cloudflare.ravensburgerplay.com/hydraproxy/api/v2/events/?"
RPH_EVENT_URL      = "https://api.cloudflare.ravensburgerplay.com/hydraproxy/api/v2/events/{event_id}"
RPH_STANDINGS_URL   = "https://api.cloudflare.ravensburgerplay.com/hydraproxy/api/v2/tournament-rounds/{round_id}/standings"
RPH_USERS_URL        = "https://api.cloudflare.ravensburgerplay.com/hydraproxy/api/v2/users/"
SHOPIFY_CLIENT_ID    = os.getenv("SHOPIFY_CLIENT_ID", "132adedeb9577449a68365ecb67722ff")
SHOPIFY_STORE_DOMAIN = os.getenv("SHOPIFY_STORE_DOMAIN", "enter-the-battlefield.myshopify.com")
RPH_RETRY_ATTEMPTS = int(os.getenv("RPH_RETRY_ATTEMPTS", 2))
RPH_RETRY_DELAY    = int(os.getenv("RPH_RETRY_DELAY", 300))


# League Constants — fallback values used by season.py
# These are overridden at runtime by Bot State values via season.init()
CURRENT_SEASON      = os.getenv("CURRENT_SEASON", "S11")

# Timezone used for converting dates to UTC timestamps for the RPH API
TIMEZONE_ET = "America/Toronto"

# Google Sheets Constants
LEAGUE_SPREADSHEET_ID = "1dSv5lzVwhot1DR0e2FghyS7R1Vm1ODZtH3d8e3C55Zo"
# Where invitational.py reads `S## Leaderboard` and keeps `S## Invitational` — overridden only
# for a test run (see INVITE_SIZE above)
INVITE_SPREADSHEET_ID = os.getenv("INVITE_SPREADSHEET_ID") or LEAGUE_SPREADSHEET_ID

# How far down a new season's Results tab the per-row formulas (C, M, N, O, P)
# are seeded. Only rows with a player in column A produce output, so extra rows
# are inert — this is headroom, and must exceed the largest expected player
# count for a season (S13 ran 127).
RESULTS_SEED_ROWS = 300

# Separate spreadsheet for bot backend data
BOT_DATABASE_SPREADSHEET_ID  = "1cKiZqVu88_umUbrGPXk-dmZhHEzx1uL-pGR6dQOJyaU"

STORE_CLASSIFICATIONS_SHEET_NAME  = "Store Classifications"
STORE_CLASSIFICATIONS_RANGE_NAME  = STORE_CLASSIFICATIONS_SHEET_NAME + "!A1:H"

# Overrides tab — manually maintained, never overwritten by the bot
# Columns: store_id | store_name | day | time | format | override_status | reason
STORE_OVERRIDES_SHEET_NAME  = "Overrides"
STORE_OVERRIDES_RANGE_NAME  = STORE_OVERRIDES_SHEET_NAME + "!A1:I"

# Bot state — persists runtime values (e.g. message IDs) across restarts
BOT_STATE_SHEET_NAME  = "Bot State"
BOT_STATE_RANGE_NAME  = BOT_STATE_SHEET_NAME + "!A1:B"

# Season calendar — hand-maintained by operators, NEVER written by the bot.
# One row per set's league cycle: prerelease → season → Set Champs. It is a table
# rather than the flat season_*/set_champs_* Bot State keys it replaces because
# neighbouring cycles overlap: S13's Set Champs ran Sep 4-27 2026 while S14's
# Hyperia City prerelease was already scheduled for Oct 16-22, and prereleases are
# listed by stores weeks before that set's season exists at all.
# Columns (A–J): Season | Set Name | Prerelease Start | Prerelease End |
#                Season Start | Season End | Set Champs Start | Set Champs End |
#                Invitational Date | Invitational Venue
SEASONS_SHEET_NAME = "Seasons"
SEASONS_RANGE_NAME = SEASONS_SHEET_NAME + "!A2:J"

STORE_DEBUG_SHEET_NAME = "Store Debug"
STORE_DEBUG_RANGE_NAME = STORE_DEBUG_SHEET_NAME + "!A1:Z"  # wide enough for 4 week columns + fixed cols

# Player Registry — combined mapping + role audit (BOT_DATABASE_SPREADSHEET_ID)
# Columns (A–J): Playhub Name | Playhub ID | Discord ID | Discord Display Name |
#                Linked At | Link Method | Legendary | Super Rare | Rare | Uncommon
# Playhub ID (B) is the identity key; Playhub Name (A) is only a fallback for
# historical rows that predate it. Role columns G–J hold the season first earned.
PLAYER_REGISTRY_SHEET_NAME = "Player Registry"
PLAYER_REGISTRY_RANGE_NAME = PLAYER_REGISTRY_SHEET_NAME + "!A2:J"

# ETB Approvals — one row per approved player (BOT_DATABASE_SPREADSHEET_ID)
# Columns (A–F): Discord ID | Playhub ID | RPH Username | Email | Approved At | Events Count
# Playhub ID (B) is the identity key, as everywhere else; RPH Username (C) is a
# display name recorded at approval time and may be stale.
ETB_APPROVALS_SHEET_NAME = "ETB Approvals"
ETB_APPROVALS_RANGE_NAME = ETB_APPROVALS_SHEET_NAME + "!A2:F"

# Scripts Constants

# Archive spreadsheet — historical seasons (S1–S10)
ARCHIVE_SPREADSHEET_ID = "1382ddPYx3dRKDTvSd60jiu4Yd_-SwkBTRy0djt84F2o"

# Historical invitational results (manually maintained)
INVITATIONAL_RESULTS_SHEET_NAME = "Invitational Results"
INVITATIONAL_RESULTS_RANGE_NAME = INVITATIONAL_RESULTS_SHEET_NAME + "!A2:C"  # Season, Player Name, Finish

