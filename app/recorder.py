import logging
import os
import re
import shutil
import subprocess
import threading
import time
import traceback
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from app.config import Config
from app.database import db
from app.telegram_sender import MAX_UPLOAD_SIZE
from app.uploader import uploader

logger = logging.getLogger(__name__)

# Telegram allows max 10 files per group upload
MAX_GROUP_UPLOAD_SIZE = 10
# Re-enqueue if upload hasn't completed within this many multiples of SEGMENT_TIME
STALE_UPLOAD_MULTIPLIER = 3
# Files recovered at startup were written as <session>_<number>.mp4
SEGMENT_FILE_RE = re.compile(r"^(?P<session>.+)_(?P<number>\d+)\.mp4$")
# Sessions created by start_recording() contain this timestamp
SESSION_TIMESTAMP_RE = re.compile(
    r"_(?P<timestamp>\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})$"
)


class Recorder:
    def __init__(self) -> None:
        Path(Config.SEGMENTS_DIR).mkdir(parents=True, exist_ok=True)
        self.running: bool = False
        self.in_grace_period: bool = False
        self.current_session: str | None = None
        self.current_title: str | None = None
        self.started_at: str = ""
        self.streamlink: subprocess.Popen[bytes] | None = None
        self.ffmpeg: subprocess.Popen[bytes] | None = None
        self._watcher_thread: threading.Thread | None = None
        self._pipeline_lock = threading.Lock()
        self._cleanup_lock = threading.Lock()
        self._cleanup_thread: threading.Thread | None = None
        self._queued_uploads: set[str] = set()

    def free_space_gb(self) -> float:
        usage = shutil.disk_usage(Config.SEGMENTS_DIR)
        return usage.free / 1024 / 1024 / 1024

    def check_disk_space(self) -> None:
        free = self.free_space_gb()
        logger.debug(
            f"Disk space check: {free:.2f}GB free (min={Config.MIN_FREE_DISK_GB}GB)"
        )
        if free < Config.MIN_FREE_DISK_GB:
            logger.warning(f"Disk space low ({free:.2f}GB)")
            raise RuntimeError(f"Disk space low ({free:.2f}GB)")

    def start_disk_cleanup(self) -> None:
        """Upload pending segments in the background when free space is low.

        Does nothing while recording or finalization is active, since those paths
        already flush segments, or when a cleanup is already running.
        """
        if self.free_space_gb() >= Config.MIN_FREE_DISK_GB:
            return
        with self._cleanup_lock:
            if (
                self.running
                or self.watcher_running()
                or (self._cleanup_thread is not None and self._cleanup_thread.is_alive())
            ):
                return
            self._cleanup_thread = threading.Thread(
                target=self._cleanup_pending_segments,
                name="disk-cleanup",
                daemon=True,
            )
            self._cleanup_thread.start()

    def _cleanup_pending_segments(self) -> None:
        try:
            free = self.free_space_gb()
            logger.warning(
                "Disk space low (%.2fGB); uploading pending segments to free space",
                free,
            )
            uploaded = set(db.get_uploaded_files())
            attempted = set(db.get_attempted_files())
            candidates: list[tuple[str, Path]] = []
            for path in sorted(Path(Config.SEGMENTS_DIR).glob("*.mp4")):
                match = SEGMENT_FILE_RE.fullmatch(path.name)
                if match and path.name not in uploaded and path.name not in attempted:
                    candidates.append((match["session"], path))
            if not candidates:
                logger.warning("No uploadable segments found to free disk space")
                return

            streams = db.get_streams()
            logger.info("Disk cleanup: %d pending segment(s) to upload", len(candidates))
            if Config.GROUP_SEGMENTS:
                for offset in range(0, len(candidates), MAX_GROUP_UPLOAD_SIZE):
                    batch: list[tuple[str, str]] = []
                    for session, path in candidates[
                        offset : offset + MAX_GROUP_UPLOAD_SIZE
                    ]:
                        title, started_at = streams.get(session, (None, None))
                        batch.append(
                            (str(path), self.format_caption(title, started_at, session))
                        )
                    self._upload_group_batch(batch, set())
                    if self.free_space_gb() >= Config.MIN_FREE_DISK_GB:
                        break
            else:
                for session, path in candidates:
                    title, started_at = streams.get(session, (None, None))
                    self._enqueue_cleanup_upload(
                        path, self.format_caption(title, started_at, session)
                    )
        except Exception:
            logger.exception("Disk cleanup failed")

    def _enqueue_cleanup_upload(self, path: Path, caption: str) -> None:
        file_str = str(path)
        with self._cleanup_lock:
            if file_str in self._queued_uploads:
                return
            self._queued_uploads.add(file_str)

        def on_uploaded(filename: str, success: bool = False) -> None:
            with self._cleanup_lock:
                self._queued_uploads.discard(filename)

        try:
            uploader.enqueue(file_str, caption, on_uploaded)
        except Exception:
            with self._cleanup_lock:
                self._queued_uploads.discard(file_str)
            raise

    def _build_streamlink_cmd(self, url: str) -> list[str]:
        return [
            "streamlink",
            "--retry-streams",
            "30",
            "--retry-max",
            "0",
            "--stdout",
            "--logformat",
            "{asctime} [{levelname}] {message}",
            "--logdateformat",
            "%Y-%m-%d %H:%M:%S %z",
            url,
            "best",
        ]

    def _build_ffmpeg_cmd(
        self, segment_pattern: str, start_number: int = 1
    ) -> list[str]:
        cmd: list[str] = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-c",
            "copy",
        ]
        cmd += [
            "-f",
            "segment",
            "-segment_time",
            f"{Config.SEGMENT_TIME}",
            "-reset_timestamps",
            "1",
            "-segment_start_number",
            str(start_number),
            "-segment_format",
            "mp4",
            # -movflags is not propagated by the segment muxer to the per-segment mp4
            # muxers, so it has to be passed via segment_format_options
            "-segment_format_options",
            "movflags=+faststart",
        ]
        cmd.append(segment_pattern)
        return cmd

    def _launch_processes(
        self,
        url: str,
        segment_pattern: str,
        start_number: int = 1,
    ) -> None:
        streamlink_cmd = self._build_streamlink_cmd(url)
        ffmpeg_cmd = self._build_ffmpeg_cmd(segment_pattern, start_number)
        self.streamlink = subprocess.Popen(
            streamlink_cmd,
            stdout=subprocess.PIPE,
        )
        assert self.streamlink.stdout is not None
        self.ffmpeg = subprocess.Popen(
            ffmpeg_cmd, stdin=self.streamlink.stdout
        )
        # Important: the parent must not keep an extra copy of the pipe open.
        self.streamlink.stdout.close()
        self.running = True

    def watcher_running(self) -> bool:
        return self._watcher_thread is not None and self._watcher_thread.is_alive()

    def start_recording(self, url: str, title: str, started_at: str, channel_name: str):
        # shortcut: starts wait for final uploads, isolate session state to allow overlap.
        if self.watcher_running():
            raise RuntimeError(
                "Previous recording watcher is still running; retry later"
            )
        self.check_disk_space()
        uploader.reset_thread_anchor()
        self.current_title = title
        self.started_at = started_at
        self.current_session = datetime.now(UTC).strftime(
            f"{channel_name}_%Y-%m-%dT%H-%M-%S"
        )
        db.create_stream(self.current_session, title, started_at)
        segment_pattern: str = os.path.join(
            Config.SEGMENTS_DIR, f"{self.current_session}_%d.mp4"
        )
        self._launch_processes(url, segment_pattern)
        self._start_watcher_thread()
        if self.streamlink and self.ffmpeg:
            logger.info(
                f"Recording started: {title} | free={self.free_space_gb():.2f}GB | pid_streamlink={self.streamlink.pid} pid_ffmpeg={self.ffmpeg.pid}"
            )

    def update_title(self, title: str) -> None:
        if self.current_title != title and self.current_session:
            logger.info(f'Stream title changed: "{self.current_title}" → "{title}"')
            self.current_title = title
            db.update_title(self.current_session, title)

    def _start_watcher_thread(self) -> None:
        if self._watcher_thread is not None and self._watcher_thread.is_alive():
            logger.warning("Watcher thread already running, skipping duplicate start")
            return
        self._watcher_thread = threading.Thread(
            target=self.segment_watcher, daemon=True
        )
        self._watcher_thread.start()

    def start_recovery(self) -> None:
        threading.Thread(
            target=self.recover_unuploaded_segments,
            name="segment-recovery",
            daemon=True,
        ).start()

    def stop_recording(self) -> None:
        self.running = False
        self._stop_pipeline()
        if self.current_session:
            ended_at = datetime.now(UTC).isoformat()
            db.finish_stream(self.current_session, ended_at)
        if self._watcher_thread and self._watcher_thread.is_alive():
            self._watcher_thread.join(timeout=60)
            if self._watcher_thread.is_alive():
                logger.warning("Watcher thread did not exit within 60s")
        if self._watcher_thread is not None and not self._watcher_thread.is_alive():
            self._watcher_thread = None
        logger.info("Recording stopped")

    def _stop_pipeline(self, timeout: int = 30) -> None:
        with self._pipeline_lock:
            streamlink = self.streamlink
            ffmpeg = self.ffmpeg
            # Stop producer first
            if streamlink and streamlink.poll() is None:
                streamlink.terminate()
                try:
                    streamlink.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    logger.warning("Streamlink did not stop, killing")
                    streamlink.kill()
                    streamlink.wait()
            # Streamlink is gone, so FFmpeg should receive EOF and finalize the MP4.
            if ffmpeg and ffmpeg.poll() is None:
                try:
                    ffmpeg.wait(timeout=timeout)
                    logger.info("FFmpeg finalized cleanly (rc=%d)", ffmpeg.returncode)
                except subprocess.TimeoutExpired:
                    logger.warning(
                        "FFmpeg did not finalize within %ds, terminating",
                        timeout,
                    )
                    ffmpeg.terminate()
                    try:
                        ffmpeg.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        logger.warning("FFmpeg did not stop, killing")
                        ffmpeg.kill()
                        ffmpeg.wait()
            self.streamlink = None
            self.ffmpeg = None

    def restart_recording(self, url: str, title: str):
        self._stop_pipeline()
        filenames = {
            f.name
            for f in Path(Config.SEGMENTS_DIR).glob(f"{self.current_session}_*.mp4")
        }
        # Successfully uploaded files may already have been deleted from disk.
        filenames.update(db.get_uploaded_files())
        pattern = re.compile(rf"{re.escape(self.current_session)}_(\d+)\.mp4")
        segments: list[int] = [
            int(match[1])
            for filename in filenames
            if (match := pattern.fullmatch(filename))
        ]
        start_number = max(segments) + 1 if segments else 1

        segment_pattern: str = os.path.join(
            Config.SEGMENTS_DIR, f"{self.current_session}_%d.mp4"
        )
        self._launch_processes(url, segment_pattern, start_number)
        logger.info(
            f"Recording restarted: {title} | segment_start_number={start_number}"
        )

    def segment_watcher(self) -> None:
        session = self.current_session
        uploaded = {str(Path(Config.SEGMENTS_DIR) / f) for f in db.get_uploaded_files()}
        if not session:
            return
        if Config.GROUP_SEGMENTS:
            self._group_watcher(session, uploaded)
        else:
            self._individual_watcher(session, uploaded)

    def _individual_watcher(self, session: str, uploaded: set[str]) -> None:
        pending: dict[str, float] = {}
        lock = threading.Lock()

        def on_uploaded(filename: str, success: bool = False) -> None:
            with lock:
                pending.pop(filename, None)
                if success:
                    uploaded.add(filename)

        stale_threshold = Config.SEGMENT_TIME * STALE_UPLOAD_MULTIPLIER

        while self.running:
            try:
                files = sorted(Path(Config.SEGMENTS_DIR).glob(f"{session}_*.mp4"))
                now = time.time()
                for file in files:
                    age = now - file.stat().st_mtime
                    if age < Config.SEGMENT_TIME:
                        continue
                    with lock:
                        if str(file) in uploaded:
                            continue
                        if str(file) in pending:
                            if now - pending[str(file)] < stale_threshold:
                                continue
                            logger.warning(
                                "_individual_watcher: retrying stale upload %s",
                                file.name,
                            )
                            pending.pop(str(file), None)
                    caption = self.build_caption()
                    logger.debug(
                        "_individual_watcher: queuing %s for upload", file.name
                    )
                    uploader.enqueue(str(file), caption, on_uploaded)
                    with lock:
                        pending[str(file)] = now
                time.sleep(10)
            except OSError, ValueError:
                logger.error("_individual_watcher error")
                traceback.print_exc()
                time.sleep(10)
        self.upload_remaining(uploaded, pending, lock, session=session)

    def _group_watcher(self, session: str, uploaded: set[str]) -> None:
        group: list[tuple[str, str]] = []

        while self.running:
            try:
                self._collect_new_segments_for_group(session, uploaded, group)
                self._flush_group_if_needed(group, uploaded)
                time.sleep(10)
            except OSError, ValueError:
                logger.error("_group_watcher error")
                traceback.print_exc()
                time.sleep(10)

        self._finalize_stream(group, uploaded, session)

    def _collect_new_segments_for_group(
        self, session: str, uploaded: set[str], group: list[tuple[str, str]]
    ) -> None:
        files = sorted(Path(Config.SEGMENTS_DIR).glob(f"{session}_*.mp4"))
        group_paths = {f for f, _ in group}
        now = time.time()
        for file in files:
            file_str = str(file)
            if file_str in uploaded or file_str in group_paths:
                continue
            age = now - file.stat().st_mtime
            if age < Config.SEGMENT_TIME:
                continue
            caption = self.build_caption()
            group.append((file_str, caption))
            logger.debug("_group_watcher: collected %s", file.name)

    def _flush_group_if_needed(
        self, group: list[tuple[str, str]], uploaded: set[str]
    ) -> None:
        low_disk = False
        try:
            self.check_disk_space()
        except RuntimeError:
            logger.warning(
                "Low disk space, stopping recording before flushing segments"
            )
            self.running = False
            self._stop_pipeline()
            low_disk = True

        attempted = db.get_attempted_files()
        group[:] = [(p, c) for p, c in group if Path(p).name not in attempted]
        while group and (
            low_disk
            or len(group) >= MAX_GROUP_UPLOAD_SIZE
            or any(Path(p).stat().st_size > MAX_UPLOAD_SIZE for p, _ in group)
        ):
            batch = group[:MAX_GROUP_UPLOAD_SIZE]
            uploaded_paths = self._upload_group_batch(batch, uploaded)
            attempted = db.get_attempted_files()
            remaining = [
                (p, c)
                for p, c in group
                if p not in uploaded_paths and Path(p).name not in attempted
            ]
            if remaining == group:
                logger.warning("Group upload made no progress; stopping flush")
                break
            group[:] = remaining
            low_disk = self.free_space_gb() < Config.MIN_FREE_DISK_GB

    def _finalize_stream(
        self, group: list[tuple[str, str]], uploaded: set[str], session: str
    ) -> None:
        self._stop_pipeline()

        files = sorted(Path(Config.SEGMENTS_DIR).glob(f"{session}_*.mp4"))
        group_paths = {f for f, _ in group}
        for file in files:
            file_str = str(file)
            if file_str in uploaded or file_str in group_paths:
                continue
            caption = self.build_caption()
            group.append((file_str, caption))
            logger.debug("_finalize_stream: collected remaining segment %s", file.name)

        logger.info(
            "_finalize_stream: uploading %d remaining segments in batches of %d",
            len(group),
            MAX_GROUP_UPLOAD_SIZE,
        )

        attempted = db.get_attempted_files()
        group[:] = [(p, c) for p, c in group if Path(p).name not in attempted]
        while group:
            batch = group[:MAX_GROUP_UPLOAD_SIZE]
            uploaded_paths = self._upload_group_batch(batch, uploaded)
            attempted = db.get_attempted_files()
            remaining = [
                (p, c)
                for p, c in group
                if p not in uploaded_paths and Path(p).name not in attempted
            ]
            if remaining == group:
                logger.warning("Group upload made no progress; keeping local files")
                break
            group[:] = remaining

    def _upload_group_batch(
        self, batch: list[tuple[str, str]], uploaded: set[str]
    ) -> set[str]:
        if not batch:
            return set()

        if len(batch) > 1:
            first_path, first_caption = batch[0]
            batch[0] = (
                first_path,
                re.sub(r"\n\nPart №\d+", "", first_caption, count=1),
            )

        uploaded_paths = uploader.upload_group(batch)
        uploaded.update(uploaded_paths)
        return uploaded_paths

    def upload_remaining(
        self,
        uploaded: set[str],
        pending: dict[str, float],
        lock: threading.Lock,
        session: str | None = None,
    ) -> None:
        if session is None:
            session = self.current_session

        self._stop_pipeline()

        files = sorted(Path(Config.SEGMENTS_DIR).glob(f"{session}_*.mp4"))
        logger.info(
            "upload_remaining: found %d total segments for %s", len(files), session
        )

        remaining: list[Path] = []
        for file in files:
            with lock:
                if str(file) not in uploaded and str(file) not in pending:
                    remaining.append(file)

        logger.info("upload_remaining: uploading %d remaining segments", len(remaining))
        for file in remaining:
            caption = self.build_caption()
            uploader.enqueue(str(file), caption)

    def recover_unuploaded_segments(self) -> None:
        """Upload segments left on disk by previous runs.

        Discovery is intentionally global here: the regular watcher only looks at
        the session it is currently recording, so files from an older session are
        otherwise never seen after a container restart.
        """
        uploaded = {Path(name).name for name in db.get_uploaded_files()}
        attempted = set(db.get_attempted_files())
        streams = db.get_streams()
        candidates: dict[str, list[tuple[int, Path]]] = {}

        for path in sorted(Path(Config.SEGMENTS_DIR).glob("*.mp4")):
            match = SEGMENT_FILE_RE.fullmatch(path.name)
            if not match:
                continue
            if path.name in uploaded or path.name in attempted:
                continue
            session = match["session"]
            if session == self.current_session:
                continue
            candidates.setdefault(session, []).append((int(match["number"]), path))

        if not candidates:
            logger.info("No unuploaded segments found to recover")
            return

        logger.info(
            "Recovering unuploaded segments from %d session(s)", len(candidates)
        )
        for session, segments in sorted(candidates.items()):
            if session == self.current_session:
                continue
            title, started_at = streams.get(session, (None, None))
            caption = self.format_caption(title, started_at, session)
            segments.sort(key=lambda item: item[0])
            if Config.GROUP_SEGMENTS:
                self._recover_group_segments(session, segments, caption)
            else:
                for _, path in segments:
                    if session == self.current_session:
                        break
                    uploader.enqueue(str(path), caption)

    def _recover_group_segments(
        self, session: str, segments: list[tuple[int, Path]], caption: str
    ) -> None:
        batch: list[tuple[str, str]] = []
        for _, path in segments:
            if session == self.current_session:
                break
            batch.append((str(path), caption))
            if len(batch) >= MAX_GROUP_UPLOAD_SIZE:
                self._flush_recovered_group(batch, session)
                batch = []
        if batch and session != self.current_session:
            self._flush_recovered_group(batch, session)

    def _flush_recovered_group(
        self, batch: list[tuple[str, str]], session: str
    ) -> None:
        sent = self._upload_group_batch(batch, set())
        if len(sent) != len(batch):
            pending = [Path(path).name for path, _ in batch if path not in sent]
            logger.warning(
                "Recovery upload incomplete for %s; keeping local files: %s",
                session,
                pending,
            )

    @staticmethod
    def format_caption(
        title: str | None, started_at: str | None, session: str | None = None
    ) -> str:
        date: datetime | None = None
        if started_at:
            try:
                date = datetime.fromisoformat(started_at).astimezone(
                    ZoneInfo(Config.TIMEZONE)
                )
            except (TypeError, ValueError):
                date = None
        if date is None and session:
            match = SESSION_TIMESTAMP_RE.search(session)
            if match:
                try:
                    date = datetime.strptime(
                        match["timestamp"], "%Y-%m-%dT%H-%M-%S"
                    ).replace(tzinfo=ZoneInfo(Config.TIMEZONE))
                except ValueError:
                    date = None
        if date is None:
            date = datetime.now(ZoneInfo(Config.TIMEZONE))
        if not title and session:
            title = SESSION_TIMESTAMP_RE.sub("", session)
        caption = f"{title or Config.channel()}\n{date.strftime('%d.%m.%Y')}"
        return caption[:1024]

    def build_caption(self) -> str:
        return self.format_caption(
            self.current_title, self.started_at, self.current_session
        )


recorder = Recorder()
