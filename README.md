# hidemyiphone

Move an iPhone's location by clicking a map on your computer. Every app on the phone that asks
"where am I?" (Find My, Maps and so on) gets the spot you pick.

It is a small program that runs on your own computer and talks to the phone over a cable (or Wi-Fi,
after the first cable setup). It uses the same location-testing feature Apple gives app developers,
through [pymobiledevice3](https://github.com/doronz88/pymobiledevice3).

## Setup (once)

1. Install: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt` (Python 3.10 to 3.12).
   - Windows: also install Apple's "Apple Devices" app (or iTunes) for the USB driver, and use
     `.venv\Scripts\pip` / `.venv\Scripts\python`.
   - Linux: also install `usbmuxd`.
2. Plug the iPhone in, unlock it, tap **Trust**.
3. Turn on Developer Mode on the phone. The page walks you through it with pictures the first time
   (Settings > Privacy & Security > Developer Mode, restart, confirm). It stays on afterwards.

## Use

```
.venv/bin/python hidemyiphone.py
```

This opens http://localhost:8000.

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
- **Unplugged:** carries on over Wi-Fi while the phone is on the same Wi-Fi network as the computer.
  Leave the house and it drops. Some networks (campus, hotel, guest Wi-Fi) block devices from seeing
  each other, and Wi-Fi mode will not work there.
- **Dropped connection:** a watchdog inside the program checks the phone every few seconds and puts
  your spot back as soon as it can reach the phone again, with or without the browser tab open.
- **Restart:** your spot is remembered (`state.json`) and put back when the program starts again.
  Ctrl+C is the exception: that deliberately returns the phone to its real location.
- **Locked phone:** iOS refuses new connections while the phone is locked, so reconnecting waits
  until you unlock it.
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
