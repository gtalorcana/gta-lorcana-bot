# Commands

## Slash Commands

| Command | Who | Description |
|---------|-----|-------------|
| `/help` | Everyone | List all commands |
| `/etb-discount` | Everyone | Opens the ETB discount form — same as the button on the `#etb-discount` post |
| `/recheck` | Admin | Reprocess any unhandled threads in `#results-reporting` |
| `/link <id\|name> [@member]` | Admin | Link a Discord member to a Playhub player. Keyed on Playhub ID; a display name is accepted but must resolve to exactly one player, otherwise it is refused. With no member, (re)posts the player's suggestion in the mod channel — its buttons only offer unlinked members. A member already linked to another Playhub ID needs a confirm click (second account) |
| `/assign-roles-from-registry` | Admin | Assign every Discord rarity role the registry records. Additive only, idempotent, safe to re-run |
| `/etb-post` | Admin | Post, or edit in place, the `#etb-discount` how-to (text from `discord/etb-discount.md`) with its apply button |
| `/league-rules-post` | Admin | Post, or edit in place, the three `#league-rules` messages (text from `discord/league-rules-post.md`, season block from the current Seasons tab row). Re-reads the tab first. If any of the three is gone it deletes the rest and reposts all three, to keep their order |
| `/season-close` | Admin | Post or refresh the season-close checklist now. Recording roles, rollover and archiving are its buttons — there are no slash commands for them |
| `/invite-send <season_id>` | Admin | The season-close checklist's **Send invites**, for a season without an open checklist — a test season, or a checklist that failed to post. Same preview, nothing sent until confirmed |
| `/invite-set <player> [status] [name] [pronouns] [email] [season_id]` | Admin | Set an Invitational invitee's status: record an answer from someone not on Discord, undo a decline (`pending` gives a fresh deadline and restores channel access), or free a duplicate account's spot. A decline or withdraw invites the next player. `name` / `pronouns` / `email` record their RSVP details in the private `S## Invitational RSVP` tab. Invites themselves are sent from the season-close checklist. See `invitational-invites.md` |
| `/tidy-registry` | Admin | Remove blank rows from the Player Registry, refresh display names from this season's sheets, and sort by rarity tier, newest season first |
| `/where-to-play` | Admin | Manually trigger a `#where-to-play` refresh |
| `/seasons [reload]` | Admin | Show the current and upcoming seasons as the bot reads them (past rows stay in the tab, hidden here), what each digest resolves to, and any problems with the Seasons tab. Read-only |
| `/set-champs` | Admin | Manually refresh and post the Set Champs digest |
| `/ccqs` | Admin | Manually refresh and post the CCQ digest in `#ccqs`. No season involved — a rolling six-month lookahead |
| `/local-qualifiers` | Admin | Manually refresh and post the local qualifier digest in `#local-qualifiers`. Same seasonless window as `/ccqs` |
| `/prereleases` | Admin | Manually refresh and post the prerelease digest. The window comes from the **Seasons** tab — it is the incoming season's, not the current one's |

> To restrict commands to specific roles, use Discord's server settings: **Server Settings → Integrations → GTA Lorcana Bot** — no code changes needed.

Admin commands are also accessible to any Discord user ID listed in `ADMIN_USER_IDS` in `constants.py`.

---

## Scheduled Tasks

| Task | When | What it does |
|------|------|-------------|
| `where_to_play_weekly` | Sundays at 11 PM ET | Edits (or posts) the `#where-to-play` messages |
| `event_digests_daily` | Every minute; acts at `DIGEST_HOUR_ET` (7 AM ET), one digest per minute in `_DIGESTS` order | Refreshes each digest that is active today. A spec's `hours` and `also_minutes` add further refreshes — local qualifiers run every half hour (:15 and :45), 7 AM → midnight ET. The header's *Last updated* line carries the time in ET. One per minute so two RPH window fetches are never in memory at once |
| ↳ `:00` Set Champs | Season start → Set Champs end, current season | Refreshes the `S## Set Champs` tab and the digest in `#gta-set-championships` |
| ↳ `:05` Prerelease | While any season's prerelease window has not ended (normally the incoming season) | Refreshes the `S## Prerelease` tab (named for the prerelease's season, created on first write) and the digest in `#gta-prereleases`. A failed sheet write is logged and does not block the post |
| ↳ `:10` CCQ | Always — rolling six-month lookahead, no season | Refreshes the digest in `#ccqs`. No sheet. The widest fetch the bot runs: 600 km, both countries, ~55 API pages |
| ↳ `:15` Local Qualifier | Always — same window and radius as CCQ | Refreshes the digest in `#local-qualifiers`: events whose **name** says "LQ" or "Local Qualifier" (`stores._LQ_NAME_RE`), nothing else. No sheet. Walks the same ~55 pages as CCQ, a minute later. An event can also appear in `#gta-set-championships` |
| `invitational_watch` | Every `INVITE_LOOP_MINUTES` (5); idle unless invites are open | Auto-declines past deadlines (extends instead if the bot was down), sends the one reminder DM, removes a decliner's access after 24h, invites replacements, reposts the roster if it was deleted. Closes the day after the invitational |
| `keepalive` | Every 30 min | Heartbeat log |
