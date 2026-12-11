"""Chaturbate status, preview, and LL-HLS recording support."""

from __future__ import annotations

import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urljoin, urlsplit

from .base import (
    SiteCheckContext,
    SitePolicy,
    SiteStatus,
    debug_exception,
    debug_log,
    run_ytdlp_status_check,
)


ORIGIN = "https://chaturbate.com"
REFERER = "https://chaturbate.com/"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:160.0) "
    "Gecko/20100101 Firefox/160.0"
)

POLICY = SitePolicy(
    key="chaturbate.com",
    display_name="Chaturbate",
    hosts=("chaturbate.com",),
    referer=REFERER,
)


@dataclass
class Track:
    kind: str
    playlist_url: str
    fragment_path: Path
    seen_segments: set[str] = field(default_factory=set)
    initialized: bool = False
    segment_count: int = 0
    bytes_written: int = 0
    duration_written: float = 0.0


@dataclass(frozen=True)
class ChaturbateDownloadResult:
    status: str
    message: str = ""
    split_requested: bool = False
    output_file: Optional[str] = None


class CurlHTTPError(RuntimeError):
    def __init__(self, status: int, description: str, detail: str):
        self.status = status
        super().__init__(f"{description} failed with HTTP {status}: {detail}")


class StreamEnded(RuntimeError):
    pass


def check_status(url: str, context: SiteCheckContext, check_args: list[str]) -> SiteStatus:
    def handle_error(stderr: str, _stdout: str) -> SiteStatus | None:
        if "room is password protected" in stderr:
            return SiteStatus("private", "🔒 Password protected")
        return None

    if not any(arg.startswith("--impersonate") for arg in check_args):
        check_args = [
            *check_args,
            "--impersonate",
            _impersonation_browser(context.browser),
        ]
    return run_ytdlp_status_check(url, context, check_args, handle_error)


def _redact_urls(text: str) -> str:
    return re.sub(
        r"(https?://[^\s?]+)\?[^\s]+",
        r"\1?<query-redacted>",
        text,
    )


def _run_capture(
    command: list[str],
    *,
    description: str,
    timeout: float,
    subprocess_kwargs: Optional[dict] = None,
) -> bytes:
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=timeout,
            **(subprocess_kwargs or {}),
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"Required executable not found: {command[0]}") from exc

    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", "replace").strip()
        detail = _redact_urls(stderr)
        status_match = re.search(r"returned error:\s*(\d{3})", detail)
        if status_match:
            raise CurlHTTPError(
                int(status_match.group(1)), description, detail[-1200:]
            )
        raise RuntimeError(
            f"{description} failed (exit {result.returncode}): {detail[-1200:]}"
        )
    return result.stdout


def _curl_args(
    curl_path: str,
    user_agent: Optional[str],
) -> list[str]:
    return [
        curl_path,
        "--http2",
        "--fail",
        "--silent",
        "--show-error",
        "--location",
        "--max-time",
        "20",
        "--user-agent",
        user_agent or DEFAULT_USER_AGENT,
        "--header",
        f"Origin: {ORIGIN}",
        "--header",
        f"Referer: {REFERER}",
        "--header",
        "Accept: */*",
    ]


def _impersonation_browser(browser: Optional[str]) -> str:
    target = (browser or "").split(":", 1)[0].strip().lower()
    return target or "firefox"


def _fetch_bytes(
    url: str,
    *,
    curl_path: str,
    user_agent: Optional[str],
    description: str,
    subprocess_kwargs: Optional[dict] = None,
) -> bytes:
    return _run_capture(
        _curl_args(curl_path, user_agent) + [url],
        description=description,
        timeout=25,
        subprocess_kwargs=subprocess_kwargs,
    )


def _extract_playlists(
    page_url: str,
    *,
    ytdlp_path: str,
    user_agent: Optional[str],
    cookie_args: list[str],
    impersonate: str = "firefox",
    subprocess_kwargs: Optional[dict] = None,
) -> list[tuple[str, str]]:
    command = [
        ytdlp_path,
        "--quiet",
        "--no-warnings",
        "--no-playlist",
        "--get-url",
        "--format",
        "bestvideo+bestaudio/best",
        "--impersonate",
        impersonate,
    ]
    if user_agent:
        command.extend(["--user-agent", user_agent])
    command.extend(cookie_args)
    command.append(page_url)
    output = _run_capture(
        command,
        description="yt-dlp stream URL extraction",
        timeout=30,
        subprocess_kwargs=subprocess_kwargs,
    ).decode("utf-8", "replace")
    urls = list(dict.fromkeys(
        line.strip()
        for line in output.splitlines()
        if line.strip().startswith("http")
    ))
    if not urls:
        raise RuntimeError("yt-dlp did not return any stream URLs")

    tracks: list[tuple[str, str]] = []
    for url in urls:
        path = urlsplit(url).path.lower()
        if "audio" in path:
            kind = "audio"
        elif "video" in path:
            kind = "video"
        elif len(urls) == 1:
            kind = "combined"
        else:
            kind = "video" if not any(k == "video" for k, _ in tracks) else "audio"
        tracks.append((kind, url))

    selected: dict[str, str] = {}
    for kind, url in tracks:
        selected.setdefault(kind, url)
    return list(selected.items())


def _parse_media_playlist(
    text: str,
    playlist_url: str,
) -> tuple[Optional[str], list[tuple[str, float]]]:
    init_uri: Optional[str] = None
    segments: list[tuple[str, float]] = []
    pending_duration: Optional[float] = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MAP:"):
            match = re.search(r'URI="([^"]+)"', line)
            if match:
                init_uri = urljoin(playlist_url, match.group(1))
        elif line.startswith("#EXTINF:"):
            value = line.split(":", 1)[1].split(",", 1)[0]
            try:
                pending_duration = float(value)
            except ValueError:
                pending_duration = 0.0
        elif line.startswith("#"):
            continue
        elif pending_duration is not None:
            segments.append((urljoin(playlist_url, line), pending_duration))
            pending_duration = None
    return init_uri, segments


def _append_resource(
    url: str,
    destination: Path,
    *,
    curl_path: str,
    user_agent: Optional[str],
    description: str,
    subprocess_kwargs: Optional[dict] = None,
) -> int:
    payload = _fetch_bytes(
        url,
        curl_path=curl_path,
        user_agent=user_agent,
        description=description,
        subprocess_kwargs=subprocess_kwargs,
    )
    if not payload:
        raise RuntimeError(f"{description} returned an empty response")
    with destination.open("ab") as handle:
        handle.write(payload)
    return len(payload)


def _update_track(
    track: Track,
    *,
    curl_path: str,
    user_agent: Optional[str],
    initial_segments: int = 3,
    subprocess_kwargs: Optional[dict] = None,
) -> float:
    try:
        playlist_data = _fetch_bytes(
            track.playlist_url,
            curl_path=curl_path,
            user_agent=user_agent,
            description=f"{track.kind} playlist",
            subprocess_kwargs=subprocess_kwargs,
        )
    except CurlHTTPError as exc:
        if exc.status == 403:
            raise StreamEnded(f"{track.kind} playlist returned HTTP 403") from exc
        raise

    init_url, segments = _parse_media_playlist(
        playlist_data.decode("utf-8", "replace"), track.playlist_url
    )
    if not segments:
        raise RuntimeError(
            f"The {track.kind} playlist contained no complete EXTINF segments"
        )

    if not track.initialized:
        if not init_url:
            raise RuntimeError(
                f"The {track.kind} playlist did not contain an EXT-X-MAP "
                "initialization URL"
            )
        size = _append_resource(
            init_url,
            track.fragment_path,
            curl_path=curl_path,
            user_agent=user_agent,
            description=f"{track.kind} initialization segment",
            subprocess_kwargs=subprocess_kwargs,
        )
        track.bytes_written += size
        track.initialized = True
        for segment in segments[:-initial_segments]:
            track.seen_segments.add(segment[0])

    added_duration = 0.0
    for segment_url, duration in segments:
        if segment_url in track.seen_segments:
            continue
        size = _append_resource(
            segment_url,
            track.fragment_path,
            curl_path=curl_path,
            user_agent=user_agent,
            description=f"{track.kind} media segment",
            subprocess_kwargs=subprocess_kwargs,
        )
        track.seen_segments.add(segment_url)
        track.segment_count += 1
        track.bytes_written += size
        track.duration_written += duration
        added_duration += duration
    return added_duration


def _mux_tracks(
    tracks: list[Track],
    output: Path,
    *,
    ffmpeg_path: str,
    subprocess_kwargs: Optional[dict] = None,
) -> None:
    command = [ffmpeg_path, "-hide_banner", "-loglevel", "error", "-y"]
    for track in tracks:
        command.extend(["-i", str(track.fragment_path)])

    if len(tracks) == 1:
        command.extend(["-map", "0", "-c", "copy"])
    else:
        video_index = next(
            (i for i, track in enumerate(tracks) if track.kind == "video"), None
        )
        audio_index = next(
            (i for i, track in enumerate(tracks) if track.kind == "audio"), None
        )
        if video_index is None or audio_index is None:
            raise RuntimeError(
                "Expected separate video and audio tracks, but could not identify both"
            )
        command.extend([
            "-map", f"{video_index}:v:0",
            "-map", f"{audio_index}:a:0",
            "-c", "copy",
        ])
    command.extend(["-movflags", "+faststart", str(output)])

    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=120,
            **(subprocess_kwargs or {}),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"FFmpeg muxing failed: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(
            f"FFmpeg muxing failed (exit {result.returncode}): {detail[-1200:]}"
        )


def _probe_video_format(
    path: Path,
    *,
    ffprobe_path: str,
    subprocess_kwargs: Optional[dict] = None,
) -> Optional[tuple[str, int]]:
    try:
        result = subprocess.run(
            [
                ffprobe_path,
                "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height,avg_frame_rate,r_frame_rate",
                "-of", "default=noprint_wrappers=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
            **(subprocess_kwargs or {}),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        debug_exception("Chaturbate", "could not probe captured video format", exc)
        return None

    if result.returncode != 0:
        detail = (result.stderr or "").strip()
        debug_log(
            "Chaturbate",
            f"ffprobe could not read captured video fragments: {detail[:1000]}",
        )
        return None

    fields = dict(
        line.split("=", 1)
        for line in result.stdout.splitlines()
        if "=" in line
    )
    try:
        width = int(fields["width"])
        height = int(fields["height"])
    except (KeyError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None

    fps = 0
    for field_name in ("avg_frame_rate", "r_frame_rate"):
        try:
            rate = float(Fraction(fields[field_name]))
        except (KeyError, ValueError, ZeroDivisionError):
            continue
        if rate > 0:
            fps = round(rate)
            break
    return f"{width}x{height}", fps


def _preview_track_data(
    playlist_url: str,
    *,
    curl_path: str,
    user_agent: Optional[str],
    subprocess_kwargs: Optional[dict],
) -> bytes:
    playlist = _fetch_bytes(
        playlist_url,
        curl_path=curl_path,
        user_agent=user_agent,
        description="video playlist",
        subprocess_kwargs=subprocess_kwargs,
    ).decode("utf-8", "replace")
    init_url, segments = _parse_media_playlist(playlist, playlist_url)
    if not init_url or not segments:
        raise RuntimeError("The video playlist has no initialization or media segment")

    with tempfile.TemporaryDirectory(prefix="chaturbate_preview_") as temp_name:
        fragment_path = Path(temp_name) / "preview_fragments.mp4"
        _append_resource(
            init_url,
            fragment_path,
            curl_path=curl_path,
            user_agent=user_agent,
            description="video initialization segment",
            subprocess_kwargs=subprocess_kwargs,
        )
        for segment in segments[-3:]:
            _append_resource(
                segment[0],
                fragment_path,
                curl_path=curl_path,
                user_agent=user_agent,
                description="video media segment",
                subprocess_kwargs=subprocess_kwargs,
            )
        return fragment_path.read_bytes()


class ChaturbateSiteAdapter:
    """Application-facing Chaturbate LL-HLS operations."""

    @staticmethod
    def matches(url: str) -> bool:
        value = (url or "").strip()
        if "://" not in value:
            value = "https://" + value
        try:
            hostname = (urlsplit(value).hostname or "").lower().rstrip(".")
        except ValueError:
            return False
        return hostname == "chaturbate.com" or hostname.endswith(".chaturbate.com")

    @staticmethod
    def preview_data(
        url: str,
        *,
        ytdlp_path: str = "yt-dlp",
        curl_path: str = "curl",
        ffmpeg_path: str = "ffmpeg",
        user_agent: Optional[str] = None,
        browser: Optional[str] = None,
        cookie_args: Optional[list[str]] = None,
        subprocess_kwargs: Optional[dict] = None,
    ) -> Optional[tuple[bytes, int, int]]:
        width, height = 320, 180
        try:
            entries = _extract_playlists(
                url,
                ytdlp_path=ytdlp_path,
                user_agent=user_agent,
                cookie_args=cookie_args or [],
                impersonate=_impersonation_browser(browser),
                subprocess_kwargs=subprocess_kwargs,
            )
            video_url = next(
                (playlist for kind, playlist in entries if kind == "video"),
                entries[0][1],
            )
            fragments = _preview_track_data(
                video_url,
                curl_path=curl_path,
                user_agent=user_agent,
                subprocess_kwargs=subprocess_kwargs,
            )
            result = subprocess.run(
                [
                    ffmpeg_path,
                    "-hide_banner",
                    "-loglevel", "error",
                    "-i", "pipe:0",
                    "-map", "0:v:0",
                    "-an",
                    "-frames:v", "1",
                    "-vf", (
                        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2"
                    ),
                    "-f", "rawvideo",
                    "-pix_fmt", "rgb24",
                    "pipe:1",
                ],
                input=fragments,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=15,
                **(subprocess_kwargs or {}),
            )
            expected = width * height * 3
            if result.returncode == 0 and len(result.stdout) >= expected:
                return result.stdout[:expected], width, height
            detail = result.stderr.decode("utf-8", "replace").strip()
            debug_log(
                "Chaturbate",
                f"FFmpeg preview failed: returncode={result.returncode}, "
                f"output_bytes={len(result.stdout)}, stderr={detail[:1200]!r}",
            )
        except CurlHTTPError as exc:
            if exc.status == 410:
                debug_log("Chaturbate", "Preview unavailable: stream has ended (HTTP 410)")
            else:
                debug_exception("Chaturbate", "preview capture failed", exc)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            debug_exception("Chaturbate", "preview capture failed", exc)
        return None

    def download(
        self,
        stream_url: str,
        output_file: str,
        *,
        ytdlp_path: str = "yt-dlp",
        curl_path: str = "curl",
        ffmpeg_path: str = "ffmpeg",
        ffprobe_path: str = "ffprobe",
        user_agent: Optional[str] = None,
        browser: Optional[str] = None,
        cookie_args: Optional[list[str]] = None,
        on_resolution: Optional[Callable[[str, int], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
        max_duration_seconds: int = 0,
        target_size_mb: int = 0,
        subprocess_kwargs: Optional[dict] = None,
    ) -> ChaturbateDownloadResult:
        def log(message: str) -> None:
            debug_log("Chaturbate", message)
            if on_log:
                on_log(message)

        try:
            entries = _extract_playlists(
                stream_url,
                ytdlp_path=ytdlp_path,
                user_agent=user_agent,
                cookie_args=cookie_args or [],
                impersonate=_impersonation_browser(browser),
                subprocess_kwargs=subprocess_kwargs,
            )
            log("Found LL-HLS tracks: " + ", ".join(kind for kind, _ in entries))
        except CurlHTTPError as exc:
            if exc.status == 410:
                log(f"Stream appears to have ended: {exc}")
                return ChaturbateDownloadResult(
                    "ended", "Stream ended before LL-HLS playlists could be resolved"
                )
            debug_exception("Chaturbate", "could not resolve LL-HLS playlists", exc)
            return ChaturbateDownloadResult("error", str(exc))
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            debug_exception("Chaturbate", "could not resolve LL-HLS playlists", exc)
            return ChaturbateDownloadResult("error", str(exc))

        output = Path(output_file)
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix="chaturbate_capture_", dir=str(output.parent)
        ) as temp_name:
            temp_dir = Path(temp_name)
            tracks = [
                Track(kind, playlist, temp_dir / f"{kind}_fragments.mp4")
                for kind, playlist in entries
            ]
            split_requested = False
            stream_ended = False
            stopped = False
            failure: Optional[str] = None
            detected_format: Optional[tuple[str, int]] = None
            last_probe_segment_count = 0

            try:
                while True:
                    if should_stop and should_stop():
                        stopped = True
                        break
                    for track in tracks:
                        _update_track(
                            track,
                            curl_path=curl_path,
                            user_agent=user_agent,
                            subprocess_kwargs=subprocess_kwargs,
                        )

                    if should_stop and should_stop():
                        stopped = True
                        break
                    video_track = next(
                        (track for track in tracks if track.kind == "video"),
                        next((track for track in tracks if track.kind != "audio"), None),
                    )
                    if (
                        detected_format is None
                        and video_track
                        and video_track.segment_count > last_probe_segment_count
                    ):
                        last_probe_segment_count = video_track.segment_count
                        detected_format = _probe_video_format(
                            video_track.fragment_path,
                            ffprobe_path=ffprobe_path,
                            subprocess_kwargs=subprocess_kwargs,
                        )
                        if detected_format and on_resolution:
                            on_resolution(*detected_format)
                            log(
                                f"Video format: {detected_format[0]} "
                                f"({detected_format[1] or '?'} fps)"
                            )
                    total_bytes = sum(track.bytes_written for track in tracks)
                    elapsed = min(track.duration_written for track in tracks)
                    if target_size_mb > 0 and total_bytes >= target_size_mb * 1024 * 1024:
                        split_requested = True
                        log(f"Reached split target ({total_bytes / 1024 / 1024:.1f} MiB)")
                        break
                    if max_duration_seconds > 0 and elapsed >= max_duration_seconds:
                        split_requested = True
                        log(f"Reached split duration target ({elapsed:.1f}s)")
                        break

                    count = sum(track.segment_count for track in tracks)
                    debug_log(
                        "Chaturbate",
                        f"captured {count} media segments, {total_bytes / 1024:.0f} KiB",
                    )
                    time.sleep(0.8)
            except StreamEnded as exc:
                stream_ended = True
                log(f"Stream appears to have ended: {exc}")
            except CurlHTTPError as exc:
                if exc.status == 410:
                    stream_ended = True
                    log(f"Stream appears to have ended: {exc}")
                else:
                    failure = str(exc)
                    debug_exception("Chaturbate", "LL-HLS capture failed", exc)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                failure = str(exc)
                debug_exception("Chaturbate", "LL-HLS capture failed", exc)

            if not any(track.segment_count for track in tracks):
                if stopped:
                    return ChaturbateDownloadResult(
                        "stopped", "Stopped before any media segments were downloaded"
                    )
                if stream_ended:
                    return ChaturbateDownloadResult(
                        "ended", "Stream ended before any media segments were downloaded"
                    )
                message = failure or "No media segments were downloaded"
                return ChaturbateDownloadResult("error", message)

            try:
                log("Muxing downloaded LL-HLS fragments with FFmpeg...")
                _mux_tracks(
                    tracks,
                    output,
                    ffmpeg_path=ffmpeg_path,
                    subprocess_kwargs=subprocess_kwargs,
                )
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                debug_exception("Chaturbate", "fragment muxing failed", exc)
                return ChaturbateDownloadResult("error", str(exc))

        if failure:
            return ChaturbateDownloadResult("error", failure, output_file=str(output))
        if split_requested:
            return ChaturbateDownloadResult(
                "success", split_requested=True, output_file=str(output)
            )
        if stopped:
            return ChaturbateDownloadResult("stopped", output_file=str(output))
        if stream_ended:
            return ChaturbateDownloadResult(
                "success", "Stream ended; saved the partial recording", output_file=str(output)
            )
        return ChaturbateDownloadResult("success", output_file=str(output))
