# Changelog

## v3.0.1

- Fixed the speaker bubbles not showing up when someone else shares their screen in full screen. Zoom moves everyone into a separate strip when that happens and MuteGlow wasn't looking there
- Fixed the bubbles not showing up when Zoom plays through a different speaker than the Windows default. It listens on every output now

## v3.0.0

- New look: just a round button with the mic, red and crossed out or green. No text anymore, so compact mode is gone too
- It stays there for the whole meeting now, also when Zoom is in front. If you liked it hiding, there's a "Hide while Zoom is in front" option in the tray menu
- Fixed it disappearing or turning grey when you minimise Zoom or share your screen. Zoom hides its main window when you do that and MuteGlow was only looking at that window
- Fixed clicking being slow. The way it pressed Zoom's button took over 2 seconds every time, now it's a few milliseconds
- Fast clicking works. Zoom ignores a second click that comes too quickly, so MuteGlow waits a moment and sends where you ended up
- If the host doesn't let you unmute, it goes back to red and shakes instead of showing the wrong thing
- Fixed every speaker showing up as "V". In speaker view Zoom's label starts with "Video content" and it was taking the V from that
- You don't get a bubble for yourself anymore when you're the host
- Uses a lot less CPU when you're not in a meeting
- install.bat closes the running copy first, so updating works without a restart
- Uses comtypes directly instead of uiautomation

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
