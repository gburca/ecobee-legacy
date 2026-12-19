# The EB-STAT-02 ↔ ts.ecobee.com protocol

This describes what the original ecobee Smart thermostat (EB-STAT-02, firmware
"idtSmart" 3.3.0.707) says to its server and what it expects back. It was
worked out from a single device by intercepting its traffic and, while
ecobee's server still answered, relaying sessions to it and comparing the
replies. Statements marked *verified* were confirmed on that device. Anything
else is the best current understanding.

Anonymized examples of every message are in [samples/](samples/) (see
"Samples" at the end).

## Finding the server

The thermostat resolves **`ts.ecobee.com`** and connects to **TCP 8089**.
Pointing that name at your own host with your router's or LAN DNS server is
all the redirection needed. No firmware change is involved.

## Transport: SSLv3

* **Protocol:** SSLv3 only, cipher `TLS_RSA_WITH_AES_128_CBC_SHA` (0x002f).
  RSA key exchange, so a capture can be decrypted offline with the server key
  (Wireshark: `tls.keys_list`).
* **ServerHello extensions:** there must be **none**. Modern OpenSSL adds
  `renegotiation_info` in answer to the client's SCSV, and the thermostat
  aborts with alert 47 (illegal parameter). `tlsgw/no-ssl3-ext.patch` removes it
  from OpenSSL 1.0.2u, the last release that supports SSLv3.
* **Server certificate:** its signature is **not checked**, but its structure
  is. A certificate is accepted when it has:
  * subject `C=CA, ST=Ontario, L=Toronto, O=ecobee communicator prod`
  * issuer `C=CA, ST=Ontario, L=Toronto, O=ecobee apps root CA`
  * `CA:FALSE`, subject and authority key identifiers
  * sha256WithRSA, RSA-2048, validity 2014-01-23 to 2034-01-18
  * only the leaf in the chain

  `make-certs.sh` generates one.
* **Client certificate:** the server sends a CertificateRequest naming the
  acceptable CA `CN=PSv2 Test`. The thermostat answers with a "no certificate"
  warning and carries on.
* **The client is OpenSSL.** Every write is split into two records
  (empty-fragment CBC countermeasure).
* **Session behaviour:**
  * The thermostat keeps the TLS session open and sends all its requests over
    it, one at a time.
  * It ignores `close_notify`.
  * If a reply is missing or rejected, it resends the identical request
    (same `X-Ecobee-Id`) about every 20 s.
  * After the session is closed it reconnects within about 1–2 minutes.

## Requests: HTTP/1.0 with zlib bodies

```
POST /version/<thermostat id> HTTP/1.0
Host: www.ecobee.com
User-Agent: idt
X-Ecobee-Auth: <32 hex digits, fixed per device>
X-Ecobee-Adler: <adler32 of the body as sent, decimal, zero-padded to 15 digits>
X-Ecobee-Id: <per-endpoint counter, zero-padded to 15 digits>
Content-Type: zlib/xml
Content-Length: <n>

<zlib-compressed XML>
```

`GET` requests have no body. Each endpoint keeps its own `X-Ecobee-Id` counter.

## Replies: the envelope must be exact

```
HTTP/1.0 200 OK
Content-Type: text/xml
Content-Length: <body length, plain decimal>
X-Ecobee-Adler: <adler32 of the body, plain decimal, NOT padded>
X-Ecobee-Date: <UTC YYYY-MM-DD>
X-Ecobee-Time: <UTC HH:MM:SS.ffffff with trailing zeros of the fraction removed>
X-Ecobee-Id: <echoed from the request>
X-Ecobee-Auth: <echoed from the request>
User-Agent: idt
X-Ecobee-Type: <type>

<plain (uncompressed) XML>
```

* **Invalid replies are dropped silently.** The thermostat reads and decrypts
  a bad reply, discards it without an alert, and resends the request. The most
  likely cause is a zero-padded `X-Ecobee-Adler` in the reply (*verified*).
* **`X-Ecobee-Type` decides what the thermostat does with the reply, not which
  request it answers.** `error` with the body below acknowledges anything. It
  is what ecobee's server sent this decommissioned device, and the thermostat
  accepts it and moves on:

  ```xml
  <error>
    <xmlVersion>1</xmlVersion>
    <number>500</number>
    <text>Internal Server Error</text>
  </error>
  ```

* **`thermostat` carries settings** (see "Settings sync" below).

## Session sequence

At the start of every session (*verified*):

1. **`POST /version`:** firmware and bootloader versions and file inventory
   (`idtVersion`, `bootVersion`).
2. **`GET /thermostat`:** the settings sync (below).
3. **`POST /boot`:** empty, seen in some sessions only. Its purpose is
   unknown.
4. **`GET /alert`, `POST /alert`, `POST /acknowledge`:** queued alerts.
5. **`GET /weather`:** the server could supply a forecast. Unanswered,
   outdoor values read `-5002`.
6. **`POST /intervalStatus`:** 5-minute history, sent as a backlog first and
   then live.

After that, in steady state:

* **`POST /status`:** empty, about every 60 s. This is the thermostat polling
  for news.
* **`POST /stateChange`:** right after the equipment or readings change:

  ```xml
  <stateChange>
    <temperature>692</temperature>  <!-- °F × 10 -->
    <humidity>38</humidity>
    <cool>0</cool><aux>0</aux><fan>0</fan><humidifier>0</humidifier>
  </stateChange>
  ```

  A gas or electric furnace reports as `aux`.
* **`POST /intervalStatus`:** every 5 minutes. Each field is a comma-separated
  list with one value per reading (`numReadings`, `intervalSeconds=300`).
  Fields include:
  * run time per stage: `auxHeat1..3`, `compHeat1..2`, `compCool1..2`, `fan`,
    `humidifier`, …
  * `outdoorTemp`, `sky`
  * dry-contact sensors
  * per zone: `climateName`, `calendarEventName`, `hvacMode`,
    `actualAveTemperature`, `expectedHeatTemperature`,
    `expectedCoolTemperature`, `actualHumidity`, …
* **`POST /thermostat`:** the full settings document. The thermostat sends it
  on its own shortly after its settings change on the device, within about
  30 s in the one case timed (*verified*).
* **`POST /log`:** stored crash or debug traces.

## Settings sync

The settings are one XML document, `<thermostat>`, with `xmlVersion` 15. It is
about 30 KB and its top-level elements are:

```
xmlVersion, revision, isRegistered, identifier, name, …, hvacMode, …,
program (calendarEvents, climates, periods), devices, setting, …, zones, …
```

Units and formats:

* Temperatures are °F × 10.
* Dates and times are the thermostat's **local** wall-clock time.
* `hvacMode` is `heat`, `cool`, `auto` or `off`.

How the sync works:

* **Getting the thermostat's copy.** Answer `GET /thermostat` with
  `X-Ecobee-Type: thermostat` and a minimal body. The thermostat refuses it as
  a settings update and then uploads its full document with
  `POST /thermostat` (*verified*). It also logs the refusal and later sends it
  in a `POST /log` (`ValidateDeviceSettings: … NOT PERMITTING device update
  from web`). That log entry is expected and harmless. Full documents sent as
  changes did not produce it. The minimal body:

  ```xml
  <thermostat>
    <xmlVersion>1</xmlVersion>
    <thermostatIdentifier>…</thermostatIdentifier>
  </thermostat>
  ```

* **Changing settings.** Send the full document back, edited, with
  `<revision>` = the thermostat's revision + 1, as `X-Ecobee-Type: thermostat`.
  It is applied whether it is the reply to `GET /thermostat` or to any
  `POST /status` poll (*verified*). The second way allows changes within about
  60 s without reconnecting. A minimal body sent to a `/status` poll does
  **not** trigger an upload.
* **Getting a fresh copy later.** The thermostat requests settings only at the
  start of a session, so the server closes the TLS session to get a new upload
  on reconnect.
* **Keep the rest of the document intact.** The bridge edits the document as
  text, changing only the elements it means to, so the rest stays
  byte-for-byte as the thermostat sent it.

Fields changed and confirmed on the device (*verified*):

| Change | How |
|---|---|
| Mode | top-level `<hvacMode>`: `heat` / `off` verified; `cool` not yet tried |
| Humidifier | `<setting><humidifierMode>` `off` / `manual` / `auto`, and `<humidity>` target % |
| Name | top-level `<name>` |
| Hold (temporary setpoint) | a `calendarEvent`, see below |
| Vacation | a `calendarEvent`, see below |

### calendarEvents: holds and vacations

`program/calendarEvents/calendarEvent` elements carry, among others:
`isActive`, `idtInitiated`, `name`, `owner`, `type`, `heatHoldTemp`,
`coolHoldTemp`, `startDate`, `startTime`, `endDate`, `endTime`. Event names
are cut to **12 characters**.

* **Hold made on the thermostat:** `name=hold`, `owner=system`,
  `idtInitiated=true`. The server **cannot** edit it; the thermostat restores
  its own copy.
* **Hold from the server:** remove any existing `hold` event and add
  `name=hold`, `owner=system`, `idtInitiated=false`, `type=useEndTime`. The
  thermostat shows it as a normal hold (*verified*).
* **Vacation:** `owner=user`, `idtInitiated=false`. The thermostat shows it as
  "vacation mode" during its window. Adding and removing several in one push
  works (*verified* with 13 at once). Removing a vacation that was created *on
  the thermostat* (`idtInitiated=true`) is untested.
* **The `_Default_` event** (`owner=template`) is the thermostat's own
  template. Leave it alone.

### Program: comfort settings and schedule

`program/climates/climate` is one comfort setting: `climateRef` (e.g.
`home`, `away`, `sleep`, `wakeup`), display `name` (Home, Away, Sleep,
Awake), `isOccupied`, and `climateZones/climateZone` with `heatTemp` and
`coolTemp` in tenths of °F.

`program/periods/period` is one schedule entry: `onTimeMinutes` (minutes
after midnight), seven day flags `monday` … `sunday`, and the `climateRef`
that starts then. The thermostat writes one period per (time, comfort
setting) pair with every day that shares it set to `true`, and gives every
day an entry at minute 0. Times are on half hours.

The thermostat's own schedule screen shows one day at a time, with a start
time or "Disabled" for each comfort setting ("I wake up at", "I leave home
at", "I come home at", "I go to sleep at"). In the XML, a disabled comfort
setting simply has no period on that day, and the minute-0 entry carries on
whatever ran at the end of the evening before.

* **Changing a comfort setting's setpoints (*verified*):** edit `heatTemp` /
  `coolTemp` in the full config pushed on `/status`. The thermostat's next
  upload has the new values.
* **Changing the schedule (*verified*):** replace the `periods` with a new
  list. The thermostat's next upload had the new entries, re-ordered by the
  thermostat (its existing entries first), and its `intervalStatus`
  `climateName` switched comfort settings at the new times.
* **Holds don't name a comfort setting.** `calendarEvent` has no
  `holdClimateRef` on this firmware. A hold carries only setpoints (and
  `isOccupied`), and `intervalStatus` `climateName` keeps reporting the
  *scheduled* comfort setting during a hold.

### Time zone and clock

* **The UTC clock is right.** The thermostat sets it from the server's
  `X-Ecobee-Date`/`X-Ecobee-Time`; `intervalStatus` timestamps (`utcDate`,
  `utcTime`) matched real UTC.
* **Local time comes from `location`:** `timeZoneOffsetMinutes`,
  `isDaylightSaving`, `dstStartDate`/`dstStartTime`, `dstEndDate`/`dstEndTime`.
* **On the test unit these went stale when the cloud stopped:** offset `-300`
  (UTC−5), daylight saving `true`, and both DST dates `2008-01-02`, so there
  is no DST window. Its timestamps in `/log` ran one hour ahead of real
  Central Standard Time (UTC−6), which fits a local clock of UTC + offset.
* **Presumably ecobee's server kept these fields current.** Without that, the
  thermostat's local clock, schedule, holds and vacations can be an hour off
  for part or all of the year.
* **Fix (*verified*):** sending the current offset (`-360`) in
  `timeZoneOffsetMinutes` corrected the clock on the screen within a minute,
  with no reboot. Leave the DST window empty and send a new offset at each
  daylight-saving change; that's what the bridge does.

## Unknowns

* The device's real limits: number of events, document size (about 47 KB was
  accepted).
* The `/weather` reply format (no weather is sent, so `auto` humidifier mode,
  which depends on outdoor temperature, isn't useful).
* The `/version` reply that would offer a firmware update. Deliberately not
  explored, to avoid bricking.
* Other firmware versions.

## Samples

Captured from the test unit with identifiers, Wi-Fi details, house details and
dates of real vacations replaced. Each XML file starts with a comment saying
what it is.

| File | Message |
|---|---|
| [http-exchange.txt](samples/http-exchange.txt) | One full request/reply with all headers, with checksums and lengths correct for the sample bodies |
| [version.xml](samples/version.xml) | `POST /version`: firmware versions and file inventory |
| [reply-thermostat-minimal.xml](samples/reply-thermostat-minimal.xml) | Reply to `GET /thermostat` that makes the thermostat upload its settings |
| [thermostat-config.xml](samples/thermostat-config.xml) | `POST /thermostat`: the full settings document (program, events, settings, equipment, …) |
| [state-change.xml](samples/state-change.xml) | `POST /stateChange`: live readings |
| [interval-status.xml](samples/interval-status.xml) | `POST /intervalStatus`: 5-minute history |
| [alert.xml](samples/alert.xml) | `POST /alert`: an alert queued on the thermostat |
| [acknowledgement.xml](samples/acknowledgement.xml) | `POST /acknowledge`: the user dismissed an alert |
| [log.xml](samples/log.xml) | `POST /log`: the expected "NOT PERMITTING" entry after a minimal reply |
| [reply-error.xml](samples/reply-error.xml) | The generic reply accepted for any request |

The hold and vacation `calendarEvent` blocks the bridge inserts are in
[../bridge/templates/](../bridge/templates/).
