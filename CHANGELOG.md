# Changelog

## v2.0.2

- Fixed the pill getting lost off screen when you have two monitors of different sizes (it could end up in a gap no screen shows). It now always snaps back onto the nearest screen, including if you unplug or move a monitor

## v2.0.1

- Fixed MuteGlow sometimes not starting after Windows restarts for an update. It now waits for the taskbar to be ready before starting
- If the pill fails to start it retries a few times instead of quietly dying
- Writes a small log to %APPDATA%\MuteGlow\muteglow.log so you can see what went wrong

## v2.0.0

Pretty much a rewrite of the pill.

- New look: dark minimal pill, colour only on the mic icon, smooth edges and a soft shadow
- Animations: springs out of a dot when you leave Zoom and tucks away when you come back, icon + label crossfade when you mute/unmute, small squish on click, grows slightly on hover
- Checks Zoom every 0.1s instead of 0.3s so it feels instant
- Starts with Windows automatically (you can turn this off in the tray menu)
- Clicking the pill no longer steals focus from whatever app you were in
- Doesn't show up in Alt+Tab anymore
- Fixed position saving when the window has padding around it
- Added install.bat

## v1.0.0

First version.

- Floating red MUTED / green LIVE pill, 110x36, 90% opacity, always on top
- Only shows while a Zoom meeting is running and Zoom isn't the focused window
- Reads mute state from Zoom's mute button with UI Automation
- Click to toggle mute, drag to move, position is remembered
- Tray icon with Reset position and Quit
