# Stream Monitor

A desktop GUI for monitoring and automatically recording live streams from multiple cam sites on Windows, macOS, and Linux.

>**Chaturbate compatibility update:** I've managed to stabilise Chaturbate status checks and recordings again following recent access restrictions. The latest changes appear to be working, but I'm going to give them some extended real-world testing before publishing another release.

>Chaturbate support should be working for now, but reliability isn't fully confirmed yet. I'll release an update once I'm confident the changes are stable.

>Other supported sites are unaffected.

**Supported sites**

- [chaturbate.com](https://chaturbate.com)
- [stripchat.com](https://stripchat.com)
- [bongacams.com](https://bongacams.com)
- [ru4.bongocams.com](https://ru4.bongocams.com)
- [camsoda.com](https://camsoda.com)
- [myfreecams.com](https://www.myfreecams.com)
- [xlovecam.com](https://www.xlovecam.com)

[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Latest Release](https://img.shields.io/github/v/release/Tazir709/stream-monitor)](https://github.com/Tazir709/stream-monitor/releases/latest)

## Feedback & Support

Found a bug, experiencing an issue, or have an idea for a new feature? **[Open an issue](https://github.com/Tazir709/stream-monitor/issues)** on GitHub.

Bug reports and feature suggestions are welcome!

## Features

- Monitor multiple models, with live status and thumbnail previews.
- Record manually or automatically when a tracked stream goes live.
- Configure recording quality, filenames, output folders, and file-size splitting.
- Use browser cookies and a custom User-Agent when a site requires them.
- Track recording progress and manage downloads from the app.

## Screenshots

![Stream Monitor showing tracked streams](https://github.com/user-attachments/assets/5b309edf-2128-4e23-888b-7a78e6ec0a5c)

![Stream Monitor settings](https://github.com/user-attachments/assets/6662865c-b07b-4da8-883b-21deac0208e8)

## Install

**Requirements:** Python 3.10+, FFmpeg available on your `PATH`, and an internet connection.

### 1. Install Python and FFmpeg

- **Windows:** Install [Python](https://www.python.org/downloads/) and FFmpeg using `winget install ffmpeg`.
- **macOS:** `brew install python ffmpeg`
- **Ubuntu/Debian:** `sudo apt install python3 python3-venv ffmpeg`
- **Fedora:** `sudo dnf install python3 ffmpeg`
- **Arch Linux:** `sudo pacman -S python python-pip python-venv ffmpeg`

### 2. Download Stream Monitor

Choose either method:

- **Download ZIP:** Download the latest release ZIP from the [Releases page](https://github.com/Tazir709/stream-monitor/releases) and extract it.
- **Clone with Git:**

  ```bash
  git clone https://github.com/Tazir709/stream-monitor.git
  cd stream-monitor
  ```

### 3. Run the setup script

Open the extracted or cloned `stream-monitor` folder.

- **Windows:** Run `setup_windows.bat`, then `launch.bat` to start Stream Monitor.
- **macOS/Linux:** Run `chmod +x setup.sh && ./setup.sh`, then follow the launch instructions below.

The setup script creates `Stream_Venv` and installs the Python dependencies. FFmpeg must be installed separately as a system application.

## Use

Launch `stream_manager.py` (double-click on Windows, or run `python stream_manager.py` from a terminal). The app starts with its project virtual environment automatically.

On Windows, you can also use the launchers in the project folder:

- Double-click `launch.bat` for normal use without a console window.
- Use **Settings → Debug Console** to enable detailed logging, filter and copy visible logs, or save the full session log. The debug launcher remains available for console-based troubleshooting.

1. Open **Settings** to choose your download folder and configure browser cookies if needed.
2. Paste a supported model URL, such as `https://chaturbate.com/username/`, and select **Add Stream**.
3. Use the per-stream **Start**/**Stop** button to control recording, or enable **Auto** to record when the model goes live. The **INFO** column shows detected resolution and FPS, such as `1920×1080@30`.

## Supported URL Formats

Paste a model's profile URL into the **Add Stream** field. The `https://` prefix and trailing slashes are optional. A leading `www.` is also accepted where present; supported URLs are normalized when added, so alternate forms of the same model count as one stream.

| Site | Accepted URL format |
|---|---|
| Chaturbate | `chaturbate.com/username` |
| Stripchat | `stripchat.com/username` or `vr.stripchat.com/cam/username` |
| CamSoda | `camsoda.com/username` |
| BongaCams | `bongacams.com/username` |
| BongaCams RU4 | `ru4.bongocams.com/username` |
| XLoveCam | `xlovecam.com/en/model/username` |
| MyFreeCams | `myfreecams.com/#username` |

## Settings at a glance

- **General:** download folders, low-disk-space fallback, auto-restart protection, and bandwidth limits.
- **Browser & Cookies:** browser/profile, optional exported cookies file, User-Agent, and an optional HTTP/2-enabled system curl path for Chaturbate.
- **Recording:** maximum resolution and FPS, filename template, and optional file-size splitting.
- **Debug Console:** optional detailed logging, live level-filtered output, copy/export, and clear-view controls. Clearing the viewer does not clear the session log.

Settings are saved automatically. The default filename template is `{username} {date} {time}`; recordings are already organized into a folder for each model. Templates support `{site}`, `{username}`, `{date}`, `{time}`, `{resolution}`, and `{fps}`. Use forward slashes (`/`) to define folders from the selected output directory, for example `{site}/{username}/{username} {date} {time}`.

File-size splitting can happen during recording (with brief gaps between segments) or after recording (which temporarily needs additional disk space). Actual segment sizes may vary with stream bitrate and keyframes.

## Troubleshooting

- **Stream appears offline or recording fails:** if the site requires login, select a browser you are logged into under **Settings → Browser & Cookies**. A matching browser User-Agent may also help.
- **BongaCams RU4 page access fails:** configure a browser under **Settings → Browser & Cookies**; RU4 requires browser cookies to read broadcaster pages.
- **Chrome/Chromium cookie access fails on Windows:** export cookies from your browser with [Get cookies.txt LOCALLY](https://chromewebstore.google.com/detail/get-cookiestxt-locally/cclelndahbckbenkjhflpdbgdldlbecc), then select the exported file in Settings.
- **FFmpeg not found:** verify `ffmpeg -version` works in a terminal and that FFmpeg is on `PATH`.
- **Chaturbate transport unavailable or requests fail:** bundled `curl_cffi` uses the selected browser's TLS fingerprint and retries failed requests before falling back to an HTTP/2-enabled `curl`. Configure one under **Settings → Browser - Cookies → Chaturbate system curl**, or leave the field blank to auto-detect `curl` on `PATH`.
- **Previews are missing:** previews require FFmpeg. Stripchat previews also require an FFmpeg build with the native H.264 decoder.
- **App does not open:** run `python stream_manager.py` from a terminal to see any startup errors.

## Output

Recordings are saved in the selected output folder, in a subfolder for each model. The default filename includes the model name and recording date/time.
