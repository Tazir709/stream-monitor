"""Chaturbate status, preview, and LL-HLS recording support."""

from __future__ import annotations

import importlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Callable, Iterable, Optional
from urllib.parse import urljoin, urlsplit

from .base import (
    SiteCheckContext,
    SitePolicy,
    SiteStatus,
    debug_exception,
    debug_log,
    run_ytdlp_status_check,
)

if TYPE_CHECKING:
    from curl_cffi import Curl, CurlHttpVersion, requests
    from curl_cffi.requests import Response as CurlResponse
    from curl_cffi.requests.exceptions import HTTPError as CurlRequestHTTPError
else:
    Curl = object
    CurlHttpVersion = object
    requests = object
    CurlResponse = object
    CurlRequestHTTPError = object


def _curl_cffi_site_packages(root: Path) -> list[Path]:
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    paths = [
        root / "Lib" / "site-packages",
        root / "lib" / f"python{version}" / "site-packages",
        root / "lib64" / f"python{version}" / "site-packages",
    ]
    return paths


_CURL_CFFI_IMPORT_ERROR = ""


def _try_import_curl_cffi() -> ModuleType | None:
    global _CURL_CFFI_IMPORT_ERROR
    try:
        return importlib.import_module("curl_cffi")
    except ModuleNotFoundError as exc:
        if exc.name != "curl_cffi":
            _CURL_CFFI_IMPORT_ERROR = str(exc)
        return None
    except ImportError as exc:
        _CURL_CFFI_IMPORT_ERROR = str(exc)
        return None


def _import_curl_cffi_from_paths(paths: list[Path]) -> ModuleType | None:
    global _CURL_CFFI_IMPORT_ERROR
    for path in paths:
        if not path.is_dir():
            continue
        path_string = str(path)
        if path_string in sys.path:
            continue
        sys.path.insert(0, path_string)
        try:
            module = importlib.import_module("curl_cffi")
        except ModuleNotFoundError as exc:
            sys.path.remove(path_string)
            if exc.name != "curl_cffi":
                _CURL_CFFI_IMPORT_ERROR = str(exc)
        except ImportError as exc:
            sys.path.remove(path_string)
            _CURL_CFFI_IMPORT_ERROR = str(exc)
        else:
            return module
    return None


def _load_curl_cffi() -> ModuleType | None:
    project_root = Path(__file__).resolve().parents[1]
    bundled_venv = project_root / "Stream_Venv"
    running_in_bundled_venv = Path(sys.prefix).resolve() == bundled_venv.resolve()

    if running_in_bundled_venv:
        module = _try_import_curl_cffi()
        if module is not None:
            return module

    module = _import_curl_cffi_from_paths(
        _curl_cffi_site_packages(bundled_venv)
    )
    return module


_curl_cffi = _load_curl_cffi()
Curl = getattr(_curl_cffi, "Curl", None) if _curl_cffi else None
CurlHttpVersion = getattr(_curl_cffi, "CurlHttpVersion", None) if _curl_cffi else None
requests = getattr(_curl_cffi, "requests", None) if _curl_cffi else None
CurlRequestHTTPError = None
_CURL_CFFI_REQUEST_EXCEPTION: type[BaseException] = Exception
if _curl_cffi:
    try:
        _curl_cffi_exceptions = importlib.import_module(
            "curl_cffi.requests.exceptions"
        )
        CurlRequestHTTPError = getattr(_curl_cffi_exceptions, "HTTPError")
        _CURL_CFFI_REQUEST_EXCEPTION = getattr(
            _curl_cffi_exceptions, "RequestException"
        )
    except ImportError as exc:
        _CURL_CFFI_IMPORT_ERROR = str(exc)
        _curl_cffi = None
        Curl = None
        CurlHttpVersion = None
        requests = None
if _curl_cffi and any(
    component is None
    for component in (
        Curl,
        CurlHttpVersion,
        requests,
        CurlRequestHTTPError,
        _CURL_CFFI_REQUEST_EXCEPTION,
    )
):
    _CURL_CFFI_IMPORT_ERROR = "curl_cffi is missing its HTTP/2 request API"
    _curl_cffi = None
    Curl = None
    CurlHttpVersion = None
    requests = None
    CurlRequestHTTPError = None
    _CURL_CFFI_REQUEST_EXCEPTION = Exception


ORIGIN = "https://chaturbate.com"
REFERER = "https://chaturbate.com/"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:160.0) "
    "Gecko/20100101 Firefox/160.0"
)
_PROJECT_VENV = Path(__file__).resolve().parents[1] / "Stream_Venv"
CURL_CFFI_BUNDLED = bool(
    _curl_cffi
    and Path(_curl_cffi.__file__).resolve().is_relative_to(_PROJECT_VENV.resolve())
)
CURL_CFFI_VERSION_TEXT = "not installed in the project virtual environment"
CURL_CFFI_HTTP2_AVAILABLE = False
CURL_CFFI_HTTP3_AVAILABLE = False
CURL_CFFI_HTTP_VERSION = None
if CURL_CFFI_BUNDLED:
    try:
        _curl = Curl()
        try:
            CURL_CFFI_VERSION_INFO = _curl.version()
        finally:
            _curl.close()
    except (ImportError, OSError, RuntimeError) as exc:
        CURL_CFFI_VERSION_TEXT = f"unavailable ({exc})"
    else:
        if isinstance(CURL_CFFI_VERSION_INFO, bytes):
            CURL_CFFI_VERSION_TEXT = CURL_CFFI_VERSION_INFO.decode("utf-8", "replace")
        else:
            CURL_CFFI_VERSION_TEXT = str(CURL_CFFI_VERSION_INFO)
        _curl_features = CURL_CFFI_VERSION_TEXT.lower()
        CURL_CFFI_HTTP2_AVAILABLE = (
            "nghttp2/" in _curl_features
            and getattr(CurlHttpVersion, "V2TLS", None) is not None
        )
        CURL_CFFI_HTTP3_AVAILABLE = (
            "ngtcp2/" in _curl_features and "nghttp3/" in _curl_features
        ) or "quiche/" in _curl_features or "msh3/" in _curl_features
        if CURL_CFFI_HTTP2_AVAILABLE:
            CURL_CFFI_HTTP_VERSION = CurlHttpVersion.V2TLS
_CURL_CFFI_BROWSER_ALIASES = {
    "brave": "chrome",
    "chromium": "chrome",
    "opera": "chrome",
}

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


@dataclass
class ChaturbateHTTPTransport:
    backend: str
    curl_path: Optional[str]
    http3_available: bool
    supports_impersonation: bool
    message: str

    @property
    def available(self) -> bool:
        return self.backend != "unavailable"


@dataclass(frozen=True)
class _SystemCurlCapabilities:
    http2: bool
    http3: bool
    supports_impersonation: bool
    error: str = ""


_SYSTEM_CURL_CAPABILITIES: dict[str, _SystemCurlCapabilities] = {}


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


def _impersonation_browser(browser: Optional[str]) -> str:
    target = (browser or "").split(":", 1)[0].strip().lower()
    return target or "firefox"


def _curl_cffi_impersonation_browser(browser: str) -> str:
    return _CURL_CFFI_BROWSER_ALIASES.get(browser, browser)


def _system_curl_candidates(configured_path: Optional[str]) -> list[str]:
    candidates: list[str] = []
    configured = (configured_path or "").strip()
    if configured:
        expanded = str(Path(configured).expanduser())
        has_directory = os.sep in expanded or (
            os.altsep is not None and os.altsep in expanded
        )
        resolved = expanded if has_directory else shutil.which(expanded) or expanded
        candidates.append(resolved)

    executable_names = ("curl.exe", "curl") if os.name == "nt" else ("curl",)
    for executable in executable_names:
        discovered = shutil.which(executable)
        if discovered:
            candidates.append(discovered)
    return list(dict.fromkeys(candidates))


def _probe_system_curl(
    curl_path: str,
    subprocess_kwargs: Optional[dict],
) -> _SystemCurlCapabilities:
    cache_key = os.path.normcase(os.path.abspath(curl_path))
    if cache_key in _SYSTEM_CURL_CAPABILITIES:
        return _SYSTEM_CURL_CAPABILITIES[cache_key]

    try:
        version_result = subprocess.run(
            [curl_path, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
            **(subprocess_kwargs or {}),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        capabilities = _SystemCurlCapabilities(
            False, False, False, f"{curl_path}: {exc}"
        )
    else:
        if version_result.returncode != 0:
            detail = (version_result.stderr or "").strip()
            capabilities = _SystemCurlCapabilities(
                False,
                False,
                False,
                f"{curl_path}: {detail or f'exit {version_result.returncode}'}",
            )
        else:
            features_line = next(
                (
                    line.partition(":")[2]
                    for line in version_result.stdout.splitlines()
                    if line.lower().startswith("features:")
                ),
                "",
            )
            feature_names = set(re.findall(r"[A-Z0-9]+", features_line.upper()))
            try:
                help_result = subprocess.run(
                    [curl_path, "--help", "all"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                    **(subprocess_kwargs or {}),
                )
                supports_impersonation = (
                    help_result.returncode == 0
                    and "--impersonate" in help_result.stdout
                )
            except (OSError, subprocess.SubprocessError):
                supports_impersonation = False
            capabilities = _SystemCurlCapabilities(
                http2="HTTP2" in feature_names,
                http3="HTTP3" in feature_names,
                supports_impersonation=supports_impersonation,
            )

    _SYSTEM_CURL_CAPABILITIES[cache_key] = capabilities
    return capabilities


def _resolve_system_curl_transport(
    system_curl_path: Optional[str],
    subprocess_kwargs: Optional[dict],
) -> tuple[Optional[ChaturbateHTTPTransport], list[str]]:
    failures: list[str] = []
    candidates = _system_curl_candidates(system_curl_path)
    if not candidates:
        failures.append("no system curl executable was found")
    for curl_path in candidates:
        capabilities = _probe_system_curl(curl_path, subprocess_kwargs)
        if capabilities.http2:
            return (
                ChaturbateHTTPTransport(
                    backend="system_curl",
                    curl_path=curl_path,
                    http3_available=capabilities.http3,
                    supports_impersonation=capabilities.supports_impersonation,
                    message=(
                        f"Chaturbate HTTP transport: system curl ({curl_path}); "
                        "HTTP/1.1 available, HTTP/2 available, "
                        f"HTTP/3 {'available' if capabilities.http3 else 'unavailable'}"
                    ),
                ),
                failures,
            )
        if capabilities.error:
            failures.append(capabilities.error)
        else:
            failures.append(
                f"{curl_path}: HTTP/1.1 available, HTTP/2 unavailable, "
                f"HTTP/3 {'available' if capabilities.http3 else 'unavailable'}"
            )
    return None, failures


def resolve_chaturbate_transport(
    system_curl_path: Optional[str] = None,
    subprocess_kwargs: Optional[dict] = None,
) -> ChaturbateHTTPTransport:
    if CURL_CFFI_BUNDLED and CURL_CFFI_HTTP2_AVAILABLE:
        version = getattr(_curl_cffi, "__version__", "unknown")
        return ChaturbateHTTPTransport(
            backend="curl_cffi",
            curl_path=None,
            http3_available=CURL_CFFI_HTTP3_AVAILABLE,
            supports_impersonation=True,
            message=(
                f"Chaturbate HTTP transport: bundled curl_cffi {version}; "
                "HTTP/1.1 available, HTTP/2 available, "
                f"HTTP/3 {'available' if CURL_CFFI_HTTP3_AVAILABLE else 'unavailable'}"
            ),
        )

    failures: list[str] = []
    if CURL_CFFI_BUNDLED:
        if CURL_CFFI_VERSION_TEXT.startswith("unavailable"):
            failures.append(f"bundled curl_cffi could not initialize: {CURL_CFFI_VERSION_TEXT}")
        else:
            failures.append(
                "bundled curl_cffi: HTTP/1.1 available, HTTP/2 unavailable, "
                f"HTTP/3 {'available' if CURL_CFFI_HTTP3_AVAILABLE else 'unavailable'}"
            )
    elif _CURL_CFFI_IMPORT_ERROR:
        failures.append(f"bundled curl_cffi could not be loaded: {_CURL_CFFI_IMPORT_ERROR}")
    else:
        failures.append("bundled curl_cffi is unavailable")

    system_transport, curl_failures = _resolve_system_curl_transport(
        system_curl_path, subprocess_kwargs
    )
    if system_transport:
        return system_transport
    failures.extend(curl_failures)

    reason = "; ".join(failures)
    return ChaturbateHTTPTransport(
        backend="unavailable",
        curl_path=None,
        http3_available=False,
        supports_impersonation=False,
        message=(
            "⚠ Chaturbate previews and downloads need an HTTP/2-capable client. "
            f"{reason}. Install/update the bundled curl_cffi package or set an "
            "HTTP/2-enabled curl executable in Settings > Browser - Cookies."
        ),
    )


def _is_tls_handshake_failure(exc: Exception) -> bool:
    message = str(exc).lower()
    return "curl: (35)" in message and (
        "tls connect error" in message or "handshake failure" in message
    )


def _switch_to_system_curl_after_tls_failure(
    transport: ChaturbateHTTPTransport,
    *,
    system_curl_path: Optional[str],
    subprocess_kwargs: Optional[dict],
    error: Exception,
    on_transport_fallback: Optional[Callable[[str], None]],
) -> bool:
    if transport.backend != "curl_cffi" or not _is_tls_handshake_failure(error):
        return False
    fallback, _ = _resolve_system_curl_transport(
        system_curl_path, subprocess_kwargs
    )
    if fallback is None:
        return False

    transport.backend = fallback.backend
    transport.curl_path = fallback.curl_path
    transport.http3_available = fallback.http3_available
    transport.supports_impersonation = fallback.supports_impersonation
    transport.message = fallback.message
    message = (
        f"curl_cffi TLS handshake failed ({_redact_urls(str(error))}); "
        f"switching to system curl ({fallback.curl_path})"
    )
    if on_transport_fallback:
        on_transport_fallback(message)
    else:
        debug_log("Chaturbate", message)
    return True


def _curl_args(
    transport: ChaturbateHTTPTransport,
    *,
    user_agent: Optional[str],
    impersonate: str,
) -> list[str]:
    if not transport.curl_path:
        raise RuntimeError("System curl was selected without an executable path")
    command = [
        transport.curl_path,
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
    if transport.supports_impersonation:
        command.extend([
            "--impersonate",
            _curl_cffi_impersonation_browser(impersonate),
        ])
    return command


def _request(
    url: str,
    *,
    user_agent: Optional[str],
    description: str,
    impersonate: str,
    timeout: float = 20,
    stream: bool = False,
) -> CurlResponse:
    if not CURL_CFFI_HTTP2_AVAILABLE or requests is None:
        raise RuntimeError("Bundled curl_cffi HTTP/2 transport is unavailable")
    headers = {
        "User-Agent": user_agent or DEFAULT_USER_AGENT,
        "Origin": ORIGIN,
        "Referer": REFERER,
        "Accept": "*/*",
    }
    response = requests.get(
        url,
        headers=headers,
        allow_redirects=True,
        http_version=CURL_CFFI_HTTP_VERSION,
        impersonate=_curl_cffi_impersonation_browser(impersonate),
        timeout=timeout,
        stream=stream,
    )
    try:
        response.raise_for_status()
    except CurlRequestHTTPError as exc:
        response.close()
        raise CurlHTTPError(
            response.status_code,
            description,
            _redact_urls(str(exc)),
        ) from exc
    return response


def _fetch_bytes(
    url: str,
    *,
    transport: ChaturbateHTTPTransport,
    user_agent: Optional[str],
    description: str,
    impersonate: str,
    subprocess_kwargs: Optional[dict] = None,
    system_curl_path: Optional[str] = None,
    on_transport_fallback: Optional[Callable[[str], None]] = None,
) -> bytes:
    if transport.backend == "system_curl":
        return _run_capture(
            _curl_args(
                transport,
                user_agent=user_agent,
                impersonate=impersonate,
            ) + [url],
            description=description,
            timeout=25,
            subprocess_kwargs=subprocess_kwargs,
        )
    if not transport.available:
        raise RuntimeError(transport.message)
    try:
        response = _request(
            url,
            user_agent=user_agent,
            description=description,
            impersonate=impersonate,
        )
        try:
            return response.content
        finally:
            response.close()
    except _CURL_CFFI_REQUEST_EXCEPTION as exc:
        if not _switch_to_system_curl_after_tls_failure(
            transport,
            system_curl_path=system_curl_path,
            subprocess_kwargs=subprocess_kwargs,
            error=exc,
            on_transport_fallback=on_transport_fallback,
        ):
            raise
        return _fetch_bytes(
            url,
            transport=transport,
            user_agent=user_agent,
            description=description,
            impersonate=impersonate,
            subprocess_kwargs=subprocess_kwargs,
            system_curl_path=system_curl_path,
            on_transport_fallback=on_transport_fallback,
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
    transport: ChaturbateHTTPTransport,
    user_agent: Optional[str],
    description: str,
    impersonate: str,
    subprocess_kwargs: Optional[dict] = None,
    system_curl_path: Optional[str] = None,
    on_transport_fallback: Optional[Callable[[str], None]] = None,
) -> int:
    if transport.backend == "system_curl":
        with tempfile.TemporaryDirectory(
            prefix="chaturbate_segment_", dir=str(destination.parent)
        ) as temp_name:
            payload_path = Path(temp_name) / "segment"
            _run_capture(
                _curl_args(
                    transport,
                    user_agent=user_agent,
                    impersonate=impersonate,
                ) + ["--output", str(payload_path), url],
                description=description,
                timeout=25,
                subprocess_kwargs=subprocess_kwargs,
            )
            with payload_path.open("rb") as payload:
                return _append_chunks(
                    iter(lambda: payload.read(65536), b""),
                    destination,
                    description=description,
                )

    if not transport.available:
        raise RuntimeError(transport.message)
    try:
        response = _request(
            url,
            user_agent=user_agent,
            description=description,
            impersonate=impersonate,
            stream=True,
        )
        try:
            return _append_chunks(
                response.iter_content(chunk_size=65536),
                destination,
                description=description,
            )
        finally:
            response.close()
    except _CURL_CFFI_REQUEST_EXCEPTION as exc:
        if not _switch_to_system_curl_after_tls_failure(
            transport,
            system_curl_path=system_curl_path,
            subprocess_kwargs=subprocess_kwargs,
            error=exc,
            on_transport_fallback=on_transport_fallback,
        ):
            raise
        return _append_resource(
            url,
            destination,
            transport=transport,
            user_agent=user_agent,
            description=description,
            impersonate=impersonate,
            subprocess_kwargs=subprocess_kwargs,
            system_curl_path=system_curl_path,
            on_transport_fallback=on_transport_fallback,
        )


def _append_chunks(
    chunks: Iterable[bytes],
    destination: Path,
    *,
    description: str,
) -> int:
    original_size = destination.stat().st_size if destination.exists() else 0
    destination_existed = destination.exists()
    bytes_written = 0
    try:
        with destination.open("ab") as handle:
            for chunk in chunks:
                if chunk:
                    handle.write(chunk)
                    bytes_written += len(chunk)
    except BaseException:
        if destination_existed:
            with destination.open("r+b") as handle:
                handle.truncate(original_size)
        else:
            destination.unlink(missing_ok=True)
        raise

    if not bytes_written:
        if not destination_existed:
            destination.unlink(missing_ok=True)
        raise RuntimeError(f"{description} returned an empty response")
    return bytes_written


def _update_track(
    track: Track,
    *,
    transport: ChaturbateHTTPTransport,
    user_agent: Optional[str],
    impersonate: str,
    initial_segments: int = 3,
    subprocess_kwargs: Optional[dict] = None,
    system_curl_path: Optional[str] = None,
    on_transport_fallback: Optional[Callable[[str], None]] = None,
) -> float:
    try:
        playlist_data = _fetch_bytes(
            track.playlist_url,
            transport=transport,
            user_agent=user_agent,
            description=f"{track.kind} playlist",
            impersonate=impersonate,
            subprocess_kwargs=subprocess_kwargs,
            system_curl_path=system_curl_path,
            on_transport_fallback=on_transport_fallback,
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
            transport=transport,
            user_agent=user_agent,
            description=f"{track.kind} initialization segment",
            impersonate=impersonate,
            subprocess_kwargs=subprocess_kwargs,
            system_curl_path=system_curl_path,
            on_transport_fallback=on_transport_fallback,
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
            transport=transport,
            user_agent=user_agent,
            description=f"{track.kind} media segment",
            impersonate=impersonate,
            subprocess_kwargs=subprocess_kwargs,
            system_curl_path=system_curl_path,
            on_transport_fallback=on_transport_fallback,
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
    transport: ChaturbateHTTPTransport,
    user_agent: Optional[str],
    impersonate: str,
    subprocess_kwargs: Optional[dict],
    system_curl_path: Optional[str],
    on_transport_fallback: Optional[Callable[[str], None]],
) -> bytes:
    playlist = _fetch_bytes(
        playlist_url,
        transport=transport,
        user_agent=user_agent,
        description="video playlist",
        impersonate=impersonate,
        subprocess_kwargs=subprocess_kwargs,
        system_curl_path=system_curl_path,
        on_transport_fallback=on_transport_fallback,
    ).decode("utf-8", "replace")
    init_url, segments = _parse_media_playlist(playlist, playlist_url)
    if not init_url or not segments:
        raise RuntimeError("The video playlist has no initialization or media segment")

    with tempfile.TemporaryDirectory(prefix="chaturbate_preview_") as temp_name:
        fragment_path = Path(temp_name) / "preview_fragments.mp4"
        _append_resource(
            init_url,
            fragment_path,
            transport=transport,
            user_agent=user_agent,
            description="video initialization segment",
            impersonate=impersonate,
            subprocess_kwargs=subprocess_kwargs,
            system_curl_path=system_curl_path,
            on_transport_fallback=on_transport_fallback,
        )
        for segment in segments[-3:]:
            _append_resource(
                segment[0],
                fragment_path,
                transport=transport,
                user_agent=user_agent,
                description="video media segment",
                impersonate=impersonate,
                subprocess_kwargs=subprocess_kwargs,
                system_curl_path=system_curl_path,
                on_transport_fallback=on_transport_fallback,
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
        ffmpeg_path: str = "ffmpeg",
        user_agent: Optional[str] = None,
        browser: Optional[str] = None,
        cookie_args: Optional[list[str]] = None,
        subprocess_kwargs: Optional[dict] = None,
        system_curl_path: Optional[str] = None,
    ) -> Optional[tuple[bytes, int, int]]:
        width, height = 320, 180
        transport = resolve_chaturbate_transport(
            system_curl_path, subprocess_kwargs
        )
        if not transport.available:
            return None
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
                transport=transport,
                user_agent=user_agent,
                impersonate=_impersonation_browser(browser),
                subprocess_kwargs=subprocess_kwargs,
                system_curl_path=system_curl_path,
                on_transport_fallback=lambda message: debug_log(
                    "Chaturbate", message
                ),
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
        system_curl_path: Optional[str] = None,
    ) -> ChaturbateDownloadResult:
        def log(message: str) -> None:
            debug_log("Chaturbate", message)
            if on_log:
                on_log(message)

        transport = resolve_chaturbate_transport(
            system_curl_path, subprocess_kwargs
        )
        if not transport.available:
            return ChaturbateDownloadResult("error", transport.message)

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
                            transport=transport,
                            user_agent=user_agent,
                            impersonate=_impersonation_browser(browser),
                            subprocess_kwargs=subprocess_kwargs,
                            system_curl_path=system_curl_path,
                            on_transport_fallback=log,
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
