# Changelog

## 2.1.0.dev0

- **Drink phase from the monitor:** `MonitorView.drink_phase` says what the
  machine does while a drink is made (`grinding`, `heating_water`,
  `pre_infusion`, `preparing`, `dispensing`, `dispensing_milk`, `hot_water`,
  `steam`, `finished`). Coffee keeps the status `ready` while it runs; the
  action byte tells the step. What the actions mean is set per model in the
  device map (`monitor_profile.drink_phases`): for the Eletta Explore
  (ECAM452), and for hot coffee on the PrimaDonna Soul (ECAM610). `None` on
  other models, when no drink is made or when the step is not known.
- **Model-specific switch bits:** a device map can name switch bits that
  mean something else on that model (`monitor_bits.switch_names`);
  `Device.switch_bits` and the view of `Device.get_monitor()` use them.
  Eletta Explore (ECAM452): bit 9 is the hot milk carafe on clean (was
  listed as a chocolate tank, which the map excludes), 11 the cold milk
  carafe, 15 the cold carafe on clean. Bit 8 keeps its key
  `milk_carafe_present`; on this model it is the hot carafe. Other maps
  keep the documented bits.

## 2.0.1

- **BeanAdapt selection no longer reports a successful slot change as failed:**
  the Soul-verified `0xB9` answer echoes `<slot> <ok>`, so the parser now reads
  the second body byte as the success byte instead of treating the echoed slot
  as an error (protocol.md §11, 2027-01-01).
- **Eletta Explore is detected automatically:** `detect_model_id()` maps the
  OEM id `DL-striker-cb` to the `ECAM452` device map (cremalink-ha#19).

## 2.0.0

First stable release of the 2.0 series. It includes all changes from the
2.0.0 development pre-releases, plus these final changes:

- **Modified standard recipe means exactly `INDEX_LENGTH == 4`:** values
  above 4, including `255` as the to-go recipes' "no size" value, no
  longer qualify for `Device.reset_recipe()`. This matches Coffee Link's
  equality predicate and avoids arming the guarded `DELETE_BEVERAGE` path
  for recipes the app does not classify as modified standard recipes
  (cremalink-ha#21).

- **More patient app-id registration over the cloud:** when nobody is
  registered (`app_id` is `0`), a registration has 25 s instead of 10 s to
  be confirmed (`app_id_confirm_unregistered_seconds`) and is sent once
  more in between, in case the first one got lost. At most once a minute
  if the machine doesn't answer. All other waits are unchanged.
- **`Device.keep_registration_alive()`:** keeps the app-id registration from
  lapsing between commands (~300 s without a frame), so the next command
  doesn't have to register first. Meant to be called regularly while the
  machine is in use; sends nothing while another app holds the machine or
  on machines without an app-id registration.

## 2.0.0.dev18

- **Cloud catalogue seed no longer crashes on bundled recipe blobs:**
  `_index_recipe_datapoints` looked each iterated blob name up in the
  snapshot, but blobs inside a JSON bundle datapoint iterate under the
  composite name `<datapoint>/<key>`, which is not a snapshot key — the
  `KeyError` killed the whole seed: no factory descriptors, no menu
  orders, no recipe datapoint index, and striker machines have no lazy
  fallback (cremalink-ha#19). The blob value is now re-encoded from its
  own decoded frame instead. No known machine bundles its recipes today;
  the fix is defensive.

## 2.0.0.dev17

Changes since 2.0.0.dev16 (and earlier entries not yet listed under a version):

- **Profile recipe saving and resetting (LAN-only):**
  `Device.save_recipe()` persists effective recipe values with the app's
  `0x83` `SAVE_BEVERAGE` mode (action `DONTCARE`, tail command 1), and
  `Device.reset_recipe()` uses the app's `DELETE_BEVERAGE` mode to reset a
  modified standard recipe. Both operations are confirmed from a fresh
  backing-recipe republish rather than the optional ack; machine-
  normalized tags 27/28 are tolerated, while BeanAdapt, inversion,
  default-source and cloud-path writes fail closed because their write
  semantics are unresolved. `RecipeParams.index_length` exposes the
  machine's `INDEX_LENGTH` classification (`4` is the app's modified
  standard/"My Recipe" marker on WiFi/LAN models). The reset restores the
  factory defaults (live-verified on the PrimaDonna Soul, hot coffee).
  Both are refused on striker machines (Eletta Explore), where they are
  unverified; `Device.savable_recipe_params()` tells callers what a machine
  can store.
- **Maintenance levels:** an awake machine that answers 0 for the whole
  datapoint family no longer reports "0 % full / freshly descaled"; the
  grounds count is read along and exposes such template zeros.
- **`Device.has_recipe(beverage_id)`:** whether the machine publishes a
  profile recipe for a drink, from the latest properties snapshot with
  profile recipes (`seed_catalog_from_properties`): `True` for any profile,
  `False` when that snapshot has none for it, `None` before such a
  snapshot. The beverage id comes from the decoded recipe, not from the
  datapoint name.
- **`CLOUD_COUNTER_USED_UP`:** names the maintenance percentages that
  count used upward (`descale_percentage`, `filter_percentage`: 0 after
  the maintenance, 100 when due), so integrations don't have to know
  that themselves. The grounds container stays a fill level.
- **`firmware_info()` works on LAN:** the machine firmware
  (`software_version` datapoint) is not in the server's property store
  until the machine republishes it, so a miss now triggers one
  `request_property` round-trip instead of returning `{}` — the Soul
  answers with the same string the cloud mirrors (`Millcore_demo 2.0.0
  Jun 18 2020 15:41:06`, protocol.md §14.7,
  `captures/lan_software_version.json`). Cloud transports keep reading
  the store only (`request_property` is LAN-only).
- **`Device.model_name`:** the device map's `model_name` key (e.g.
  "PrimaDonna Soul", "Eletta Explore") is now exposed on the device —
  the HA integration puts it on the device registry's `model` field.
- **Eletta statistics counters match the machine's screen:** `total_milk_drinks`
  (hot milk: `d702` milk drinks + milk only) and the new
  `total_iced_milk_drinks` (`d733`) match its "total with hot / cold milk"
  lines; `total_beverages` also counts the iced coffees (`d701` + `d733`,
  new `+` candidate syntax that adds datapoints); `total_other_beverages`
  is tea, hot water and pot only (the `d702` JSON also holds the milk drinks).
- **Favourite drinks per profile:** the `0xAC` blobs (`dNNN_favorite_priority_<p>`)
  are parsed into `RecipeCatalogue.favorite_lists` and cached with the cloud
  catalogue seed; `Device.favorite_beverages(profile)` returns the ids in the
  machine's favourite order (`None` when unknown, `[]` when the profile has
  none). ECAM452 lists the four datapoints. No extra machine request.
- **Coffee temperature setting** (`temperature`, param `0x003D`, `d281`):
  readable/writable like water hardness, levels low/medium/high/max, gated
  by the map's `globalTemperature` flag. How many levels a machine offers
  comes from the map's `setting_levels` (ECAM452: 3, ECAM610/612: 4, the
  app's count from param 194; 3 when a map does not say);
  `Device.setting_options(key)` returns the valid ones and `set_setting`
  rejects the others.
- **ECAM452 brews every drink with the machine's own recipe:** all drinks
  now send the recipe-less short form already used for espresso, so the
  machine uses the strength, size and amounts stored for the active
  profile instead of values captured on another machine; `doppio_plus`
  no longer starts with action 2 (stop). Adds tea, coffee pot, brew over
  ice, the iced drinks (50-57) and the cold brew drinks (120-124). The
  18 mug variants carry `"mug_variant": true` in the map;
  `Device.is_mug_variant(beverage_id)` tells them apart, so an
  integration can decide how to show them.

Changes since 2.0.0.dev9:

- **Cloud water counters in litres:** `water_total_quantity` and
  `water_filter_quantity` were divided by 1000, but the raw value counts
  half-millilitres (`/ 2000`, like the LAN statistics). Eletta Explore:
  raw 1782545 is 891 l on the machine's own statistics screen.

Changes since 2.0.0.dev8:

- **ECAM452 recipe catalogue from the cloud** (merge of KindOfNerdy's
  #17 — details in its entry below): cloud-seeded recipe index, cold
  brew drinks, custom slots and `Device.custom_recipe_names()`.

Changes since 2.0.0.dev7:

- **Standby wake frames really do deliver promptly now** (`local_server_app`,
  protocol.md §15 — production-log verified 2026-11-19): the enqueue edge
  was derived from the queue state at the previous nudger tick, so with
  ~30 s standby ticks a queue that filled and drained between ticks kept
  "already pending" and a wake frame sat ~9.4 s until the keepalive PUT
  carried `notify:1` (observed trigger→`waking_up` ≈ 14 s, felt ~30 s).
  `LocalServerState.enqueue_seq` now counts every `queue_*` append and
  the nudger compares against the last seen value — an enqueue between
  ticks is always fresh; work pending at the job's first tick counts as
  fresh too.
- **Model names, firmware info, cloud-counter additions, statistics
  freshness** — merges of KindOfNerdy's #16, #18, #19 and #20 (details
  in their entries below): `model_name` in the bundled maps,
  `Device.firmware_info()`, ECAM452 maintenance/usage counters with
  `#key` candidates, and `StatisticsReport.data_updated_at`.

Changes since 2.0.0.dev6:

- **Statistics report knows how fresh it is:** `StatisticsReport.data_updated_at`
  is the newest cloud `data_updated_at` among the `d5xx`/`d7xx` datapoints
  (`None` where the transport has no per-datapoint times), so front-ends can
  show when the machine last reported its counters, not just when they
  were fetched.
- **Standby wake writes deliver in <1 s** (`local_server_app`,
  protocol.md §15 — live-verified 2026-11-18: `HassTurnOn` → first
  `command_served` in 0.78 s): standby quiet mode previously suppressed
  every nudge, so a queued wake/brew frame waited for the next ~20 s
  keepalive PUT before the machine even saw `notify:1`. Now an enqueue
  edge still nudges during standby — newly queued work is user intent —
  while periodic re-nudges stay silent. New `work_enqueued` event on
  `LocalServerState` is signalled by every `queue_*` append and wakes
  the nudger sleep instantly instead of after the 30 s standby tick.
- **Striker (ECAM452/Eletta) app-id registration hardened** — the old
  `_ensure_app_id` trusted the cloud `app_id` value blindly: when the
  machine dropped a registration (~300 s TTL) and the reset never
  reached the cloud, every `send_command` was silently ignored for
  hours. Now only a self-confirmed registration is refreshed
  (`_app_id_refreshed_at` window); otherwise the device re-registers
  and confirms via `app_id` echo + datapoint republish — LAN confirms
  by value change, cloud by `data_updated_at`. Registration is
  serialized under `_app_id_lock`, polls every 3 s, and refreshes no
  more than every 60 s (each command already renews the registration).
- **Cloud transport fixes:** request timeouts on every cloud call (a
  hung request previously blocked an executor thread indefinitely),
  automatic Gigya access-token renewal on HTTP 401, thread-safe token
  rotation, and `get_monitor` now reads the real `data_updated_at`
  field — the old `updated_at` key does not exist in Ayla responses, so
  monitor freshness was always assumed.
- **Eletta datapoint map cleaned up** (`ECAM452.json`): five statistics
  datapoints the model never publishes were dropped, two monitor bits
  with model-specific meaning removed from the active set, and
  `monitor_bits` policy now travels with the device map.
- **Cloud/LAN capability split** (`Device`): cloud devices no longer
  run into LAN-only paths — mailbox polling, `sett_profile` republish
  reads and `data_response` waits are gated by real capability checks
  (the previous `getattr(...)` probe never fired because the method
  exists on every transport and merely raises). Passive profile polling
  keeps standby quiet on cloud devices too, and the cloud write-confirm
  timeout rose to 45 s for the observed ~21 s republish latency.
- **ECAM452 cloud settings/profiles:** `read_catalog` and the profile
  reads now resolve striker datapoints (`sett_profile`, `_profile_name`
  alongside `_profiles_`) so an Eletta works cloud-only; the
  `aoff`→`off` settings hint covers both naming schemes.
- **ECAM452 espresso preset:** the espresso command brews the machine's
  stored volume instead of a hardcoded amount.

Changes since 2.0.0.dev5:

- **Recipe-parameter brew support** (`004-recipe-brew-params`): brewing can
  now carry per-call parameter overrides that are merged into the
  effective `0x83` recipe frame client-side — exactly like the Coffee Link
  app (`ParameterModel.defValue`), never persisted on the machine.
  - New `cremalink.ecam.params` module: `ParamMeta`/`PARAMS` registry for
    user-adjustable recipe parameters (display units + raw scaling),
    `to_display`/`to_raw` conversions.
  - `ecam.builder.merge_recipe_params` merges overrides into raw TLV
    values; `ecam.builder.build_brew_params` builds a brew frame from a
    value map (applies the APK's `E0` inclusion filter and wide-tag
    encoding).
  - `Device.recipe_params(beverage_id)` returns `RecipeParams` — the
    machine-defined `0xB0` bounds plus the active profile's current
    `0xA6` values (or descriptor defaults on read failure, flagged via
    `RecipeParams.source`).
  - `Device.brew(beverage_id, overrides=..., params=...)` sends one
    gated brew frame with the effective values.
  - `Device.beverage_catalog()` and `Device.brew_entry()` expose the
    machine-catalogued beverages and their command-map entries.
  - **Lazy, sweep-free catalogue** (research.md R11): the recipe list is
    the app's static model table; a recipe's `0xB0` bounds cost one GET on
    first use and are cached, the profile menu order one GET per profile.
    `Device.beverage_catalog(fetch_priority=...)` and
    `Device.recipe_priority_loaded()` expose this. `read_catalog()` stays
    as an explicit full-sweep diagnostic and is never called implicitly.
  - **Fix:** `authenticate_cloud` failed with an `IndexError` since the
    Gigya consent page started emitting `consentObj2Sig` in double quotes;
    the parser accepts both quote styles and raises a clear error if the
    page layout changes again.
  - **One-request cloud seed:** `Client.fetch_properties(dsn)` fetches
    every datapoint in a single cloud call (the app's store sync) and
    `Device.seed_catalog_from_properties(props)` fills the descriptor and
    menu-order caches from it; live recipe values are always read from the
    machine (cloud copies can be stale).
  - **Offline breaker** (`Device._upstream_call`): a 502 or missing
    response on any upstream POST (property request/write/command/
    refresh) marks the machine unreachable with exponential backoff
    (10 s → 60 s cap). While the breaker is open, upstream POSTs and the
    read wait loops behind them are skipped instead of each blocking a
    worker thread in a ~10 s timeout — observed 2026-11-12 with the
    machine in standby, where queued reads stalled ~6 HA SyncWorkers for
    the whole bootstrap. Local property-store harvests still run, any
    successful POST closes the breaker again, and it re-probes on its own
    after backoff.
  - **Session-register hardening** (`local_server_app`):
    `register_with_device` now catches `TimeoutError` alongside aiohttp
    errors (it escaped as an unhandled exception with an empty message),
    logs the exception type in every failure event, serializes
    concurrent register attempts under a lock, resolves PUT-vs-POST
    inside the lock, and defers a second session-opening POST while one
    is in flight or awaiting its key exchange — the observed 3-POSTs-in-
    <1 s race that matches the earlier datapoint-engine wedge.
  - **Cloud-side session wake** (research.md R17): when `local_reg`
    keeps failing consecutively (`cloud_wake_threshold`, default 3), the
    embedded server POSTs `device_connected` through the Ayla cloud
    channel — the same write the app uses to wake the machine's
    datapoint engine, which is independent of the dead LAN session
    module. New `Client.create_datapoint(dsn, name, value)` (verified
    `datapoints.json` endpoint + `x-ayla-source` header). Throttled to
    `cloud_wake_interval_seconds` (default 60), run off the event loop,
    skipped when `cloud_token_path` is unset, failure counter resets on
    the next successful registration and an announce failure never masks
    the local `ConnectionError`.
  - **Bean Adapt support:** `Device.selected_bean_slot()` decodes the
    currently selected bean system from the `d250`–`d256` bean blobs;
    bean beverages resolve their values from the profile- and
    bean-slot-specific `bs_recipe` datapoints and brew with the app's
    `0x80` multi bit set.
  - **Bean-system selection (US4, protocol-derived — `0xB9` is on
    protocol.md §13's untested-write list):** `Device.bean_systems()`
    decodes configured bean slots and their user-assigned UTF-16BE names
    from the `d25x_beansystem_N` `ba f0` blobs (DECODED `G0` parser
    layout); `Device.select_bean_system(slot)` sends the session-gated
    `0D 06 B9 F0 <slot>` select frame via the same gated path as the
    verified `0xA9` profile select (announce → frame → optional
    `B9 F0 <ok>` simple ack; a silent channel counts as applied, matching
    non-striker `0xA9` semantics). New `ecam.builder.build_bean_select` +
    `REQ_BEAN_SELECT`. Bean-name/configuration writes (`0xBB`) are not
    implemented.
  - **Control set matches the app's brew sheet** (research.md R12 —
    verified `MainBeveragesFragment.E1()`; supersedes the `RecipeDefaults`
    rules which are dead code in APK 4.9.6): `PARAMS` now covers only
    coffee amount (1), taste (2), milk (9), tea temperature `THE_TEMP`
    (13 — only beverages whose descriptor carries tag 13, i.e. Tea on
    the Soul) and water (15). `blend`, `inversion` and generic
    `temp` are gone — inversion is a brew-command flag, not a slider,
    blend needs `nGrinders > 1` (Soul: 0), and generic temperature is a
    global machine setting on `globalTemperature` models. Enable rules:
    `min < max`, quantity current value > 0 (profile-stored value wins
    over the descriptor default), BeanAdapt beverages get coffee alone.
  - **Debug diagnostics:** `authenticate_cloud` logs each auth step at
    debug level (no secrets — the previous error path could dump the
    Gigya response incl. session fields), `Client.fetch_properties`
    logs request timing/response shape/datapoint counts per family, and
    `Device` logs catalogue seeds and `recipe_params` sources.
- **Model names in device maps:** each bundled map carries a `model_name`
  (e.g. "Eletta Explore") so front-ends can label the map choice.
- **ECAM452 maintenance and usage counters:** grounds container, descale
  and filter percentages as the machine publishes them
  (`CLOUD_COUNTER_PERCENTAGES`), aborted, iced and cold brew beverage totals.
  A counter candidate can name keys of a JSON datapoint
  (`d734_tot_bev_usage#bev_abort_cnt`); `candidate_datapoint()` strips them.
- **Firmware versions:** `Device.firmware_info()` returns the machine
  firmware (`software_version` datapoint) and, over the cloud, the Wi-Fi
  module firmware with the date the cloud last updated it.
- **ECAM452 recipe catalogue from the cloud:** bundled JSON descriptors
  (`d002_rec_default_1` …) are unpacked, profile recipes are found by blob
  content (their names follow no formula), menu orders use the striker
  names (`d26N_recipe_priority_N`), cold brew drinks and programmed custom
  slots join `beverage_catalog`, and `Device.custom_recipe_names()` returns
  the custom recipe names.
- **Standby quiet mode for the embedded server** (`local_server_app`,
  research.md R16): `LocalServerState.machine_asleep` (set via
  `EmbeddedLocalServer.set_machine_asleep`, logged as
  `machine_sleep_state`) silences the nudger entirely — queued reads
  wait out the sleep and dead-session re-registration is suppressed, so
  no POST/key-exchange ever hits a sleeping machine. The monitor job
  slows to `monitor_poll_interval_standby` (30 s), while the 20 s
  session keep-alive stays active for datapoint pushes and instant
  wake writes. Standalone servers keep the normal cadence.
- **Nudge cadence matches the app** (`nudger_job`, protocol.md §14.9):
  `local_reg` PUTs now go out only when the machine's `commands.json`
  poll loop looks stopped — an enqueue edge, a poll-stall edge
  (`last_commands_poll_at` older than `commands_poll_active_seconds`),
  or an asleep→awake transition — plus a still-pending re-nudge every
  `nudger_renudge_seconds` (10 s, the app's keepalive cadence) while the
  loop stays dead. A healthy ~2 s poll loop produces zero nudges (live
  drop: ~1 PUT/s → ~0 under load).
- **Register-per-request removed** (`api.py`): the queueing endpoints
  (`/command`, `/property`, `/properties/request`, `/refresh_monitor`,
  `/get_properties`) register only when `session_live()` is false —
  previously every client read cost one `local_reg` PUT (~25/min in HA).
  `/configure` and `/register` keep their unconditional register, and
  zombie sessions still self-heal through keepalive PUT failures.
- **Republish waits are event-driven** (`state.py`, `api.py`,
  `transports/local`, `device.py`): new `GET /wait_datapoint?since=N&timeout=S`
  blocks until a datapoint lands (generation counter, no missed
  arrivals). `Device._wait_datapoint` uses it in every harvest loop —
  recipe fetches, named-property collects, param reads, write-confirm
  and the `data_response` mailbox — replacing the 250 ms `get_property`
  poll that produced ~20 HTTP 404s per recipe read (protocol.md §13).
  Transports without the endpoint fall back to `response_poll` slices.

Changes since 2.0.0.dev4:

- **LAN session lifecycle follows the app's model:** poll silence no longer
  kills the session. A standby/idle machine can go minutes without polling
  `commands.json` while still answering `local_reg` — the previous 4 s probe
  declared it dead and re-POSTed every ~23 s, producing ~7.4k
  registration + key-exchange storms per day that wedged the module's
  datapoint engine machine-side (it kept accepting registrations but stopped
  polling entirely, until a machine power-cycle). Silence below
  `session_silence_reset_seconds` (default 900 s) is now logged at DEBUG and
  the session stays live on PUT keepalives; only transport errors — or
  silence beyond the backstop — trigger a re-POST.
- **`notify` reflects real queue depth** (`1` when commands are pending, `0`
  when idle) instead of hardcoded `1`, matching the app's
  `_pendingLanCommands.isEmpty()` rule.
- **`commands.json` and datapoint replies return `206 PARTIAL_CONTENT`**
  while commands remain queued and `200 OK` when drained — the machine's
  "keep polling" signal (app parity: `getResponseCode`).
- **`commands.json` accepts any HTTP method** (aioecam parity);
  **`POST /local_lan/property/datapoint/ack.json`** is routed to the
  datapoint handler instead of a silent 404.
- **Key-exchange fields `proto`, `ver`, `key_id`, `sec` are parsed and
  logged**; a non-empty `sec` (secure-setup exchange) is flagged via
  `key_exchange_secure_unsupported` so future firmware changes are
  diagnosable.
- **`local_lan_unhandled` catch-all** logs any machine request on an
  unrouted `local_lan` path — previously invisible silent 404/405s.
- **New setting:** `LocalServerSettings.session_silence_reset_seconds`
  (default `900.0`). `session_probe_timeout_seconds` is now informational
  only.
- **Docs/CI:** Sphinx author updated to Lodzen; docs deploy now also
  triggers on `development` branch pushes.

**Full Changelog**:
<https://github.com/lodzen/cremalink/compare/2.0.0.dev4...2.0.0.dev5>
