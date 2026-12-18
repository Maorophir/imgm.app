# Handoff (2026-12-18: Play Next keeps up to date, released; the Gemini model migration is pending; continue on either machine)

Read `.claude/CLAUDE.md` first: it explains how everything works. This file says where things stand.

## Where things are
- **Live:** `main` = **47ecbd8f** (2026-12-18, second release of the day: questions of fact are chat and an answer in words stands, the server streams the check's cards, implausible time-to-beat dropped in Express, and the user's fix: undated games count as not out, "Date TBA"). Cloud Run **`imgm-ai-00021-z82`**, Render and Vercel redeployed (bundle `index-Dc2-1bES.js`). Before it the same day: 674829fd (`imgm-ai-00020`: today's date, web search first, the chat's lookups, the tool-free writer); 631c1a77 (2026-12-04, the tests). `development` = main.
- The site is a public beta. **Play Next**, **Discover** and the **daily Guess the game** are open to every player. The user is getting ready to post IMGM on LinkedIn (drafts below).
- **Done by the user (2026-11-06/07):** made themselves admin on Neon; a budget alert in Google Cloud; the `GRANT SELECT` on the Steam tables for the AI's read-only Neon user (see CLAUDE.md → Architecture).
- **The privacy notice question is closed:** the user chose no bell line about the 2026-11-05 Privacy Policy changes ("only close friends use it so far").

## Released 2026-11-06/07, oldest first
- **a503c7cb: the community features** (admin with Stats and Visitors, the bell and opt-in emails, follows / taste match / compare links, card sets, First Edition, the Community menu), the **daily game rework** (Skip, captions, quote / studio / blurred trailer clues, the share picture), and **Google login taking over an unconfirmed account**. Smoke test passed on imgm.app with a throwaway account.
- **c9f26b8d: launch safety** after a full security check: rate limits on the visitor's real address (Better Auth had ONE login bucket for the whole site), per-email login limits, better-auth 1.7.18 (two "sign in as another user" advisories), security headers, Play Next's site-wide ceiling (1000 a day), Log in / Sign up returning to the page. Checked live.
- **a6fa82e8: countries in the visitor counter** (Vercel doesn't pass its country header through the rewrite, so the server looks it up: ip3country, credited in the Privacy Policy).
- **25f0abe2: the Games page** (five shelves, search as you type, titles typed halfway) and the **daily game's layout** (the guess box under the picture, clues and guesses in the side column on computers, the same six pictures at the end with "Show them as you played them", no starting over once the answer is known, every account starting clean).
- **b8ecf1ad: Play Next reads the player's Steam hours** (the Steam menu at the bottom left of the Play Next panel; `get_my_steam_games`; library picks marked on their cards). The user designed the menu and wrote/approved each agent step.
- **0debb6c5: the README brought up to date** (the daily game, Steam in Play Next, Jev, the Games page, the community, four new "problems worth reading about"; new screenshots `docs/readme/daily.webp`, `games.webp`).
- **6f69bdc0: two Play Next fixes.** (1) After b8ecf1ad every Play Next answer failed in production (`permission denied for table SteamLibraryGame`: the read-only Neon user had no grant on the new tables); the user ran the GRANT, and now a Steam read that fails is logged and skipped, never fatal. (2) One length rule for the agent and the writer ("play this weekend" is no limit, "finish this weekend" is under 10h): an answer that took 62s with a fix round now takes ~28s. Found by reading LangSmith's `imgm-production` traces.
- **Migrations since 2026-11-05:** `admin_role_activity`, `notifications`, `daily_guess`, `follows`, `visitor_counter`, `daily_quote_clip` (all live; new tables or columns, nothing dropped).

## The LinkedIn post
A separate agent drafted it from the memory files, CLAUDE.md, this file, the README and git history: a short version, a story version (Claude recommended it), three openings, an image suggestion (attach nothing: the link preview shows the share picture), hashtags and a check list. They were given to the user in the chat on 2026-11-07 (the scratchpad copy doesn't survive). Checked since: the repo is public, and Play Next's Steam hours are live. Open for the user: tag roiegold by name if he's on LinkedIn, keep or cut the security paragraph, links in the post or the first comment.

## The other machine
All of 2026-11-06/07 was on the **laptop**. To catch up the desktop:
```bash
cd /home/maorophir/IMGM/imgm.app && git switch development && git pull imgm.app development
docker compose up -d && docker compose restart server client   # npm install (better-auth 1.7.18, ip3country…), the daily_quote_clip migration, prisma generate
cd imgm-ai && uv sync                                           # nothing new since typesafe-sdk, but cheap to run
```
- No new `.env` values. Locally the AI service uses the full-access database user, so permission problems like 2026-11-07's only show in production (CLAUDE.md → Architecture).
- Playwright's browser: `chromium_headless_shell-1243` on the laptop, `1248` on the desktop.

## Automated tests (released 2026-12-04)
- 60 pytest tests for Play Next's check in `imgm-ai/tests/`, run by GitHub Actions on every push or PR that changes `imgm-ai/` (CLAUDE.md → Commands). Passing on the feature branch, `development` and `main`; the README's tests badge reads `main`.
- The Cloud Build trigger now ignores `imgm-ai/tests/**` as well as `evals/**` (CLAUDE.md → Releasing). Deploys don't wait for the tests: they're a signal, not a gate. Ideas if that should change: a Test step in the trigger before Build, or a required status check on `main`.

## Play Next keeps up to date (feature/play-next-fresh 2026-12-05 + feature/chat-web-search 2026-12-18, released 2026-12-18 in 674829fd)
The user's report: Play Next said GTA VI isn't out (it came out 2026-11-19). The model's memory stops in March 2026 and nothing told it today's date. The user's plan: **search the web first, then verify with the catalog and reviews** (they turned down putting recent releases in every prompt).
- Done: today's date in every prompt (`today_note()`); search lines end with "not out yet (due …)"; `line_title` fix for undated games; **Step 1, a web search in every find answer** (the prompt asks for it in the first round, `with_web_search()` in `nodes.py` adds one if the model skips it; in the eval the model never skipped it).
- **`evals/freshness.py`** (12 questions, real graph on Vertex, ~5 cents each, one at a time: Express allows 30 searches a minute per player). Before Step 1: facts 0/5, recent 3/5, control 2/2. After: recent 4/5 (horror still picked 2024 games), control 2/2, find answers ~5s slower (median ~41s → ~46s).
- **Step 4 done (2026-12-18, feature/chat-web-search): the chat can look things up.** `chat ⇄ chat_tools` in `graph.py`; `CHAT_TOOLS = [get_release_date, search_web]`. `get_release_date` (`tools.py`) is the catalog (IGDB through Express) with the verdict worked out in code (`release_text`: "out since 2026-11-19" / "not out yet (due …)"), so the model only repeats it; web search alone wasn't enough (it still said GTA VI wasn't out, and gave 007 First Light's old date). Not `search_games`: its results would make `searched_before()` think picks were made. Both chat prompts: look up facts that change, nothing else. `search_web`'s description now says "search first when recommending" (it said "every request", so the chat searched even for dates). The timeline shows the chat's lookups (`server.py`). Eval 2026-12-18 (Jev on locally): **facts 5/5, recent 4/5 (Switch 2 picked 2025 launch games and a 2024 Switch 1 game), control 2/2**; web searches in fact answers 7 → 1; Jev eval unchanged (79/79, 0 wrong, 6 to Gemini).
- **Found in the traces 2026-12-18, fixed the same day (feature/no-tools-writer): Vertex's Gemini 3.8 Flash ignores `tool_choice="none"` once the conversation already has tool calls** (3 of 3 in a direct test; in a fresh conversation it works). So `chat_writer` didn't end the chat after one round (one answer took 4 lookup rounds, guessing the tool's name and argument), and the agent's `writer` (the 16-lookup / 150s budget) didn't hold either. Now `write_without_tools()` (`nodes.py`) calls a model with NO tools bound and gives it the turn's lookups as plain text (no tool calls in its input), with a `<lookups_done>` note: without it Gemini 3.6 Flash, given no tools, still tried to call one (empty answer, `MALFORMED_FUNCTION_CALL`, 3 of 3; with it 6 of 6 answered on 3.6 Flash and 3.5 Flash-Lite), and an empty answer gets one more try. Eval after: facts 5/5, **every chat exactly one lookup round, median 7.6s** (was 6–28s); the full run just before the note: recent 5/5, control 2/2.
- **Fix rounds in production** (traces 2026-12-04 → 12-18, few answers because the old LangSmith key died 12-16): 1 of 4 find answers had one ("new telltale games": two picks graded weak fits). In the 2026-12-18 eval: 1 of 7 (Elden Ring). The timeline shows "Double-checking every pick" on every answer; a fix round says "Fixing N issue(s)".
- **From the first production traces after the release (2026-12-18, feature/question-routing):** "is GTA VI out ?" worked (4.5s, one lookup); "is there a game that was released today?" went to find and the check forced 5 unrelated picks (fixed: questions of fact are chat, an answer in words stands, see CLAUDE.md Decisions); GTA VI's time-to-beat was 4121h (fixed in Express); a horror request picked mostly 2024 games because the player's saved length preference was short (not a bug). Freshness eval after: **12/12** (facts 5/5, recent 5/5, control 2/2).
- Next steps of the plan, each measured with the eval: **Step 3** a check rule: no "not out yet" pick unless the player asked for upcoming games; **Step 2** fresher web results (Tavily `time_range="year"` for requests about new games: the horror query then found Silent Hill: Townfall, Reanimal, RE Requiem; longer snippets); **Step 5** Tavily cost (free tier 1,000 searches a month; every find answer now uses 1–2) with a 6-hour cache of identical queries.

## Known issues
- **Things only a real phone can check:** the daily game's blurred trailer moment on an iPhone (never played on a real one), "Share your result" → Share image, iPhone sound from game to game in Discover (20c2ca9d, unconfirmed), and paused YouTube trailers showing YouTube's "More videos" panel (a dark fade was offered, not answered).
- **Steam login** fails now and then (Steam's firewall turns Render's address away; the check is tried 3 times). Email and Google sign-up are the reliable paths.
- **Steam lists some games twice** (GTA V and GTA V Enhanced): the model can name one twice; the duplicate rule catches it, at the cost of a fix round.
- **Slow agent turns:** single Gemini calls of ~19s happen (seen in a trace); answers run 20–40s, sometimes 60–75s.
- **Right after a release, one Discover feed loses its Steam trailers for ~5 minutes** (Steam refuses the first lookup after Render restarts; the 5-minute retry fixes it).
- **Two cards never show First Edition:** the one that pops after a one-tap score in Discover, and the Steam library's rated cards.
- **After Sort**, the model sometimes makes a new game the Best Pick (the kept picks' order isn't checked in code).
- **LangSmith:** reading traces now uses the async `client.runs.query()` / `client.runs.retrieve()` (how: CLAUDE.md, "Reading LangSmith traces"). The old `list_runs` / `read_run` call `POST /runs/query`, which starts failing on 2027-01-11; LangSmith flagged the debugging key for it on 2026-12-17. Nothing in the repo calls it, and sending traces isn't affected.
- **Resend's free plan** sends 100 emails a day: a busy sign-up day could hit it (the user was asked to check their plan).
- **Old saved chats** keep a wrong "0 reviews" in their data; the badge hides a 0 count. Shared Steam games older than two weeks can't be fetched.

## Next
0. **Remove Gemini 3.6 Flash before 2027-01-28** (it shuts down on Vertex then). **Decided 2026-12-05: no Gemini 4 switch for now** (the user's call). The benchmark that day: Hydrogen's picks were as good or slightly better, but on Vertex it answered 5 of 6 questions and timed out (504) on 3 of 8 screen calls; on the free key it answered 2 of 6; it writes 2–4× more tokens (~+40% an answer) and is ~4s slower. Both 3.8 Flash and Hydrogen say their knowledge stops in March 2026, so a newer model doesn't fix stale answers (Play Next's web search does, below). **To do:** delete `"gemini-3.6-flash"` from `FREE_TIER_MODELS` and `PAID_TIER_MODELS` in `llm.py` (agent code: show the diff, apply when the user says), leaving 3.8 Flash → 3.5 Flash-Lite.
1. **The LinkedIn post** (the user's), then watch the admin pages (who comes, what they do, countries) and Render's / Cloud Run's logs.
2. **Emails:** `EMAILS` is still off on Render (only a dry run in the log). The user decides when to turn the opt-in emails on.
3. **Jev suggesting the agent's path** (the user's idea for the agent; the user writes it, one small step at a time, Claude asks before every agent edit): Jev answers yes/no questions about a find request (names a game? new games? limits?) in the same call as the route, and the agent gets hints. Measure in traces.
4. **Discover ideas the user liked:** a "For you" order from votes and scores; a "guess the game" card every few clips.
5. **Branch cleanup** (the user runs it: Claude's branch deletions are blocked). Every local `feature/*`, `fix/*` and `hotfix/*` branch is merged into `main`:
   ```bash
   git branch --merged origin/main --format='%(refname:short)' | grep -vE '^(main|development)$' | xargs git branch -d
   # Not merged, delete only if unwanted: First-initialization, backup-before-strip, backup-old-main (local), feature/style-options (remote)
   ```

## How to release (see .claude/CLAUDE.md → Releasing)
`development` → `main` push (only when the user says so), then back to `development` and restart `imgm-client`; check the new bundle is live. `imgm-ai/` changes deploy themselves through Cloud Build (check the build and the new revision). A table the agent starts reading needs a GRANT for the read-only Neon user first. Then a smoke test on imgm.app with a `delivered+<tag>@resend.dev` account, deleted after.
