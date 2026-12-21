# Actions, entities and fonts

Reference for the actions this integration registers (`write`, `write_guarded` and `flash_led`), the data they return, the entities each tag exposes, and font lookup. For what goes inside `payload:` see [imagespec](https://github.com/eigger/imagespec); for a first write see the [README](../README.md#quick-start).

## Actions

> **Admin only.** `write` and `write_guarded` can only be called by administrators (or by automations and scripts started without a user, such as time or state triggers). `dlimg` reads local image files and fetches URLs with Home Assistant's own access, and the rendered result is shown in the preview image entities, so a non-admin user must not be able to supply a payload. For a dashboard button used by non-admins, trigger an automation (for example from an `input_button` press) and call `ble_esl.write` inside it.

`write` and `write_guarded` take a standard `target:`: a BLE ESL device, any of its entities, or an area/floor/label containing one. Several tags can be targeted in one call; they are written one at a time (one BLE attempt holds the radio at a time; a tag that has to retry lets the others go first) and failures are reported together at the end. The examples below use `device_id`.

### `ble_esl.write`

Renders the payload and sends it to the tag (unless `dry_run: true`).

| Parameter | Required | Default | Description |
|-----------|----------|---------|-------------|
| `payload` | yes | — | List of [imagespec elements](https://github.com/eigger/imagespec/blob/main/docs/elements.md) |
| `rotate` | no | `0` | `0`, `90`, `180`, or `270` |
| `background` | no | `white` | `white`, `black`, `red`, or `yellow` |
| `dry_run` | no | `false` | Render only; updates **Preview Content** image entity without BLE send |
| `led` | no | — | Flash the tag's LED right after the image is written, in the same connection (see below) |

`payload` must be a list of elements. Use `payload: []` for an intentional blank screen; `null`, strings, numbers and mappings are rejected.

Basic example:

```yaml
action: ble_esl.write
target:
  device_id: <your device>
data:
  payload:
    - type: text
      value: Hello World!
      x: 10
      "y": 10
      size: 40
```

### Per-element dither (photos / charts)

Do **not** dither the whole panel. Add `dither` on chart/media elements that use off-palette colors (`dlimg`, `pie`, `diagram`, `plot`, `sparkline`, `progress_bar`, `gauge`):

```yaml
action: ble_esl.write
target:
  device_id: <your device>
data:
  payload:
    - type: text
      value: Living room
      x: 10
      "y": 8
      size: 28
    - type: dlimg
      url: "/config/www/photo.jpg"
      x: 10
      "y": 40
      xsize: 120
      ysize: 90
      dither: floyd
    - type: pie
      x: 150
      "y": 40
      radius: 40
      values: "A,40,orange;B,60,blue"
      dither: atkinson
    - type: diagram
      x: 250
      "y": 40
      width: 130
      height: 90
      bars:
        values: "Mon,10;Tue,25;Wed,15;Thu,30"
        color: orange
      dither: bayer8
```

### More examples

Rotation and background:

```yaml
action: ble_esl.write
target:
  device_id: <your device>
data:
  rotate: 90
  background: black
  payload:
    - type: text
      value: Rotated!
      x: 10
      "y": 10
      size: 30
      color: white
```

Preview without sending (`dry_run` updates the tag's **Preview Content** image entity):

```yaml
action: ble_esl.write
target:
  device_id: <your device>
data:
  dry_run: true
  payload:
    - type: text
      value: Preview Test
      x: 10
      "y": 10
      size: 30
```

Combined dashboard-style example:

```yaml
action: ble_esl.write
target:
  device_id: <your device>
data:
  background: white
  payload:
    - type: text
      value: "Home Status"
      x: 10
      "y": 5
      size: 24
      font: "fonts/NotoSansKR-Bold.ttf"
    - type: line
      x_start: 0
      x_end: 250
      y_start: 35
      y_end: 35
      fill: black
      width: 1
    - type: icon
      value: thermometer
      x: 10
      "y": 45
      size: 24
    - type: text
      value: "{{ states('sensor.temperature') }}°C"
      x: 40
      "y": 48
      size: 20
    - type: progress_bar
      x_start: 10
      y_start: 80
      x_end: 240
      y_end: 95
      progress: "{{ states('sensor.humidity') | int }}"
      fill: black
      show_percentage: true
    - type: qrcode
      data: "https://www.home-assistant.io"
      x: 180
      "y": 40
      width: 60
      height: 60
```

#### Flashing the LED after the write

`led` takes the same fields as [`ble_esl.flash_led`](#ble_eslflash_led), all optional: `rgb_color` (default white), `interval_ms` (default 500), `duration_s` (default 10). `led: {}` flashes white every 500 ms for 10 s. It runs in the same Bluetooth connection as the upload, so it costs no second connect, and only after the image has been written successfully. Without `led` nothing flashes.

```yaml
# Flash green for 5 s when the price tag changes
action: ble_esl.write
target:
  device_id: <your device>
data:
  led:
    rgb_color: [0, 255, 0]
    duration_s: 5
  payload:
    - type: text
      value: "{{ states('sensor.price') }}"
      x: 10
      "y": 10
      size: 40
```

- It works on PickSmart (Gicisky) BWRY tags. On any other tag the write goes ahead normally and the response says `led: unsupported`.
- The image is already on the tag by then, so an LED failure never fails the write or triggers a retry: the status stays `written`, the response has `led: failed` with `led_error`, and a warning is logged. On success it says `led: flashed`.
- It is part of a write, so nothing flashes for `dry_run` or when `write_guarded` skips the write (`duplicate`, `locked`, `dropped`): duplicate detection looks at the image only, and an unchanged image is still a `duplicate`. A debounced `write_guarded` flashes with the `led` of the call that finally runs (the last one).
- The LED step is part of the write's measured time (up to about 20 s on top of the upload): it is in the **Write Duration** sensor, the `duration_s` of the response and the `led` / `led_s` entries of `timing`.
- The after-write flash is untested on real hardware. If a tag ignores commands while it refreshes the e-paper, the response shows `led: failed` and the image is unaffected.
- The designer and the LLM tools do not take `led`.

### `ble_esl.write_guarded`

Same rendering as `ble_esl.write`, with guards before BLE transmission:

- duplicate image skip (when **Prevent Duplicate Send** is enabled)
- write lock check
- debounce scheduling (**Debounce Delay** option, overridable per call)

`ble_esl.write` always sends: it ignores the **Write Lock** switch, **Prevent Duplicate Send** and **Debounce Delay**. Only `ble_esl.write_guarded` honours them. Both actions still drop a write that a newer request superseded or whose config entry was unloaded (`dropped`).

| Parameter | Required | Default | Description |
|-----------|----------|---------|-------------|
| `payload` | yes | — | Same as `ble_esl.write` |
| `rotate`, `background`, `dry_run`, `led` | no | — | Same as `ble_esl.write` |
| `debounce_override_ms` | no | option value | Override debounce for this call (`0` = write immediately) |

```yaml
action: ble_esl.write_guarded
target:
  device_id: <your device>
data:
  payload:
    - type: text
      value: Guarded Write
      x: 10
      "y": 10
      size: 36
```

Immediate write (skip debounce once):

```yaml
action: ble_esl.write_guarded
target:
  device_id: <your device>
data:
  debounce_override_ms: 0
  payload:
    - type: text
      value: Immediate
      x: 10
      "y": 10
      size: 36
```

| Action | When to use |
|---------|-------------|
| `ble_esl.write` | Always send (except explicit `dry_run`) |
| `ble_esl.write_guarded` | Automations that fire often; skip duplicates and coalesce rapid updates |

### `ble_esl.flash_led`

Flashes a tag's LED, for example to find it. If you are writing an image anyway, use the `led` field of `write` / `write_guarded` instead: it flashes in the same connection, after the upload. It is not a write: it never touches the display, the *Last Write* / failure / duration sensors or the **Write Lock** switch, and a flashing LED is harmless, so (unlike `write`) any user may call it. It waits for an image write that is running on the same tag and never runs alongside one.

| Field | Default | Meaning |
|-------|---------|---------|
| `rgb_color` | `[255, 255, 255]` | `[r, g, b]`, 0-255 |
| `interval_ms` | `500` | time between flashes, 100-65535 |
| `duration_s` | `10` | how long it flashes, 1-3600 |

Each colour channel is only on or off: a value of 128 or more is on, anything below is off. That gives seven colours plus white (red, green, blue, yellow, cyan, magenta, white); `[255, 128, 0]` flashes yellow, not orange. A colour that rounds to black (all channels below 128) is rejected.

The LED keeps flashing after the action returns (the Bluetooth link is already closed) until `duration_s` runs out. A new call replaces a flash that is still running, and the earlier one does not come back afterwards, so to stop a flash early call `flash_led` again with `duration_s: 1`. An image write also stops a running flash; that is why the `led` option of `write` flashes after the upload, not before.

Supported: PickSmart (Gicisky) BWRY tags (2.1", 2.9" and 4.2"), tested on a 2.9" BWRY. Other PickSmart models are not: a 2.1" BWR connects but never answers the LED command, and the vendor app has no LED command to check against. Like every action it takes a standard `target:`; tags without an LED are skipped, and the call fails only when no targeted tag has one (the error names them). With several targets they flash one connection at a time; a tag that fails, including one no Bluetooth adapter or proxy currently sees, does not stop the others, and the failures are reported together at the end.

```yaml
# "Find my tag": a script, or a dashboard button
script:
  find_office_tag:
    alias: Find the office tag
    sequence:
      - action: ble_esl.flash_led
        target:
          device_id: YOUR_DEVICE_ID
        data:
          rgb_color: [255, 0, 0]
          interval_ms: 300
          duration_s: 30
```

### Response data

`write` and `write_guarded` can return what happened to each target (`flash_led` returns nothing). Ask for it with `response_variable`; the result is a map keyed by device id:

```yaml
- action: ble_esl.write
  target:
    device_id: <your device>
  data:
    payload: [...]
  response_variable: result
- if: "{{ result.values() | selectattr('status', 'eq', 'failed') | list }}"
  then:
    - action: notify.mobile_app_phone
      data:
        message: "ESL write failed: {{ result.values() | map(attribute='error') | join(', ') }}"
```

| `status` | Meaning | Extra fields |
|---|---|---|
| `written` | Image is on the tag | `attempts`, `duration_s` (whole write, including time spent queued behind other tags between attempts), `timing` (the [write breakdown](#write-breakdown) of the attempt) |
| `failed` | Every attempt failed | `error`, `attempts`, `duration_s`, `timing` of the last attempt |
| `scheduled` | `write_guarded` debounced the write; it runs in the background after the quiet period (`delay_ms`). **Its result is not part of this response** — check the *Display In Sync* / *Failure Count* entities if you need it | `delay_ms` |
| `duplicate` | `write_guarded`: image unchanged, not sent (**Prevent Duplicate Send**) | |
| `locked` | `write_guarded`: write lock switch is on; preview updated only | |
| `preview` | `dry_run`: rendered only | |
| `dropped` | A queued write was superseded or its config entry unloaded before it reached the BLE lock | |

When a response is requested, a failed tag is **reported instead of raising**, so the automation continues and can branch on it. Without `response_variable` a failure still raises (and stops the automation) as before. Targeting no loaded tag at all always raises.

## Entities

Every tag is one device with these entities:

| Entity | Type | Meaning |
|---|---|---|
| Battery / Battery Voltage | sensor | See below; a **Battery** binary sensor turns on when low |
| Temperature | sensor | Only on protocols that report it in the write session (easyTag) |
| Signal Strength | sensor | RSSI of the last advertisement |
| Connectivity | binary sensor | On while a write is in progress, including its retries |
| Display In Sync | binary sensor | On when the last rendered image matches the last known written image; off when they differ; unknown when either image is unknown |
| Write Duration | sensor | Seconds of the last write; attributes describe the attempt |
| Failure Count / Last Failure Time | sensor | Failed writes so far, and when the last one happened — its attributes hold that write's [breakdown](#write-breakdown) |
| Last Updated Content | image | Last image the tag received; kept across restarts (`.storage`) and used by **Prevent Duplicate Send**. Cleared if an entry is unloaded during an active write because the tag may finish after reload. |
| Preview Content | image | Last image rendered, sent or not (`dry_run` too); kept across restarts |
| Alias | text | Free-form label for the tag |
| Write Lock | switch | On: `ble_esl.write_guarded` sends nothing to the tag and only updates the preview; `ble_esl.write` is not affected |

- **Write monitoring:** the **Write Duration** sensor's attributes describe the last write attempt (see [Write breakdown](#write-breakdown)); the same data is in the diagnostics download.
- **Battery:** the tag voltage is mapped linearly to **Battery** (%) over 2.5–2.9 V for every protocol that reports a voltage (PickSmart and WOLINK from the advertisement, easyTag from the write session), and a **Battery** binary sensor (low battery) turns on at 2.5 V or below, where e-paper refresh becomes unreliable even though BLE still works. XTE (Poshiji) tags advertise a percentage directly; the low-battery sensor turns on at 10 % or below.

## Write breakdown

Every write attempt is recorded on the **Write Duration** sensor's attributes and returned in the action's `timing` (with `response_variable`), so a slow or flaky tag can be diagnosed without debug logging. When a write fails (every retry exhausted), the same breakdown of its final attempt is also kept on the **Last Failure Time** sensor's attributes until the next failure — so an intermittent failure can still be read after later writes have succeeded.

| Attribute | Meaning |
|---|---|
| `attempt` / `success` / `error` | Which retry this was and how it ended |
| `likely_cause` | On a failure, one sentence on what it most likely means, from the stage, the error and the radio situation (e.g. *"The tag kept asking for the same part: a marginal link. The signal is weak (-91 dBm via esp-kitchen (…)) and no other radio reaches the tag — move the tag or add a proxy."*). Best effort; `error` keeps the exact detail |
| `likely_cause_key` | Present when `likely_cause` is one of the shared generic sentences (`connect.no_slot`, `link_lost`, `transfer.no_answer`, …): its stable name, for a template that wants to render its own wording. A sentence written for these tags has no key |
| `failed_stage` | On a failure, where it died: `unreachable` (no radio saw the tag), `connect` (link never came up), `session` (connected, failed before the protocol's first stage), `auth` (the handshake: START / auth / size command — `failed_detail: handshake`), `transfer` (sending the image), `finish` (completion wait — the panel refresh on WOLINK/easyTag, the end-command reply on XTE). `error` has the detail |
| `failed_detail` | The tag's own name for the stage, when it differs from the shared one (`handshake` for `auth`) |
| `skipped` | Present instead of `error` when a guard stopped the write as it reached the BLE lock: `locked`, `duplicate` or `dropped` (a debounced write superseded by a newer one, or a queued write invalidated by entry unload). `success` is `false` — nothing was sent — but it is not a failure, and the Failure Count / Last Failure Time sensors are untouched |
| `pacing_s` | Present when this attempt was sent slower than usual: 0.05 s per earlier attempt that failed mid-transfer |
| `via` / `via_type` | The radio the write went through, as `name (MAC)`: a Bluetooth **proxy** (`esp-livingroom (AA:BB:…)`) or a local **adapter** (`hci0 (00:1A:…)`) |
| `via_unconfirmed` | `true` when `via` is only the radio that heard the tag best, not one the connection is known to have used (the write failed to connect, or the route was unknown). Absent when `via` is the radio the link took |
| `advertised_via` | The radio with the strongest advertisement, shown only when it is not the one the link took |
| `rssi` | Signal strength of the tag's last advertisement as seen by that radio |
| `paths` | How many connectable radios currently see the tag (1 = no failover possible) |
| `connect_s` | Establishing the BLE link — includes any connection retries |
| `session_s` | Everything after the link was up (the stages below) |
| `settle_s` | Fixed pause after subscribing to notifications |
| `start_s` | Handshake before the image data: START/SIZE/IMAGE commands (PickSmart), AES authentication (WOLINK), the size command (XTE) |
| `parts` / `bytes` | Number of frames the image is sent as, and its encoded size. PickSmart and WOLINK also count `sends` — frames actually written, which on a failed attempt shows how far it got |
| `transfer_s` | Sending the image data |
| `finish_s` | From the last data frame until the tag confirms; for WOLINK and easyTag this is the e-paper refresh itself |

Protocol-specific extras: PickSmart adds `start_probes` (how many START commands were needed — should mostly be 1), `sends` / `resends` (chunks the tag asked for again), `round_trip_ms` (per-chunk round trip; the best measure of path quality) and `completed_by_tag`; XTE and WOLINK add `chunk_size` (the per-chunk payload size: 20–244 on XTE, 200–506 on WOLINK based on MTU; larger sizes reduce transfer round trips and dominate `transfer_s`).

Reading it (the [troubleshooting guide](troubleshooting.md) goes case by case): start with `failed_stage`. An `error` beginning *The link dropped* means the link went away mid-session — the wait ends there rather than running the step's timeout out, so `transfer_s` / `finish_s` show when the link went, not a full timeout. `unreachable` / `connect` with a low `rssi` or `paths: 1` points at placement or a missing proxy; `auth` (`failed_detail: handshake`) is the tag not answering after the link is up (PickSmart `start_probes: 3`, a WOLINK auth error); `finish` is the panel, not the link. Within a `transfer` failure, `resends` or `start_probes` above 1 point at a marginal link (a retry after a failure *during* the transfer is automatically paced slower — `pacing_s` — while a retry after a connect or `auth` failure runs at full speed; if the counters stay high, move the tag or proxy); a large `finish_s` on WOLINK/easyTag is the panel refresh, which grows with panel size and cold temperature and is not a transport problem. `via` tells you which proxy the tag actually used, which is what to move or replace — unless `via_unconfirmed` is `true`, in which case it is only the proxy that heard the tag best (typical after a failed connect).

## Fonts

The default font is `fonts/NotoSansKR-Regular.ttf`. The integration checks `custom_components/ble_esl/fonts/` first, then `config/www/fonts/`.

### Built-in fonts

| Family | Files |
|--------|-------|
| **CookieRun** | `CookieRunRegular.ttf`, `CookieRunBold.ttf`, `CookieRunBlack.ttf` |
| **Gmarket Sans** | `GmarketSansTTFLight.ttf`, `GmarketSansTTFMedium.ttf`, `GmarketSansTTFBold.ttf` |
| **Noto Sans KR** | Thin through Black weights (`NotoSansKR-*.ttf`) |
| **OwnglyphParkDaHyun** | `OwnglyphParkDaHyun.ttf` |

Custom font example:

```yaml
- type: text
  value: "Custom Font"
  x: 10
  "y": 10
  size: 30
  font: "MyCustomFont.ttf"
```

Place `MyCustomFont.ttf` in `config/www/fonts/`.
