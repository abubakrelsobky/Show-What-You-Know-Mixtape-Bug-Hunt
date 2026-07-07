# Project 5: Mixtape Bug Hunt — Submission

## AI Usage

I used an AI coding assistant (Claude Code) throughout this project, mostly for **navigation and verification**, not for guessing fixes.

- **Codebase orientation.** I had the assistant read every service and route file in parallel and summarize each module's responsibility, then I confirmed each summary against the code myself. This is how I built the codebase map below.
- **Understanding a suspicious construct.** For Issue #3 I asked it to explain *why* an `outerjoin` against `song_tags` returns one row per tag, and whether SQLAlchemy would deduplicate. Its first answer ("the ORM auto-dedupes single entities") was only *half* right — I verified it myself by running raw SQL (`SELECT ... LEFT OUTER JOIN song_tags`) which returned **3 rows** for a 3-tag song, while the legacy `Query.all()` returned 1. That verification changed my root-cause writeup: the duplicate is real at the SQL layer but currently *masked* by SQLAlchemy 2.0's legacy-`Query` entity uniquing. I would not have caught the nuance if I'd trusted the AI's summary alone.
- **datetime semantics.** For Issue #1 I confirmed with the assistant that Python's `datetime.weekday()` returns `6` for Sunday (vs `isoweekday()` returning `7`), then verified by reading the failing test's dates (`2024-06-16` is a Sunday).
- **Reproduction scripting.** I used it to write the small throwaway `flask`-context scripts that drove each service function directly (e.g. calling `get_friends_listening_now(kenji.id)`), which was faster than firing HTTP requests.
- **Where I drove, not the AI.** Every root cause below was confirmed by me reproducing the bug against the seeded DB *before* any code changed, and by re-running the reproduction after the fix. The AI never diagnosed a bug I hadn't already reproduced.

---

## Codebase Map

*(Written during Milestone 1, before touching any bug.)*

Mixtape is a Flask JSON API for a social music app. It uses the **application-factory** pattern and a clean **route → service → model** layering.

### Main files and their roles

- **`app.py`** — Flask application factory (`create_app`). Configures the SQLite DB, initializes the shared `db = SQLAlchemy()` object, registers the four blueprints under URL prefixes (`/songs`, `/playlists`, `/users`, `/feed`), and calls `db.create_all()`. **Important:** the app must be started with `FLASK_APP=app:create_app flask run`, not `python app.py`, to avoid a double-import of `db`.
- **`models.py`** — Six SQLAlchemy models plus three association tables:
  - `User`, `Song`, `Tag`, `ListeningEvent`, `Rating`, `Playlist`, `Notification`.
  - `friendships` — symmetric many-to-many self-join on `User` (each friendship is inserted **both directions** in the seed).
  - `song_tags` — many-to-many between `Song` and `Tag`.
  - `playlist_entries` — many-to-many between `Playlist` and `Song`, but with **extra columns** `position` (explicit ordering, not insertion order), `added_by`, and `added_at`. Songs in a playlist have a deliberate position.
  - `Rating` has a `UniqueConstraint(user_id, song_id)` — a user can rate a song at most once (re-rating updates the score).
- **`routes/`** — Thin HTTP layer. Each route parses input, calls exactly one service function, and formats the JSON response. Routes translate service `ValueError`s into 400/404 responses. No business logic lives here.
  - `songs.py`: `/search`, `/<id>`, `/<id>/rate` (POST), `/<id>/listen` (POST).
  - `playlists.py`: create, get detail, get songs, add song (POST).
  - `users.py`: get user, `/<id>/streak`, `/<id>/notifications`, mark notification read.
  - `feed.py`: `/<id>/listening-now`, `/<id>/activity`.
- **`services/`** — All business logic. This is where the five bugs live.
  - `streak_service.py` — `record_listening_event` (creates a `ListeningEvent` + updates streak) and `update_listening_streak` (the consecutive-day counter).
  - `feed_service.py` — `get_friends_listening_now` (recent, thresholded) and `get_activity_feed` (most-recent-N, unthresholded).
  - `search_service.py` — `search_songs` (title/artist ILIKE match) and `get_song`.
  - `notification_service.py` — `create_notification`, `add_to_playlist` (adds song + notifies sharer), `rate_song` (saves/updates a rating), `get_notifications`, `mark_as_read`.
  - `playlist_service.py` — `create_playlist`, `get_playlist_songs` (ordered by `position`), `get_playlist`, `get_user_playlists`.
- **`seed_data.py`** — Drops/recreates all tables and inserts 5 users with friendships, 13 songs (with 0 / 1 / 3+ tags to expose the search bug), 3 playlists, recent + stale listening events, streak state, and one existing playlist-add notification (so the *working* notification pattern is visible for Issue #4).
- **`tests/`** — pytest suites for streaks, search, and playlists. Each uses an in-memory SQLite DB. Several tests are written to **fail** against the buggy code and pass once fixed.

### Data flow — "a friend adds my song to a playlist and I get notified"

1. `POST /playlists/<playlist_id>/songs` with `{song_id, added_by}` hits `add_song` in `routes/playlists.py`.
2. The route validates the body and calls `add_to_playlist(playlist_id, song_id, added_by)` in `notification_service.py`.
3. `add_to_playlist` loads the `Song`, the adder `User`, and the `Playlist`; appends the song to `playlist.songs` (via the `playlist_entries` association) if not already present; commits.
4. It then checks `if song.shared_by != added_by_user_id:` and, if so, calls `create_notification(user_id=song.shared_by, type="song_added_to_playlist", body=...)`.
5. `create_notification` persists a `Notification` row for the original sharer. Later, `GET /users/<sharer_id>/notifications` → `get_notifications` returns it.

This "act, then notify the sharer if it wasn't the sharer themselves" pattern is the template that Issue #4's `rate_song` was *missing*.

### Patterns I noticed

- Every route delegates immediately to one service function; validation/formatting in routes, logic in services.
- Services raise `ValueError` for not-found/invalid input; routes map those to HTTP errors.
- Timestamps are stored as timezone-aware UTC (`datetime.now(timezone.utc)`), and streak code defensively re-attaches `tzinfo=timezone.utc` to naive values read back from SQLite.
- Association tables carry real data (`position`, `added_by`) — the schema encodes intent, so ordering bugs (Issue #5) are logic bugs, not schema bugs.

---

## Reproduction Summary (Milestone 2)

All bugs were reproduced against the seeded DB / test suite before any code change:

| # | Reproduction |
|---|---|
| 1 | `pytest tests/test_streaks.py::test_streak_increments_on_sunday` → FAIL (streak 1, expected 2). |
| 2 | `get_friends_listening_now(kenji)` → shows nova "listening now" from **122 min** ago. |
| 3 | Raw `LEFT OUTER JOIN song_tags` returns **3 rows** for the 3-tag song (masked to 1 by legacy `Query` uniquing). |
| 4 | `rate_song(darius, simone's_song, 5)` → simone's notification count stays **0**. |
| 5 | `pytest tests/test_playlists.py::test_playlist_returns_all_songs` → FAIL (returns 4 of 5). |

---

## Root Cause Analysis

### Issue #1 — My listening streak keeps resetting

**How I reproduced it.** Ran the existing suite: `pytest tests/test_streaks.py::test_streak_increments_on_sunday` failed with `assert 1 == 2`. The test listens on Saturday `2024-06-15` then Sunday `2024-06-16` and expects the streak to go 1 → 2; instead it stayed at 1. So *any* streak update whose day is a Sunday was being treated as a reset rather than a continuation.

**How I found the root cause.** Route path `POST /songs/<id>/listen` → `record_listening_event` → `update_listening_streak` in `services/streak_service.py`. Reading `update_listening_streak`, the consecutive-day branch was `elif days_since_last == 1 and today.weekday() != 6:`. The `today.weekday() != 6` conjunct jumped out — I confirmed with the assistant and by checking the calendar that `datetime.weekday()` returns `6` for Sunday. That was the moment it was clearly the cause, not just suspicious: the branch that *extends* the streak was explicitly excluded whenever today is Sunday, so on Sundays execution always fell through to the `else`, which resets to 1.

**The root cause.** `datetime.weekday()` maps Monday=0 … Sunday=6. The condition `days_since_last == 1 and today.weekday() != 6` means "extend the streak only if yesterday was the last listen **and today is not Sunday**." There is no business reason a streak shouldn't continue into a Sunday — the `!= 6` check was spurious. When a user listened on consecutive days and the second day landed on a Sunday, `days_since_last == 1` was true but `today.weekday() != 6` was false, so the whole `elif` was false and the streak reset to 1 instead of incrementing.

**My fix and side-effect check.** Removed the `and today.weekday() != 6` conjunct so the branch is simply `elif days_since_last == 1:`. A consecutive day now always extends the streak regardless of weekday. Side-effect check: re-ran the full `tests/test_streaks.py` — all 5 pass, including the same-day no-double-count case (`days_since_last == 0` still returns early) and the skipped-day reset case (`days_since_last > 1` still hits the `else`). Both sides of the day boundary remain correct; only the erroneous Sunday exclusion is gone.

### Issue #5 — The last song in a playlist never shows up

**How I reproduced it.** `pytest tests/test_playlists.py::test_playlist_returns_all_songs` failed: a 5-song playlist returned only 4 songs. `test_playlist_returns_songs_in_order` also failed because it expected `["Track 1" … "Track 5"]` but got `["Track 1" … "Track 4"]`. I confirmed against the seeded DB too — the last-position song was consistently missing.

**How I found the root cause.** Route `GET /playlists/<id>/songs` → `get_playlist_songs` in `services/playlist_service.py`. The query itself is correct — it joins `playlist_entries`, filters by playlist, and orders by `position` ascending. The bug was in the very last line: the return statement sliced the ordered list with `songs[:-1]`, which drops the final element.

**The root cause.** `return [song.to_dict() for song in songs[:-1]]` — the `[:-1]` slice returns every element *except the last*. Because the query is ordered ascending by `position`, "the last element" is always the highest-position (most recently ordered) song, so the final song in every non-empty playlist was silently omitted. The function's own docstring says "returns all songs in the playlist," so the slice directly contradicts the intended behavior.

**My fix and side-effect check.** Changed `songs[:-1]` to `songs` so all rows are returned. Side-effect check: re-ran `tests/test_playlists.py` — all 3 pass, including `test_empty_playlist_returns_empty_list` (an empty playlist now correctly returns `[]`; note the old `[:-1]` on an empty list also happened to yield `[]`, so the empty case was never the failing one — only non-empty playlists lost a song). Ordering is preserved since I did not touch the `ORDER BY position`.

### Issue #2 — Friends Listening Now shows people from yesterday

**How I reproduced it.** I drove `get_friends_listening_now` directly against the seeded DB for each user. For **kenji** (friends: aaliya, nova) the feed returned **nova, listened 122 minutes ago** — someone from two hours back showing up under "listening *now*." The seed's own comments confirm the intent: recent events (past ~30 min) *should* appear; events "1–14 days ago" should *not*. Nova's own feed hid the bug because all of nova's friends had a fresh (<30 min) event that shadowed their stale ones — the bug only surfaces for a user whose friend's *most recent* event is stale, which is exactly kenji↔nova.

**How I found the root cause.** Route `GET /feed/<id>/listening-now` → `get_friends_listening_now` in `services/feed_service.py`. The query filters `ListeningEvent.listened_at >= cutoff`, where `cutoff = now - RECENT_THRESHOLD`. The logic is sound; the tunable is the module constant. Reading the top of the file, `RECENT_THRESHOLD = timedelta(hours=24)` was clearly the culprit — a 24-hour window is "listened in the last day," which is exactly "people from yesterday," not "listening now."

**The root cause.** `RECENT_THRESHOLD` was set to `timedelta(hours=24)`. "Listening now" is meant to be a live/near-live signal (minutes), but a 24-hour cutoff admits any event within the past day. So a friend who listened hours ago (kenji's feed showing nova at 122 min) was reported as currently listening. The distinction matters because `get_activity_feed` already exists as the *unthresholded* "recent history" view — `listening-now` is supposed to be the short, live window, and the two had collapsed into the same thing.

**My fix and side-effect check.** Changed `RECENT_THRESHOLD` to `timedelta(minutes=30)`, matching the seed data's stated "past 30 minutes" intent for the live feed. After the fix: kenji's feed returns **0** (nova's 122-min event is correctly excluded), while nova's feed still returns its 3 friends whose events are 18/23/28 min old — i.e. the genuinely-recent entries on the *near* side of the boundary are retained. Side-effect check: `get_activity_feed` is untouched and still returns the most-recent-N history regardless of age, so the "recent activity" view keeps working; only the live feed tightened.

### Issue #4 — Notified when a friend added my song to a playlist, but not when they rated it

**How I reproduced it.** Drove the services directly against the seeded DB: `rate_song(darius, <a song shared by simone>, 5)`, then `get_notifications(simone)`. Simone's notification count stayed at **0**, and no `song_rated` entry ever appeared — confirming the reported asymmetry. By contrast `add_to_playlist(...)` on the same data *does* create a `song_added_to_playlist` notification, so the notification plumbing itself works.

**How I found the root cause.** Route `POST /songs/<id>/rate` → `rate_song` in `services/notification_service.py`. Following the hint that this is *architectural, not a typo*, I read `add_to_playlist` and `rate_song` line-by-line side by side. `add_to_playlist` ends with a "notify the sharer unless they did it themselves" block that calls `create_notification`. `rate_song` performs the write (`existing.score = score` / new `Rating` + `commit`) and then simply `return rating` — it never calls `create_notification` at all. The two interaction handlers live in the same file but only one implements the notify step; that missing step is the root cause.

**The root cause.** `rate_song` had no notification logic whatsoever. It correctly upserts the `Rating` and commits, but the "notify the song's original sharer" responsibility that `add_to_playlist` fulfills was never implemented for ratings. So rating a song was silently invisible to the sharer.

**My fix and side-effect check.** After the commit that saves the rating, I added the same guarded notify block used by `add_to_playlist`:

```python
if song.shared_by != user_id:
    create_notification(
        user_id=song.shared_by,
        notification_type="song_rated",
        body=f"{rater.username} rated your song '{song.title}' {score}/5.",
    )
```

I placed it *after* the `db.session.commit()` so the rating is durably persisted before the notification is created (matching `add_to_playlist`, and `create_notification` commits its own transaction). Both the `song` and `rater` objects are already loaded/validated earlier in the function, so no extra queries were needed. The `song.shared_by != user_id` guard mirrors `add_to_playlist` so a user rating their *own* song isn't notified.

Side-effect check: verified against the seeded DB that (a) darius rating simone's song now yields exactly one `song_rated` notification with the expected body, (b) simone rating her *own* song yields zero notifications, and (c) re-rating (score update path) still notifies. I also added a new regression suite `tests/test_notifications.py` (see below) covering all three cases; the whole `pytest tests/` run stays green.

---

## Stretch: Regression Test

`tests/test_notifications.py` is a new suite I wrote specifically for Issue #4 — there was no notification test before. It would have caught the bug at introduction:

- `test_rating_a_song_notifies_the_sharer` — asserts the sharer's notification count increases by 1 and the newest notification is `type == "song_rated"`. Against the pre-fix code this fails with delta `0`.
- `test_rating_your_own_song_does_not_notify` — guards the `song.shared_by != user_id` condition so a future change can't start self-notifying.
- `test_updating_a_rating_still_notifies` — covers the `existing` (re-rate/update) branch, which is easy to miss when adding the notify call only to the insert path.

Run with `pytest tests/test_notifications.py`.

---

## Issue #3 — The same song keeps showing up twice in search

*(This entry goes last because its root cause has a subtle version-dependent nuance I want to explain fully.)*

**How I reproduced it.** Route `GET /songs/search?q=...` → `search_songs`. Following the hint that "the bug is conditional," I searched for songs with different tag counts. The condition that triggers it is **a song with 2+ tags**: the query left-joins `song_tags`, and the join emits one row per matching tag. Songs with 0 or 1 tags produce 1 row (fine); a song with 3 tags produces 3 rows. To *see* the duplication I bypassed the ORM's uniquing and ran the underlying SQL directly:
`SELECT COUNT(*) FROM song LEFT JOIN song_tags ... WHERE title LIKE '%Crown Heights%'` → **3 rows** for the 3-tag song. That is the "second code path": every extra tag is another joined row for the same song.

**How I found the root cause — and an important nuance.** Reading `search_songs`, the `.outerjoin(song_tags, Song.id == song_tags.c.song_id)` is the only thing that could multiply rows, and nothing in the function uses the joined columns — `to_dict()` reads tags through the `Song.tags` relationship, not through this join. So the join is pure dead weight whose *only* effect is row multiplication. The nuance I verified myself (and which the AI's first summary got half-wrong): with the pinned **SQLAlchemy 2.0 legacy `Query.all()`**, a query for a single full entity is automatically de-duplicated by identity, so `search_songs("Crown Heights")` currently returns 1 row *despite* the 3-row join. The duplication is therefore **latent** here — real at the SQL layer (proven above), but masked by ORM uniquing. That masking is fragile: it disappears the moment the code moves to `select()` / `.scalars()` / `.unique()` or a future ORM version, or if the query selected additional columns. Relying on it is a bug waiting to surface.

**The root cause.** `search_songs` joined `song_tags` for no functional reason. The join produces one result row per (song, tag) pair, so any song with more than one tag is represented multiple times in the raw result set. The intended output is one entry per matching song, with its tags nested — which the `song.tags` relationship already provides without any join.

**My fix and side-effect check.** Removed the `.outerjoin(song_tags, ...)` entirely (and the now-unused `Tag`/`song_tags` imports), leaving a plain `title/artist ILIKE` filter over `Song`. This eliminates the duplicate-row source at the SQL level rather than papering over it with `.distinct()` or relying on ORM uniquing. After the fix, `search_songs` for a 3-tag song, a 1-tag song, and a 0-tag song each return exactly 1 result, and each still carries its full `tags` list (loaded via the relationship). Side-effect check: all `tests/test_search.py` cases pass — matching search, no-match empty result, and the no-duplicate assertions for 0/1/3-tag songs — and the full `pytest tests/` run (16 tests) is green.

---

## Summary

All **5** issues fixed, each as its own `fix:` commit on `bugfix/mixtape`, plus a new regression test suite for Issue #4. `pytest tests/` → 16 passed.

### `git log --oneline` (branch `bugfix/mixtape`)

![git log --oneline on bugfix/mixtape](git-log-screenshot.png)

```
b1c647f fix: stop duplicating multi-tag songs in search results
4cb7d85 fix: notify song sharer when their song is rated
6de11dc fix: narrow Friends Listening Now window from 24h to 30 min
de93fe2 fix: return all playlist songs instead of dropping the last one
6add80f fix: remove spurious Sunday exclusion from streak increment
a2fc6a4 docs: add codebase map and reproduction summary
```



