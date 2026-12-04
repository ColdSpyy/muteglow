# MuteGlow

A small floating pill that shows if you're muted in Zoom.

![MuteGlow demo](docs/demo.gif)

I kept talking while muted because the Zoom window was buried behind my browser. So now there's this little thing in the corner of my screen. It only shows up when you're in a meeting and you've clicked away from Zoom, and it disapears when you go back to Zoom.

![muted](docs/muted.png) ![live](docs/live.png)

## Features

- Reads your real mute state from Zoom about 10 times a second
- Click it to mute or unmute without switching back to Zoom
- Drag it anywhere, it remembers the spot
- Lives in the tray and starts with Windows
- Shows who's talking: a little initial bubble pops up next to the pill for each person who speaks, with a green ring on whoever is talking right now. The last person to talk always sits next to the pill. Hover a bubble to see their full name

![speaker bubbles](docs/speakers.gif)

Free and open source (MIT).

## Install

Easiest way, no Python needed: grab `MuteGlow.exe` from the [latest release](https://github.com/ColdSpyy/muteglow/releases/latest) and double click it. It copies itself to `%LOCALAPPDATA%\MuteGlow`, starts, and turns on start with Windows. To update, download the new one and run it again.

Windows might show a blue "Windows protected your PC" box because the exe isn't signed. Click More info > Run anyway.

### From source

Windows 10 or 11 with Python 3.9+ (tick "Add python.exe to PATH" when you install Python).

Download the repo, unzip, double click `install.bat`. That's it, look for the mic icon in your tray.

Or manually:

```
pip install -r requirements.txt
pythonw muteglow.py
```

## How it works

No Zoom API, no login, nothing goes over the network. It uses Windows UI Automation (the accessibility layer screen readers use) to read the label on Zoom's mute button, and clicking the pill presses that same button.

## Notes

- Windows only for now
- If a Zoom update renames the mute button the pill turns grey. The names it looks for are at the top of `muteglow.py` (`MEETING_CLASSES`, `MUTE_RE`)
- Tested on Zoom Workplace 6.x

## Uninstall

Tray icon > uncheck Start with Windows > Quit, then delete `%LOCALAPPDATA%\MuteGlow`.

## Versions

See [CHANGELOG.md](CHANGELOG.md). Older versions are on the Releases page.
