# AGENTS.md

## Commands & toolchain
- Python 3.14 is mandatory (`requires-python >=3.14`, `.python-version`); code uses PEP 758 `except OSError, ValueError:` syntax.
- Tests: `uv run python -m unittest discover -s tests` (focus with `-k <test_name>`); lint: `uv run ruff check app plugins tests`.
- `pyproject.toml`/`uv.lock` provide ruff for local checks; Docker installs pinned `requirements.txt` instead (streamlink 8.6.1 vs 8.4.0 in `uv.lock`).
- `test_real_ffmpeg_split_preserves_duration_and_checks_each_upload_size` invokes real `ffmpeg`/`ffprobe`; all other tests use temp SQLite DBs and mock `requests.post`.

## Config & import side effects
- `app/config.py` calls `load_dotenv()` and reads `PLATFORM`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID` with `os.environ[...]` at import; importing any `app.*` module without them raises `KeyError`. `DB_PATH`/`SEGMENTS_DIR` default to `/data/$PLATFORM/{recorder.db,segments}` — set unique paths for multiple instances of the same platform.
- Module-level singletons create files/dirs on import: `db = Database()` (SQLite tables), `recorder = Recorder()` (`SEGMENTS_DIR`), `telegram = TelegramSender()` (logs channel), `uploader = UploadWorker()`. `tests/test_group_upload.py` patches `dotenv.load_dotenv` and injects a minimal env before importing, then patches `app.<module>.db`/`telegram`/`uploader` and closes DB connections via `unittest.addModuleCleanup`.
- `.env.example` sets values that differ from code defaults (`GROUP_SEGMENTS=true`, `CHECK_INTERVAL=15`, `MIN_FREE_DISK_GB=3`) and defines `METAINFO_CHECK_INTERVAL` and `TELEGRAM_SECOND_CHANNEL_ID` (absent from README's table); `app/config.py` is authoritative.

## Wiring & deployment
- Entrypoint `python -m app.main`: poll loop uses `streamlink --json <url> best` for live detection, then `app/{twitch,kick,wtv}` for title/start time. Twitch uses unauthenticated GraphQL unless both `TWITCH_CLIENT_ID` and `TWITCH_CLIENT_SECRET` are set (then Helix).
- `app/recorder.py` pipes `streamlink --stdout ... best` into `ffmpeg -c copy -f segment` (default 2630s segments, `+faststart`) writing `<channel>_<timestamp>_<n>.mp4`; a daemon watcher hands files to `app/uploader.py` → `app/telegram_sender.py` (`sendVideo`/`sendDocument`/`sendMediaGroup` with `file://` paths; default `TELEGRAM_API_URL=https://api.telegram.org`).
- `GROUP_SEGMENTS=true` batches up to 10 files per album and flushes on stream end, low disk, or >2 GB file; `false` enqueues each segment individually.
- `plugins/wtv.py` is a sideloaded Streamlink plugin (Dockerfile copies it to `/root/.local/share/streamlink/plugins/wtv.py`); manual runs must sideload it too or W.TV fails.
- `docker-compose.yml` runs `telegram-bot-api` (aiogram, `TELEGRAM_API_ID`/`API_HASH`, `TELEGRAM_LOCAL=true`, `./data:/data`) plus three archiver services overriding only `PLATFORM`; Docker needs `TELEGRAM_API_URL=http://telegram-bot-api:8081`.

## Upload safety (do not "fix" by auto-retrying)
- SQLite tracks `streams`, `uploaded_segments`, and `group_upload_attempts`. `claim_group_upload` records a one-shot claim in a separate atomic transaction; a timeout or lost response may mean Telegram accepted the album, so failed/claimed files are kept on disk and **never auto-retried**, even across restarts.
- Files >2 GB are split copy-only with FFmpeg into `_partNNNN.mp4` parts; the original is deleted only after all parts are confirmed uploaded.
- On startup, `recover_unuploaded_segments()` scans `SEGMENTS_DIR` for `<session>_<n>.mp4` absent from both `uploaded_segments` and `group_upload_attempts` (excluding the active session) and queues them for upload.
- Manual retry: verify the album in Telegram, stop the instance, delete only the affected filenames from `group_upload_attempts` (check original and `_partNNNN.mp4` rows for splits), keep files and `uploaded_segments` rows, then restart.
- Sessions do not overlap: while the previous watcher is still finalizing uploads, `start_recording()` raises `RuntimeError` and the main loop retries on later polls.
