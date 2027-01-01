# Changelog

## Unreleased

### Added

- **PickSmart (Gicisky) 2.1" BWRY** (`0x010E`, 250x128) is detected and has a preset, confirmed on tags by the reporter (#398).

### Fixed

- All protocols reconnect once without the Bleak services cache if a required GATT service or characteristic is missing before a write or LED command (#406).

- **PickSmart (Gicisky) 2.1" TFT (`0x00A0`) showed ragged text** because the image was scaled to half its columns before sending. The panel has all 250x132 pixels, with two adjacent columns interleaved in each memory line, so every pixel is now sent as drawn. Mapping confirmed on a tag by the reporter (#403). With **Prevent Duplicate Send** on, an unchanged image is still skipped after the update; send it once with `ble_esl.write` to refresh the tag.

- **WOLINK 5.83" BWRY (`583`) showed garbage** because the image was turned 270°, which made rows 480 pixels wide while the panel scans 648-pixel rows from the top (like `420` and `750`). The preset now sends the image unrotated. Not yet confirmed on a tag (#394).

## 2.1.0

### Changed

- **The LED is limited to PickSmart (Gicisky) BWRY tags** (2.9" and 4.2"), where the LED command was tested. Other PickSmart models, such as the 2.1" BWR, connected but never answered it, so `flash_led` failed after about 20 s of retries; now it skips them at once (an error when no targeted tag has an LED), and the `led` write option reports `led: unsupported` for them. A protocol can narrow LED support to some models with `has_led(preset)`.

- **`flash_led` docs** now say that the LED keeps flashing after the action returns, that a short call (`duration_s: 1`) stops a running flash, and that an image write stops it too, as tested on a 2.9" BWRY (#389).

### Added

- **`ble_esl.flash_led` action** flashes a tag's LED, for example to find it: `rgb_color` (default white), `interval_ms` (100-65535, default 500) and `duration_s` (1-3600, default 10). Supported on PickSmart (Gicisky) tags, tested on a 2.9" BWRY; other tags are skipped. Each colour channel is only on or off (128 and up is on), so there are seven colours plus white. It is not a write: it leaves the display, the write sensors and the **Write Lock** alone, waits for an image write on the same tag, and is not admin-only (#389, #390).

- **`led` option for `ble_esl.write` and `ble_esl.write_guarded`** flashes the LED right after the image is written, in the same Bluetooth connection (`led: {}` is white, 500 ms, 10 s; or give `rgb_color`, `interval_ms`, `duration_s`). It never fails the write: the response reports `led: flashed`, `failed` (with `led_error`) or `unsupported`, and nothing flashes for `dry_run` or a skipped write (`duplicate`, `locked`) (#390).

## 2.0.1

### Changed

- The safety layer for payloads written by an AI agent (limits, public-only image downloads and the resource-limited render process) now comes from `imagespec.untrusted`, so the integration needs **imagespec 1.3.0** or newer. The limits, error messages and the user agent of image downloads are unchanged.

## 2.0.0

### Changed

- **Minimum Home Assistant is now 2026.8.0** (was 2025.12.0), the first release with the Model Context Protocol Server's per-API endpoint used by the LLM API (`/api/mcp/ble_esl`). Home Assistant 2026.8 needs Python 3.14.

- The **Write Lock** switch now applies only to `ble_esl.write_guarded`. `ble_esl.write` and the designer's Send always send, even with the lock on, so automations that relied on the lock to block writes should switch to `ble_esl.write_guarded`. **Prevent Duplicate Send** and **Debounce Delay** likewise apply only to `ble_esl.write_guarded`, and the action and option descriptions now say so (#374, #376).
- Design templates `weather_now`, `weather_forecast` and `weather_commute` (renamed *Outing weather* / 외출 날씨 브리핑) have new layouts arranged per tag shape. `weather_now`: a header or footer bar, a big temperature with today's high (in the new accent color) and low, and feels-like, humidity, wind and chance-of-rain readings; tags from 5.8 inches add a three-hourly strip. `weather_forecast`: today on top and one row per coming day with chance of rain and a low-to-high temperature bar on 4.2-inch and larger tags, side-by-side days on short wide tags and a short list on narrow tall tags. `weather_commute`: a verdict banner (umbrella, snow, temperature gap, wind) above an hourly forecast with a temperature trend and feels-like, humidity, wind and sunset readings, replacing the weekly strip. Missing values show `—` instead of `--`, nothing or a lone icon. The automations of `weather_now` and `weather_commute` now also fetch the hourly forecast (`fc_hourly`), `weather_now` fetches the daily forecast for the high and low, and the first two templates gained an *accent* color parameter.
- Design templates `sensor_card`, `date_weather`, `calendar_next`, `calendar_weather`, `print_progress`, `energy_power`, `ev_charging`, `indoor_climate`, `home_presence` and `appliance_status` follow the same look: a black header bar with the title and a status pill (in the accent color when alerting), dividers instead of outlined boxes, and larger labels and values; 7.5-inch and larger tags get dedicated layouts. `sensor_card` shows how long ago the value changed, `calendar_next` shows the time until the event and the following event, `print_progress` shows the remaining time and nozzle/bed temperatures in cells, and `date_weather` adds today's high, low and chance of rain, so its automation now also fetches the daily forecast (`fc`). The dashboard templates keep their existing small-tag layouts, and `calendar_weather` keeps its layouts under 4 inches.

### Added

- **LLM API for AI agents.** An LLM API named **BLE ESL** is registered, so an agent connected through Home Assistant's Model Context Protocol Server (selected in the server's configuration, or through the administrator-only `/api/mcp/ble_esl`) can use `list_tags` (size, colors, battery, Write Lock and last write of each tag), `get_payload_guide` and `write_tag`, which draws an imagespec `payload` or a full `image` (https or `data:` URL) in `write` mode (the default, like `ble_esl.write`) or `guarded` mode (like `ble_esl.write_guarded`). The tools are for administrators only, render in an untrusted mode, in a separate memory- (about 1 GiB) and time-limited process, with plots limited to 4 entities and 24 hours and images to 12 megapixels (no local image files, `data:` and public `https://` images only with every redirect checked, size limits) and accept one write per tag every 30 seconds. `guarded` mode skips an unchanged image only when the tag's Prevent Duplicate Send option is on. See the README.
- **`draft_automation` LLM tool.** An agent can now draft a Home Assistant automation that writes a tag: the `payload` may use Jinja templates, which are rendered against the current states and checked like `write_tag` (undefined entities, `unknown` states and render errors come back with the path of the string), and the automation (triggers, conditions, the `ble_esl.write` or `ble_esl.write_guarded` action and the forecast steps a weather template needs) is validated by Home Assistant itself, so the agent can fix its own mistakes. It returns `automation_yaml` for an administrator to paste into a new automation; nothing is saved. `preview` dry-runs the rendered payload into the tag's preview image (one per 5 seconds). Templates are allowed only in plain values (not in `type`, `elements`, `url`, any value of a `dlimg`, or keys) and a rendered list or object only in data fields, because the saved automation runs in trusted mode; values that exist only at run time (`trigger`, `this`, `variables`, action responses) are not previewed and give a warning, as do unknown entities in triggers and conditions. Rendering is limited to 50 templates and 5 s per call, and only simple templates (states, attributes, basic filters and tests; no regex, `*`, `**`, `%`, `format`, `replace`, `{% set %}`, `{% for %}`, `range`, `map` with extra arguments or long templates; a name that does not exist is an error) are evaluated: others are kept as written, not compiled or checked, and give a warning, because they can freeze Home Assistant. The payload guide now describes automations.
- XTE device number 176 is the Poshiji PSJ-750 7.5" BWRY tag (800×480, no rotation), verified on a real tag from a user report (#360). It is now picked automatically from the advertisement; the `psj-750` preset key is unchanged, so existing config entries keep working.

### Fixed

- The designer now lists, opens and saves automations that use `ble_esl.write_guarded`, keeping the action they use; before, it only recognised `ble_esl.write` (#375).

## 1.10.3

### Fixed

- Two tags whose addresses differ only in the first bytes (for example Poshiji `B9:B9:00:18:39:37` and `F3:83:00:18:39:37`) shared the same entity unique ids, because only the last 8 hex digits of the address were used. Tags added from now on use the full address. Tags that are already set up keep their current unique ids, so their entity ids and automations do not change; two tags that already collide must be removed and added again to get distinct ids.

## 1.10.0

### Added

- Design templates `sensor_card` (any sensor's icon, title and value), `calendar_next` (the current or next event of a calendar), `print_progress` (a 3D printer's progress bar, status and finish time), `date_weather` (date and weekday beside a weather entity's conditions) and `countdown` (days left until a date, D-12 / D-Day / D+3), each with 250×128 and 400×300 layouts and an automation.

### Fixed

- A `rectangle` whose start and end are on the same row or column (a zero-height or zero-width bar) no longer leaves stray outline pixels next to it; it is drawn as a single line (imagespec 1.1.1).

## 1.9.0

### Changed

- **`design` and `design_specs` are no longer read.** An action that still carries the designer source an older release saved now runs from its `payload`, whose values are as they were when it was last saved (a sensor or entity-bound component that was only followed through `design` shows its saved value until the automation is saved again from the ESL Manager). The two fields are gone from the `ble_esl.write` / `ble_esl.write_guarded` descriptions, and the Repairs notice and log line now say that the source is unused. Opening such an automation in the designer imports its payload, as for any other, and keeps the background of its source (releases before 1.8 drew that one); saving it drops both fields.
- Designer: a design that reads the weather forecast from `fc['weather.xxx']` (the `weather_forecast` template does) is previewed with the real daily forecast, which the designer fetches itself and never saves. A new automation made from it gets the *Weather: Get forecasts* step (`response_variable: fc`) before the write, and *Save to existing automation* offers to add that step when the automation has none.
- Designer: *Import JSON* is gone, and *Export JSON* is offered only for sensor tile styles. A design is exchanged as its payload (*Payload YAML* and *Import YAML*), not as the designer's own document.
- **The designer saves only the payload.** Saving into an automation writes the `ble_esl.write` payload with its templates kept; the designer source (`design` / `design_specs`) is no longer written. Components that follow an entity are saved as templates where Home Assistant can follow the entity: a sensor's value with its unit, a data field's text, the icon a rule picks, a bar's or gauge's progress. A piece is templated only when its template renders exactly what was drawn and Home Assistant cannot turn the rendered text back into a number (a sensor value needs a unit; data-field text with two or more decimals cannot be followed); anything else (field templates, binary and weather icons, sensors drawn through a sensor template, a sensor that is unavailable when saved) is saved as of now, and the save message says so. Hidden elements are saved as `visible: false` and come back when the automation is reopened.
- **Automations saved by earlier releases keep working.** An action that carries `design` still runs. While one does, `ble_esl.write` logs once and Home Assistant raises a Repairs notice for that tag (it goes away when the tag is unloaded or Home Assistant restarts). Opening such an automation in the designer shows its entity-bound components as imagespec elements where that draws exactly what they did, and leaves any other as it was; saving it again replaces `design` with the payload, which fixes at their current value the parts a payload cannot follow (field templates, binary and weather icon rules, sensor templates, data fields with two or more decimals, templated polygon corners). Such an automation can be left as it is; the notice comes back on the first write after a restart, and a design with a weather forecast or a free angle cannot be saved again until those become a template or a quarter turn.
- **A payload holds no weather forecast and no free-angle rotation**, so the designer no longer offers them: rotation moves in steps of 90°, the forecast time selector is gone (an older design's forecast can be set back to now), and such an element cannot be saved into an automation. Read a forecast with a *Weather: Get forecasts* action and a template over its response, as the new `weather_forecast` template does.
- **A sensor put on the display becomes imagespec elements** (icon, name, and a value that follows the entity), so what is edited is what the payload holds. *Add component*, *Conditional icon*, *Progress bar*, *Gauge* and *Dynamic fields* are gone; *Configure* is offered only for an older design's component that already follows an entity (and in sensor-tile style mode), an icon's picker no longer binds anything, and *Convert to elements* turns any older component into imagespec elements. Converting and saving write the same templates.
- Designer: a sensor added past the 100-element limit says so instead of being placed.


### Added

- Designer and ESL Manager: **Discard changes** drops a tag's unsaved design (a button next to the "Unsaved changes" badge on the card and in the editor bar), and editing a design back to how it started no longer leaves it marked as unsaved.
- Design template `weather_forecast`: the next three days of a weather entity's daily forecast. Its automation carries the `weather.get_forecasts` step that fills it in; templates can now bring `actions` that run before the write.


### Fixed

- Designer: buttons in the editor, the ESL Manager, its dialogs and the component editor now react to the mouse pointer, including emphasised (primary) buttons, *Save to automation* and *Connected automations*, which showed no hover change before.
- Designer: *Discard changes* is available while editing an automation design and puts back the design as it was opened or last saved to the automation.
- Designer: the status line under the toolbar keeps its height, so sending a display no longer shifts the page.

## 1.8.0

### Added

- Designer: pressing `?` on the canvas opens a list of all keyboard and mouse shortcuts (built from the same translated tips shown under the canvas).
- Designer: the selected element gets a floating action bar above it (duplicate, delete), clear of the resize handles, instead of a trash button beside the corner handle.
- Designer: the fixed error messages the server raises (e.g. "Select an automation entity", "This ESL does not support writing") are shown in the Home Assistant language; messages with values in them and Home Assistant's own errors still appear as sent.
- A translation glossary (`docs/translation-glossary.md`) and a test that keeps retired term variants out of the catalogs: one word per concept in each language.

### Changed

- Designer: the toolbar groups the ESL, edit and zoom controls apart from the output actions (Save, Send to ESL, Create automation, Save to automation…), which sit together on the right (on their own row on narrow screens).
- Designer: the device is called "ESL" throughout (Send to ESL, Edit ESL design, ESL orientation…) instead of a mix of tag and label, and the two preview modes are named "Edit view" and "Rendered view"; all 13 languages follow the same terms, and `payload` is the same word everywhere instead of a mix of translation and original.
- Designer: accent, error and warning colours follow the Home Assistant theme, touch targets reach 44 px on touch screens, and animations stop with the "reduce motion" setting.
- Designer: imagespec field names in the element inspector are named after their YAML keys (e.g. "Font size" for `font_size`) in every language, also when several elements are selected, instead of a mix of translated and English labels.
- Designer: restoring a kept automation draft says that Cancel discards it, the draft badge explains where the design is kept, the tips mention multi-select, zoom buttons have tooltips, and an empty search result offers to clear the search and filter.
- Designer: moving several selected elements by keyboard or drag stops at the label edges (like a single element), and repeated arrow-key nudges count as one undo step.

### Fixed

- Designer: leaving an automation design (browser Back to another ESL, or navigating elsewhere in Home Assistant) no longer drops unsaved changes silently; Back asks first and an unsaved design is offered back when the automation is opened again.
- Designer: *Create automation* is disabled while the design has validation errors, the YAML export works for automation designs that use preview parameters, and a failed save names the validation errors.
- Designer: the background of an opened automation design can be changed and is saved; disabled `ble_esl.write` steps are no longer offered; an unsupported `rotate` value is reported instead of being treated as 0; an unimportable payload no longer prevents opening the design.
- Designer: undoing back to the loaded or saved design no longer leaves the editor marked as having unsaved changes.
- Designer: *Image rotation (°)*, the note about components and conditional rules and the note shown when creating an automation with input triggers are translated instead of showing in English; several translation mistakes (for example "Link automation" read as a noun, "show for state" read as a US state, wrong words in Chinese, French, Japanese, Italian and Polish) are corrected.

## 1.7.0

### Added

- ETAG tags now report battery percentage and a low-battery indicator (≤10%) from the raw advertisement; requires a scanner and Home Assistant version that expose raw advertisements.
- Designer elements can be rotated to any angle with a slider or numeric entry; free-angle groups are exported as portable imagespec images.
- Rectangular tags can be switched between portrait and landscape from the editor toolbar.
- Home Assistant Material icons are used throughout the manager and editor, and hidden or null icons show a selectable preview-only ghost.
- The selected tag is kept in the URL, so reload and browser back/forward restore the open editor.
- Multiple elements can be selected with a marquee or Shift/Ctrl/Cmd-click, moved together by drag or keyboard, edited through shared properties, and duplicated or deleted as a group with undo.
- The designer can save the current design into an existing automation of the tag: *Save to existing automation…* from a blank start, or *Save to another automation…* while editing a loaded automation. Only automations with a `ble_esl.write` action targeting this tag are offered; when one has several, the action to replace is chosen. Only that action's `payload`, `design`, `design_specs`, `rotate` (and a non-default background) change.

### Changed

- The designer opens a tag with a blank design (or the unsaved browser draft) instead of a design stored on the server for the tag; designs are loaded from and saved to automations.
- **Send to tag** only sends; it no longer stores the design first, so a sent design stays marked as unsaved (kept as the browser draft) until it is saved into an automation.

### Removed

- Stored per-tag designs are no longer used; open the automation that uses a design, or recreate it. The designer's per-tag **Save** and **Restore** buttons, the `save` websocket action and the `document` field of the tag list are gone; outside an automation, keep a design with **Create automation** or **Save to existing automation…**. Sensor tile styles keep their own **Save**. The old `.storage/ble_esl.designer` file is no longer read or written and is left untouched.

## 1.5.1

### Fixed

- XTE (Poshiji) writes that fail through an ESP32 Bluetooth proxy with *No response from device within 5s after command 0x04* are retried with ATT writes of at most 182 bytes, 30 ms apart; the first attempt keeps full-size writes. The proxy reports the dropped writes only in its own log (`status=143`, GATT congested), so the slower writes start after a failed attempt.

### Changed

- Refresh the shared repository standards, README templates, Bluetooth troubleshooting, and reusable CI at the reviewed 2026-10-21 standards commit.
- Show the verified HACS Default status, official HACS Downloads badge, and direct HACS repository installation link in both README languages.
- Document executable payload examples and validate them through Home Assistant and the installed imagespec renderer in current and minimum dependency environments.
- Classify the electronic shelf label displays as `productivity_information` in the integration manifest.

## 1.5.0

### Added

- Designer elements can be rotated (0/90/180/270°) without converting them to imagespec; the rotated element keeps its live entity bindings and conditional rules.

### Changed

- Automations made in the designer keep component rules live: the write action carries the original design (`design`) and re-renders it with current entity states on every run. Templated imagespec elements are passed as `design_specs`, which Home Assistant renders with the automation's own variables such as `trigger`.
- New designer automations trigger on state changes only: attribute-only updates and a change to `unavailable`/`unknown` no longer rewrite the tag, and overflow runs are dropped silently.
- Invalid `design` or `design_specs` input is reported as a service validation error.

## 1.4.1

### Security

- `ble_esl.write` and `ble_esl.write_guarded` are now admin-only services. Their payload can make `dlimg` open any local image file Home Assistant can read and fetch any HTTP(S) URL, and the rendered image is shown in the Preview Content and Last Updated Content image entities, which every logged-in user can view. A non-admin user could therefore read image files or make Home Assistant request internal URLs.

### Changed

- Behavior change: calls from non-admin users, including a dashboard button or a script run by a non-admin user, now fail with `Unauthorized`. Automations and scripts started without a user (time or state triggers, designer-made automations) are unaffected. To let non-admins refresh a tag, trigger an automation that calls `ble_esl.write`.

## 1.4.0

### Changed

- Minimum Home Assistant stays at 2025.12; it is now tested in CI against exactly 2025.12.0 as well as the current release.
- Tests moved to `tests/components/ble_esl/`; CI now uses the shared hass-repo-standards workflows (see `STANDARDS.md`).
- The `write` and `write_guarded` services now validate their known options: `rotate` must be 0, 90, 180 or 270, `background` a color name or `#RGB`/`#RRGGBB`, `dry_run` a boolean and `debounce_override_ms` a non-negative integer. Invalid values are rejected before rendering instead of failing mid-render or silently falling back to white. Other keys are still accepted. Behavior changes for existing automations: `dry_run: "false"`/`"off"` is now read as false (it used to count as true and only preview), while `dry_run` null/empty, a negative `debounce_override_ms`, and an empty, `null` or unknown `background` are now rejected instead of being tolerated.
- The Failure Count sensor's state class is now `total_increasing`, since the count restarts at 0 when the entry reloads.
- `bluetooth-sensor-state-data` and `sensor-state-data`, which the integration imports directly, are now declared in the manifest requirements, and the manifest declares `integration_type: device`.
- A failed write attempt that will be retried is logged at debug level; only the final failure is a warning.
- Tag entities are no longer polled every 30 seconds; the Alias text entity writes its state itself.
- Manual setup lists only tags a connectable Bluetooth radio sees.

### Fixed

- Diagnostics no longer include the tag's MAC address inside write error messages.
- A designer panel registration failure no longer leaves the entry's platforms loaded behind a failed setup.
- Home Assistant's YAML editor reads a bare `y` as a boolean and saved `y: 22` as `'true': 22`, so `write` failed with a missing `y`. Designer exports now quote `"y"` (and `y`/`n`/`yes`/`no`/`on`/`off` values), a `true` element key is repaired back to `y` with a warning, and the docs and examples write `"y":`.

## 1.3.0

### Added

- Expose imagespec element rotation in the ESL Manager designer.

### Fixed

- Sensor device info is no longer mutated in the cache.

## 1.2.3

### Added

- Restore saved ESL designs from the Designer.

### Changed

- Improved automation design editing, including clearer save and restore behavior and focus handling.

### Fixed

- Designer toast messages no longer resize the hidden status line or shift the canvas, including on narrow screens.
- The Designer shows all missing automation preview variables together.

## 1.2.3b2

### Fixed

- Designer toast messages no longer resize the hidden status line and shift the canvas, including on narrow screens.

## 1.2.3b1

### Added

- Designer element action bar for duplicating, deleting, reordering and centering selected elements; improved touch controls and phone layout.
- ESL Manager and Designer show the integration version, and the Manager adapts better to narrow screens.

### Changed

- Updated Designer labels and toolbar wording, added an action picker dialog, and made save/send feedback stay visible while working.
- Unsaved designs now have clearer discard prompts and can be restored after navigating away from the panel.

### Fixed

- Translated the remaining Designer text and the device discovery troubleshooting hint across supported locales.
- Deleting an ESL config entry now removes its saved automation associations.

## 1.2.2

### Fixed

- **Designer: sensor & anchored element boundary clamp**: Element movement (drag and arrow keys) and direct coordinate inputs now clamp against actual rendered content bounds rather than bounding frames, allowing sensors and anchored elements (`mm`, `rb`, etc.) to naturally reach label edges (#166).
- **Designer: multi-move & resize containment**: Maintained active label boundary containment across consecutive drags and element resize operations even when frames partially extend beyond label edges (#166).

## 1.2.1

### Fixed

- **Designer: imagespec selection and hit area**: `imagespec` elements (shapes, diagrams, plots, circles, and anchored automation elements) now align their selection box and clickable hit area over their rendered content bounds, fixing selection displacement on anchored text and server-rendered elements (#161, #164).
- **Designer: imagespec preview on save**: Preserved `layerRecords` for `imagespec` elements in `adoptDocument` so saving or sending does not revert rendered elements to the "Preview updating…" placeholder (#162).
- **Designer: spec input validation**: Passed Home Assistant context to `applySpecInput` when changing select dropdown options in the properties panel (#162).

## 1.2.0

The first stable release of the 1.2 series (betas 1.2.0b1 to 1.2.0b4 are listed below).

### Added

- **Design templates**: pick a ready-made design under **Browse templates** in the Designer, adjust its parameters and add it as ordinary, editable elements, optionally with the automation that keeps it up to date (see [Design templates](docs/design-templates.md)). Bundled: Date label, Wi-Fi QR code, Message, Color check and Weather now. Save your own, or add files to `<config>/ble_esl/templates/`.
- Create a Home Assistant automation from the current ESL design, and edit an existing automation's `ble_esl.write` payload directly from ESL Manager.
- ESL Manager dashboard improvements: direct automation design editing, battery-warning filters, sorting, read-only badges and a README screenshot.

### Fixed

- Drop-downs in the Designer toolbar and left panel and in ESL Manager now match the buttons' height in Safari and other WebKit browsers (including the Home Assistant macOS app), which ignored the height of native drop-downs; they draw their own arrow.
- ESL Manager's search box and filter/sort drop-downs share one height; the drop-downs are as wide as their longest option (at least 12rem), so nothing is cut off and nothing moves when the selection changes.
- On a phone the editor bar (Dashboard, context, Connected automations) wraps instead of squeezing the context text into a one-character-wide column.
- The Manager's sort and filter labels, the "Last successful image" caption, the automation-design buttons and headings, and the messages for importing from and saving to an automation are translated in the 11 languages that still showed them in English; "design" is used consistently in French, Italian and Brazilian Portuguese. The preview-parameter dialog strings are still partly English.

## 1.2.0b4

### Changed

- README shows the ESL Manager dashboard.
- ESL Manager no longer shifts its search box and drop-downs sideways when the filter or search changes the number of cards (the scrollbar space is reserved), and the filter and sort drop-downs keep a fixed width.
- The Designer's template entry point is now the first block of the left panel (**Browse templates**, with a short explanation), and the toolbar and left-panel buttons and drop-downs share one height.

## 1.2.0b3

### Added

- **Design templates.** Pick a ready-made design under **Templates** in the Designer, adjust its parameters (font, colors, entity, time…) and add it as ordinary, editable elements. The gallery shows a thumbnail of each template and the chosen one redraws as you edit its parameters, both drawn by the real renderer for the tag. See [Design templates](docs/design-templates.md), which also explains how to write one.
- Templates can come with an automation: **Replace and create automation** opens Create automation with the template's triggers already filled in (the Date label updates daily at 12:00).
- Bundled templates: Date label, Wi-Fi QR code, Message, Color check and Weather now (any `weather` entity).
- Your own templates: files in `<config>/ble_esl/templates/` appear in the gallery, and **Save as template** keeps the current design there. Template parameters can be text, numbers, colors, fonts, times, choices or entities.

### Changed

- Manager cards offer direct automation design editing, labelled last-successful images with surrounding margins, read-only badges, battery-warning filters, and sorting by attention, battery, or name. Editor headers identify the tag and automation; normal notices and save confirmations use distinct status styles.
- Preview parameters use a typed form with field validation and optional advanced JSON editing. Automation save buttons retain their text on narrow screens, imported designs start without pending edits, and less common element properties are grouped under Advanced settings.

### Fixed

- Automation design imports and previews use separate preview parameters for action-local variables. Missing parameters block rendering instead of logging undefined-variable warnings or substituting empty values. Saving preserves the original Jinja expressions and excludes preview parameters.
- Separated the 3D Print example's Python helper from its YAML so the entire example can be parsed.

## 1.2.0b2

### Added

- Create a Home Assistant automation from the current ESL design, including unsaved edits. Configure its triggers and conditions in Home Assistant after creation.
- Open an existing automation's `ble_esl.write` payload directly from ESL Manager, edit the design, and save to the same automation without copying YAML. Saving rereads the latest configuration and changes only the uniquely matched action's payload, preserving triggers, conditions, other actions, and other service data. Saving does not send over Bluetooth.

### Fixed

- Automation editing uses an isolated session and restores the ordinary design, drafts, and undo history on exit. Delayed imports, conversions, image uploads, and cancelled YAML imports cannot modify another session.
- Invalid payloads, non-finite numbers, changed or ambiguous actions, unsupported targets, and background changes block automation saves. Action matching follows Home Assistant's target precedence and does not infer targets from payload content.
- Corrected Designer panel layout and updated the English and Korean guides for direct automation editing.

### Known limitation

- Home Assistant's configuration API has no conditional write: an external change between the latest configuration read and save cannot be protected atomically.

## 1.2.0b1

### Added

- ESL Manager card dashboard with each tag's alias, battery, display size, last successful image and send time, transmission duration, and error status. The sidebar uses `mdi:label-multiple`.
- Existing Home Assistant automations can be viewed and associated with tags, including multiple automations per tag.
- Manager and Designer now follow Home Assistant's selected language, supporting English, Korean, German, Spanish, French, Italian, Japanese, Dutch, Polish, Brazilian Portuguese, Russian, Simplified Chinese, and Traditional Chinese. Switching languages preserves the current design and unsaved edits.

### Changed

- Designer sends are manual only. The Auto update sensor option and Designer's automatic send scheduler have been removed; use Home Assistant automations for scheduled or event-triggered sends. Associating an automation in Manager does not create or change its actions.
- Requires `imagespec[datamatrix]>=1.0.1` (was `>=1.0.0`).

### Fixed

- Manager and Designer headers stay visible while dashboard cards and editor content scroll, including short desktop windows and mobile layouts.

## 1.1.3

### Changed

- The ESL Designer now shows loading progress (fonts, icons, templates, component specs, devices) under its header and reveals the editor once they are loaded, instead of a blank toolbar. These requests now run in parallel, and a failed first load shows the error with a Retry button. Refresh tags keeps the editor on screen and only disables its button while it reloads.
- Requires `blesession>=0.9.0` (was `>=0.8.0`). The Failure Count and Last Failure Time sensors now come from blesession's `SessionReports` (`failures`, `last_failure_at`); their values are unchanged: one failure per write that failed with every retry exhausted, none for an attempt a retry recovered from or a write a guard declined.
- While a write waits to retry a failed attempt, the Write Duration sensor's attributes carry `retrying: true` for that attempt (blesession's report key). The attempt that ends a write never has it.
- The diagnostics download's `sensors.last_failure` is now in UTC (`+00:00`) instead of Home Assistant's local time zone. It is the same moment; the sensor's state is unaffected.
- A bug while building a write's breakdown no longer stops the write: it is logged as an error with its traceback and a minimal report (outcome, error, failed stage, attempt) is recorded in its place, still counted as a failure only when the write fails.

## 1.1.2

### Changed

- Requires `blesession>=0.8.0` (was pinned to `0.7.0`) and `imagespec>=1.0.0` (was pinned to `1.0.0`). The only behaviour change is in the library's own log: a failed unsubscribe is now logged by the `blesession.subscribe` logger instead of `blesession.notifications`. The integration's write paths are unchanged.

## 1.1.1

### Fixed

- `plot` elements read their history on the recorder's executor, so Home Assistant no longer logs "accesses the database without the database executor". The render itself still runs on the generic executor; only the query is handed to the recorder.

## 1.1.0

### Changed

- Updated to `blesession 0.7.0`. The failure sentences take blesession's `Failure` (stage, error, radio facts) instead of positional arguments, and the protocol errors (`WolinkError`, `PickSmartError`, `EasyTagError`, `XteError`, `EtagError`, `WriteRefused`) derive from blesession's `DeviceError`: WOLINK's error code is read from `WolinkError.code` instead of the message text, and a retry stops at an error that says it is final (`retryable = False`: `WriteRefused`, and a tag that lacks the GATT profile) through `default_retry_if`. Behaviour changes: a missing service, characteristic or property is no longer retried (it was retried to the retry count before); a write that never returned now reads as blesession's `write_timeout` ("the adapter or proxy stopped taking data") instead of a silent tag. The PICKSMART START probe no longer re-probes a hung write: it fails as that `WriteTimeout` at once. Each WOLINK/XTE chunk write is bounded at 10 seconds: a chunk write that hung used to run to the 10-minute attempt bound and was then not retried; it now fails after 10 seconds, is retried like any transfer failure (up to the retry count, with the extra packet pacing a failed transfer earns). A hung ETAG/PICKSMART command write (already bounded by the reply timeout) is now a `WriteTimeout` too. PICKSMART's "insufficient characteristics" is a `GattMismatch` now, so it is no longer retried.
- The ETAG and XTE GATT lookups use `characteristic_or_raise()`, so a missing service or characteristic (both), a missing property (XTE) or a too-small write size (ETAG) is reported as blesession's `GattMismatch` instead of the protocol error, with slightly different wording. Its failure sentence has its own `likely_cause_key`, `session.gatt_mismatch` (was `session.refused`). The failure sentences read the error's type (`NotificationTimeout`, `SessionDropped`) instead of matching its text.
- Request/reply exchanges (ETAG, PICKSMART) use `Notifications.request()`, and chunked uploads (WOLINK, XTE) use `write_chunks()`. On those exchanges, a link that has already dropped now fails as `SessionDropped` instead of a backend write error, and a request's write is bounded by the same timeout as its reply (the PICKSMART START probe gives its write a separate, longer limit).

## 1.0.0

First stable release of BLE ESL.

### Added

- A visual ESL Designer with alignment guides, improved selection and resizing, more responsive gestures, and better keyboard focus handling.
- BLE write diagnostics that retain the last known image state when an integration entry unloads during a write.

### Changed

- BLE writes are serialized in request order, and queued writes are discarded when their integration entry unloads. Duplicate guarded writes cancel stale debounce timers.
- `ble_esl.write` and `ble_esl.write_guarded` now require `payload` to be a list. Use `payload: []` to intentionally send a blank screen.
- Rendering uses `imagespec 1.0.0`; BLE session reporting uses `blesession 0.4.1`.

### Compatibility

- Existing valid payloads and stored designer layouts keep their format.
- Automations or scripts that call a write action without `payload` must add one before upgrading.
- Requires Home Assistant 2025.12 or newer.
