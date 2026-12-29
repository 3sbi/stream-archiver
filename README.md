# Twitch/Kick/W.TV to Telegram archiver

Detects when a live stream begins on Twitch, Kick, or W.TV, records it in real time, and archives the recorded segments in a Telegram channel.

Optimized for and tested on low-spec machine (i.e. VPS with 1 GiB RAM and 1 vCPU), requires no more than 220Mb.

## Setup

Copy `.env.example` to `.env` and fill in the values.

### Environment Variables

| Variable                  | Required | Default                    | Description                                                                                                            |
| ------------------------- | -------- | -------------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| `TWITCH_CHANNEL`          | No       | —                          | Twitch channel name to monitor and record                                                                              |
| `KICK_CHANNEL`            | No       | —                          | Kick channel name to monitor and record                                                                                |
| `WTV_CHANNEL`             | No       | —                          | W.TV channel name to monitor and record                                                                                |
| `PLATFORM`                | Yes      | —                          | Streaming platform: `twitch`, `kick`, or `wtv`                                                                         |
| `TWITCH_CLIENT_ID`        | No       | —                          | Twitch app client ID (optional — GraphQL API is used by default)                                                       |
| `TWITCH_CLIENT_SECRET`    | No       | —                          | Twitch app client secret (optional — GraphQL API is used by default)                                                   |
| `TELEGRAM_BOT_TOKEN`      | Yes      | —                          | Bot token from [@BotFather](https://t.me/BotFather)                                                                    |
| `TELEGRAM_CHANNEL_ID`     | Yes      | —                          | Target channel/chat ID or public handle starting with @                                                                |
| `TELEGRAM_API_ID`         | Yes      | —                          | App API ID from [my.telegram.org](https://my.telegram.org)                                                             |
| `TELEGRAM_API_HASH`       | Yes      | —                          | App API hash from [my.telegram.org](https://my.telegram.org)                                                           |
| `TELEGRAM_API_URL`        | No       | `https://api.telegram.org` | Telegram Bot API server URL (use `http://telegram-bot-api:8081` with docker)                                           |
| `TELEGRAM_LOCAL`          | No       | `true`                     | Should always be `true` — allows uploading local files without loading them entirely into memory                       |
| `TELEGRAM_UPLOAD_MODE`    | No       | `video`                    | Upload format: `video` or `document`                                                                                   |
| `TELEGRAM_WATERMARK_TEXT` | No       | —                          | Text to render as a watermark on the video (set to `channel_name` to use the channel name, or leave empty to disable)  |
| `GROUP_SEGMENTS`          | No       | `false`                    | When `true`, segments are collected and sent as a media group once the stream ends or disk space is low                |
| `CHECK_INTERVAL`          | No       | `10`                       | Seconds between live-status checks                                                                                     |
| `GRACE_PERIOD`            | No       | `240`                      | Seconds to wait after a stream interruption or an unexpected recorder crash before finalizing the upload. If the stream resumes within this window, recording continues in the same session (files will be uploaded as the same media group) |
| `MIN_FREE_DISK_GB`        | No       | `2`                        | Minimum free disk space in GiB; recording stops when this is reached                                                   |
| `SEGMENT_TIME`            | No       | `2630`                     | Target segment duration in seconds. Each segment should stay under Telegram's 2 GiB upload limit (~2630s at 6200 kbps) |
| `DB_PATH`                 | No       | `/data/$PLATFORM/recorder.db` | Path to the SQLite database file. Set it explicitly when running several instances of the same platform, otherwise they would share one database |
| `SEGMENTS_DIR`            | No       | `/data/$PLATFORM/segments` | Directory for temporary segment files. Must be unique per instance for the same reason as `DB_PATH`                                         |
| `TIMEZONE`                | No       | `Europe/Moscow`            | Timezone for log timestamps                                                                                            |
| `LOG_LEVEL`               | No       | `INFO`                     | Logging level: `DEBUG`, `INFO`, `WARNING`, `ERROR`                                                                     |

## Running

### Docker (recommended)

Each platform runs as a separate service with its own environment file and data directory.

```bash
docker compose up -d
```

### Group upload failures

Recording sessions do not overlap. If the previous watcher is still finalizing
uploads, the main loop retries starting the next recording on later polls.

Recording stops when free space reaches `MIN_FREE_DISK_GB`, before flushing collected
segments. The main loop also checks disk space while an upload is running. Recording
can start again after space is available and the previous watcher has finished.

If free space is already below `MIN_FREE_DISK_GB` when a stream is detected (or at
any poll), the recorder uploads leftover segments that are neither uploaded nor
blocked in `group_upload_attempts`, in the background, until enough space is freed.
It does not log an error or start a new recording while space is low. If no
uploadable segments remain, free space must be reclaimed manually (see below).

Completed files larger than 2,000,000,000 bytes trigger an early flush and are
split with FFmpeg without re-encoding.
Every part is checked against that limit before sending. Splitting needs temporary
space for a copy of the source; if space is insufficient or splitting fails, the
original is retained. The original is deleted only after every part is confirmed
uploaded. Empty files are rejected.

Main-channel batches are recorded in SQLite's `group_upload_attempts` table before
sending. Each file is attempted once, including across restarts. A timeout or lost
response may mean Telegram accepted the album, so failed attempts keep their local
files and are not automatically retried. This also applies to confirmed failures.
For HTTP errors during album uploads, the logs include the response status and
body from the API server; check these for the reason the request failed.
Blocked files are excluded from later batches, so they do not prevent newer files
from uploading. They remain on disk until handled manually.

On startup, segments left in `SEGMENTS_DIR` by previous runs are scanned and queued
for upload if they are absent from both `uploaded_segments` and
`group_upload_attempts`. Recovery runs in the background, groups files by session
when `GROUP_SEGMENTS=true`, and skips the session currently being recorded. Captions
come from the matching `streams` row; when that row is missing, the session name and
its embedded timestamp are used instead.

Verify the affected album in the main channel before retrying. If it is absent,
stop that recorder instance and remove only the affected filenames from
`group_upload_attempts` in its database. Retain the files and the
`uploaded_segments` records. The next start will recover them.
For a split file, verify its parts too: attempts use the original filename and
`<original-stem>_partNNNN.mp4` filenames. Retain confirmed part records to avoid
resending them during a retry.

### Tests

```bash
uv run python -m unittest discover -s tests
uv run ruff check app plugins tests
```

Regression tests use temporary SQLite databases and mock Telegram requests.

### Manually

##### Requirements

- Python 3.14+
- ffmpeg
- Telegram Bot API server

```bash
pip install -r requirements.txt
TWITCH_CHANNEL=xqc PLATFORM=twitch python -m app.main
```
