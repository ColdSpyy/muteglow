# Changelog

## v2.3.0

- Muting or unmuting now has a proper bit of feedback: the mic does a little bounce and the pill glows red or green for a moment
- Each speaker bubble gets a thin ring showing their share of the talking so far, so you can see who's been talking the most
- Compact mode (tray menu): the pill shrinks down to a round button with just the mic, and the bubbles follow it in
- Much smoother: it was only managing about 30fps and the animations ran slow because of it. Drawing is roughly 5x cheaper now, it runs at your screen's refresh rate (60, 120, 144...) and animations keep the right speed even if a frame is late
- Fixed two names being half open at once when you move the mouse quickly along the bubbles. Now one closes before the next one opens

## v2.2.0

- Hover a speaker bubble to see who it is. The bubble stretches into a little capsule with their full name and the others slide over to make room
- There's a proper Windows build now, so you don't need Python. Download the zip from Releases, unzip, run MuteGlow.exe and it installs itself to %LOCALAPPDATA%\MuteGlow\app and starts with Windows. Running a newer one updates it
- Bubbles draw a lot faster (it was redrawing a mostly empty window every frame)

## v2.1.0

- New: speaker bubbles. When someone talks their initial pops up next to the pill with a green ring, like the border Zoom puts around the active speaker. If someone else talks they slide in next to the pill and push the others along, so the order is always who spoke most recently. Up to 4 people, and anyone quiet for 20 seconds fades out
- It only counts someone as talking if Zoom marks them as the active speaker, they're unmuted and Zoom is actually playing sound, because Zoom keeps the last speaker marked even after they stop
- The ring breathes a little with how loud they are
- Needs pycaw now (added to requirements.txt)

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
