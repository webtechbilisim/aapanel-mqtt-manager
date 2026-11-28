# aaPanel MQTT Manager (MVP v0.1.0)

An aaPanel plugin built on Mosquitto. It connects the MQTT broker to the parts aaPanel already manages: domains, SSL, Nginx and notification channels.

## What the MVP includes

| Feature | How it works |
|---|---|
| Mosquitto setup | `install.sh` installs it via apt/dnf/yum; the plugin generates `mosquitto.conf` (the original is backed up) |
| Device management | Add / edit / disable / delete devices, reset passwords. Per-device ACL, last seen time, IP |
| Onboarding info | The password is shown once (only the hash is stored). QR code + JSON + a `mosquitto_pub` test command |
| Live topic viewer | Topic tree, recent messages (2 s polling), publish from the browser (QoS / retain) |
| TLS (`mqtts://`) | A panel site's Let's Encrypt certificate is bound to port 8883. Renewals are picked up automatically by an hourly check |
| WSS | Adds an Nginx `location = /mqtt` proxy block to the site. Rolled back if `nginx -t` fails |
| Offline alerts | Connect / disconnect events from the broker log + LWT. "Device X has been offline for N minutes" and "back online" notifications |
| Notification channels | aaPanel's own channels (`class/msg/*_msg.py`), a generic JSON webhook, a direct Telegram bot |
| Free edition limit | 10 devices (`FREE_DEVICE_LIMIT`), lifted with `edition: pro` |

Security defaults: anonymous access is off, 1883 is bound to `127.0.0.1` only, the WebSocket port (9001) is local only, and passwords are hashed in Mosquitto's format (`mosquitto_passwd -U`, or PBKDF2-SHA512 `$7$` if the tool is missing). All device-supplied content is escaped in the UI, and topic / username validation prevents line injection into the ACL file.

## File layout

```
mqtt_manager/                 → on the server: /www/server/panel/plugin/mqtt_manager/
  info.json                   plugin metadata
  install.sh                  install / uninstall (called by aaPanel)
  mqtt_manager_main.py        panel class (API methods) + CLI: init | apply | cleanup
  mqtt_core.py                pure logic: config/ACL/passwd generation, Nginx block, log parser, DB
  monitor.py                  systemd service (aapanel-mqtt-monitor): paho-mqtt, log tailing, alerts
  notifier.py                 alert delivery
  index.html                  panel UI (jQuery + layer, the panel's own components)
  icon.png
tests/                        31 unit tests (no server required)
build.py                      builds dist/mqtt_manager.zip (with LF line endings)
```

Runtime data lives in `/www/server/mqtt_manager/` (config.json, mqtt.db, passwd, acl, certs/, logs/). This folder is kept on uninstall so devices are not lost.

## Device convention

- Username = Client ID
- Default permission: `readwrite devices/<name>/#`
- Last Will: `devices/<name>/status` = `offline` (retained); publish `online` after connecting
- Every message under `devices/<name>/...` updates "last seen" (reliable, because the ACL only lets that device write there)

## Development

```powershell
python -m unittest discover -s tests
```

```powershell
python build.py
```

To try it on a server: aaPanel > App Store > Import plugin with `dist/mqtt_manager.zip`. Or copy the folder to `/www/server/panel/plugin/mqtt_manager/` and run `bash install.sh install`.

## Deliberate deviation from the original plan

**The live viewer does not connect directly from the browser with MQTT.js**; it polls through the panel instead. Reasons: it works before WSS is set up, no broker credentials are sent to the browser, the panel session already handles authorization, and there is no CDN dependency. If it falls short under heavy traffic (hundreds of msg/s), an MQTT.js mode can be added as a second option.

## To verify on a real aaPanel server

The code was tested on Windows. The following depend on the aaPanel version and have not yet been tried on a real server:

1. **Notification channels:** the signatures of `public.init_msg(name)` and the channel objects' `send_msg` / `push_data` vary between versions. `notifier.send_panel` tries several; check with "Send test alert".
2. **Firewall:** `firewalls.firewalls().AddAcceptPort` may have moved to a different module in newer aaPanel versions. If it fails, the UI tells the user to open the port manually.
3. **Nginx vhost:** the block is inserted after the `#SSL-END` line, or after the `server_name` line if that marker is missing. Check this in case aaPanel changes its vhost template.
4. **`info.json` fields** and the plugin window width (`.layui-layer-page` is set to 960px).
5. **Mosquitto 1.6** (Ubuntu 20.04): the config is written to be compatible but has not been tested.
6. `request_token`: assumes the panel's global CSRF header is added to `$.ajax` calls.

## Next phase (Pro)

Saving topics to MySQL (automatic table creation), HTTP webhooks (topic → local PHP/Node app), a rule engine, unlimited devices, EMQX support, an optional MQTT.js live viewer.

## License

[MIT](LICENSE)
