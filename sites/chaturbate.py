"""Chaturbate status, preview, and LL-HLS recording support."""

from __future__ import annotations

import importlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Callable, Iterable, Optional, TypeVar
from urllib.parse import parse_qsl, urljoin, urlsplit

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
    from curl_cffi.requests import Session as CurlSession
else:
    Curl = object
    CurlHttpVersion = object
    requests = object
    CurlResponse = object
    CurlSession = object


_PROJECT_VENV = Path(__file__).resolve().parents[1] / "Stream_Venv"


def _venv_site_packages(root: Path) -> list[Path]:
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    paths = [
        root / "Lib" / "site-packages",
        root / "lib" / f"python{version}" / "site-packages",
        root / "lib64" / f"python{version}" / "site-packages",
    ]
    return paths


_CURL_CFFI_IMPORT_ERROR = ""
_RetryResult = TypeVar("_RetryResult")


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
        added_to_path = path_string not in sys.path
        if added_to_path:
            sys.path.insert(0, path_string)
        try:
            module = importlib.import_module("curl_cffi")
        except ModuleNotFoundError as exc:
            if added_to_path:
                sys.path.remove(path_string)
            if exc.name != "curl_cffi":
                _CURL_CFFI_IMPORT_ERROR = str(exc)
        except ImportError as exc:
            if added_to_path:
                sys.path.remove(path_string)
            _CURL_CFFI_IMPORT_ERROR = str(exc)
        else:
            return module
    return None


def _load_bundled_curl_cffi() -> ModuleType | None:
    running_in_bundled_venv = Path(sys.prefix).resolve() == _PROJECT_VENV.resolve()

    if running_in_bundled_venv:
        module = _try_import_curl_cffi()
        if module is not None and Path(
            getattr(module, "__file__", "")
        ).resolve().is_relative_to(_PROJECT_VENV.resolve()):
            return module
        if module is not None:
            _CURL_CFFI_IMPORT_ERROR = (
                "curl_cffi was not loaded from the project virtual environment"
            )

    module = _import_curl_cffi_from_paths(_venv_site_packages(_PROJECT_VENV))
    if module and Path(
        getattr(module, "__file__", "")
    ).resolve().is_relative_to(_PROJECT_VENV.resolve()):
        return module
    if module:
        _CURL_CFFI_IMPORT_ERROR = (
            "curl_cffi was not loaded from the project virtual environment"
        )
    return None


ORIGIN = "https://chaturbate.com"
REFERER = "https://chaturbate.com/"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:160.0) "
    "Gecko/20100101 Firefox/160.0"
)
_curl_cffi = _load_bundled_curl_cffi()
CURL = getattr(_curl_cffi, "Curl", None) if _curl_cffi else None
CURL_HTTP_VERSION = (
    getattr(_curl_cffi, "CurlHttpVersion", None) if _curl_cffi else None
)
requests = getattr(_curl_cffi, "requests", None) if _curl_cffi else None


class _NoCurlCffiRequestException(Exception):
    pass


CURL_REQUEST_HTTP_ERROR: type[BaseException] = _NoCurlCffiRequestException
_CURL_CFFI_REQUEST_EXCEPTION: type[BaseException] = _NoCurlCffiRequestException
if _curl_cffi:
    try:
        _curl_cffi_exceptions = importlib.import_module(
            "curl_cffi.requests.exceptions"
        )
        CURL_REQUEST_HTTP_ERROR = getattr(_curl_cffi_exceptions, "HTTPError")
        _CURL_CFFI_REQUEST_EXCEPTION = getattr(
            _curl_cffi_exceptions, "RequestException"
        )
    except (AttributeError, ImportError) as exc:
        _CURL_CFFI_IMPORT_ERROR = str(exc)
        _curl_cffi = None
        CURL = None
        CURL_HTTP_VERSION = None
        requests = None

if _curl_cffi and any(
    component is None
    for component in (
        CURL,
        CURL_HTTP_VERSION,
        requests,
        CURL_REQUEST_HTTP_ERROR,
        _CURL_CFFI_REQUEST_EXCEPTION,
    )
):
    _CURL_CFFI_IMPORT_ERROR = "curl_cffi is missing its HTTP/2 request API"
    _curl_cffi = None
    CURL = None
    CURL_HTTP_VERSION = None
    requests = None

CURL_CFFI_BUNDLED = bool(
    _curl_cffi
    and Path(getattr(_curl_cffi, "__file__", "")).resolve().is_relative_to(
        _PROJECT_VENV.resolve()
    )
)
CURL_CFFI_VERSION = getattr(_curl_cffi, "__version__", "unknown")
CURL_CFFI_VERSION_TEXT = "not installed in the project virtual environment"
CURL_CFFI_HTTP2_AVAILABLE = False
CURL_CFFI_HTTP3_AVAILABLE = False
CURL_CFFI_HTTP_VERSION = None
if CURL_CFFI_BUNDLED:
    try:
        curl = CURL()
        try:
            curl_version_info = curl.version()
        finally:
            curl.close()
    except (ImportError, OSError, RuntimeError) as exc:
        CURL_CFFI_VERSION_TEXT = f"unavailable ({exc})"
    else:
        if isinstance(curl_version_info, bytes):
            CURL_CFFI_VERSION_TEXT = curl_version_info.decode("utf-8", "replace")
        else:
            CURL_CFFI_VERSION_TEXT = str(curl_version_info)
        curl_features = CURL_CFFI_VERSION_TEXT.lower()
        CURL_CFFI_HTTP2_AVAILABLE = (
            "nghttp2/" in curl_features
            and getattr(CURL_HTTP_VERSION, "V2TLS", None) is not None
        )
        CURL_CFFI_HTTP3_AVAILABLE = (
            "ngtcp2/" in curl_features and "nghttp3/" in curl_features
        ) or "quiche/" in curl_features or "msh3/" in curl_features
        if CURL_CFFI_HTTP2_AVAILABLE:
            CURL_CFFI_HTTP_VERSION = CURL_HTTP_VERSION.V2TLS

_SYSTEM_CURL_BROWSER_ALIASES = {
    "brave": "chrome",
    "chromium": "chrome",
    "opera": "chrome",
}
_CURL_CFFI_BROWSER_ALIASES = dict(_SYSTEM_CURL_BROWSER_ALIASES)

POLICY = SitePolicy(
    key="chaturbate.com",
    display_name="Chaturbate",
    hosts=("chaturbate.com",),
    referer=REFERER,
)


@dataclass
class PendingSegment:
    url: str
    duration: float
    # The link it was requested with, to tell an old link from a refused one.
    playlist_url: str
    download: Future[Optional[bytes]]
    # Segments that expired before this one was listed.
    missed_before: int = 0


@dataclass
class Track:
    kind: str
    playlist_url: str
    fragment_path: Path
    # Paths, not full URLs: the session code in the URL changes when it expires.
    seen_segments: set[str] = field(default_factory=set)
    initialized: bool = False
    segment_count: int = 0
    bytes_written: int = 0
    duration_written: float = 0.0
    last_sequence: Optional[int] = None
    # Requested but not written yet, in playlist order.
    pending: deque[PendingSegment] = field(default_factory=deque)
    # Lost since the last segment written. Only a hole if another one follows.
    skipped_segments: int = 0
    missed_segments: int = 0
    missed_duration: float = 0.0


@dataclass(frozen=True)
class ChaturbateDownloadResult:
    status: str
    message: str = ""
    split_requested: bool = False
    output_file: Optional[str] = None
    error_logged: bool = False


class CurlHTTPError(RuntimeError):
    def __init__(
        self,
        status: int,
        description: str,
        detail: str,
        *,
        server_header: Optional[str] = None,
        x_reason_header: Optional[str] = None,
    ):
        self.status = status
        self.server_header = server_header
        self.x_reason_header = x_reason_header
        super().__init__(f"{description} failed with HTTP {status}: {detail}")


class CurlTransportError(RuntimeError):
    pass


@dataclass
class ChaturbateHTTPTransport:
    backend: str
    curl_path: Optional[str]
    http3_available: bool
    supports_impersonation: bool
    message: str
    # Keeps connections open between requests while recording.
    session: Optional[CurlSession] = field(default=None, repr=False, compare=False)
    fallback_lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False
    )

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


_REQUEST_MAX_ATTEMPTS = 3
_REQUEST_RETRY_BASE_DELAY = 1.0
# A missing segment has usually expired, so don't fall behind waiting for it.
_MISSING_SEGMENT_MAX_ATTEMPTS = 2
# Finish the recording if no new segment arrives for this long.
_NO_PROGRESS_SECONDS = 60
_CAPTURE_PREFIX = "chaturbate_capture_"
_CAPTURE_INFO = "capture.json"
# The CDN limits the speed of each connection, and one connection can be too
# slow for 1080p. Fetch a few segments at once so none expire before we get them.
_MAX_PARALLEL_SEGMENTS = 4
# An audio step longer than this many seconds means a segment is missing.
_AUDIO_HOLE_SECONDS = 0.1


def check_status(
    url: str,
    context: SiteCheckContext,
    check_args: list[str],
) -> SiteStatus:
    def handle_error(stderr: str, _stdout: str) -> SiteStatus | None:
        if "room is password protected" in stderr:
            return SiteStatus("private", "🔒 Password protected")
        return None

    browser = _impersonation_browser(context.browser)
    if not any(arg.startswith("--impersonate") for arg in check_args):
        check_args = [*check_args, "--impersonate", browser]

    cookie_options = (*context.cookie_args, *check_args)
    if context.browser and not any(
        arg in ("--cookies", "--cookies-from-browser")
        for arg in cookie_options
    ):
        check_args = [
            *check_args,
            "--cookies-from-browser",
            context.browser,
        ]

    check_args = [
        *check_args,
        "--add-headers", "Origin: https://chaturbate.com",
        "--add-headers", "Referer: https://chaturbate.com/",
    ]

    status_context = replace(context, user_agent="")
    return run_ytdlp_status_check(url, status_context, check_args, handle_error)


def _redact_urls(text: str) -> str:
    return re.sub(
        r"(https?://[^\s?]+)\?[^\s]+",
        r"\1?<query-redacted>",
        text,
    )


def _session_parameter_present(url: str) -> bool:
    try:
        return any(
            name == "session"
            for name, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True)
        )
    except ValueError:
        return False


def _curl_response_diagnostic_headers(
    header_path: Path,
) -> tuple[Optional[str], Optional[str]]:
    try:
        lines = header_path.read_text(
            encoding="iso-8859-1",
            errors="replace",
        ).splitlines()
    except OSError:
        return None, None

    server_header: Optional[str] = None
    x_reason_header: Optional[str] = None
    for line in lines:
        if line.startswith("HTTP/"):
            server_header = None
            x_reason_header = None
            continue
        name, separator, value = line.partition(":")
        if not separator:
            continue
        if name.strip().lower() == "server":
            server_header = value.strip()
        elif name.strip().lower() == "x-reason":
            x_reason_header = value.strip()
    return server_header, x_reason_header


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
        status_match = re.search(
            r"(?:returned error:\s*|HTTP(?:/\d(?:\.\d+)?)?\s+Error\s+)(\d{3})",
            detail,
            re.IGNORECASE,
        )
        if status_match:
            raise CurlHTTPError(
                int(status_match.group(1)), description, detail[-1200:]
            )
        lowered_detail = detail.lower()
        if re.search(r"\bcurl:\s*\(\d+\)", lowered_detail) or any(
            marker in lowered_detail
            for marker in (
                "connection refused",
                "connection reset",
                "connection aborted",
                "connection timed out",
                "network is unreachable",
                "temporary failure in name resolution",
                "remote end closed",
                "read operation timed out",
                "read error",
                "ssl",
                "tls",
                "timed out",
            )
        ):
            raise CurlTransportError(
                f"{description} failed (exit {result.returncode}): {detail[-1200:]}"
            )
        raise RuntimeError(
            f"{description} failed (exit {result.returncode}): {detail[-1200:]}"
        )
    return result.stdout


def _impersonation_browser(browser: Optional[str]) -> str:
    target = (browser or "").split(":", 1)[0].strip().lower()
    return target or "firefox"


def _system_curl_impersonation_browser(browser: str) -> str:
    return _SYSTEM_CURL_BROWSER_ALIASES.get(browser, browser)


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
        return ChaturbateHTTPTransport(
            backend="curl_cffi",
            curl_path=None,
            http3_available=CURL_CFFI_HTTP3_AVAILABLE,
            supports_impersonation=True,
            message=(
                f"Chaturbate HTTP transport: bundled curl_cffi {CURL_CFFI_VERSION}; "
                "HTTP/1.1 available, HTTP/2 available, "
                f"HTTP/3 {'available' if CURL_CFFI_HTTP3_AVAILABLE else 'unavailable'}"
            ),
        )

    failures: list[str] = []
    if CURL_CFFI_BUNDLED and _CURL_CFFI_IMPORT_ERROR:
        failures.append(
            f"bundled curl_cffi could not initialize: {_CURL_CFFI_IMPORT_ERROR}"
        )
    elif CURL_CFFI_BUNDLED and CURL_CFFI_VERSION_TEXT.startswith("unavailable"):
        failures.append(
            f"bundled curl_cffi could not initialize: {CURL_CFFI_VERSION_TEXT}"
        )
    elif CURL_CFFI_BUNDLED:
        failures.append(
            "bundled curl_cffi: HTTP/1.1 available, HTTP/2 unavailable, "
            f"HTTP/3 {'available' if CURL_CFFI_HTTP3_AVAILABLE else 'unavailable'}"
        )
    elif _CURL_CFFI_IMPORT_ERROR:
        failures.append(
            f"bundled curl_cffi could not be loaded: {_CURL_CFFI_IMPORT_ERROR}"
        )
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
            f"{reason}. Run setup.sh or setup_windows.bat to install bundled "
            "curl_cffi, or set an HTTP/2-enabled curl executable in "
            "Settings > Browser - Cookies."
        ),
    )


def _switch_to_system_curl_after_curl_cffi_failure(
    transport: ChaturbateHTTPTransport,
    *,
    system_curl_path: Optional[str],
    subprocess_kwargs: Optional[dict],
    error: Exception,
    on_transport_fallback: Optional[Callable[[str], None]],
) -> bool:
    with transport.fallback_lock:
        if transport.backend == "system_curl":
            return True  # Another download already switched.
        if transport.backend != "curl_cffi":
            return False
        fallback, _ = _resolve_system_curl_transport(
            system_curl_path, subprocess_kwargs
        )
        if fallback is None:
            return False

        transport.curl_path = fallback.curl_path
        transport.http3_available = fallback.http3_available
        transport.supports_impersonation = fallback.supports_impersonation
        transport.message = fallback.message
        # Last, because other downloads check it before using the rest.
        transport.backend = fallback.backend
    message = (
        f"bundled curl_cffi request failed after retries "
        f"({_redact_urls(str(error))}); switching to system curl "
        f"({fallback.curl_path})"
    )
    if on_transport_fallback:
        on_transport_fallback(message)
    else:
        debug_log("Chaturbate", message)
    return True


def _is_retryable_http_status(status: int) -> bool:
    return status in (404, 410) or 500 <= status <= 599


def _retry_chaturbate_request(
    operation: Callable[[], _RetryResult],
    *,
    description: str,
    transport_backend: Optional[str] = None,
    request_url: Optional[str] = None,
    missing_max_attempts: int = _REQUEST_MAX_ATTEMPTS,
) -> _RetryResult:
    last_error: Optional[BaseException] = None
    for attempt in range(1, _REQUEST_MAX_ATTEMPTS + 1):
        try:
            return operation()
        except CurlHTTPError as exc:
            failure = f"{description} request failed with HTTP {exc.status}"
            if description == "video playlist":
                diagnostics: list[str] = []
                if transport_backend:
                    transport_name = (
                        "bundled curl_cffi"
                        if transport_backend == "curl_cffi"
                        else "system curl"
                        if transport_backend == "system_curl"
                        else transport_backend
                    )
                    diagnostics.append(f"transport={transport_name}")
                if exc.server_header:
                    diagnostics.append(
                        f"server={exc.server_header[:200]!r}"
                    )
                if exc.x_reason_header:
                    diagnostics.append(
                        f"x-reason={exc.x_reason_header[:200]!r}"
                    )
                if request_url:
                    session_present = _session_parameter_present(request_url)
                    diagnostics.append(
                        "session query parameter present="
                        f"{'yes' if session_present else 'no'}"
                    )
                if diagnostics:
                    failure += f" ({'; '.join(diagnostics)})"
            debug_log(
                "Chaturbate",
                failure,
            )
            if not _is_retryable_http_status(exc.status):
                raise
            if exc.status in (404, 410) and attempt >= missing_max_attempts:
                raise
            last_error = exc
        except _CURL_CFFI_REQUEST_EXCEPTION as exc:
            debug_log(
                "Chaturbate",
                f"{description} request failed without an HTTP status: "
                f"{_redact_urls(str(exc))}",
            )
            last_error = exc
        except (CurlTransportError, subprocess.TimeoutExpired) as exc:
            debug_log(
                "Chaturbate",
                f"{description} request failed without an HTTP status: "
                f"{_redact_urls(str(exc))}",
            )
            last_error = exc

        if attempt == _REQUEST_MAX_ATTEMPTS:
            assert last_error is not None
            raise last_error

        # Vary it, so rooms that failed together don't all retry together.
        delay = (
            _REQUEST_RETRY_BASE_DELAY * (2 ** (attempt - 1)) * random.uniform(0.5, 1.5)
        )
        if isinstance(last_error, CurlHTTPError):
            reason = f"HTTP {last_error.status}"
        else:
            reason = _redact_urls(str(last_error))
        debug_log(
            "Chaturbate",
            f"{description} failed on attempt {attempt}; "
            f"retrying in {delay:.1f}s: {reason}",
        )
        time.sleep(delay)

    raise AssertionError("request retry loop exited unexpectedly")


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
            _system_curl_impersonation_browser(impersonate),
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
    session: Optional[CurlSession] = None,
) -> CurlResponse:
    if not CURL_CFFI_HTTP2_AVAILABLE or requests is None:
        raise RuntimeError("Bundled curl_cffi HTTP/2 transport is unavailable")
    headers = {
        "User-Agent": user_agent or DEFAULT_USER_AGENT,
        "Origin": ORIGIN,
        "Referer": REFERER,
        "Accept": "*/*",
    }
    browser_fingerprint = _curl_cffi_impersonation_browser(impersonate)
    debug_log(
        "Chaturbate",
        f"Requesting {description} via bundled curl_cffi "
        f"impersonating {browser_fingerprint}",
    )
    response = (session or requests).get(
        url,
        headers=headers,
        allow_redirects=True,
        http_version=CURL_CFFI_HTTP_VERSION,
        impersonate=browser_fingerprint,
        timeout=timeout,
        stream=stream,
    )
    try:
        response.raise_for_status()
    except CURL_REQUEST_HTTP_ERROR as exc:
        server_header = response.headers.get("server")
        x_reason_header = response.headers.get("x-reason")
        response.close()
        raise CurlHTTPError(
            response.status_code,
            description,
            _redact_urls(str(exc)),
            server_header=server_header,
            x_reason_header=x_reason_header,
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
    missing_max_attempts: int = _REQUEST_MAX_ATTEMPTS,
) -> bytes:
    if transport.backend == "system_curl":
        def fetch_system_curl() -> bytes:
            base_command = _curl_args(
                transport,
                user_agent=user_agent,
                impersonate=impersonate,
            )
            if description == "video playlist":
                with tempfile.TemporaryDirectory(
                    prefix="chaturbate_playlist_"
                ) as temp_name:
                    header_path = Path(temp_name) / "response-headers"
                    command = base_command + [
                        "--dump-header",
                        str(header_path),
                        url,
                    ]
                    debug_log("Chaturbate", f"Requesting {description}")
                    try:
                        return _run_capture(
                            command,
                            description=description,
                            timeout=25,
                            subprocess_kwargs=subprocess_kwargs,
                        )
                    except CurlHTTPError as exc:
                        (
                            exc.server_header,
                            exc.x_reason_header,
                        ) = _curl_response_diagnostic_headers(header_path)
                        raise
            command = base_command + [url]
            debug_log("Chaturbate", f"Requesting {description}")
            return _run_capture(
                command,
                description=description,
                timeout=25,
                subprocess_kwargs=subprocess_kwargs,
            )

        return _retry_chaturbate_request(
            fetch_system_curl,
            description=description,
            transport_backend=transport.backend,
            request_url=url,
            missing_max_attempts=missing_max_attempts,
        )
    if not transport.available:
        raise RuntimeError(transport.message)

    def fetch_curl_cffi() -> bytes:
        response = _request(
            url,
            user_agent=user_agent,
            description=description,
            impersonate=impersonate,
            session=transport.session,
        )
        try:
            return response.content
        finally:
            response.close()

    try:
        return _retry_chaturbate_request(
            fetch_curl_cffi,
            description=description,
            transport_backend=transport.backend,
            request_url=url,
            missing_max_attempts=missing_max_attempts,
        )
    except _CURL_CFFI_REQUEST_EXCEPTION as exc:
        if not _switch_to_system_curl_after_curl_cffi_failure(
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
            missing_max_attempts=missing_max_attempts,
        )


def _extract_playlists(
    source_url: str,
    *,
    ytdlp_path: str,
    user_agent: Optional[str],
    cookie_args: list[str],
    format_selector: Optional[str] = None,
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
        format_selector or "bestvideo+bestaudio/best",
        "--impersonate",
        impersonate,
        "--add-headers",
        "Origin: https://chaturbate.com",
        "--add-headers",
        "Referer: https://chaturbate.com/",
    ]
    if user_agent:
        command.extend(["--user-agent", user_agent])
    command.extend(cookie_args)
    command.append(source_url)

    def extract_stream_urls() -> bytes:
        return _run_capture(
            command,
            description="yt-dlp stream URL extraction",
            timeout=30,
            subprocess_kwargs=subprocess_kwargs,
        )

    output = _retry_chaturbate_request(
        extract_stream_urls,
        description="yt-dlp stream URL extraction",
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
    video_url = selected.get("video")
    if video_url:
        debug_log(
            "Chaturbate",
            "Extracted video playlist URL session query parameter present: "
            f"{'yes' if _session_parameter_present(video_url) else 'no'}",
        )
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


def _media_sequence(text: str) -> Optional[int]:
    match = re.search(r"^#EXT-X-MEDIA-SEQUENCE:(\d+)", text, re.MULTILINE)
    return int(match.group(1)) if match else None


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
        def append_system_curl_resource() -> int:
            with tempfile.TemporaryDirectory(
                prefix="chaturbate_segment_", dir=str(destination.parent)
            ) as temp_name:
                payload_path = Path(temp_name) / "segment"
                command = _curl_args(
                    transport,
                    user_agent=user_agent,
                    impersonate=impersonate,
                ) + ["--output", str(payload_path), url]
                debug_log("Chaturbate", f"Requesting {description}")
                _run_capture(
                    command,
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

        return _retry_chaturbate_request(
            append_system_curl_resource,
            description=description,
        )

    if not transport.available:
        raise RuntimeError(transport.message)

    def append_curl_cffi_resource() -> int:
        response = _request(
            url,
            user_agent=user_agent,
            description=description,
            impersonate=impersonate,
            stream=True,
            session=transport.session,
        )
        try:
            return _append_chunks(
                response.iter_content(chunk_size=65536),
                destination,
                description=description,
            )
        finally:
            response.close()

    try:
        return _retry_chaturbate_request(
            append_curl_cffi_resource,
            description=description,
        )
    except _CURL_CFFI_REQUEST_EXCEPTION as exc:
        if not _switch_to_system_curl_after_curl_cffi_failure(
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
    pool: ThreadPoolExecutor,
    initial_segments: int = 3,
    subprocess_kwargs: Optional[dict] = None,
    system_curl_path: Optional[str] = None,
    on_transport_fallback: Optional[Callable[[str], None]] = None,
) -> None:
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
        if exc.status == 410:
            raise StreamEnded(
                f"{track.kind} playlist returned HTTP 410 after retries"
            ) from exc
        raise

    playlist_text = playlist_data.decode("utf-8", "replace")
    init_url, segments = _parse_media_playlist(playlist_text, track.playlist_url)
    first_sequence = _media_sequence(playlist_text)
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
            description=f"{track.kind} init segment",
            impersonate=impersonate,
            subprocess_kwargs=subprocess_kwargs,
            system_curl_path=system_curl_path,
            on_transport_fallback=on_transport_fallback,
        )
        track.bytes_written += size
        track.initialized = True
        for segment in segments[:-initial_segments]:
            track.seen_segments.add(urlsplit(segment[0]).path)

    def fetch_segment(segment_url: str) -> Optional[bytes]:
        try:
            return _fetch_bytes(
                segment_url,
                transport=transport,
                user_agent=user_agent,
                description=f"{track.kind} media segment",
                impersonate=impersonate,
                subprocess_kwargs=subprocess_kwargs,
                system_curl_path=system_curl_path,
                on_transport_fallback=on_transport_fallback,
                missing_max_attempts=_MISSING_SEGMENT_MAX_ATTEMPTS,
            )
        except CurlHTTPError as exc:
            if exc.status == 403:
                raise
            error: BaseException = exc
        except (
            _CURL_CFFI_REQUEST_EXCEPTION,
            CurlTransportError,
            subprocess.TimeoutExpired,
        ) as exc:
            error = exc
        # One bad segment shouldn't end the recording.
        debug_log(
            "Chaturbate",
            f"Gave up on a {track.kind} segment: {_redact_urls(str(error))}",
        )
        return None

    # Ask again for segments that were refused because the link had expired.
    listed_urls = {urlsplit(url).path: url for url, _ in segments}
    new_query = urlsplit(segments[-1][0]).query
    for segment in track.pending:
        if segment.playlist_url != track.playlist_url and _was_refused(segment):
            parts = urlsplit(segment.url)
            segment.url = listed_urls.get(
                parts.path, parts._replace(query=new_query).geturl()
            )
            segment.playlist_url = track.playlist_url
            segment.download = pool.submit(fetch_segment, segment.url)

    for index, (segment_url, duration) in enumerate(segments):
        path = urlsplit(segment_url).path
        if path in track.seen_segments:
            continue
        track.seen_segments.add(path)
        missed_before = 0
        if first_sequence is not None:
            sequence = first_sequence + index
            if track.last_sequence is not None:
                missed_before = max(0, sequence - track.last_sequence - 1)
            track.last_sequence = sequence
        track.pending.append(PendingSegment(
            segment_url,
            duration,
            track.playlist_url,
            pool.submit(fetch_segment, segment_url),
            missed_before,
        ))

    _write_segments(track)


def _was_refused(segment: PendingSegment) -> bool:
    if not segment.download.done():
        return False
    error = segment.download.exception()
    return isinstance(error, CurlHTTPError) and error.status == 403


def _write_segments(track: Track, *, finish: bool = False) -> None:
    """Write the downloaded segments in order, up to the first unfinished one.

    With finish, wait for the unfinished ones and leave out any that failed.
    """
    while track.pending:
        segment = track.pending[0]
        if finish:
            wait([segment.download])
        elif not segment.download.done():
            return
        if _was_refused(segment):
            if not finish:
                if segment.playlist_url != track.playlist_url:
                    return  # The next update asks again with the new link.
                segment.download.result()  # Raises the error.
            data = None
        else:
            data = segment.download.result()

        track.pending.popleft()
        track.skipped_segments += segment.missed_before
        if not data:
            track.skipped_segments += 1
            continue
        if track.skipped_segments:
            debug_log(
                "Chaturbate",
                f"Missed {track.skipped_segments} {track.kind} segment(s)",
            )
            track.missed_segments += track.skipped_segments
            track.missed_duration += track.skipped_segments * segment.duration
            track.skipped_segments = 0
        track.bytes_written += _append_chunks(
            [data],
            track.fragment_path,
            description=f"{track.kind} media segment",
        )
        track.segment_count += 1
        track.duration_written += segment.duration


def _audio_has_holes(
    path: Path,
    *,
    ffprobe_path: str,
    subprocess_kwargs: Optional[dict] = None,
) -> bool:
    try:
        result = subprocess.run(
            [
                ffprobe_path,
                "-v", "error",
                "-select_streams", "a:0",
                "-show_entries", "packet=pts_time",
                "-of", "csv=p=0",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=False,
            **(subprocess_kwargs or {}),
        )
        times = [
            float(line.split(",")[0])
            for line in result.stdout.splitlines()
            if line and not line.startswith("N/A")
        ]
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        debug_exception("Chaturbate", "could not check audio for holes", exc)
        return True
    if result.returncode != 0 or not times:
        return True
    return any(
        not 0 <= later - earlier <= _AUDIO_HOLE_SECONDS
        for earlier, later in zip(times, times[1:])
    )


def _mux_tracks(
    tracks: list[Track],
    output: Path,
    *,
    ffmpeg_path: str,
    ffprobe_path: str = "ffprobe",
    subprocess_kwargs: Optional[dict] = None,
) -> None:
    # The tracks rarely start at the same moment. Keep their original timestamps
    # so FFmpeg doesn't reset each one to zero and play the audio early.
    command = [ffmpeg_path, "-hide_banner", "-loglevel", "error", "-y", "-copyts"]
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
        if _audio_has_holes(
            tracks[audio_index].fragment_path,
            ffprobe_path=ffprobe_path,
            subprocess_kwargs=subprocess_kwargs,
        ):
            # Many players skip over holes and play the rest of the audio early.
            # Fill them with silence, which means re-encoding the audio.
            debug_log("Chaturbate", "Audio has holes; filling them with silence")
            command.extend([
                "-af", "aresample=async=1",
                "-c:a", "aac",
                "-b:a", "192k",
            ])
    command.extend([
        "-avoid_negative_ts", "make_zero",
        "-movflags", "+faststart",
    ])
    # Firefox gets the start delay of a track wrong, by many times over, unless
    # the file and its tracks use the same timescale. 48000 is the audio's.
    same_timescale = ["-video_track_timescale", "48000", "-movie_timescale", "48000"]

    def run_ffmpeg(options: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            [*command, *options, str(output)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            **(subprocess_kwargs or {}),
        )

    try:
        result = run_ffmpeg(same_timescale)
        if result.returncode != 0 and b"movie_timescale" in result.stderr:
            debug_log("Chaturbate", "FFmpeg is too old for -movie_timescale")
            result = run_ffmpeg([])
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"FFmpeg muxing failed: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(
            f"FFmpeg muxing failed (exit {result.returncode}): {detail[-1200:]}"
        )


def _write_capture_info(capture_dir: Path, output: Path) -> None:
    """Note what recover_captures() needs if the app closes before the merge."""
    info = {"output": output.name, "pid": os.getpid(), "started": time.time()}
    try:
        (capture_dir / _CAPTURE_INFO).write_text(json.dumps(info), encoding="utf-8")
    except OSError as exc:
        debug_exception("Chaturbate", "could not save capture details", exc)


def recover_captures(
    folder: Path,
    *,
    ffmpeg_path: str,
    ffprobe_path: str,
    is_in_use: Callable[[int, float], bool],
    on_log: Callable[[str], None],
    should_stop: Callable[[], bool],
    subprocess_kwargs: Optional[dict] = None,
) -> None:
    """Merge recordings that were left unmerged when the app closed or crashed.

    is_in_use(pid, started) says whether the app that started a capture is still
    running. A capture is only deleted after it has been merged.
    """
    for capture_dir in sorted(folder.rglob(f"{_CAPTURE_PREFIX}*")):
        if should_stop():
            return
        try:
            info = json.loads(
                (capture_dir / _CAPTURE_INFO).read_text(encoding="utf-8")
            )
            name = Path(info["output"]).name
            if is_in_use(int(info["pid"]), float(info["started"])):
                continue
        except (OSError, ValueError, KeyError, TypeError):
            continue  # Not a capture we know enough about to touch.

        tracks = [
            Track(kind, "", path)
            for kind in ("video", "audio", "combined")
            if (path := capture_dir / f"{kind}_fragments.mp4").is_file()
            and path.stat().st_size
        ]
        if not tracks:
            continue
        on_log(f"Recovering unfinished recording: {name}")
        merged = capture_dir / "recovered.mp4"
        try:
            _mux_tracks(
                tracks,
                merged,
                ffmpeg_path=ffmpeg_path,
                ffprobe_path=ffprobe_path,
                subprocess_kwargs=subprocess_kwargs,
            )
            stem, number = f"{Path(name).stem} (recovered)", 1
            output = capture_dir.parent / f"{stem}.mp4"
            while output.exists():
                number += 1
                output = capture_dir.parent / f"{stem} {number}.mp4"
            merged.rename(output)
        except (OSError, RuntimeError) as exc:
            merged.unlink(missing_ok=True)
            debug_exception("Chaturbate", "could not recover a recording", exc)
            on_log(f"Could not recover {name}. The raw capture is in {capture_dir}")
            continue
        shutil.rmtree(capture_dir, ignore_errors=True)
        on_log(f"Recovered recording saved: {output.name}")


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
            description="video init segment",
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
        format_selector: Optional[str] = None,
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
                format_selector=format_selector,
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
            elif exc.status == 403:
                debug_log(
                    "Chaturbate",
                    "Preview access denied (HTTP 403); the stream may have ended "
                    "or access may have been invalidated",
                )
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
        format_selector: Optional[str] = None,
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

        def find_playlists() -> list[tuple[str, str]]:
            return _extract_playlists(
                stream_url,
                ytdlp_path=ytdlp_path,
                user_agent=user_agent,
                cookie_args=cookie_args or [],
                format_selector=format_selector,
                impersonate=_impersonation_browser(browser),
                subprocess_kwargs=subprocess_kwargs,
            )

        try:
            entries = find_playlists()
            log("Found LL-HLS tracks: " + ", ".join(kind for kind, _ in entries))
        except CurlHTTPError as exc:
            if exc.status == 410:
                log(f"Stream appears to have ended: {exc}")
                return ChaturbateDownloadResult(
                    "ended", "Stream ended before LL-HLS playlists could be resolved"
                )
            if exc.status == 403:
                message = (
                    "Access denied (HTTP 403); the stream may have ended or "
                    "access may have been invalidated"
                )
                log(f"Chaturbate: {message}")
                return ChaturbateDownloadResult(
                    "error",
                    message,
                    error_logged=True,
                )
            debug_exception("Chaturbate", "could not resolve LL-HLS playlists", exc)
            return ChaturbateDownloadResult("error", str(exc))
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            debug_exception("Chaturbate", "could not resolve LL-HLS playlists", exc)
            return ChaturbateDownloadResult("error", str(exc))

        output = Path(output_file)
        output.parent.mkdir(parents=True, exist_ok=True)
        temp_dir = Path(
            tempfile.mkdtemp(prefix=_CAPTURE_PREFIX, dir=str(output.parent))
        )
        _write_capture_info(temp_dir, output)
        # Only set once the raw tracks are no longer needed, so that a failed
        # merge or an unexpected error never deletes the recording.
        discard_capture = False
        # Kept for the whole recording, so each thread can reuse its connection.
        track_pool = ThreadPoolExecutor(max_workers=len(entries))
        segment_pools = {
            kind: ThreadPoolExecutor(max_workers=_MAX_PARALLEL_SEGMENTS)
            for kind, _ in entries
        }
        if transport.backend == "curl_cffi":
            transport.session = requests.Session()
        try:
            tracks = [
                Track(kind, playlist, temp_dir / f"{kind}_fragments.mp4")
                for kind, playlist in entries
            ]

            def update_track(track: Track) -> None:
                _update_track(
                    track,
                    transport=transport,
                    user_agent=user_agent,
                    impersonate=_impersonation_browser(browser),
                    pool=segment_pools[track.kind],
                    subprocess_kwargs=subprocess_kwargs,
                    system_curl_path=system_curl_path,
                    on_transport_fallback=log,
                )

            def refresh_links(expired: CurlHTTPError) -> None:
                log("The stream link was refused (HTTP 403); getting a new one...")
                try:
                    links = dict(find_playlists())
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    debug_exception("Chaturbate", "could not get a new link", exc)
                    raise expired from exc
                for track in tracks:
                    link = links.get(track.kind, "")
                    if urlsplit(link).path != urlsplit(track.playlist_url).path:
                        # A restarted stream can't be added to the same file.
                        raise StreamEnded("the stream was restarted or changed")
                for track in tracks:
                    track.playlist_url = links[track.kind]

            split_requested = False
            stream_ended = False
            stopped = False
            failure: Optional[str] = None
            failure_logged = False
            detected_format: Optional[tuple[str, int]] = None
            last_probe_segment_count = 0
            counts_at_refresh: list[int] = []
            last_segment_count = 0
            last_progress = time.monotonic()

            try:
                while True:
                    if should_stop and should_stop():
                        stopped = True
                        break
                    update_started = time.monotonic()
                    # Side by side, so a slow video doesn't delay the audio.
                    updates = [track_pool.submit(update_track, t) for t in tracks]
                    wait(updates)
                    try:
                        for update in updates:
                            update.result()
                    except CurlHTTPError as exc:
                        # Give up if the last new link didn't help every track.
                        counts = [track.segment_count for track in tracks]
                        if exc.status != 403 or any(
                            count == before
                            for count, before in zip(counts, counts_at_refresh)
                        ):
                            raise
                        refresh_links(exc)
                        counts_at_refresh = counts
                        continue

                    count = sum(track.segment_count for track in tracks)
                    if count > last_segment_count:
                        last_segment_count = count
                        last_progress = time.monotonic()
                    elif time.monotonic() - last_progress > _NO_PROGRESS_SECONDS:
                        raise StreamEnded(
                            f"nothing new for {_NO_PROGRESS_SECONDS} seconds"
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

                    debug_log(
                        "Chaturbate",
                        f"captured {count} media segments, {total_bytes / 1024:.0f} KiB",
                    )
                    time.sleep(
                        max(0.0, 0.8 - (time.monotonic() - update_started))
                    )
            except StreamEnded as exc:
                stream_ended = True
                log(f"Stream appears to have ended: {exc}")
            except CurlHTTPError as exc:
                if exc.status == 410:
                    stream_ended = True
                    log(f"Stream appears to have ended: {exc}")
                elif exc.status == 403:
                    failure = (
                        "Access denied (HTTP 403); the stream may have ended or "
                        "access may have been invalidated"
                    )
                    log(f"Chaturbate: {failure}")
                    failure_logged = True
                else:
                    failure = str(exc)
                    debug_exception("Chaturbate", "LL-HLS capture failed", exc)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                failure = str(exc)
                debug_exception("Chaturbate", "LL-HLS capture failed", exc)

            try:
                for track in tracks:
                    _write_segments(track, finish=True)
            except (OSError, RuntimeError) as exc:
                failure = failure or str(exc)
                debug_exception("Chaturbate", "could not save the last segments", exc)

            missed = [
                f"{track.missed_duration:.1f}s of {track.kind}"
                for track in tracks if track.missed_segments
            ]
            if missed:
                log(f"Could not download about {' and '.join(missed)} in time")

            if not any(track.segment_count for track in tracks):
                discard_capture = True
                if stopped:
                    return ChaturbateDownloadResult(
                        "stopped", "Stopped before any media segments were downloaded"
                    )
                if stream_ended:
                    return ChaturbateDownloadResult(
                        "ended", "Stream ended before any media segments were downloaded"
                    )
                message = failure or "No media segments were downloaded"
                return ChaturbateDownloadResult(
                    "error",
                    message,
                    error_logged=failure_logged,
                )

            try:
                log("Muxing downloaded LL-HLS fragments with FFmpeg...")
                _mux_tracks(
                    tracks,
                    output,
                    ffmpeg_path=ffmpeg_path,
                    ffprobe_path=ffprobe_path,
                    subprocess_kwargs=subprocess_kwargs,
                )
                discard_capture = True
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                debug_exception("Chaturbate", "fragment muxing failed", exc)
                return ChaturbateDownloadResult(
                    "error", f"{exc}. Raw capture preserved at {temp_dir}"
                )
        finally:
            for pool in (track_pool, *segment_pools.values()):
                pool.shutdown()
            if transport.session:
                transport.session.close()
            if discard_capture:
                shutil.rmtree(temp_dir, ignore_errors=True)

        if failure:
            return ChaturbateDownloadResult(
                "error",
                failure,
                output_file=str(output),
                error_logged=failure_logged,
            )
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
