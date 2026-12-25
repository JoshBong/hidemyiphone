# hidemyiphone

Move an iPhone's location by clicking a map on your computer. Every app on the phone that asks
"where am I?" (Find My, Maps and so on) gets the spot you pick.

Free and open source, with no account, no jailbreak and nothing installed on the phone. It is a small program
that runs on your own computer and uses the same location-testing feature Apple gives app developers, through
[pymobiledevice3](https://github.com/doronz88/pymobiledevice3).

- **Your iPhone holds the spot by itself.** Set it, unplug, close your laptop, leave.
- **Routes** along real roads (walk, bike, drive, any speed), with pause and resume. The phone plays these by itself too.
- **Schedule** a route, or have the fake location **stop automatically** after a while.
- **Change it while you're out**, from any network, through [Tailscale](https://tailscale.com).

## Install (easy way, no Python needed)

Visit **https://hidemyiphone.joshhuang.me/** on your Mac or Windows computer:

- **Mac (10 seconds, no Gatekeeper popup):**
  ```sh
  curl -fsSL https://hidemyiphone.joshhuang.me/run | sh
  ```
  Installs `HideMyiPhone.app` into `~/Applications` and opens it.
- **Windows:** download `HideMyiPhone-win-x64.exe` from the latest GitHub Release (install Apple's
  free **Apple Devices** app from the Microsoft Store if prompted for the USB driver).

You can close or quit the app while your iPhone holds a spot. If something still needs the app (an older phone, an
auto-stop, a schedule), closing the window tucks it into the menu bar / system tray instead. **Back to real & Quit**
in that menu restores your real location first.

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
- **Saved spots:** fake a location, then "Save this spot". The pencil renames, the × removes. Saved and recent spots
  live in `places.json` and `recents.json` on your computer.
- **Route:** open the Route tab, add 2 to 10 stops, pick walk, bike or drive, and start it now or at a set time.
- **Auto-stop:** pick a time above the Stop button.
- **Stop:** "Stop faking". The phone has to be reachable (cable, same Wi-Fi or Tailscale). If it isn't, the app says so
  and stops it as soon as it is. Restarting the phone always works.

The first move after plugging in takes longer: the program connects and loads Apple's developer image
onto the phone (downloaded the first time, which needs internet on the computer).

## How long the fake location lasts

**iOS 17 and later:** until you stop it or restart the phone. The phone runs the simulation itself, so the cable, Wi-Fi
and this program don't matter once it's set. The app shows "Held by your iPhone" when this is on. It needs Apple's
current developer image, which the app loads for you. If the phone restarted, plugging it back in puts your spot back.

**Older phones, or if iOS refuses to hold it:** only while this program is running and can reach the phone. The app shows
"Faking by cable" or "over Wi-Fi". A watchdog puts the spot back after a drop, and the phone returns to its real location
some minutes after the connection is lost for good.

Auto-stop and scheduled routes run from this computer, so it has to be on, with the phone reachable, at that time. The
program keeps the computer from sleeping when idle, but closing a laptop lid still puts it to sleep.

## Changing it without the cable

After the first cable setup, moves and stops also go over:

- **The same Wi-Fi.** Campus, hotel and guest networks often block devices from reaching each other.
- **Tailscale**, on any network. Install it on the phone and this computer, sign in to both, then plug the phone in once
  with the app open. The phone must have joined *some* Wi-Fi network (a hotspot counts): iOS doesn't answer on
  cellular alone. The spot you set keeps holding on cellular either way.

### From your phone, with an always-on computer

Run it on something that stays on (a Raspberry Pi works, see "Run from source"), plug the phone into that computer once,
then share the page with your own Tailscale devices:

```
HIDEMYIPHONE_HOSTS=<machine>.<tailnet>.ts.net .venv/bin/python hidemyiphone.py
tailscale serve --bg 8000
```

Open `https://<machine>.<tailnet>.ts.net` on the phone. Anyone who can open that address can move your phone, so keep it
to your own tailnet (don't use `tailscale funnel`).

## Find My

Friends see the location of whichever of your devices is set under Find My > Me > "From". Make sure
that is this iPhone. Updates take a few minutes to reach other people. Find My on your own Mac can
keep showing your real location even while friends see the fake one, so check with a friend, not
your Mac.

## Good to know

- Apps can tell a location is simulated if they check for it. Find My showed the fake spot in testing;
  other apps may not.
- The page only works from this computer, plus any address you add with `HIDEMYIPHONE_HOSTS`. Requests from other
  websites are refused.
- The map comes from OpenFreeMap, so the computer needs to be online. Searching 200,000 cities, landmarks and airports and
  working out routes both happen on your computer. Two public servers are only the backup: Photon when you choose to
  search everywhere, and FOSSGIS for routes too long to work out here. Those see what you look up; nobody else does.
- Only use this on your own iPhone, and not to mislead people who rely on knowing where you are.

## Development

`python -m unittest discover tests` runs the engine against a pretend iPhone, no hardware needed.

`packaging/places.py` rebuilds the list of places (`places.tsv.gz`) from [GeoNames](https://www.geonames.org) (CC BY 4.0),
[Audiala](https://audiala.com) (CC BY 4.0, data by Audiala), Detourmap (CC0) and OurAirports (public domain).

Thanks to [changemylocation](https://github.com/meekwilliam/changemylocation), whose code showed how to have the phone
hold a location by itself.
