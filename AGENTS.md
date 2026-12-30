# Shipping changes to peteamdpc

A request to implement a TopSignal change includes deployment to peteamdpc by
default. Make the change in the local checkout, test it, review the diff, then use
`npm run release -- ship` to commit, push and deploy exactly the intended change.
Follow [the runbook](docs/releasing.md), preserve unrelated work and keep the local
app closed. Verify the served page before telling the user to refresh peteamdpc.
Report the release lane and timing.

For display changes, run focused regressions and `npm run preview:release`
before shipping. Inspect the relevant screenshots in the reported folder.
This builds production assets in isolation, uses fixture data in headless
Chromium and leaves the local app closed. See [the runbook](docs/releasing.md)
for setup, safe OHLCV samples and the scope of the browser checks.
Keep display edits separate from unrelated changes. Let `ship` compare both
serving commits and select the lane. Never force a fast publication, bypass a
gate, auto-approve a research gap or manually rearm trading during a release.
Only the verified full-switch workflow may continue an already-running,
opted-in pinned Practice bot for its remaining owner-approved dates. Never
invoke the continuation separately or retry an uncertain start. For a dashboard release,
report when backend CI is still running and check its eventual result. Report
push-to-verified time separately from waits, retries and measured downtime.

For every push or deployment, use the following PR template. Put it in the PR
description when using a PR. For a direct push, including `release -- ship`,
put it in the commit body after a short subject and a blank line. Fill in each
Markdown heading with details specific to the change.

- `## What changed` — Summarize the edits in plain language.
- `## Why` — Explain the problem or reason for the change.
- `## Impact` — Describe what users, operators, or developers will experience.
- `## Validation` — List the checks run and their results. Identify any checks
  still pending at push time.

If the user asks to prepare and hold for “okay deploy”, push and stage with
`--prepare-only`, then resume the prepared SHA on approval. Surface a research
wait promptly and follow the runbook for release-specific approval.

Honor a narrower request such as “local only” or “don't deploy”. Questions, plans
and reviews call for an answer. Approval to cut research windows short applies
only to the specific release the user approved.

# Running TopSignal on the viewing PC

For requests to run TopSignal locally on this PC, use `npm start`. It refreshes the local Expenses calendar from peteamdpc, runs checkout code on 5174 and opens the Bot page for account 29593203. Port 4173 serves the deployed host dashboard.

# Storage rules for TopSignal

Current architecture: see the [November 13 maintenance receipt](docs/audits/2026-11-13/storage-maintenance.md).
Local PostgreSQL on peteamdpc is the sole execution authority. The application,
trusted-device authentication, independent recorder, Discord reader and backup
helper now use protected local stores. Journal is removed and archived; the
compact-record mirror is retired, its task disabled, capture triggers disabled,
outbox empty and dedicated logins NOLOGIN. Authority/cloud fences remain enabled.
Historical environments and cloud data are recovery material, never fallbacks.
Verify live state and dated receipts; the earlier health audit is a baseline,
not the current architecture or proof that final acceptance is complete.

Follow the [retirement/recovery procedure](docs/supabase-retirement.md). Preserve
encrypted host/off-device Journal archives, historical tables/migrations and
cloud audit records. Release 87 cannot accept the new migration ledger or retired
mirror state; do not blindly roll back to it or reenable the old sync task.
Keep the API and independent recorder tasks at scheduler priority 4; optional
derivation/backup work remains lower priority. Keep collection independent of
bot arm state, account selection and browser/development-PC availability.

Read [the Supabase storage policy](docs/supabase-storage-policy.md) before changing
historical-data imports, backtest persistence, database migrations, retention,
or deployment storage.

- Keep Databento archives, bulk historical candles, Parquet files, and replay
  arrays on the backend filesystem under `TOPSIGNAL_DATABENTO_CACHE_DIR`.
  Use `backend/tools/build_databento_cache.py`; do not populate the legacy
  `databento_*` PostgreSQL tables or restore their historical rows to Supabase.
- Preserve the SQLite-only relational import guard and local replay behavior.
  New symbols, timeframes, and datasets follow the same filesystem policy.
- Keep authoritative accounts, journals, trades, credentials, bot configuration
  and saved results in the application database; preserve existing cloud mirror
  and audit records. Never use the mirror as an execution fallback. Keep raw
  depth, worker evidence and trade-progress recordings on the backend filesystem
  with verified off-device backups. Do not persist full input candle series
  inside result JSON or add unbounded historical caches to cloud tables.
- Before bulk database writes, inspect storage usage and estimate growth.
  Do not silently upgrade billing, disable spend caps, or purge user/audit data.
  Destructive cleanup requires explicit user authorization and a verified backup.
- Keep original Databento source archives with the cache and back them up off
  device. Git and Supabase backups do not include these ignored local files.
- Check backup scope as well as freshness: a focused recording snapshot does not
  replace full-cache or PostgreSQL disaster recovery. Do not enable disabled
  schedules or launch heavy backup scans during read-only health checks.

# Trading clip editing style

Use the final **Day 11 HD** chart edit as the default for recorded trades unless
the user requests a change. The local reference is
`~/Videos/TikTok Uploads/2026-12-21 MNQ Short/Day 11 - December 21 - 33s HD.mp4`.
The music is added in TikTok Studio.

## Capture the closing screenshots

For each new trade edit, open https://topstepx.com/stats in the user's
signed-in browser and capture two fresh, full-resolution PNGs yourself.
If sign-in is required, let the user sign in and then resume capture.

1. Capture the P&L calendar for the trade's month with the correct trading
   date, daily result, weekly totals and monthly P&L visible.
2. Expand the account dropdown and capture all five XFA labels and balances
   together without switching accounts.

Verify both screenshots match the trade before finishing the video. Never
reuse screenshots from a previous trade. Keep private originals outside
the upload folder and mask every account number before scaling or export.

## Recording and 33-second edit

- For Streamlabs trade recordings, use a 1080 × 1920 canvas and matching output at 60 fps. Record MP4 with NVIDIA NVENC H.264, CQP 8, preset P7, High Quality tuning, full-resolution two-pass encoding and High profile. Preserve the `TopstepX - Left Chart` crop and framing, and use Lanczos scale filtering on its Window Capture source. Reapply these defaults if the recording profile or scene is recreated.
- Use the original recording whenever available. Preserve its framing, native resolution, frame rate and color settings unless the user requests a change. If the trade went unrecorded, follow the revised Day 14 workflow below.
- Prioritize chart legibility over file size. For H.264 MP4 exports, use x264 CRF 8 with the slow preset as the quality baseline. Compare chart labels and candle edges against the source at native size, and apply mild sharpening only when it improves readability without visible halos.
- Use 30 seconds of chart footage followed by exactly 3 seconds of the two screenshots together. At 60 fps this is 1,800 chart frames and 180 ending frames.
- Show the full recorded trade in one continuous shot, with no jump cuts or skipped stretches. Ease into a steady time-lapse during the hold and smoothly return to real time before the exit. Allow time for any pans or zooms in the recording so viewers can follow the chart.
- Ease down to slightly faster than real time around the entry so viewers can see the pending order fill and the position open. For the exit, return to real time before price reaches the stop-loss or take-profit and stay there through the fill so viewers can see the position close.
- When the recording allows, time the exit fill at 28.5 seconds and hold the closed position at real speed for 1.5 seconds.

## Missing recording — revised Day 14 chart reconstruction

Use the **revised Day 14** cut for candle styling and movement whenever a trade
went unrecorded. The reference is
`~/Videos/TikTok Uploads/2026-12-24 MNQ Short/Day 14 - December 24 - 33s HD.mp4`.
Start in `~/Videos/Trade Editing/2026-12-24 MNQ Replay/Movement revision/`.
The parent folder contains the earlier, overly smooth cut.

Read `Movement notes.md`. Copy the Python scripts, `track11.txt`, `track12.txt`,
`d12-26.png` and `ref-496.png` into a new trade folder. Before running them,
adapt the session, contract, segments, direction, size, levels, order events,
camera framing and assertions to the new trade. Use fresh cache and output
paths and remove Day 14's file replacement logic from the delivery step.

1. **Identify the trade.** Adapt `evidence.py` to read peteamdpc's
   `trade-progress-v1/progress.sqlite3` in read-only mode. Match the XFA
   leader, owner, exact delivery contract and session across positions, order
   events, fills and copy links. Use the leader's size and P&L alone.
   Reconcile net P&L after fees and commissions with the calendar. Use
   `America/New_York` for chart times and the calendar trading date for the
   caption. Evening fills can fall on the previous calendar day.
2. **Rebuild the candles.** Find the matching `depth-recordings-v1` segments
   by time, including prior chart history and the post-exit hold. Verify
   checksums and coverage. Keep the extracted data under
   `TOPSIGNAL_DATABENTO_CACHE_DIR/trade-review-v1/`. In `timeline.py`, build
   one-minute candles from actual trade prints in provider timestamp order.
   Process every intervening tick through each frame, including during the
   time-lapse. Use broker fills for executions. Report gaps or ambiguous
   matches to the user. Never invent price action or fills.
3. **Match the revised Day 14 candles.** Use `skin.py` with Pillow and NumPy.
   Place the 1080 × 800 chart at y=560 on the black 1080 × 1920 canvas.
   Use solid blue (`#6CB5FD`) bodies when the close is at or above the open
   and white (`#F2F2F2`) bodies otherwise. Keep the matching one-pixel wicks,
   crisp edges and body widths that scale with bar spacing. Match the axes,
   fill markers, live gross P&L and shaded risk box. Combine pending limits
   on the same side at the same price and update the quantity in place.
4. **Match the recorded mouse movements.** Use `motion.py` and `pointer.py`
   with the Day 11 and Day 12 tracks. Adapt their short, uneven drags,
   discrete wheel zooms, small corrections and pauses to the new trade.
   Move the cursor to the price scale for a resize. Let it rest or leave
   the chart during the hold. Between gestures, keep the live candle in
   the same column and shift history left one bar on the first print of
   each new minute. Ease the time-lapse speed only. Avoid continuous camera
   glides, smoothed cursor paths and artificial jitter.
5. **Keep the exit accurate.** Show the new trade's actual order changes,
   levels and fills at their recorded times. Keep the exit visible and omit
   simulated manual-close clicks. Keep “replay” off the chart, title and
   caption. Explain any reconstructed details to the user.
6. **Preview and finish.** Adapt `export.py` for a chart-only preview while
   waiting for screenshots. Use the same `skin.py` renderer for both cuts.
   Compare the motion at playback speed with the revised Day 14 cut. Verify
   that camera changes preserve candle values and execution timing. Adapt
   `day14_final.py`, `render_day14.py` and `verify_day14.py` for the new
   screenshots, masks and event times. Check the exported order changes and
   fills at native size, the voice cues at each limit fill and the exit
   (normally frame 1710 at 28.5 seconds), and all 180 ending frames.
   Save the verified MP4 and `Description.txt` in a new dated folder under
   `~/Videos/TikTok Uploads/`. Follow the ending, sound and draft rules below.

## Final three seconds

- Use `~/Videos/Trade Editing/Ending layout/Approved ending.png` as the layout reference for every recorded or reconstructed trade. Always use fresh PNGs for the actual content. Hold the 1080 × 1920 frame static for the last three seconds (180 frames at 60 fps) with no added text.
- Fill the top 1,000 pixels with `#22262F`. Place the 960 × 921 expanded five-XFA dropdown at x=60, y=20. Capture the 320 × 307 dropdown area at 3× resolution. Fit opaque `#4F525A` masks to the current account numbers before any resizing. Keep all five labels and balances visible.
- Fill the lower 920 pixels with `#2A292F`. Place the 994 × 767 P&L calendar at x=43, y=1050. Center the monthly P&L heading above the native-resolution grid. Keep the month, Monday through Friday and weekly totals. Crop out Sunday and the Today button.
- Compose the two prepared PNGs with `~/Videos/Trade Editing/Ending layout/compose.py` using the masked dropdown, cropped calendar and output PNG paths in that order. Match the reference framing with cropping or background padding and preserve aspect ratios. Inspect an exported frame at full size for alignment, legibility, correct figures and complete account masking.

## Sound and caption

- For every recorded or reconstructed trade, use `~/Videos/Trade Editing/Order filled - Slower and softer.wav`. The file already has 0.9× speed, natural pitch and a 5 dB volume reduction. Use it as-is, including when adapting older editing scripts.
- Check the source audio first and replace any existing fill announcements. Start “Order filled” on the first frame of each distinct limit fill, including entries and scale-ins, and on the frame where the position closes. Use one cue for contracts filled together and one for a limit that also closes the position. Skip pending orders, changes and cancellations. Verify each cue against the exported frames.
- Keep the voice in the MP4. Use TikTok Sounds for the standard version of “snowfall” by Øneheart & reidenshi at −13 dB with no fade-in. Start the three-second fade-out on the first calendar frame and reach silence on the final frame. Check that the announcement is clear over the music.
- Include a copy-ready caption with every trade video. Match `Day 11 | December 21, 2026 | +$1,298 | +108.75 points #daytrading #nq`. Continue from the last posted trading day. Use the calendar trade date, signed net dollars rounded to whole dollars with the sign before the dollar symbol, and signed points with any fractional points retained. Omit account count and size.

## TikTok Studio drafts

When the user says “get it ready to upload”, “get it ready to be uploaded”
or anything equivalent for a trade video, complete the TikTok Studio draft
without asking for confirmation again. This is standing authorization to
upload the finished clip and caption to `@drewstakex` and save an unpublished
draft. Honor any request to keep the edit local.

1. Use the latest verified MP4 for that trade. Check that the ending shows
   the correct P&L calendar and all five XFA balances with account numbers
   masked. Reuse a matching draft when possible to avoid duplicates.
2. Upload the clip to TikTok Studio and enter the matching caption and
   hashtags from `Description.txt`.
3. Add the standard “snowfall” by Øneheart & reidenshi from the user's
   TikTok Sounds library. Apply the volume and fades in **Sound and caption**
   and keep each slower, softer “Order filled” cue audible.
4. Save the edit and choose **Save draft**. Verify the saved clip, caption
   and sound settings before reporting it ready. Share the draft link when
   available and flag any unfinished steps.

Never publish or schedule a trade video unless the user explicitly asks.
