"""Native MyFreeCams status, preview, and HLS recording support."""

import json
import os
import queue
import re
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import quote, urljoin, urlsplit

import requests

from .base import (
    SiteCheckContext,
    SitePolicy,
    SiteStatus,
    debug_exception,
    debug_log,
)


API_BASE = "https://api-edge.myfreecams.com/usernameLookup/"
SERVER_CONFIG_URL = "https://www.myfreecams.com/_js/serverconfig.js"
REFERER = "https://www.myfreecams.com/"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:159.0) "
    "Gecko/20100101 Firefox/159.0"
)
_STREAM_FORMAT_RE = re.compile(
    r"Video:.*?\b(\d{2,5})x(\d{2,5})\b.*?\b([\d.]+)\s*fps",
    re.IGNORECASE,
)
_STREAM_INDEX_RE = re.compile(r"Stream #\d+:(\d+)(?:\[[^\]]+\])?:\s*Video:")
_STREAM_MAPPING_RE = re.compile(r"Stream #\d+:(\d+)\s*->\s*#\d+:\d+")
_HLS_SEGMENT_REQUEST_RE = re.compile(
    r"request:\s+GET\s+(\S+)\s+HTTP/[\d.]+",
    re.IGNORECASE,
)
_HLS_SEGMENT_FAILURE_RE = re.compile(
    r"Segment\s+(\d+)\s+of playlist\s+(\d+)"
    r"\s+failed too many times,\s*skipping",
    re.IGNORECASE,
)
_HLS_ATTRIBUTE_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')

POLICY = SitePolicy(
    key="myfreecams.com",
    display_name="MyFreeCams",
    hosts=("myfreecams.com",),
    referer=REFERER,
)

_VSTATE_STATUSES = {
    0: SiteStatus("online", "🟢 LIVE"),
    2: SiteStatus("offline", "💤 Not broadcasting"),
    12: SiteStatus("private", "🔒 Private show"),
    13: SiteStatus("private", "🔒 Group show"),
    14: SiteStatus("private", "🔒 Club show"),
    90: SiteStatus("away", "🌙 Away"),
}


@dataclass(frozen=True)
class MyFreeCamsDownloadResult:
    status: str
    message: str = ""
    split_requested: bool = False
    output_file: Optional[str] = None
    resolution: str = ""
    fps: int = 0


@dataclass(frozen=True)
class MyFreeCamsPlaylistSelection:
    master_url: str
    video_url: str
    audio_url: Optional[str]
    program_id: int


class MyFreeCamsAPIError(RuntimeError):
    """Raised when the MyFreeCams lookup response cannot identify a model."""


def username_from_url(url: str) -> str:
    """Extract a MyFreeCams username from its fragment-style room URL."""
    value = (url or "").strip()
    if "://" not in value and "/" not in value:
        username = value.lstrip("#")
    else:
        if "://" not in value:
            value = "https://" + value
        try:
            parsed = urlsplit(value)
        except ValueError:
            return ""
        username = parsed.fragment or parsed.path.rstrip("/").rsplit("/", 1)[-1]
    username = username.strip()
    return username if re.fullmatch(r"[A-Za-z0-9_]+", username) else ""


def status_from_vstate(vstate: object) -> SiteStatus:
    """Translate the API's VState code into the manager's neutral status."""
    try:
        code = int(vstate)
    except (TypeError, ValueError):
        return SiteStatus("unknown", f"❓ Invalid MyFreeCams VState: {vstate!r}")
    return _VSTATE_STATUSES.get(
        code, SiteStatus("unknown", f"❓ Unknown MyFreeCams VState: {code}")
    )


def _request_headers(user_agent: Optional[str]) -> dict[str, str]:
    return {
        "Referer": REFERER,
        "Origin": "https://www.myfreecams.com",
        "User-Agent": user_agent or DEFAULT_USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }


def _lookup_user(username: str, user_agent: Optional[str]) -> dict:
    response = requests.get(
        API_BASE + quote(username, safe=""),
        headers=_request_headers(user_agent),
        timeout=20,
    )
    response.raise_for_status()

    try:
        payload = response.json()
    except ValueError as exc:
        raise MyFreeCamsAPIError("MyFreeCams API returned invalid JSON") from exc

    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, dict) or not result.get("success"):
        message = result.get("message") if isinstance(result, dict) else None
        detail = f": {message}" if message else ""
        raise MyFreeCamsAPIError(f"MyFreeCams lookup failed{detail}")
    user = result.get("user")
    if not isinstance(user, dict):
        raise MyFreeCamsAPIError("MyFreeCams API response has no user object")
    return user


def _model_session(user: dict) -> Optional[dict]:
    sessions = user.get("sessions")
    if not isinstance(sessions, list):
        raise MyFreeCamsAPIError("MyFreeCams API response has no session list")
    candidates = [
        session for session in sessions
        if isinstance(session, dict) and "vstate" in session
    ]
    return next(
        (session for session in candidates if session.get("server_name")),
        candidates[0] if candidates else None,
    )


def _first_value(objects: list[dict], *keys: str):
    for obj in objects:
        for key in keys:
            value = obj.get(key)
            if value not in (None, ""):
                return value
    return None


def _get_server_config() -> dict:
    response = requests.get(
        SERVER_CONFIG_URL,
        headers=_request_headers(None),
        timeout=20,
    )
    response.raise_for_status()

    start = response.text.find("{")
    if start < 0:
        raise MyFreeCamsAPIError(
            "MyFreeCams serverconfig.js contains no JSON object"
        )
    try:
        config, _ = json.JSONDecoder().raw_decode(response.text[start:])
    except ValueError as exc:
        raise MyFreeCamsAPIError(
            "MyFreeCams serverconfig.js contains invalid JSON"
        ) from exc
    if not isinstance(config, dict):
        raise MyFreeCamsAPIError(
            "MyFreeCams serverconfig.js has an invalid format"
        )
    return config


def resolution_limit_dimensions(max_resolution: str) -> tuple[int, int]:
    """Convert a GUI resolution value such as ``1920x1080`` to width/height."""
    match = re.fullmatch(r"(\d+)x(\d+)", max_resolution.strip())
    if not match:
        raise ValueError(f"Invalid maximum resolution: {max_resolution!r}")
    width, height = (int(value) for value in match.groups())
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid maximum resolution: {max_resolution!r}")
    return width, height


def _parse_hls_attributes(line: str) -> dict[str, str]:
    attributes = {}
    for match in _HLS_ATTRIBUTE_RE.finditer(line.partition(":")[2]):
        key, value = match.groups()
        attributes[key] = value.strip('"')
    return attributes


def _is_hls_media_segment(url: str) -> bool:
    try:
        path = urlsplit(url).path.lower()
    except ValueError:
        return False
    filename = path.rsplit("/", 1)[-1]
    return path.endswith(
        (".ts", ".m4s", ".m4v", ".mp4", ".m4a", ".aac", ".cmfv", ".cmfa")
    ) and not filename.startswith(("init", "initialization"))


def _select_master_variant(
    master_text: str,
    master_url: str,
    max_resolution: str = "3840x2160",
) -> MyFreeCamsPlaylistSelection:
    """Select the best master variant under the cap and resolve its renditions."""
    max_width, max_height = resolution_limit_dimensions(max_resolution)
    lines = master_text.splitlines()
    media_groups = [
        _parse_hls_attributes(line)
        for line in lines
        if line.startswith("#EXT-X-MEDIA:")
    ]
    variants = []
    program_id = 0
    for index, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        attributes = _parse_hls_attributes(line)
        uri = next(
            (
                following.strip()
                for following in lines[index + 1:]
                if following.strip() and not following.strip().startswith("#")
            ),
            "",
        )
        resolution = re.fullmatch(r"(\d+)x(\d+)", attributes.get("RESOLUTION", ""))
        if uri and resolution:
            width, height = (int(value) for value in resolution.groups())
            bandwidth = int(attributes.get("BANDWIDTH", "0"))
            if width <= max_width and height <= max_height:
                variants.append(
                    (
                        height,
                        width,
                        bandwidth,
                        program_id,
                        uri,
                        attributes.get("AUDIO"),
                    )
                )
        program_id += 1
    if not variants:
        raise MyFreeCamsAPIError(
            "MyFreeCams master playlist has no variants within "
            f"the {max_resolution} resolution limit"
        )
    selected_variant = max(variants, key=lambda variant: variant[:3])
    program_id, video_uri, audio_group = selected_variant[3:]
    audio_uri = None
    if audio_group:
        audio_group_members = [
            media
            for media in media_groups
            if media.get("TYPE") == "AUDIO"
            and media.get("GROUP-ID") == audio_group
        ]
        if not audio_group_members:
            raise MyFreeCamsAPIError(
                f"MyFreeCams master playlist references missing audio group {audio_group!r}"
            )
        audio_candidates = [
            media for media in audio_group_members if media.get("URI")
        ]
        if audio_candidates:
            selected_audio = next(
                (
                    media
                    for media in audio_candidates
                    if media.get("DEFAULT", "").upper() == "YES"
                ),
                audio_candidates[0],
            )
            audio_uri = selected_audio["URI"]

    return MyFreeCamsPlaylistSelection(
        master_url=master_url,
        video_url=urljoin(master_url, video_uri),
        audio_url=urljoin(master_url, audio_uri) if audio_uri else None,
        program_id=program_id,
    )


def pick_highest_quality(
    master_text: str,
    master_url: str,
    max_resolution: str = "3840x2160",
) -> str:
    """Return the selected video's absolute playlist URL."""
    return _select_master_variant(master_text, master_url, max_resolution).video_url


def check_status(
    url: str,
    context: SiteCheckContext,
    _: list[str],
) -> SiteStatus:
    """Look up a room and report its status using the API's VState value."""
    username = username_from_url(url)
    if not username:
        debug_log("MyFreeCams", f"invalid model URL received: {url}")
        return SiteStatus("error", "❌ Invalid MyFreeCams model URL")
    try:
        debug_log("MyFreeCams", f"looking up status for {username}")
        user = _lookup_user(username, context.user_agent)
        model_session = _model_session(user)
    except requests.RequestException as exc:
        debug_exception("MyFreeCams", f"status request failed for {username}", exc)
        return SiteStatus("error", f"❌ MyFreeCams request failed: {exc}")
    except MyFreeCamsAPIError as exc:
        debug_exception("MyFreeCams", f"status response invalid for {username}", exc)
        return SiteStatus("error", f"❌ {exc}")
    if model_session is None:
        # No active session means the model isn't broadcasting.
        # This is a normal offline state, not an API failure.
        debug_log("MyFreeCams", f"no active session for {username} (offline)")
        return SiteStatus("offline", "💤 Offline")
    debug_log(
        "MyFreeCams",
        f"status for {username}: VState={model_session['vstate']}",
    )
    return status_from_vstate(model_session["vstate"])


class MyFreeCamsSiteAdapter:
    """Application-facing MyFreeCams API and HLS operations."""

    @staticmethod
    def matches(url: str) -> bool:
        value = (url or "").strip()
        if "://" not in value:
            value = "https://" + value
        try:
            hostname = (urlsplit(value).hostname or "").lower().rstrip(".")
        except ValueError:
            return False
        return hostname == "myfreecams.com" or hostname.endswith(".myfreecams.com")

    def check(self, url: str, user_agent: Optional[str] = None) -> SiteStatus:
        context = SiteCheckContext(
            ytdlp_path="",
            browser="",
            cookie_args=[],
            user_agent=user_agent or "",
            subprocess_kwargs={},
            format_error=lambda stderr, stdout: stderr or stdout,
        )
        return check_status(url, context, [])

    @staticmethod
    def _live_playlist(
        url: str,
        user_agent: Optional[str],
        max_resolution: str = "3840x2160",
    ) -> MyFreeCamsPlaylistSelection:
        username = username_from_url(url)
        if not username:
            raise ValueError("A MyFreeCams model username is required")
        user = _lookup_user(username, user_agent)
        model_session = _model_session(user)
        if model_session is None:
            raise RuntimeError("MyFreeCams returned no VState")
        status = status_from_vstate(model_session["vstate"])
        if status.value != "online":
            raise RuntimeError(status.message or "MyFreeCams model is not public")

        
        user_id = str(user.get("id", ""))
        objects = [model_session, user]
        camserv = _first_value(objects, "camserv", "videoserver", "host_id")

        video_server_type = _first_value(objects, "video_server_type")
        server_type = _first_value(objects, "server_type")

        user_id_valid = user_id.isdigit()
        camserv_valid = camserv not in (None, "")

        if not user_id_valid or not camserv_valid:
            debug_log(
                "MyFreeCams",
                "live session validation failed: "
                f"user_id={user_id!r} (valid={user_id_valid}), "
                f"camserv={camserv!r} (valid={camserv_valid})",
            )
            invalid_fields = [
                name
                for name, valid in (
                    ("user_id", user_id_valid),
                    ("camserv", camserv_valid),
                )
                if not valid
            ]
            raise MyFreeCamsAPIError(
                "MyFreeCams returned invalid live session data "
                f"({', '.join(invalid_fields)})"
            )

        debug_log("MyFreeCams", f"user_id={user_id!r}")
        debug_log("MyFreeCams", f"camserv={camserv!r}")
        debug_log("MyFreeCams", f"video_server_type={video_server_type!r}")
        debug_log("MyFreeCams", f"server_type={server_type!r}")

        server_key = str(camserv)

        supported_types = {
            "wzobs": ("wzobs_servers", "a_"),
            "h5video": ("h5video_servers", ""),
        }

        # Prefer an explicitly supported video_server_type, then server_type.
        selected_type = None
        for candidate in (video_server_type, server_type):
            candidate = str(candidate or "").lower()
            if candidate in supported_types:
                selected_type = candidate
                break

        config = _get_server_config()

        if selected_type:
            section, prefix = supported_types[selected_type]
            mapping = config.get(section)
            hostname = (
                mapping.get(server_key)
                if isinstance(mapping, dict)
                else None
            )

            if not hostname:
                raise MyFreeCamsAPIError(
                    f"MyFreeCams serverconfig.js has no {section} mapping "
                    f"for camserv {server_key}"
                )

        else:
            # Fall back to serverconfig.js when the API's server type
            # is missing or generic (for example, "video").
            matching_sections = [
                (section, prefix)
                for section, prefix in supported_types.values()
                if isinstance(config.get(section), dict)
                and server_key in config[section]
            ]

            if len(matching_sections) != 1:
                if not matching_sections:
                    reason = "no supported server mapping found"
                else:
                    reason = (
                        "multiple supported server mappings found: "
                        + ", ".join(section for section, _ in matching_sections)
                    )

                raise MyFreeCamsAPIError(
                    f"Could not identify MyFreeCams server family for "
                    f"camserv {server_key} (server_type={server_type!r}): "
                    f"{reason}"
                )

            section, prefix = matching_sections[0]
            hostname = config[section][server_key]

            debug_log(
                "MyFreeCams",
                f"identified server family from serverconfig.js: {section}",
            )

        legacy_id = int(user_id) + 100000000
        stream_name = f"mfc_{prefix}{legacy_id}"
        master_url = (
            f"https://{hostname}.myfreecams.com/NxServer/"
            f"ngrp:{stream_name}.f4v_mobile/playlist.m3u8"
        )

        debug_log("MyFreeCams", f"requesting master playlist: {master_url}")
        response = requests.get(
            master_url,
            headers=_request_headers(user_agent),
            timeout=20,
        )
        response.raise_for_status()
        if not response.text.lstrip().startswith("#EXTM3U"):
            raise MyFreeCamsAPIError(
                "MyFreeCams response is not an HLS playlist"
            )
        resolved_master_url = getattr(response, "url", None) or master_url
        return _select_master_variant(
            response.text, resolved_master_url, max_resolution
        )

    @classmethod
    def _log_live_preview_failure(
        cls,
        url: str,
        user_agent: Optional[str],
    ) -> None:
        status = cls().check(url, user_agent)
        if status.value == "online":
            username = username_from_url(url)
            debug_log(
                "MyFreeCams",
                f"{username}: live but no video preview captured; "
                "check the stream directly in your browser",
            )

    @classmethod
    def preview_data(
        cls,
        url: str,
        user_agent: Optional[str] = None,
        ffmpeg_path: str = "ffmpeg",
        subprocess_kwargs: Optional[dict] = None,
        max_resolution: str = "3840x2160",
    ) -> Optional[tuple[bytes, int, int]]:
        playlist = cls._live_playlist(url, user_agent, max_resolution)
        effective_user_agent = user_agent or DEFAULT_USER_AGENT
        ffmpeg_headers = (
            f"User-Agent: {effective_user_agent}\r\n"
            f"Referer: {REFERER}\r\n"
            "Origin: https://www.myfreecams.com\r\n"
        )
        width, height = 320, 180
        try:
            result = subprocess.run(
                [
                    ffmpeg_path,
                    "-hide_banner",
                    "-loglevel", "error",
                    "-user_agent", effective_user_agent,
                    "-headers", ffmpeg_headers,
                    "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
                    "-extension_picky", "0",
                    "-allowed_extensions", "ALL",
                    "-i", playlist.master_url,
                    "-map", f"0:p:{playlist.program_id}",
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
                capture_output=True,
                timeout=45,
                **(subprocess_kwargs or {}),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            debug_exception("MyFreeCams", "FFmpeg preview failed", exc)
            cls._log_live_preview_failure(url, user_agent)
            return None
        expected = width * height * 3
        if result.returncode == 0 and len(result.stdout) >= expected:
            return result.stdout[:expected], width, height

        stderr = (
            result.stderr.decode("utf-8", errors="replace")
            if isinstance(result.stderr, bytes)
            else (result.stderr or "")
        ).strip()

        debug_log(
            "MyFreeCams",
            f"FFmpeg preview failed: returncode={result.returncode}, "
            f"output_bytes={len(result.stdout)}, expected_bytes={expected}",
        )

        if stderr:
            debug_log("MyFreeCams", f"FFmpeg preview stderr: {stderr[:2000]}")

        cls._log_live_preview_failure(url, user_agent)
        return None

    def download(
        self,
        stream_url: str,
        output_file: str,
        user_agent: Optional[str] = None,
        ffmpeg_path: str = "ffmpeg",
        on_log: Optional[Callable[[str], None]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
        max_duration_seconds: int = 0,
        subprocess_kwargs: Optional[dict] = None,
        on_resolution: Optional[Callable[[str, int], None]] = None,
        max_resolution: str = "3840x2160",
    ) -> MyFreeCamsDownloadResult:
        try:
            debug_log(
                "MyFreeCams",
                f"requesting live playlist for {username_from_url(stream_url)}",
            )
            playlist = self._live_playlist(
                stream_url, user_agent, max_resolution
            )
        except (requests.RequestException, MyFreeCamsAPIError, RuntimeError, ValueError) as exc:
            debug_exception("MyFreeCams", "could not prepare HLS playlist", exc)
            return MyFreeCamsDownloadResult("error", str(exc))

        output_directory = os.path.dirname(os.path.abspath(output_file))
        os.makedirs(output_directory, exist_ok=True)
        capture_file = f"{output_file}.temp.ts"
        effective_user_agent = user_agent or DEFAULT_USER_AGENT
        ffmpeg_headers = (
            f"User-Agent: {effective_user_agent}\r\n"
            f"Referer: {REFERER}\r\n"
            "Origin: https://www.myfreecams.com\r\n"
        )
        command = [
            ffmpeg_path,
            "-hide_banner",
            "-loglevel", "debug",
            "-nostats",
            "-user_agent", effective_user_agent,
            "-headers", ffmpeg_headers,
            "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
            "-allowed_extensions", "ALL",
            "-extension_picky", "0",
            "-i", playlist.video_url,
            # This is one variant's own playlist, so the variant's position in
            # the master playlist (program_id) doesn't apply here.
            "-map", "0:v:0",
            "-map", "0:a:0?",
        ]
        if max_duration_seconds > 0:
            command.extend(["-t", str(max_duration_seconds)])
        command.extend(["-c", "copy", "-y", capture_file])
        if on_log:
            on_log("Recording MyFreeCams HLS stream with FFmpeg...")

        try:
            process = subprocess.Popen(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                **(subprocess_kwargs or {}),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            debug_exception("MyFreeCams", "FFmpeg capture could not start", exc)
            return MyFreeCamsDownloadResult("error", f"FFmpeg failed to start: {exc}")
        if process.stderr is None:
            process.terminate()
            process.wait()
            return MyFreeCamsDownloadResult("error", "FFmpeg stderr pipe was not created")

        started_at = time.monotonic()
        stopped = False
        log_lines: deque[str] = deque(maxlen=100)
        log_queue: queue.Queue[Optional[str]] = queue.Queue()
        observed_segments: set[str] = set()
        missed_segments: set[tuple[str, str]] = set()
        segment_intervals: list[float] = []
        last_segment_at: Optional[float] = None

        def drain_stderr() -> None:
            try:
                for line in process.stderr:
                    log_queue.put(line.rstrip())
            finally:
                log_queue.put(None)

        reader = threading.Thread(target=drain_stderr, daemon=True)
        reader.start()
        reader_finished = False
        detected_format: Optional[tuple[str, int]] = None
        input_video_formats: dict[int, tuple[str, int]] = {}
        mapped_input_streams: set[int] = set()
        duration_limit_reached = False
        while process.poll() is None or not reader_finished:
            elapsed = time.monotonic() - started_at
            duration_reached = (
                max_duration_seconds > 0 and elapsed >= max_duration_seconds
            )
            stop_requested = bool(should_stop and should_stop())
            if process.poll() is None and (stop_requested or duration_reached):
                stopped = stop_requested
                duration_limit_reached = duration_reached and not stop_requested
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
                if process.poll() is None:
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
            try:
                line = log_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if line is None:
                reader_finished = True
            elif line:
                segment_request = _HLS_SEGMENT_REQUEST_RE.search(line)
                if (
                    segment_request
                    and _is_hls_media_segment(segment_request.group(1))
                ):
                    segment_url = segment_request.group(1)
                    if segment_url not in observed_segments:
                        observed_segments.add(segment_url)
                        segment_at = time.monotonic()
                        interval = (
                            segment_at - last_segment_at
                            if last_segment_at is not None
                            else None
                        )
                        if interval is not None:
                            segment_intervals.append(interval)
                        last_segment_at = segment_at
                        debug_log(
                            "MyFreeCams",
                            f"segment observed: total={len(observed_segments)}, "
                            f"interval={interval:.2f}s"
                            if interval is not None
                            else "segment observed: total=1, interval=n/a",
                        )

                segment_failure = _HLS_SEGMENT_FAILURE_RE.search(line)
                if segment_failure:
                    missed_segment = (
                        segment_failure.group(2),
                        segment_failure.group(1),
                    )
                    missed_segments.add(missed_segment)
                    debug_log(
                        "MyFreeCams",
                        f"FFmpeg missed segment {missed_segment[1]} "
                        f"of playlist {missed_segment[0]} "
                        f"(unique missed={len(missed_segments)})",
                    )

                if "Video:" in line:
                    debug_log("MyFreeCams", f"VIDEO FORMAT RAW: {line}")
                match = _STREAM_FORMAT_RE.search(line)
                mapping_match = _STREAM_MAPPING_RE.search(line)
                if match:
                    stream_format = (
                        f"{match.group(1)}x{match.group(2)}",
                        round(float(match.group(3))),
                    )
                    source_match = _STREAM_INDEX_RE.search(line)
                    if source_match:
                        source_stream = int(source_match.group(1))
                        input_video_formats[source_stream] = stream_format
                        should_report = (
                            source_stream in mapped_input_streams
                            or not mapped_input_streams
                        )
                    else:
                        should_report = True
                    if should_report and stream_format != detected_format:
                        detected_format = stream_format
                        if on_resolution:
                            on_resolution(*stream_format)

                if mapping_match:
                    source_stream = int(mapping_match.group(1))
                    mapped_input_streams.add(source_stream)
                    stream_format = input_video_formats.get(source_stream)
                    if stream_format and stream_format != detected_format:
                        detected_format = stream_format
                        if on_resolution:
                            on_resolution(*stream_format)

                # Keep useful diagnostics, but discard routine FFmpeg output.
                lower = line.lower()

                diagnostic_terms = (
                    "warning",
                    "error",
                    "failed",
                    "failure",
                    "assertion",
                    "retrying",
                    "skipping",
                    "timed out",
                    "timeout",
                    "404",
                    "403",
                    "503",
                    "end of file",
                    "connection reset",
                    "server returned",
                    "corrupt",
                    "invalid",
                    "not found",
                    "could not",
                    "unable",
                )

                is_diagnostic = any(
                    term in lower for term in diagnostic_terms
                )

                # Preserve the stream information used for resolution detection.
                if is_diagnostic or match or mapping_match:
                    # Avoid filling the log with repeated identical messages.
                    if line not in log_lines:
                        log_lines.append(line)

        reader.join()
        capture_elapsed = time.monotonic() - started_at
        stderr = "\n".join(log_lines).strip()
        try:
            capture_size = os.path.getsize(capture_file)
        except OSError:
            capture_size = 0
        result_format = detected_format or ("", 0)
        average_segment_interval = (
            sum(segment_intervals) / len(segment_intervals)
            if segment_intervals
            else 0.0
        )
        debug_log(
            "MyFreeCams",
            f"capture ended: ffmpeg_exit={process.returncode}, "
            f"elapsed={capture_elapsed:.1f}s, bytes={capture_size}, "
            f"total_segments={len(observed_segments)}, "
            f"segments_missed={len(missed_segments)}, "
            f"avg_segment_interval={average_segment_interval:.2f}s, "
            f"stopped={stopped}, duration_limit={duration_limit_reached}",
        )
        if capture_size <= 0:
            if stopped:
                return MyFreeCamsDownloadResult(
                    "stopped",
                    "Stopped before FFmpeg produced a recording",
                    resolution=result_format[0],
                    fps=result_format[1],
                )
            return MyFreeCamsDownloadResult(
                "error",
                stderr or f"FFmpeg exited with code {process.returncode} without a recording",
                output_file=capture_file,
                resolution=result_format[0],
                fps=result_format[1],
            )
        capture_warning = ""
        if process.returncode != 0 and not (stopped or duration_limit_reached):
            capture_warning = (
                f"FFmpeg exited with code {process.returncode}; "
                "attempting to remux the partial capture"
            )
            if on_log:
                on_log(f"⚠ MyFreeCams {capture_warning}")
                if stderr:
                    on_log(f"MyFreeCams FFmpeg diagnostics:\n{stderr}")

        if on_log:
            on_log("Remuxing MyFreeCams capture with FFmpeg...")
        remux_command = [
            ffmpeg_path,
            "-hide_banner",
            "-loglevel", "error",
            "-y",
            "-fflags", "+genpts",
            "-i", capture_file,
            "-c", "copy",
            "-movflags", "+faststart",
            output_file,
        ]
        try:
            remux_result = subprocess.run(
                remux_command,
                capture_output=True,
                text=True,
                **(subprocess_kwargs or {}),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            debug_exception("MyFreeCams", "FFmpeg remux failed to run", exc)
            return MyFreeCamsDownloadResult(
                "error",
                f"FFmpeg remux failed: {exc}. Raw capture preserved at {capture_file}",
                output_file=capture_file,
                resolution=result_format[0],
                fps=result_format[1],
            )
        if remux_result.returncode != 0:
            debug_log(
                "MyFreeCams",
                f"primary remux failed with exit={remux_result.returncode}; "
                f"stderr={(remux_result.stderr or '').strip()[:1200]!r}",
            )
            fallback_command = [
                ffmpeg_path,
                "-hide_banner",
                "-loglevel", "error",
                "-y",
                "-fflags", "+genpts",
                "-i", capture_file,
                "-map", "0:v?",
                "-map", "0:a?",
                "-c:v", "copy",
                "-c:a", "aac",
                "-b:a", "96k",
                "-movflags", "+faststart",
                output_file,
            ]
            try:
                fallback_result = subprocess.run(
                    fallback_command,
                    capture_output=True,
                    text=True,
                    **(subprocess_kwargs or {}),
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return MyFreeCamsDownloadResult(
                    "error",
                    f"FFmpeg audio fallback failed: {exc}. Raw capture preserved at {capture_file}",
                    output_file=capture_file,
                    resolution=result_format[0],
                    fps=result_format[1],
                )
            if fallback_result.returncode != 0:
                detail = (fallback_result.stderr or fallback_result.stdout or "").strip()
                return MyFreeCamsDownloadResult(
                    "error",
                    (
                        "FFmpeg could not remux the capture"
                        + (f": {detail}" if detail else "")
                        + f". Raw capture preserved at {capture_file}"
                    ),
                    output_file=capture_file,
                    resolution=result_format[0],
                    fps=result_format[1],
                )
            if on_log:
                on_log("Remux succeeded with audio re-encoded.")

        try:
            if os.path.getsize(output_file) <= 0:
                return MyFreeCamsDownloadResult(
                    "error",
                    f"FFmpeg remux produced no usable MP4. Raw capture preserved at {capture_file}",
                    output_file=capture_file,
                    resolution=result_format[0],
                    fps=result_format[1],
                )
            os.remove(capture_file)
        except OSError as exc:
            return MyFreeCamsDownloadResult(
                "error",
                f"Could not finalize the MP4 recording: {exc}. Raw capture preserved at {capture_file}",
                output_file=capture_file,
                resolution=result_format[0],
                fps=result_format[1],
            )

        split_requested = (
            duration_limit_reached
            or (
                max_duration_seconds > 0
                and capture_elapsed >= max_duration_seconds - 2
            )
        )
        if on_log:
            on_log(f"Remuxed to: {output_file}")
        return MyFreeCamsDownloadResult(
            "stopped" if stopped else "success",
            (
                f"Partial capture remuxed successfully after FFmpeg exit "
                f"code {process.returncode}"
                if capture_warning
                else "Recording completed"
            ),
            split_requested=split_requested,
            output_file=output_file,
            resolution=result_format[0],
            fps=result_format[1],
        )
