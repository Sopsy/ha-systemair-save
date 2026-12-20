# Systemair SAVE for Home Assistant

Monitor and control a **Systemair SAVE** ventilation unit (VTR, VSR, VTC, VSC and other SAVE models with the SAVE TOUCH or SAVE LIGHT controller) from Home Assistant. This unofficial integration talks to the unit locally, over any of:

- **Modbus TCP**: SAVE Connect 1, or a Modbus TCP to RTU gateway such as Systemair item 454345.
- **Modbus RTU**: an RS-485 adapter wired to the unit's A(+), B(-) and GND terminals.
- **SAVE Connect 2**: the module's local web interface, the same one the Systemair app uses.

All three read the same Modbus registers, so every option offers the same entities. Modbus connections use Home Assistant's built-in [Modbus](https://www.home-assistant.io/integrations/modbus/) connection handling and can share a gateway with other integrations.

<!-- ha-marketplace:exclude-start -->
![Systemair SAVE icon](custom_components/systemair_save/brand/icon.png)
<!-- ha-marketplace:exclude-end -->

## Install and connect

<!-- ha-marketplace:exclude-start -->
[![Open in Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=Sopsy&repository=ha-systemair-save&category=integration)
<!-- ha-marketplace:exclude-end -->

You need **Home Assistant 2026.12.0 or later**.

1. Open **Settings → Marketplace → Add from link**. Add `https://github.com/Sopsy/ha-systemair-save` and install **Systemair SAVE**.
2. Open **Settings → Devices & services → Add device or integration** and search for **Systemair SAVE**.
3. Choose how Home Assistant reaches the unit:
   - **SAVE Connect 2**: enter the module's IP address or hostname.
   - **Modbus TCP**: enter the gateway's host, port (usually 502) and the unit's Modbus address (1 unless changed).
   - **Modbus RTU**: choose the serial port and enter the baud rate, parity and Modbus address set on the unit under **Service → Communication → Modbus** (115200, none and 1 by default).
4. Describe the unit:
   - **Heat exchanger**: rotary for V\*R models such as VTR 500, counterflow for V\*C models such as VTC 300. It is preselected from the model name or setup register the unit reports, and the entry is named after the model.
   - **Extra controller**: the mode the unit's extra controller is set to: **None**, **Preheater**, **Heating**, **Cooling** or **GEO exchanger**. It is preselected from the mode the unit reports. Every mode but **None** adds the extra controller's temperature, output, circulation pump, actuator and alarms; **Preheater** also adds the preheater's high outdoor temperature cutoff, and **GEO exchanger** the GEO mode and its summer and winter settings.
   - **Installed options**: tick only the hardware that is fitted, such as a reheater, cooler, CO₂ sensors or a room sensor. Entities for missing hardware are not added. Options the unit reports are ticked for you: configured heater, water heater, cooler and change-over hardware, temperature sensors that read a value (an input without a sensor reads 0 °C), external humidity and CO₂ sensors, and pressure or flow control. Check the rest yourself. **Week schedule** (32 entities) and **Alarm history** (20 entities) are off by default.

Home Assistant reads the unit before saving, so wrong connection details are reported in the form.

## Change or remove a unit

In **Settings → Devices & services → Systemair SAVE**, use the entry's menu:

- **Reconfigure** changes the connection details, the heat exchanger, the extra controller or the installed options. Entities of deselected options are removed.
- **Configure** opens the device options described below.
- **Delete** removes the unit and its entities and releases the connection. Nothing on the unit is changed.

## Device options

- **Show installer settings** adds the settings that the unit's manuals put in its password-protected **Service** menu. Without it, only what the control panel lets users change is shown: **ECO mode**, the week schedule, the filter interval and kit, and the clock, daylight saving time, hour format and country. The installer settings are ECO offset; free cooling; demand control by humidity and CO₂ and its fan levels; moisture transfer; cooling recovery; defrosting mode; user mode durations, fan levels, crowded temperature offset and fallback mode, and the off delays of user modes started by a digital input; extra controller and GEO exchanger setpoints; **Allow manual fan stop**; the low supply air temperature alarm; fan speed levels per mode in %, RPM, pressure and flow; fan regulation type; temperature control mode; outdoor air compensation; passive house; PI controller tuning; and the **Unit setup**, **Manual outputs** and **Sensor corrections** entities. Wrong values can make the unit run poorly or stop it.
- **Allow changing settings** is off by default. The unit saves settings in permanent memory (EEPROM), which wears out after about 200,000 writes, so Home Assistant refuses to change settings until you allow it. Some values are live inputs that the unit keeps only in working memory (RAM). Writing them causes no wear, so they can always be sent, but the unit forgets them when it restarts: **CO2 from Home Assistant**, **Humidity from Home Assistant**, the external fan control values, and **Clear alarms**. **Set clock** also causes no EEPROM wear and always works. **Filter replaced** is a rare single EEPROM write that also works while this is off. The unit saves only switching between auto and manual mode, so the temporary presets (crowded, refresh, fireplace, away and holiday), and returning from one of them to auto or manual mode, also work while this is off. Switching between auto and manual mode, and choosing a manual fan speed, need it.

## Readings and controls

| Entities | What they do |
| --- | --- |
| Climate | Temperature setpoint, user mode presets (auto, manual, crowded, refresh, fireplace, away, holiday), current temperature of the regulated air, and heating, cooling or fan activity. Fan modes low, normal and high switch to manual mode at that speed; fan mode auto is shown while another user mode sets the speed, and choosing it in manual mode switches to auto mode. HVAC mode off stops the fans and is only offered while **Allow manual fan stop** is on |
| Ventilation fan | Manual fan speed (low, normal, high). Changing it switches the unit to manual mode. Turning it off is offered only while **Allow manual fan stop** is on (an installer setting, shown with **Show installer settings**) |
| Temperatures and air | Outdoor, supply, extract and room air temperatures, extract air humidity, highest CO₂ and humidity, indoor air quality, fan speeds, RPM, pressure and flow |
| Functions | ECO mode; with **Show installer settings**, also ECO offset, free cooling, demand control by humidity and CO₂, moisture transfer, cooling recovery and its limit, user mode durations and fan levels, how long user modes started by a digital input stay on after it opens |
| Heat recovery, heating and cooling | Heat recovery, heater and cooler demand, heat recovery efficiency, defrosting and secondary air, heater, cooler and extra controller outputs, circulation pumps and their start and stop settings, change-over feedback, extra controller and preheater settings, GEO exchanger |
| Filter | Time left, replacement interval and last replacement; **Filter replaced** restarts the filter timer after a filter change; **Filter kit** chooses among the kits the unit offers, named with their item number in parentheses, with the item number and supply and extract air filter classes of the selected kit as attributes |
| Alarms | **Alarms** shows "No alarms" or the most serious active alarm (type A before B before C), with the IDs of all active alarms, most serious first, in the **Active alarms** attribute and their number in **Count**; type A, B and C alarm entities, with the IDs of their active alarms; **Clear alarms** |
| Diagnostics | Alarm history, main board inputs and outputs, fan operating time per speed range, uptime and when the unit started, writes to the unit's permanent memory and its wear |
| Clock | **Clock offset**, how many seconds the unit's clock is ahead of Home Assistant's (behind when negative); **Set clock** sets it to Home Assistant's time; automatic daylight saving time, 12- or 24-hour clock and the unit's country |
| Unit setup | Installer settings for everything else the SAVE Connect 2 web interface changes, so the unit can be run over Modbus alone: airflow and temperature units; heater, cooler and heat exchanger type; extra controller mode; bypass location; actuator signals, including the change-over coil's; SATC split; the analog setpoint output's signal, range and source; pressure sensor ranges, alarm limits and fan K-factors; pressure card types and readings; built-in humidity and extract air sensors; analog, universal and digital input functions and contacts; analog, digital and TRIAC output functions; PI tuning of the humidity, CO₂, fan, temperature, cascade, moisture transfer and extra controller loops; Modbus address, baud rate, parity and termination; startup wizard |
| Manual outputs | Installer settings that force analog outputs 1–5 (0–10 V), digital outputs 1–4, the TRIAC output and the supply and extract fans (0–100 %) to a value, as the web interface's I/O page does. The unit stops controlling a forced output until it is switched back |
| Sensor corrections | Installer settings that add offsets to sensor readings, with the web interface's limits: analog temperature inputs 1–7 (±10 °C), the built-in humidity (±9 %) and extract air (±9.9 °C) sensors, pressure cards (±99 Pa), and universal analog inputs 1–6 set up as a humidity (±9 %) or CO₂ sensor (±99 ppm); a universal input with another function has no correction and is shown unavailable. Like the **Unit setup** entities they read undocumented registers, and changing them needs **Allow changing settings** |

Only the most useful entities are enabled by default: the climate and fan entities, main temperatures and humidity, fan speeds, heat recovery and heater demand, heat recovery efficiency, user mode and its remaining time, filter time left, **Filter replaced**, **Alarms**, **Clear alarms** and **ECO mode**. Everything else is added disabled; enable it on the device page when you need it. Settings use input boxes rather than sliders.

### Heat recovery efficiency

The unit does not report its efficiency, so Home Assistant calculates the temperature efficiency (EN 308) from the outdoor and extract air temperatures and one more sensor:

- **Heat recovery efficiency (supply air)** uses the supply air temperature and works on every unit. The supply air sensor sits after the heater and cooler, so the value is unknown while the heater, cooler or change-over coil runs. It follows whether they actually run, not their demand: ECO mode can keep the heater off while its demand is 100 %.
- **Heat recovery efficiency (exhaust air)** uses the optional exhaust air sensor (Systemair's efficiency sensor) and is not affected by the heater. It is only added with the **Exhaust air temperature sensor** option.

Both are unknown while the extract and outdoor air temperatures are less than 3 °C apart, because small sensor offsets then dominate. Results are limited to 0–100 %.

### Data updates

The integration polls every 10 seconds. It reads only the registers of enabled entities, in as few requests as possible. The individual alarm statuses are read only while the unit reports active alarms, and slow-changing registers (alarm history and filter time left) are read on startup, on alarm or filter changes, and every five minutes. About a second after a setting is changed, it polls again, as settings change what sensors show. Changes made within that second share the poll.

Over Modbus, a request reads up to 125 registers, bridging small gaps (and falling back to adjacent reads if a unit refuses them). Over SAVE Connect 2, a request reads any registers, as many as fit in the longest URL the unit accepts, so the default entities take one request.

### Example: Feed a CO₂ sensor to the unit

The unit can use a CO₂ reading from Home Assistant for demand control. Tick **CO2 sensors** in the installed options, enable **CO2 from Home Assistant**, and add this automation, replacing `sensor.living_room_co2` with your sensor and `number.systemair_save_co2_from_home_assistant` with the enabled entity:

```yaml
alias: Ventilation CO2
triggers:
  - trigger: state
    entity_id: sensor.living_room_co2
  - trigger: time_pattern
    minutes: /5
actions:
  - action: number.set_value
    target:
      entity_id: number.systemair_save_co2_from_home_assistant
    data:
      value: "{{ states('sensor.living_room_co2') | int(0) }}"
```

The unit forgets the value when it restarts, so the automation also repeats it every five minutes.

### Example: Boost while cooking

```yaml
alias: Ventilation boost while cooking
triggers:
  - trigger: state
    entity_id: binary_sensor.stove_on
    to: "on"
actions:
  - action: climate.set_preset_mode
    target:
      entity_id: climate.systemair_save
    data:
      preset_mode: refresh
```

## Known limitations

- The device shows the model, item number, serial number and main board software and hardware versions the unit reports. Home Assistant has one firmware field, so the other running versions follow the main board's in parentheses: the control panel's HMI software, HMI STM software and resources, and over SAVE Connect 2 its own version, such as `1.24.0 (HMI 1.24.0, HMI STM 1.24.0, resources 1.12.0, SAVE Connect 1.4.0)`. Unset versions (0.0.0) are left out. Which of the panel's first two versions is the HMI software and which the HMI STM software is assumed. Over Modbus the details come from undocumented registers, so a unit or firmware without them shows **SAVE**. Modbus units are identified by their connection details, as the serial number may be unset.
- Flow readings normalize to m³/h internally and suggest the unit's configured flow unit (l/s, m³/h or cfm) from an undocumented register so changing the unit later does not break long-term statistics. Should the unit report an unknown flow unit code, flow readings report unknown and flow settings have no unit.
- **Uptime**, **Memory writes**, **Memory wear**, **Airflow unit**, **Country**, and the **Unit setup**, **Manual outputs** and **Sensor corrections** entities read undocumented registers, found on a VTR 500 with main board software 1.24.0; see [Undocumented registers](#undocumented-registers). They are disabled by default. A unit or firmware without one of them refuses the read, which makes every entity unavailable until you disable that entity again. Over Modbus their register type is assumed: settings the web interface changes are read as holding registers, readings as input registers.
- **Filter kit** offers the kits the unit describes, read once when the integration starts; a unit that describes none gets no **Filter kit** entity. It is a setting in the unit's permanent memory, so choosing a kit needs **Allow changing settings**. Choosing a kit does not restart the filter timer.
- **Filter replaced** reads the current replacement interval and writes it back to the unit on press. The unit restarts the filter timer whenever the interval is set, which is how its panel and the SAVE Connect 2 web interface confirm a filter change. To prevent an accidental repeat, it refuses within a week of the last replacement the unit recorded, or within a day when **Allow changing settings** is on. It also refuses an interval outside 3–15 months, which the unit would not accept.
- The unit's clock changes every second, so it is shown as **Clock offset**, which changes only when the clock drifts or is set. As a measurement in seconds it stays out of the logbook. **Set clock** sets the date and time, but not the daylight saving settings. Setting the clock does not add to **Memory writes**, so it works without **Allow changing settings** and however little the clock is off. Over Modbus it writes all six date and time registers atomically in a single FC16 request rounded to the nearest second; over SAVE Connect 2 it writes seconds as 0, then date, hour and minute, then the current seconds one second ahead to offset HTTP latency.
- The unit keeps its times, such as **Filter replaced**, **Started** and its clock, in local time without a time zone, so Home Assistant reads and sets them in its own time zone. Systemair's register list describes the register behind **Started** as the time since power up, but the unit reports the time it started. **Uptime** counts the seconds since it started; it differs from **Started** once the clock was set after the start.
- Systemair's register list swaps the names of the free cooling outdoor limits. As the unit's own names and values show, register 4103 is the high limit and 4104 the low limit.
- Systemair's register list puts the configurable input off delays at registers 1186–1188, but the web interface sets them at 1188–1190, which the integration follows.
- Changing the unit's Modbus address, baud rate or parity cuts Home Assistant off until the connection is reconfigured to match. Changing the heat exchanger type or extra controller mode, or adding hardware, does not change which entities are added: reconfigure the entry to match.
- The web interface limits the pressure levels to the pressure sensor's range and the flow levels to the flow the K-factor gives at 500 Pa. The integration allows 0–2500 Pa and the flow of the highest K-factor, 1000, in the airflow unit, so the unit may refuse a value it does not accept.

## Troubleshooting

- **The unit did not answer**: check the address. For Modbus, check the Modbus address, baud rate and parity on the unit under **Service → Communication → Modbus**, and that the RS-485 wiring is A to A and B to B. For SAVE Connect 2, open `http://<address>/` in a browser.
- **The Modbus device is already in use**: another integration uses the same gateway or serial port with different settings. Use the same settings in both.
- **Entities are unavailable**: the unit stopped answering. SAVE Connect 2 retries when it reports a lost main board; check the module's connection cable to the unit.
- **Changing a setting is refused**: enable **Allow changing settings** in the device options. Switching between auto and manual mode counts as changing a setting.
- **Reporting an issue**: choose **Download diagnostics** from the entry's menu. The report includes the integration settings without the host or serial device, the unit's model and versions (with the serial number redacted), and the latest register values.

## Development

The registers are described in [`registers.yaml`](custom_components/systemair_save/registers.yaml), numbered as in Systemair's Modbus register list. Each entry names its platform, scaling, unit, default visibility, and the optional hardware or heat exchanger it needs. Entity names and option labels are in [`translations/en.json`](custom_components/systemair_save/translations/en.json), icons in [`icons.json`](custom_components/systemair_save/icons.json).

SAVE Connect 2 reads and writes registers with `GET /mread?{"<address>":1,...}` and `GET /mwrite?{"<address>":<value>}`, where the address is the register number minus one. The integration uses the same register catalog and field decoding over both Modbus and SAVE Connect 2.

The JSON is sent unencoded, which the unit accepts. The path and query may be at most 1009 characters, enough for 100 five-digit addresses; a longer request is refused with `414 URI is too long`. Should a unit refuse a shorter one, the integration splits it and keeps to the shorter length.

Run the checks and tests with Python 3.14:

```sh
python -m pip install -r tests/requirements.txt
ruff check custom_components tests
ruff format --check custom_components tests
python -m mypy --strict --explicit-package-bases custom_components/systemair_save tests
python -m coverage run --branch --source=custom_components/systemair_save -m pytest tests
python -m coverage report --show-missing
```

### Undocumented registers

The device details come from undocumented input registers, which SAVE Connect 2 also shows at `GET /unit_version`, except the panel versions, which it shows only on its software update page. Addresses are 0-based:

| Address | Content |
| --- | --- |
| 8020–8059 | Model, such as `SAVE VTR 500`, one ASCII character per register |
| 8060–8079 | Item number, `-` when unset |
| 8900–8949 | Serial number |
| 20000–20002 | Main board software version: major, minor, build |
| 20006–20008 | Control panel HMI software version, assumed |
| 20009–20011 | Control panel HMI STM software version, assumed |
| 20012–20014 | Control panel HMI resources version, the only one of the three that differs on the unit found |
| 22000 | Main board hardware version |

More undocumented registers are read by entities. They are marked in [`registers.yaml`](custom_components/systemair_save/registers.yaml), which gives their register numbers (the address plus one). **Uptime** reads the seconds since the unit started at address 30064–30065. **Airflow unit**, **Country**, and the **Unit setup**, **Manual outputs** and **Sensor corrections** entities read and change the registers the SAVE Connect 2 web interface (`/`, `/scripts.js`, `/IO.js`) shows and changes, named after its labels and the register names in its scripts, with its limits and scaling.

**Memory writes** reads address 30050–30051, which the web interface does not show. It rose by one each time a setting was changed and stayed put otherwise, so it likely counts the writes to the unit's permanent memory; 30051 reads 0 and is assumed to be the high word of a 32-bit counter, like the uptime. Setting the clock does not raise it. Whether writing a setting's current value counts too is unknown. **Memory wear** gives the count as a share of the 200 000 writes the memory is rated for, 0.0005 % a write. No register or pair of registers holds 200 000, so the rating is fixed in the integration.

**Filter kit** reads the selected kit at address 7007, which changes when a kit is chosen on the unit's panel. The kits are described in input registers at 7000 + 100 × the kit number: a flag that the slot holds a kit (+0), then as text the item number (+10), the name (+20), the supply air filter class (+50) and the extract air filter class (+70). A VTR 500 offers kit 1 (`25315`, `BF VTR 500 STD kit`), 4 (`317698`, `BF VTR 500 OPT kit 2`) and 5 (`317697`, `BF VTR 500 OPT kit 1`); slots 2 and 3 are empty.

The unit answers on thousands more undocumented registers. These were found on a VTR 500 with main board software 1.24.0 by reading every register through SAVE Connect 2. They are not used, because their meaning is guessed from the values. Addresses are 0-based:

| Address | Likely content |
| --- | --- |
| 6010–6011, 2224–2225 | The clock as a 32-bit SAVE timestamp, low word first; the second copy a few seconds behind |
| 30040–30041 | Fast running counter, 32-bit |
| 49950 | Counter that goes up by one every 2 minutes; it did not move with setting changes. Perhaps a timer, or a periodic save to permanent memory, which would wear it faster than changing settings |
| 1502 | Counter that counts seconds |
| 20003–20005 | An empty version triplet (0.0.0) |
| 20015–20020, 21054–21055 | Running counters that change on every read; each block repeats one value |
| 22001–22006 | Probably the controller chip's 96-bit unique ID |
| 22007–22008 | Constant values (29 and 36) next to the hardware version, not interpreted |
| 1300–1349 | Fan speeds in % per level and user mode, supply and extract in pairs |
| 1571–1579 | Fan speed range limits of the operating time log (20, 40, 60, 80, 100) |
| 2051–2079 | Temperature limits in 0.1 °C |
| 4004–4096 | Six repeating blocks, probably limits or delays per sensor |
| 5100–5113 | On and off flags |
| 12040–12046, 30003–30009 | Raw sensor readings |
| 52010–56105 | 4096 bytes without visible structure, possibly encrypted or flash data |

Other non-zero clusters around 1010–1028 are not interpreted.

Registers 21056–21076 hold the versions of the firmware files stored for updates, as major, minor, build, in the order SAVE Connect 2's `GET /file_ver` lists them. Only the HMI resources differ in version, and they are third in both, so the order is assumed to match. These are the stored files, which need not be the running versions:

| Address | `GET /file_ver` | Stored file |
| --- | --- | --- |
| 21056–21058 | `MB_file ver` | `Bifrost_release_Mainboard` |
| 21059–21061 | `HMI_file ver` | `Bifrost_release_HMI_software` |
| 21062–21064 | `HMI_resources_file ver` | `Bifrost_release_HMI_resources` |
| 21066–21068 | `MB_l486 ver` | `Bifrost_release_MB_L486` |
| 21071–21073 | `HMI_STM ver` | `Bifrost_release_HMI_STM_software` |
| 21074–21076 | `MB_G487 ver` | `Bifrost_release_MB_G473` |

Between the entries, 21065 and 21069 read 0 and 21070 a constant 280, perhaps further fields of an entry.

SAVE Connect 2's software update page (`GET /file_ver`) shows the same files stored in the main board (`MB_flash`), in each control panel (`HMIs`) and in itself (`IAM_flash`), in the columns MB1 (`MB_file ver`), MB2 (`MB_l486 ver`), MB3 (`MB_G487 ver`), HMI (`HMI_file ver`), HMI2 (`HMI_STM ver`) and RES (`HMI_resources_file ver`). Only the main board's row has registers.

The web interface uses a few more registers that are not used, because their exact meaning, unit or presence on other units is uncertain. Addresses are 0-based:

| Address | Content |
| --- | --- |
| 12705–12706, 12805–12806 | Supply and extract flow factor and signed exponent; the web interface computes K = 12705 / 100 × 500^(12706 / 1000) and the highest flow as K × √500 Pa in m³/h |
| 17003 | Modbus stop bits; the values are not named |
| 13300–13303 | Digital outputs after mapping, like the documented digital outputs |
| 15500, 15521, 15563 | Alarm blocks of manual output mode (type C), manual fan stop (type C) and rotor motor feedback (type B), laid out like the documented ones (status at the next address). Reading a missing one on older firmware would fail every poll while alarms are active, so they are not named on the alarm entities |
