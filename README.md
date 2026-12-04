# desk-notify

Turn an old Android tablet into a desk notification display for a Linux (XFCE) PC.

Selected desktop notifications (Slack, Discord, Telegram, anything that uses
`org.freedesktop.Notifications`) are forwarded over the LAN to a tablet running
[Fully Kiosk Browser](https://www.fully-kiosk.com/), shown as a full-screen, high-contrast
tile feed, and hidden on the PC while the tablet is connected. Tapping a tile brings the app
(for Slack: the exact channel or DM) to the front on the PC.

Everything stays on the local network: no cloud, no accounts, one Python file plus one HTML page.

| New message | Long message, auto-scrolled | Everything read |
|---|---|---|
| ![Active alert tile with the next tile below](docs/alert.png) | ![Deploy message with a bullet list](docs/deploy.png) | ![Clock view](docs/clock.png) |

*Screenshots taken on a Samsung tablet with Fully Kiosk Browser; the notifications are made up.*

## Features

- **Tile feed.** The active tile sits at the top of the screen. A progress bar shows how long it stays,
  long messages scroll by themselves, then the feed moves on to the next tile. When everything is read,
  a clock is shown.
- **Touch.** Scroll with a finger: the tile at the top becomes active and is replayed as if it had just
  arrived. **Tap** opens it on the PC, **swipe left** deletes it, **swipe right** pins it.
  Pinned tiles never expire.
- **Per-channel colours and counters.** Each Slack channel or person gets its own colour. The badge in
  the top right corner shows the channel and the tile's position within it (`#deploys 2 / 2`).
- **Slack deep links.** A tap opens the exact channel or DM in the Slack desktop app (`slack://` link)
  and raises its window.
- **Readable text.** Hard-wrapped bot and commit messages are reflowed, and bullet lists get a
  hanging indent.
- **Screen control.** The tablet wakes up for a new notification and goes dark after everything is read
  (via the Fully REST API).
- **No duplicates.** Forwarded apps are muted in xfce4-notifyd while a tablet is connected, and unmuted
  when it goes away or the server stops.
- **Survives restarts.** Tiles are saved to disk. Notifications that arrived while the server was not
  running are imported from the xfce4-notifyd log.
- **Connection dot.** The dot in the bottom right corner is green while the tablet is connected to the
  server and red otherwise. The page reconnects by itself.

## Requirements

- Linux desktop with a freedesktop notification daemon. Tested with XFCE4 and xfce4-notifyd. Muting
  on the PC and importing missed notifications are xfce4-notifyd specific; forwarding works with any daemon.
- Python ≥ 3.11 with `python3-dbus` and `python3-gi` (preinstalled on most desktops).
- `wmctrl` for raising windows: `sudo apt install wmctrl`.
- An Android tablet with Fully Kiosk Browser. Screen control and remote administration need the
  PLUS licence; without it the page still works, but the screen is not switched on and off.

## How it works

```
D-Bus session bus ──► desk_notify.py ──WebSocket──► tablet page (static/index.html)
  (Notify calls)        │    ▲                        │
                        │    └──── tap / read / pin ──┘
                        ├──► Fully Kiosk REST (wake / darken screen)
                        ├──► xfconf (mute apps in xfce4-notifyd)
                        └──► xdg-open slack://…, wmctrl (raise window)
```

1. `desk_notify.py` monitors the session bus for `org.freedesktop.Notifications.Notify` calls and
   matches the notification's `app_name` against the `[[app]]` rules from the config.
2. A matching notification is sent to the tablet over a WebSocket, and Fully is told to wake the screen.
3. The tablet page shows it, marks it read after it has been on screen for its full time, and reports back.
   Once nothing is unread, the server darkens the screen after `off_delay` seconds.

## Installation

```sh
git clone https://github.com/<you>/desk-notify.git ~/Development/desk-notify
cd ~/Development/desk-notify
sudo apt install wmctrl
mkdir -p ~/.config/desk-notify
cp config.example.toml ~/.config/desk-notify/config.toml
chmod 600 ~/.config/desk-notify/config.toml        # it holds the Fully password

python3 desk_notify.py --discover    # print app_name of incoming notifications, to write [[app]] rules
wmctrl -lx                           # WM_CLASS of open windows (3rd column), for wm_class
python3 desk_notify.py               # run
notify-send -a desk-test "Hello" "It works"        # test (matches the desk-test rule)
```

Then open `http://<PC-IP>:8765/` on the tablet. If a firewall is running, allow TCP port 8765 from the LAN.

**Autostart with the XFCE session** (inherits `DISPLAY` and the D-Bus session; logs to
`~/.cache/desk-notify.log`). Adjust the path in the `Exec=` line if you cloned the repository elsewhere.

```sh
cp desk-notify.desktop ~/.config/autostart/
```

Stopping the server (logout, shutdown or `pkill -f desk_notify.py`) unmutes the apps on the PC, saves
the tiles and darkens the tablet.

## Tablet setup (Fully Kiosk Browser)

1. **Start URL:** `http://<PC-IP>:8765/`. Append `?token=…` if you set `[server] token`.
2. **Remote Administration:** enable it, set a password, allow access from the local network. Put the
   tablet's IP, port 2323 and the password into `[fully]`, and set `enabled = true`. The server follows
   the tablet to a new IP by itself (DHCP, random Wi-Fi MAC): it checks every connecting page for a Fully
   instance that accepts the password.
3. **Device Management:** turn *Keep Screen On* on. The server controls the screen.
4. **Screensaver:** brightness `0`, wallpaper black (`fully://color#000000`), timer `0`. The server
   "turns the screen off" by starting this black screensaver. A real `screenOff` lets Android put Wi-Fi
   to sleep after about 30 s, and then the tablet cannot be woken up over the network.
5. **Power settings:** enable *Wi-Fi wakelock*. On Samsung tablets also set battery usage for Fully to
   *Unrestricted*.
6. **Web Content:** disable pull-to-refresh and zoom.

## Slack: opening the exact channel

A Slack notification only contains the workspace and channel *name*
(`[my-workspace] in #my-channel`, `[my-workspace] from Jane Doe`, or `New message in #my-channel`
when signed in to a single workspace), not its ID. To open the right
conversation, map names to IDs in the config:

1. `python3 desk_notify.py --slack-missing` lists channels and people from recent notifications that
   have no mapping yet.
2. In Slack: right-click a channel → *Copy* → *Copy link*. For a person: profile → ⋮ → *Copy member ID*.
3. Add them to `~/.config/desk-notify/config.toml` and restart the server:
   ```toml
   [slack.channels]
   "my-channel" = "https://my-workspace.slack.com/archives/C0123456789"

   [slack.users]
   "Jane Doe" = "U0123456789"
   ```

The workspace's team ID is read from the Slack desktop app (`~/.config/Slack/storage/root-state.json`).
Tapping a tile from an unmapped channel shows *channel not found* and only raises the Slack window.

Alternatively, `[slack] tokens = ["xoxp-…"]` (a user token with `channels:read groups:read im:read
mpim:read users:read`) resolves names through the Slack Web API. This needs an app installed in the
workspace, which usually requires an admin.

Tile colours per channel can be set in `[slack.colors]`; channels not listed get a fixed colour from a
palette, derived from the name.

## Configuration

All options with comments are in [`config.example.toml`](config.example.toml). The ones you are most
likely to change:

| Option | Default | Meaning |
|---|---|---|
| `[fully] off_delay` | `5` | Seconds after everything is read before the screen goes dark. |
| `[display] screen_idle` | `60` | Clock shown untouched this long → dark again (after waking the tablet by hand). |
| `[display] seconds_per_message` | `8` | Minimum time a tile stays active. |
| `[display] scroll_speed` | `40` | Auto-scroll speed of long messages, px/s. |
| `[display] tile_ttl` | `7200` | Read, unpinned tiles disappear after this many seconds. |
| `[behaviour] max_age` | `7200` | Unread notifications older than this are dropped. |
| `[behaviour] unmute_after_disconnect` | `120` | Tablet gone this long → muted apps show on the PC again. |

The server reads the config at startup; restart it after a change and reload the page on the tablet.

## Files

| Path | Contents |
|---|---|
| `~/.config/desk-notify/config.toml` | Configuration. |
| `~/.local/state/desk-notify/items.json` | Saved tiles (read state, pins). |
| `~/.cache/desk-notify.log` | Log, when started from the autostart entry. |

## Troubleshooting

- **The screen does not wake up or go dark.** Check the log for `fully … failed`. `No route to host`
  means a wrong IP or a sleeping tablet; see the Fully setup above.
- **A notification is not forwarded.** Run `python3 desk_notify.py --discover` and compare its
  `app_name` with the `match` list of your `[[app]]` rule.
- **Tap does nothing on the PC.** Install `wmctrl` and check `wm_class` with `wmctrl -lx`.

## License

[MIT](LICENSE)
