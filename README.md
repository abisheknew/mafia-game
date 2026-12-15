Mafia Game

This is an Online Mafia game where a moderator can host a game, have people join and then assign the roles. Each individual player can see their role and the moderator can see all assignments.

Recent changes
---------------
- 2026-12-14: Faster, clearer UI and live updates.
  - **New look**: one shared stylesheet/script (`static/app.css`, `static/app.js`), mobile-first. The host screen follows the game's stages (lobby → roles dealt → night → day → game over). Players get a single screen (`/play`) that switches between lobby, secret role card, night action, voting, spectating and game over without reloading.
  - **Instant updates**: clients listen on `/api/rooms/<room>/events` (server-sent events) and refetch one tailored `/api/rooms/<room>/state` when something changes, instead of polling several endpoints every 1-3 s. A slow poll remains as a fallback.
  - **Sessions persist**: joining redirects to the stable `/play` URL. Player cookies last 7 days (`SESSION_COOKIE_TTL_SECONDS`), each player has a secret token kept in a cookie and in localStorage, and `/api/session/resume` restores the session if cookies were lost. Opening `/`, the room link or an old tab goes straight back to the player screen. Hosts are restored the same way.
  - **Host night alerts**: whenever a player completes their night action, the host gets a push notification ("✓ Doctor is done · Next: Bodyguard"). It buzzes the host's phone even when it is locked or showing another app, such as a player session in Chrome. Players' phones stay quiet. Once every night role that is alive has acted, the day starts automatically and the host gets a "☀ Day has started" notification with who died (or "Game over" if the night decided the game); the host can still end the night early by hand. The host's dashboard also flashes/beeps while it is open. The screen is kept awake during a game.
    - **iPhone host setup (once):** open the site in Safari → Share → *Add to Home Screen*; open *Mafia* from the Home Screen and log in as host **there** (the installed app keeps its own login); Settings → *Night alert notifications* → on → Allow; tap *Send test alert* with the phone locked to check. Keep "Play Haptics in Silent Mode" on (Settings › Sounds & Haptics) to feel it with the silent switch on.
    - Android/desktop Chrome: just turn the toggle on, no install needed.
  - **Host who also plays**: on the host dashboard (lobby), tap *Play in this game too* and enter a name. The same browser / Home Screen app then holds both sessions; switch with the **🎭 My role | 🎬 Host** tabs at the top. The player screen also shows a small "You're the host" card with the next step (start night, start voting, end night early, play again). While the host plays, the host view is **spoiler-free**: the server sends it only what any player could see (no other players' roles, no night choices or who is acting, no in-game spectator chat). *Reveal roles…* opts in (with a warning); roles hide again on the next deal, and everything is revealed anyway once the host is eliminated or the game ends. *⋯ → Stop playing* on their own row goes back to hosting only.
    - Server: Web Push (VAPID) via `pywebpush`. The VAPID key is derived from `SECRET_KEY`, so it stays stable across restarts with no extra config; set `VAPID_PRIVATE_KEY` (PEM or base64url) to use your own. Changing either invalidates existing subscriptions (the host just toggles alerts on again).
  - Players can no longer read other players' roles from `/api/rooms/<room>/players` or `/debug`. The night action endpoint now skips absent roles itself, so a fast player is never rejected.
- 2026-06-10: Fix session/cookie collision bug where multiple visitors (for example, behind the same NAT or with identical browser fingerprints) could receive the same `device_id` and be treated as the same player. The server now generates a secure random `device_id` for visitors who don't already have a cookie, and caches it per-request. The player entry append is also now performed while holding the room lock to avoid a race condition.

Files added/updated for this fix
-------------------------------
- `mafia.py` — updated `get_device_id()` to generate secure random ids when no cookie exists and moved player append inside the lock.
- `simulate_joins.py` — helper script to simulate multiple clients joining a room and verify unique `device_id` assignment.
- `ChangeLog` — recorded the fix.

Running locally
---------------
Install requirements and run the server:

```bash
pip install -r requirements.txt
python mafia.py
```

Tests:

```bash
pytest -q tests                                  # API / session / buzz tests
python tools/e2e_browser_test.py --shots shots   # full game in headless Chrome (needs playwright)
```

Run the simulation (server must be running):

```bash
python simulate_joins.py
```

Notes
-----
- For production, set a strong `SECRET_KEY` environment variable. The `device_id` cookie is set with an expiration matching the room TTL by default.
- If you want additional protection, consider enforcing server-side validation that the number of joined players does not exceed the total configured roles (optional enhancement).
