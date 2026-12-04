# Helping with Echo

Thanks for wanting to help! Echo is a small project, and every bug report, fix and idea counts.

## Reporting a bug

[Open a bug report](https://github.com/Echocapture/echo/issues/new?template=bug_report.yml) and fill in
the form. The most useful things to include:

- Your Echo version (right-click the tray icon; it's at the top of the menu).
- Your Windows version and graphics card.
- What you did, what you expected, and what happened instead.
- The end of Echo's log: press **Win + R**, type `%LOCALAPPDATA%\Echo`, open `log.txt` and copy
  the last 30 or so lines. Have a quick look first: it can contain your folder names.

## Suggesting an idea

[Open an idea](https://github.com/Echocapture/echo/issues/new?template=feature_request.yml) and
describe what you'd like Echo to do, and why.

## Working on the code

Echo is written in Python 3.12 and uses ffmpeg for capture and video.

### Run Echo from source

1. Install [Python 3.12](https://www.python.org/downloads/) and ffmpeg (`winget install Gyan.FFmpeg`).
2. Quit the installed Echo first (only one Echo can run at a time).
3. Double-click `Start Echo.bat`. The first run sets up the Python packages, which takes a minute.

Or by hand:

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-build.txt
.venv\Scripts\python echo.py
```

### Build the installer

Install [Inno Setup 6](https://jrsoftware.org/isinfo.php), then:

```powershell
.\build.ps1 -Python .venv\Scripts\python.exe
```

The installer ends up in `build\Echo-Setup.exe`.

### Where things are

| File | What it is |
|---|---|
| `echo.py` | The app: capture buffer, menu, preview, editors, settings, notifications, updates |
| `echo_audio.py` | Audio: game sound with or without voice chat (Windows process loopback), microphone, mixing |
| `echo_media.py` | Media: recent captures, thumbnails, preview player, trimming, Recycle Bin |
| `installer/Echo.iss` | Inno Setup script for `Echo-Setup.exe` |
| `installer/README.txt` | The user guide that's installed next to the app |
| `installer/make_art.py` | Draws the installer artwork into `installer/art/` |
| `build.ps1` | Builds `Echo.exe` and the installer in one go |

Settings and the log live in `%LOCALAPPDATA%\Echo`. The save folder is stored in
`HKCU\Software\Echo`.

### Before you send a change

- Keep the change focused on one thing, and describe what it fixes or adds.
- Check the code: `.venv\Scripts\python -m pyflakes echo.py echo_audio.py echo_media.py`
- Try it for real: run Echo from source, save a clip, take a screenshot, start and stop a
  recording, and open Settings.
- Echo should never delete a user's captures by itself, and never update without the user clicking.

### Versions and releases

Versions are named **Beta V** + a build number (Beta V40, then V41, ...). For a new release the
number goes up in three places: `APP_VERSION` in `echo.py`, `AppVersion` in
`installer/Echo.iss` and the title of `installer/README.txt`.

Releases are published on GitHub with the tag `Beta-V40` (no spaces) and the installer attached
as `Echo-Setup.exe`. Each `- ` line in the release text becomes a line in the "What's new" card
that Echo shows before updating, so keep them short and written for players.

## Licence

Echo is licensed under the [GNU GPL v3](LICENSE) (or any later version). By sending a change, you
agree that it's shared under the same licence.
