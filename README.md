# hidemyiphone

Move an iPhone's location by clicking a map on your computer. Every app on the phone that asks
"where am I?" (Find My, Maps and so on) gets the spot you pick.

It is a small program that runs on your own computer and talks to the phone over a cable (or Wi-Fi,
after the first cable setup). It uses the same location-testing feature Apple gives app developers,
through [pymobiledevice3](https://github.com/doronz88/pymobiledevice3).

## Install (easy way, no Python needed)

Visit **https://hidemyiphone.joshhuang.me/** on your Mac or Windows computer:

- **Mac (10 seconds, no Gatekeeper popup):**
  ```sh
  curl -fsSL https://hidemyiphone.joshhuang.me/run | sh
  ```
  Installs `HideMyiPhone.app` into `~/Applications` and opens it.
- **Windows:** download `HideMyiPhone-win-x64.exe` from the latest GitHub Release (install Apple's
  free **Apple Devices** app from the Microsoft Store if prompted for the USB driver).

Closing the app window while faking tucks it into your menu bar / system tray so the fake location
stays active. Choose **Back to real & Quit** (or `⌘Q`) to restore your real location and exit.

## Run from source (developers)

1. Install: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt` (Python 3.10 to 3.12).
   - Windows: also install Apple's "Apple Devices" app (or iTunes) for the USB driver, and use
     `.venv\Scripts\pip` / `.venv\Scripts\python`.
   - Linux: also install `usbmuxd`.
2. Plug the iPhone in, unlock it, tap **Trust**.
3. Turn on Developer Mode on the phone. The page walks you through it with pictures the first time
   (Settings > Privacy & Security > Developer Mode, restart, confirm). It stays on afterwards.

Run in browser mode:

```
.venv/bin/python hidemyiphone.py
```

Or build the standalone native desktop app locally (macOS/Windows):

```
.venv/bin/pip install -r requirements-app.txt
.venv/bin/python packaging/build.py
```

Tagging a release (`git tag v1.0.0 && git push --tags`) builds Mac (Apple Silicon + Intel) and
Windows binaries automatically via GitHub Actions and publishes them to GitHub Releases.

## Use

This opens the map (or http://localhost:8000 in browser mode).

- **Pick a spot:** click the map, drag the pin, search for a place, or choose a saved spot.
- **Exact spot:** paste an address, coordinates (`40.7580, -73.9855`) or a Google Maps link into the
  search box.
- **Saved spots:** up to 5. Fake a location, then "Save this spot". The pencil renames, the × removes.
  They live in `places.json` on your computer; a fresh install starts with four.
- **Stop:** "Back to real location", or Ctrl+C in the terminal.

The first move after plugging in takes longer: the program connects and loads Apple's developer image
onto the phone (downloaded the first time, which needs internet on the computer).

## How long the fake location lasts

It lasts while this program is running and can reach the phone. The phone goes back to its real
location some minutes after the connection is lost.

- **Cable:** stays on as long as it is plugged in.
- **Unplugged:** while plugged in, hidemyiphone records the phone's Wi-Fi addresses, MAC, and
  `.local` hostname (`state.json`) so unplugging hands off directly over Wi-Fi without waiting on
  slow multicast broadcasts. Leave the house and it drops. Some networks (campus, hotel, guest
  Wi-Fi) block devices from talking to each other at all, and Wi-Fi mode will not work there.
- **Dropped connection:** a watchdog inside the program checks the phone every few seconds and puts
  your spot back as soon as it can reach the phone again, with or without the browser tab open.
- **Restart:** your spot is remembered (`state.json`) and put back when the program starts again.
  Ctrl+C is the exception: that deliberately returns the phone to its real location.
- **Locked phone:** normal screen-off Wi-Fi sleep wakes on direct reconnect; if iOS itself refuses
  new developer connections (after a reboot or a long lock), hidemyiphone reports it as locked and
  retries every 5 seconds until you unlock it.
- **Sleep:** the program keeps the computer from sleeping when idle (macOS, Windows, and Linux with
  systemd). Closing a laptop lid still puts it to sleep.

## Find My

Friends see the location of whichever of your devices is set under Find My > Me > "From". Make sure
that is this iPhone. Updates take a few minutes to reach other people. Find My on your own Mac can
keep showing your real location even while friends see the fake one, so check with a friend, not
your Mac.

## Good to know

- Apps can tell a location is simulated if they check for it. Find My showed the fake spot in testing;
  other apps may not.
- The page only works from this computer. Requests from other websites are refused.
- The page loads its map from the internet, so the computer needs to be online.
