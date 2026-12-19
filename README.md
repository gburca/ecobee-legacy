# ecobee-legacy

**Local server and Home Assistant bridge for the original ecobee Smart
thermostat (EB-STAT-02), after ecobee's cloud dropped it.**

The first-generation ecobee Smart thermostat from around 2009 (model
EB-STAT-02, firmware "idtSmart") was controlled only through ecobee's cloud.
Once that support ended, the thermostat still heats and cools but can no
longer be viewed or changed remotely. ecobee-legacy answers the thermostat in
the cloud's place, on your own network, and makes it a normal device in
[Home Assistant](https://www.home-assistant.io/) through MQTT.

What you get in Home Assistant:

* current temperature, humidity, setpoints, and heating/cooling activity
* mode (heat / cool / off) and setpoint changes, held for 2, 4 or 8 hours or
  indefinitely, plus resume schedule
* comfort settings (Home, Away, Sleep, ...): switch to one from a dropdown on
  the thermostat card, and edit each one's heat and cool setpoints
* the weekly schedule, edited like the thermostat's own schedule screen: pick
  a day (or weekdays, weekends, every day), then set when you wake up, leave
  home, come home and go to sleep, or disable any of them
* humidifier on/off and target humidity
* vacations: schedule as many as you like with a start and end date and time,
  see them listed, remove any of them
* a ready-made dashboard
* the thermostat's clock kept right, including daylight-saving changes (the
  cloud used to do this)

No firmware changes and no opening of the thermostat: it just needs its server
name redirected with DNS.

> **Not affiliated with or endorsed by ecobee.** "ecobee" is a trademark of
> ecobee Inc. and is used here only to say which thermostat this works with.
> This software controls your heating and cooling. It is provided as is, with
> no warranty, and you use it at your own risk.

Newer ecobee thermostats (ecobee3, ecobee4, SmartThermostat, …) are a different
product. Use Home Assistant's built-in
[ecobee integration](https://www.home-assistant.io/integrations/ecobee/) for
those.

## Status

This was developed on one EB-STAT-02 running firmware **3.3.0.707** with a
furnace, central air and a humidifier. Verified on that device:

* reading temperature, humidity and equipment state
* switching between heat and off
* holds
* humidifier on/off and target
* adding and removing vacations (13 at once)
* changes made on the thermostat's screen showing up in Home Assistant

**Not yet tested:**

* switching to **cool** (developed in winter)
* removing a vacation that was created on the thermostat's own screen
* other firmware versions
* heat pumps and multi-stage systems

Reports and fixes are welcome. [docs/PROTOCOL.md](docs/PROTOCOL.md) describes
everything known about how the thermostat talks to its server.

## How it works

```
thermostat ──SSLv3 :8089──▶ tlsgw ──HTTP 127.0.0.1:8090──▶ bridge ──MQTT──▶ broker ◀── Home Assistant
             (DNS: ts.ecobee.com → this host)
```

* **tlsgw** (`tlsgw/`) is a small C gateway. It accepts the thermostat's
  SSLv3 connection and passes the plain HTTP to the bridge. It is built
  against OpenSSL 1.0.2u, the last release with SSLv3, patched so the
  connection setup carries nothing the thermostat rejects. It keeps the
  thermostat's connection open, as ecobee's server did.
* **bridge** (`bridge/bridge.py`, Python + paho-mqtt) answers the
  thermostat's requests and keeps a copy of its settings in
  `data/config.xml`. It publishes everything to Home Assistant with MQTT
  discovery and sends your changes on the thermostat's next once-a-minute
  check-in.

## Requirements

* A Linux host on the thermostat's network with **Docker** and Docker
  Compose. Both containers use host networking.
* **TCP port 8089** on that host reachable from the thermostat.
* **DNS:** the thermostat must resolve **`ts.ecobee.com` to this host**. The
  thermostat uses whatever DNS server your router gives it, so add a local
  override there:
  * dnsmasq (OpenWrt, UniFi, many routers): `address=/ts.ecobee.com/192.168.1.10`
  * Pi-hole: *Local DNS → DNS Records*
  * AdGuard Home: *Filters → DNS rewrites*

  Replace the example address with your host's. The override has to survive
  router reboots; how you make it permanent depends on the router.
* **An MQTT broker** Home Assistant is connected to, for example the
  Mosquitto add-on or a Mosquitto container.
* The thermostat's **time zone** name, e.g. `America/New_York`. Hold and
  vacation times are local time.

## Setup

```sh
git clone <this repository> ecobee-legacy && cd ecobee-legacy
./make-certs.sh                       # creates certs/ (keep certs/leaf.key private)
cp .env.example .env && chmod 600 .env
$EDITOR .env                          # TZ and the MQTT broker/user/password
docker compose up -d --build
docker compose logs -f bridge
```

The first build compiles OpenSSL and takes a few minutes.

**MQTT account.** Create a user for the bridge on your broker:

* Mosquitto add-on: add a Home Assistant user, or a login in the add-on's
  configuration.
* Plain Mosquitto:
  ```sh
  mosquitto_passwd -b /mosquitto/config/passwd ecobee '<password>'
  ```
  then reload Mosquitto.

If the broker runs on another machine, set `MQTT_HOST` to its address.

**Check it's working.** The thermostat retries its server every minute or so.
Once DNS points at this host, the log shows:

```
POST /version/<id> -> error         (normal: this is the expected reply)
GET /thermostat/<id> -> thermostat
POST /thermostat/<id> -> error      (the thermostat uploaded its settings)
```

After that the thermostat checks in about every 60 s (`POST /status`; those
check-ins aren't logged), and a device called **Ecobee thermostat** appears in
Home Assistant.

If nothing arrives:

* Check that `ts.ecobee.com` resolves to this host from the thermostat's
  network.
* Check that nothing blocks port 8089.
* Restart the thermostat to make it reconnect sooner.

## Home Assistant

The bridge uses MQTT discovery, so the device and all its entities appear
automatically once Home Assistant's MQTT integration is connected to the same
broker. Entity IDs are predictable (`climate.ecobee_thermostat`,
`sensor.ecobee_temperature`, …) whatever you name the device.

### Dashboard

`homeassistant/dashboard.yaml` is a complete dashboard: current state,
controls (including a comfort-setting dropdown), humidifier, vacations with a
form and one Remove button per scheduled vacation, and the program: comfort
setting setpoints and the weekly schedule, with the day and start-time
pickers and a list of the whole week (one Remove button per entry). To
install it:

1. Put the file in your Home Assistant configuration directory, for example
   as `dashboards/ecobee.yaml`. You can copy it, or with HA in Docker
   bind-mount it so `git pull` updates it:

   ```yaml
   volumes:
     - /path/to/ecobee-legacy/homeassistant:/config/ecobee-legacy:ro
   ```

2. Register it in `configuration.yaml` and restart Home Assistant:

   ```yaml
   lovelace:
     dashboards:
       ecobee-thermostat:           # URL; must contain a hyphen
         mode: yaml
         title: Thermostat
         icon: mdi:thermostat
         show_in_sidebar: true
         filename: dashboards/ecobee.yaml   # or ecobee-legacy/dashboard.yaml
   ```

Or add only the cards you want to one of your own dashboards.

### Entities

| Entity | What it does |
|---|---|
| `climate.ecobee_thermostat` | Current temperature, mode (heat / cool / off), setpoint, heating/cooling activity. A setpoint change creates a *hold*. Its presets are the thermostat's comfort settings: picking one holds that comfort setting's heat and cool setpoints for the hold duration, and "None" resumes the schedule. With no hold, the preset is the comfort setting the schedule is running. |
| `select.ecobee_hold_duration` | How long a setpoint or comfort-setting change lasts: 2, 4 or 8 hours, or indefinitely. |
| `button.ecobee_resume_schedule` | Ends the hold and returns to the thermostat's program. |
| `humidifier.ecobee_humidifier` | On/off and target humidity (15–50 %); shows whether it's running. On is the thermostat's "manual" mode. "Auto" is not offered, because it needs outdoor temperatures and no weather is sent. |
| `date.ecobee_vacation_start_date` / `time.ecobee_vacation_start_time`, `date.ecobee_vacation_end_date` / `time.ecobee_vacation_end_time`, `number.ecobee_vacation_heat_setpoint` / `_cool_setpoint`, `button.ecobee_schedule_vacation` | The form for a new vacation. Times round to 15 minutes. If the start moves past the end, the end moves too, keeping the trip length. Overlapping or past vacations are refused. |
| `button.ecobee_vacation_slot_1` … `_24` | One per scheduled vacation. The name is its start ("Mon Feb 1 2027, 8:00 AM →"), and the `until` attribute holds its end and setpoints ("Tue Feb 2 2027, 6:00 PM · 55°–85°F"); the dashboard shows these as two lines. **Pressing the button removes that vacation**; on the dashboard, tapping the tile asks for confirmation first. Unused slots are unavailable, and the dashboard hides them. |
| `number.ecobee_comfort_1_heat` / `_cool` … `_6_heat` / `_cool` | Each comfort setting's heat and cool setpoints, in the thermostat's order (Sleep, Home, Awake, Away by default); named after the comfort setting, e.g. "Home heat". The cool setpoint stays at least 2°F above heat (the thermostat's own Awake default is 72°/74°): raising heat past it raises cool too, and the other way round. Unused numbers are unavailable. |
| `select.ecobee_schedule_day` | The day the schedule pickers below show and change: one weekday, or Weekdays, Weekends, Every day. |
| `select.ecobee_schedule_home`, `_sleep`, `_wakeup`, `_away` | One per comfort setting, like the thermostat's day screen: "I come home at", "I go to sleep at", "I wake up at", "I leave home at". The value is when that comfort setting starts on the chosen day, in 30-minute steps, or *Disabled*. **Choosing a value changes the thermostat's schedule right away**: it replaces that comfort setting's start time on the chosen day(s), and *Disabled* removes it, so whatever ran before carries on. *Varies* means the chosen days differ (choosing it changes nothing). |
| `button.ecobee_schedule_slot_1` … `_24` | One per schedule entry, named after its days and time ("Mon–Fri, 8:00 AM"); the `comfort` attribute holds the comfort setting and its setpoints. **Pressing the button removes that entry**, so whatever ran before it carries on; the dashboard asks for confirmation first. A day's midnight entry is shown only when it changes the comfort setting. |
| `sensor.ecobee_last_schedule_change` | The result of the last schedule change. |
| `sensor.ecobee_vacation_notice` | The result of the last vacation add or remove, including why one was refused. |
| Sensors | Temperature, humidity, heat and cool setpoints in effect, comfort setting (Home/Away/Sleep; a hold at a comfort setting's setpoints counts as that comfort setting), active event, hold end, number of scheduled vacations (the list is in its attributes), sync status, last contact, connected, config revision. |
| `button.ecobee_refresh_from_thermostat` | Re-reads the settings from the thermostat. It reconnects the thermostat, which takes about 2 minutes. |

Temperatures are published in °F, the thermostat's own unit. Home Assistant
converts them if your system uses °C.

### How changes reach the thermostat

* A change made in Home Assistant appears in HA immediately, and *Sync status*
  reads "sending to thermostat". It goes out on the thermostat's next check-in,
  within about 60 s. Changes made in the meantime are sent together.
* Changes made on the thermostat itself are uploaded by the thermostat shortly
  afterwards and show up in Home Assistant.
* As a safety net, every 6 hours the bridge re-reads the full settings, which
  briefly reconnects the thermostat.
* If the thermostat doesn't pick up a change within 3 minutes, the bridge
  reconnects it and sends the change during the reconnect.
* **Clock:** the thermostat's local time is UTC plus an offset stored in its
  settings, which ecobee's cloud kept up to date. Without it, the clock may be
  stuck an hour off, so the schedule, holds and vacations run an hour off too.
  The bridge checks every minute and sends the current offset for `TZ`, which
  also handles daylight-saving changes within a minute of the switch. Set
  `CLOCK_SYNC=0` in `.env` to turn this off.

### MQTT topics

These are for automations and scripts. The base topic is
`ecobee/<thermostat id>/`; the id is in the `POST /version/<id>` log line.

| Topic | Direction | Payload |
|---|---|---|
| `state` | bridge → | Retained JSON with everything the entities show |
| `availability` | bridge → | `online` / `offline` |
| `mode/set` | → bridge | `heat`, `cool`, `off` |
| `target/set` | → bridge | °F, e.g. `70`; creates a hold for the selected duration |
| `preset/set` | → bridge | a comfort setting's name, e.g. `Away`, held for the selected duration; `none` ends the hold |
| `comfort/<n>/heat/set`, `comfort/<n>/cool/set` | → bridge | °F; setpoint of the n-th comfort setting |
| `schedule/day/set` | → bridge | `Monday` … `Sunday`, `Weekdays`, `Weekends`, `Every day`: the day the pickers show |
| `schedule/time/<climateRef>/set` | → bridge | `8:00 AM` (or `08:00`) or `Disabled`, for the day in `schedule/day/set` |
| `schedule/set` | → bridge | JSON for scripts: `{"days": "Weekdays", "comfort": "Away", "time": "08:00"}`; `"time": null` disables |
| `schedule/remove` | → bridge | `<minute of the day>\|<day numbers, 0 = Monday>`, e.g. `480\|0,1,2,3,4` |
| `hold_duration/set` | → bridge | `2 hours`, `4 hours`, `8 hours`, `Indefinite` |
| `resume` | → bridge | anything; ends the hold |
| `humidifier/set` | → bridge | `ON` / `OFF` |
| `humidity/set` | → bridge | 15–50 |
| `vacation/start/set`, `vacation/end/set` | → bridge | ISO date-time, or `YYYY-MM-DD HH:MM` local |
| `vacation/start_date/set`, `vacation/end_date/set` | → bridge | `YYYY-MM-DD` (keeps the time) |
| `vacation/start_time/set`, `vacation/end_time/set` | → bridge | `HH:MM[:SS]` (keeps the date) |
| `vacation/heat/set`, `vacation/cool/set` | → bridge | °F |
| `vacation/add` | → bridge | empty = use the form; or JSON `{"start":"2027-03-01 08:00","end":"2027-03-08 18:00","heat":55,"cool":85}` |
| `vacation/remove` | → bridge | `YYYY-MM-DD HH:MM\|YYYY-MM-DD HH:MM` (start\|end) |
| `refresh` | → bridge | anything; re-read the settings from the thermostat |

## Operation

* **Logs:** `docker compose logs -f bridge`, and `… tlsgw` for the
  connection side.
* **Protocol debugging:** set `REQUEST_LOG_DIR=/data/requests` in `.env` and
  run `docker compose up -d`. Every request and reply is then saved under
  `data/requests/` (about 1,400 files a day).
* **What to back up:** `certs/`, `.env` and `data/`. If `data/` is lost, it is
  rebuilt from the thermostat's next upload.
* **Updating:** `git pull && docker compose up -d --build`.
* **If the server is down:** the thermostat keeps running its own program,
  holds and vacations; only remote control and monitoring stop.

## Security notes

* **SSLv3 is obsolete and breakable.** This connection exists only because the
  thermostat can do nothing better. Keep port 8089 on your LAN; never forward
  it from the internet.
* **No authentication between thermostat and server.** Anything on your LAN
  that reaches port 8089 can talk to the bridge as if it were the thermostat.
* **Remote access** goes through Home Assistant (Nabu Casa, a VPN such as
  Tailscale, or a reverse proxy). Nothing in this project needs to be exposed.

## License

MIT, see [LICENSE](LICENSE). The build downloads OpenSSL 1.0.2u, which is
under the OpenSSL/SSLeay licenses.
