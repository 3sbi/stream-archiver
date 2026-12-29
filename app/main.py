import logging
import os
import subprocess
import time

import psutil

from app.config import Config
from app.kick import kick
from app.recorder import recorder
from app.twitch import twitch
from app.uploader import uploader
from app.wtv import wtv

logger = logging.getLogger(__name__)


def log_memory():
    proc = psutil.Process(os.getpid())

    total = proc.memory_info().rss
    logger.debug(
        "Python: %.1f MB",
        total / 1024 / 1024,
    )

    for child in proc.children(recursive=True):
        try:
            rss = child.memory_info().rss
            total += rss
            logger.debug(
                "  %s (pid=%d): %.1f MB",
                child.name(),
                child.pid,
                rss / 1024 / 1024,
            )
        except psutil.NoSuchProcess:
            pass

    logger.debug("Total (Python + children): %.1f MB", total / 1024 / 1024)


logging.basicConfig(
    level=getattr(logging, Config.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S %z",
    force=True,
)


def check_stream_via_streamlink(url: str) -> bool:
    try:
        result = subprocess.run(
            ["streamlink", "--json", url, "best"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        return result.returncode == 0
    except subprocess.TimeoutExpired:
        logger.warning("Streamlink check timed out")
        return False
    except OSError as exc:
        logger.warning("Streamlink check failed: %s", exc)
        return False


PLATFORMS = {
    "twitch": {
        "url": "https://twitch.tv",
        "emoji": "🟣",
    },
    "kick": {
        "url": "https://kick.com",
        "emoji": "🟢",
    },
    "wtv": {
        "url": "https://w.tv",
        "emoji": "⚪",
    },
}


def get_platform() -> tuple[str, str, str]:
    """Returns (platform_name, channel_name, stream_url)."""
    platform = Config.PLATFORM.lower()
    if platform not in PLATFORMS:
        raise ValueError(
            f"PLATFORM must be one of: {', '.join(PLATFORMS)}, got '{Config.PLATFORM}'"
        )
    url_origin = PLATFORMS[platform]["url"]
    channel_name = Config.channel()
    return platform, channel_name, f"{url_origin}/{channel_name}"


def get_stream_info(platform: str):
    if platform == "kick":
        return kick.get_stream_info()
    if platform == "wtv":
        return wtv.get_stream_info()
    return twitch.get_stream_info()


def main():
    platform, channel_name, url = get_platform()
    emoji = PLATFORMS[platform]["emoji"]
    logger.info(f"{emoji} Watching {platform.capitalize()} channel: {channel_name}")
    logger.debug(
        "Config: "
        f"platform={platform}, "
        f"upload_mode={Config.TELEGRAM_UPLOAD_MODE}, "
        f"segment_time={Config.SEGMENT_TIME}s, "
        f"streamlink_check_interval={Config.CHECK_INTERVAL}s, "
        f"min_free_disk={Config.MIN_FREE_DISK_GB}GiB, "
        f"timezone={Config.TIMEZONE}, "
        f"watermark={Config.TELEGRAM_WATERMARK_TEXT}"
    )
    uploader.start()
    recorder.start_recovery()
    stream_was_live: bool = False
    in_grace_period: bool = False
    grace_period_start: float = 0
    last_title_update: float = 0

    while True:
        try:
            log_memory()
            recorder.start_disk_cleanup()

            if recorder.running:
                try:
                    recorder.check_disk_space()
                except RuntimeError:
                    recorder.stop_recording()
                    stream_was_live = False
                    in_grace_period = False
                    recorder.in_grace_period = False

            live = check_stream_via_streamlink(url)

            if stream_was_live and not recorder.running:
                recorder.stop_recording()
                stream_was_live = False
                in_grace_period = False
                recorder.in_grace_period = False

            if not live and not stream_was_live:
                logger.debug("No stream found for %s", Config.channel())

            # Stream just started
            if live and not stream_was_live:
                if recorder.watcher_running():
                    logger.info(
                        "Previous recording watcher still finalizing, waiting before restart"
                    )
                elif recorder.free_space_gb() < Config.MIN_FREE_DISK_GB:
                    logger.debug("Waiting for free disk space before starting recording")
                else:
                    info = get_stream_info(platform)
                    if info:
                        try:
                            recorder.start_recording(
                                url, info.title, info.startedAt, channel_name
                            )
                        except RuntimeError as exc:
                            if "Disk space low" not in str(exc):
                                raise
                            logger.warning("Recording not started: %s", exc)
                            recorder.start_disk_cleanup()
                        else:
                            logger.info("🚀 LIVE STREAM DETECTED")
                            stream_was_live = True
                            last_title_update = time.time()
                            in_grace_period = False

            # Stream ended or interrupted
            elif not live and stream_was_live:
                if not in_grace_period:
                    in_grace_period = True
                    grace_period_start = time.time()
                    recorder.in_grace_period = True
                    logger.info(
                        "Stream interrupted, waiting %ds before finalizing...",
                        Config.GRACE_PERIOD,
                    )

                if recorder.streamlink and recorder.streamlink.poll() is not None:
                    rc = recorder.streamlink.returncode
                    if rc == 0:
                        logger.info(
                            "Streamlink exited cleanly; waiting %ds for possible stream resume",
                            Config.GRACE_PERIOD,
                        )
                    else:
                        logger.warning(
                            "Streamlink exited unexpectedly (rc=%d); waiting %ds",
                            rc,
                            Config.GRACE_PERIOD,
                        )
                    if not in_grace_period:
                        in_grace_period = True
                        grace_period_start = time.time()
                        recorder.in_grace_period = True

                if time.time() - grace_period_start > Config.GRACE_PERIOD:
                    logger.info("🏁 Grace period expired, stream truly ended")
                    recorder.stop_recording()
                    stream_was_live = False
                    in_grace_period = False
                    recorder.in_grace_period = False

            # Stream still live or was resumed during grace period
            elif live and stream_was_live:
                if in_grace_period:
                    logger.info(
                        "Stream resumed after interruption, continuing recording"
                    )
                    in_grace_period = False
                    recorder.in_grace_period = False

                    if recorder.streamlink and recorder.streamlink.poll() is not None:
                        info = get_stream_info(platform)
                        if info:
                            logger.info("Restarting recorder after stream resume")
                            recorder.restart_recording(url, info.title)
                            last_title_update = time.time()
                # Update title periodically via Twitch API
                if time.time() - last_title_update > Config.METAINFO_CHECK_INTERVAL:
                    info = get_stream_info(platform)
                    if info:
                        recorder.update_title(info.title)
                        last_title_update = time.time()

                # Detect unexpected recorder crash
                if recorder.streamlink and recorder.streamlink.poll() is not None:
                    streamlink_rc = recorder.streamlink.returncode
                    if not in_grace_period:
                        in_grace_period = True
                        grace_period_start = time.time()
                        recorder.in_grace_period = True
                        logger.warning(
                            "Recorder crashed (rc=%d), waiting %ds before finalizing...",
                            streamlink_rc,
                            Config.GRACE_PERIOD,
                        )

        except RuntimeError as exc:
            if "Previous recording watcher is still running" in str(exc):
                logger.warning("%s", exc)
            elif "Disk space low" in str(exc):
                logger.warning("Recording paused: %s", exc)
                recorder.start_disk_cleanup()
            else:
                logger.exception("MAIN LOOP ERROR")
        except Exception:
            logger.exception("MAIN LOOP ERROR")

        time.sleep(Config.CHECK_INTERVAL)


if __name__ == "__main__":
    main()
