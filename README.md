<div align="center">

# Echo

**Save the moment after it happens.**

Echo quietly keeps the last few minutes of your game in the background.
Something great happens? Press a key and keep it.

[**⬇ Download Echo for Windows**](https://github.com/Echocapture/echo/releases/latest/download/Echo-Setup.exe)

Free and open source · Windows 10 & 11 (64-bit) · [What's new](https://github.com/Echocapture/echo/releases)

</div>

![Something great happens, you open Echo and save the last 30 seconds as a clip](images/save-a-moment.gif)

## What it does

- **Save recent gameplay.** The last 15 seconds, 30 seconds, 1, 2, 5, 15 or 30 minutes, saved after it happened.
- **Screenshots** of the moment you pressed the keys, even in games where normal screenshots come out black.
- **Recordings** you start and stop yourself.
- **Game sound and voice chat** in every clip. Your own mic only if you turn it on.
- **Trim** clips right in the menu. Save the trim as a new clip, or replace the original.
- **A folder for each game**, named after the game.
- **Only while gaming** (optional): Echo captures only while a game is in front, and stays out of the way the rest of the time.
- **Light on your PC.** Uses your graphics card's video encoder (NVIDIA, AMD or Intel), so games barely slow down.
- **Updates itself, when you say so.** Click the update notice to see what's new, then **Update now**. You can also right-click the tray icon → **Check for updates**, or use Settings → System.

## A quick tour

**The menu.** Press the shortcut over any game: take a screenshot, save recent gameplay, start a recording or open your captures. Your latest capture is on the left.

![The Echo menu over a game](images/1-menu.png)

**Save recent gameplay.** Pick how far back to go. Echo saves what already happened.

![Save recent gameplay](images/2-save-gameplay.png)

**Watch your captures.** Open a clip right in the menu to play it, trim it, delete it or find it in its folder. Use ↑ ↓ to flip through older captures.

![Previewing a clip](images/3-preview.png)

**Trim.** Move the start and end, watch the part you picked, and press Enter. Then choose **Save as new clip** (the original stays as it is) or **Replace original** (the original goes to the Recycle Bin, so you can still get it back).

![Watching a clip in the menu and trimming it to the best part](images/watch-and-trim.gif)

![Save as new clip or replace the original](images/4b-trim-save.png)

**Settings.** Tabs down the left (Shortcuts, Saving, Video, Sound, Look, System) keep everything a click away: shortcuts, save folder, video quality, resolution, frame rate, sound, microphone and more. Press **Tab** to go to the next tab.

![Settings](images/5-settings.png)

**Menu styles.** Pick a look in Settings → **Look** → Menu style: Classic, Midnight, Neon, Sunset, Forest, Light, Aero, Aero Night, Forest Glass, Abyss, Bio, Storm or DORFic. Aero and Aero Night are inspired by Frutiger Aero (glossy buttons, sky-blue glass, bubbles); Forest Glass, Abyss, Bio, Storm and DORFic are its dark, moody side. Each one styles the menu, Settings, notices and tray menu together, and the menu changes as you pick.

![Going through the menu styles in Settings](images/menu-styles.gif)

**Notices.** A small notice confirms every save; click it to see the file. While you record, a REC timer shows how long it's been going.

<p align="center"><img src="images/6-notices.png" width="560" alt="Recording, screenshot and clip notices"></p>

**The tray icon.** Click it to open the menu; right-click it for your captures folder, Settings, updates and **What's new** in your version.

<p align="center"><img src="images/7-tray-menu.png" width="420" alt="The tray menu"></p>

## Install

1. Click **[Download Echo](https://github.com/Echocapture/echo/releases/latest/download/Echo-Setup.exe)** and run `Echo-Setup.exe`.
2. Windows may show **"Windows protected your PC"** because Echo is new and not yet well known.
   Click **More info → Run anyway**.
3. Pick a folder for your videos and screenshots, then finish. Echo starts and shows
   **"Echo is capturing"** in the top-right corner.
4. Press **Ctrl + Alt + C** to open the menu. You can change the keys in Settings.

## How to use

| | |
|---|---|
| **Ctrl + Alt + C** | Open or close the Echo menu |
| **← →** or **A / D** | Move |
| **Enter** | Select |
| **Esc** | Back / close |

In the trim screen: **← →** moves 1 second, **↑ ↓** switches between start and end. Click the video or press **Space** to pause; while paused, moving the start or end shows that exact frame.

## Performance

Echo hands the video work to your graphics card's built-in video encoder, a separate part of the chip from the one that draws your game, so it barely touches your frame rate.

Measured with Echo Beta V40, keeping the last 10 minutes with game sound, on a 4K screen showing moving 60 fps video:

| What Echo is doing | CPU | RAM | Graphics card |
|---|---|---|---|
| Waiting for a game (*Only while gaming* on) | 0% | 70 MB | 0% |
| Capturing at 4K, 60 fps (the screen's own size) | 0.3% (a tenth of one core) | 280 MB | 5% busy · video encoder 23% |
| Capturing at 1440p, 60 fps | 2.3% (about ¾ of one core) | 410 MB | 10% busy · video encoder 13% |
| Capturing at 1080p, 60 fps | 2.4% (about ¾ of one core) | 370 MB | 9% busy · video encoder 7% |

<sub>Test PC: AMD Ryzen 9 9950X3D (16 cores), NVIDIA GeForce RTX 5090. CPU is the share of the whole processor, as Task Manager shows it; on a CPU with fewer cores the same work shows as a bigger share. Recording below your screen's size costs a bit more CPU, because Echo shrinks each frame first. Saving a clip briefly uses more while the file is written.</sub>

Recent gameplay is kept on your drive, not in RAM: up to about 5–6 GB for 15 minutes, cleared when Echo closes.

## Good to know

- Works with windowed and borderless games. In exclusive fullscreen the menu may not show over the game, but an **instant clip shortcut** (set one in Settings) still saves.
- If a game runs as administrator, Echo's shortcuts only work if Echo does too.
- **Uninstall:** Settings → Apps → Installed apps → Echo. Your videos and screenshots are kept.

## Help make Echo better

Echo is made by one person, and it's open source so anyone can help.

- **Found a bug?** [Report it](https://github.com/Echocapture/echo/issues/new?template=bug_report.yml). Your graphics card and the end of Echo's log help a lot.
- **Have an idea?** [Suggest it](https://github.com/Echocapture/echo/issues/new?template=feature_request.yml).
- **Want to code?** Echo is written in Python. [CONTRIBUTING.md](CONTRIBUTING.md) shows how to run it from source, build the installer and send a change.
  Help testing on **AMD** and **Intel** graphics cards is especially welcome.

## Support Echo

Echo is free. If it saved a moment you love, you can [buy me a coffee on Ko-fi](https://ko-fi.com/echocapture) ☕.

---

<sub>© 2026 Echocapture and contributors. Echo is free software under the [GNU General Public License v3](LICENSE) or later:
you can use, study, share and change it, as long as what you share stays under the same licence.
Echo includes [FFmpeg](https://ffmpeg.org) (GNU GPL v3), which runs as a separate program. Its licence comes with the installer, and its source code is at
[github.com/FFmpeg/FFmpeg](https://github.com/FFmpeg/FFmpeg/commit/946fcce07b).</sub>
