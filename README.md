# aaPanel MQTT Manager

![aaPanel MQTT Manager](docs/images/social-preview.png)

[![CI](https://github.com/webtechbilisim/aapanel-mqtt-manager/actions/workflows/ci.yml/badge.svg)](https://github.com/webtechbilisim/aapanel-mqtt-manager/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/webtechbilisim/aapanel-mqtt-manager)](https://github.com/webtechbilisim/aapanel-mqtt-manager/releases/latest)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Discussions](https://img.shields.io/github/discussions/webtechbilisim/aapanel-mqtt-manager)](https://github.com/webtechbilisim/aapanel-mqtt-manager/discussions)

An aaPanel plugin that turns a panel server into an IoT backend. It runs an MQTT broker (Mosquitto or EMQX) and connects it to the parts aaPanel already manages: domains, SSL certificates, Nginx, MySQL and notification channels.

Free and open source (MIT). No device limits, no paid tier.

| Usually done by hand | In the plugin |
|---|---|
| Get and renew a TLS certificate for the broker | The panel's Let's Encrypt certificate is bound to `mqtts://` (8883) and re-applied after each renewal |
| WebSocket setup for browsers | One click adds an Nginx `wss://your-site/mqtt` reverse proxy |
| Write usernames, passwords and ACLs per device | "Add device" generates credentials, allowed topics and a QR code with the connection details |
| Code a service that writes messages to a database | A rule stores matching topics in the panel's MySQL; tables and columns are created automatically |
| Push data to a website on the same server | A rule sends an HTTP webhook (optionally HMAC-signed) to a local PHP or Node app |
| Get notified when a device drops | "Device X has been offline for 10 minutes" through aaPanel's own channels (email, Telegram, ...), a webhook or a Telegram bot |

## Screenshots

| Devices | Rules |
|---|---|
| ![Devices](docs/images/ui/en/devices.png) | ![Rule editor](docs/images/ui/en/rule-mysql.png) |
| **Live topics** | **TLS & WSS** |
| ![Live topics](docs/images/ui/en/live-topics.png) | ![TLS and WSS](docs/images/ui/en/tls-wss.png) |

## Features

- **Brokers:** Mosquitto (default, light) or EMQX 5 (high throughput), switchable from the panel. Devices, rules and TLS/WSS settings carry over.
- **Devices:** add / edit / disable / delete, password reset, per-device topic ACL, online status, last seen, IP. Passwords are shown once and stored as PBKDF2-SHA512 hashes.
- **Live topic viewer:** topic tree, recent messages, publish from the browser. Two modes: *via panel* (works without WSS) or *direct* (MQTT.js over `wss://`).
- **Rule engine:** topic filter + conditions on JSON fields (`temperature > 30`, `data.state == open`) + actions:
  - `mysql`: store the message; extra columns can be extracted from JSON paths
  - `webhook`: HTTP POST with JSON body, retries, `X-MQTT-Signature: sha256=…` when a secret is set
  - `republish`: templated topic / payload (`alerts/{device}`, `{json.temperature}`)
  - `alert`: notification with cooldown
  - Dry-run tester in the rule editor, per-rule match / error statistics, rate limit and loop protection
- **MySQL:** one click creates a dedicated database and user on the panel's MySQL, or connect to any existing database.
- **TLS and WSS:** panel certificates, Nginx config tested with `nginx -t` and rolled back on error.
- **Offline alerts:** broker connection events + Last Will messages.

### Security defaults

Anonymous access is off. Plain MQTT (1883) is bound to `127.0.0.1` unless you explicitly open it. WebSocket and the EMQX dashboard are local only. All device-supplied content is escaped in the UI, and topic / username validation prevents injection into the ACL file. With EMQX, authentication and ACL checks go to a token-protected HTTP endpoint on `127.0.0.1`. Every plugin method requires a panel login (no `_check` bypass), and the UI loads no code from external CDNs: MQTT.js and qrcodejs are bundled under `static/js` (MIT, see [THIRD_PARTY.md](mqtt_manager/static/js/THIRD_PARTY.md)).

## Installation

1. Download `mqtt_manager.zip` from the [latest release](https://github.com/webtechbilisim/aapanel-mqtt-manager/releases/latest).
2. aaPanel → **App Store** → **Import plugin** → select the zip.
3. Open **MQTT Manager**, then **TLS & WSS** → enable `mqtts://` with one of your site certificates.
4. Allow TCP 8883 in your cloud provider's firewall / security group.

Manual install: copy the `mqtt_manager/` folder to `/www/server/panel/plugin/mqtt_manager/` and run `bash install.sh install` there.

Requirements: aaPanel 7+ with Nginx, Mosquitto 2.x (installed automatically on Debian/Ubuntu/RHEL family). EMQX needs at least 1-2 GB RAM. MySQL actions need MySQL 5.7+ / MariaDB 10.3+.

## Tested environments

aaPanel's internal APIs change between versions, so this table is filled from real-world reports. **Running the plugin? Please [send a compatibility report](https://github.com/webtechbilisim/aapanel-mqtt-manager/issues/new?template=compatibility_report.yml)**, even if everything works.

The built-in self-test checks the whole setup in about a minute and prints a table ready to paste into the report (details in [docs/testing.md](docs/testing.md)):

```bash
/www/server/panel/pyenv/bin/python /www/server/panel/plugin/mqtt_manager/selftest.py
```

| Plugin | aaPanel | OS | Broker | Result | Report |
|---|---|---|---|---|---|
| 0.2.2 | 8.0.8 | Ubuntu 24.04 (arm64), MariaDB 10.11 | Mosquitto 2.0.18 | ✅ all features except EMQX | [#8](https://github.com/webtechbilisim/aapanel-mqtt-manager/issues/8) |
| 0.2.0–0.2.1 | any | any | Mosquitto | ❌ passwords rejected, fixed in 0.2.2 | [#7](https://github.com/webtechbilisim/aapanel-mqtt-manager/pull/7) |

Legend: ✅ works · ⚠️ works with issues (see report) · ❌ broken

## Device convention

- Username = Client ID
- Default permission: `readwrite devices/<name>/#`
- Last Will: `devices/<name>/status` = `offline` (retained); publish `online` after connecting
- Every message under `devices/<name>/...` updates "last seen" (reliable, because the ACL only lets that device write there)

Step-by-step ESP32 guide: [English](docs/esp32-setup-guide.md) · [Türkçe](docs/esp32-kurulum-rehberi.md).

## How it works

```
mqtt_manager/                 → on the server: /www/server/panel/plugin/mqtt_manager/
  info.json                   plugin metadata
  install.sh                  install / uninstall (called by aaPanel)
  emqx_install.sh             installs EMQX from the official repository (Broker tab)
  mqtt_manager_main.py        panel class (API methods) + CLI: init | apply | cleanup
  mqtt_core.py                config/ACL/passwd generation, topic matching, log & event parsing, DB
  rules.py                    rule engine: conditions, templates, MySQL writer, webhooks
  emqx.py                     EMQX config + HTTP auth/ACL endpoint
  monitor.py                  systemd service (aapanel-mqtt-monitor)
  notifier.py                 alert delivery
  index.html                  panel UI
tests/                        unit tests (no server required)
build.py                      builds dist/mqtt_manager.zip
```

The **monitor service** (`aapanel-mqtt-monitor`) subscribes to all topics as an internal user: it feeds the live viewer, runs rules, tracks device status (Mosquitto log or EMQX `$SYS` client events), sends alerts and watches certificate renewals. With EMQX it also serves the auth endpoint, so **devices cannot log in while the monitor is stopped** (systemd restarts it automatically).

Runtime data lives in `/www/server/mqtt_manager/` (config.json, mqtt.db, passwd, acl, certs/, logs/). It is kept on uninstall so devices are not lost.

## Development

```powershell
python -m unittest discover -s tests
```

```powershell
python build.py
```

## Known limitations / to verify on your panel version

The plugin is unit tested but aaPanel's internal APIs change between versions. Items 1–4 are verified on aaPanel 8.0.8 (see [#8](https://github.com/webtechbilisim/aapanel-mqtt-manager/issues/8)). Please open an issue if one of these fails on your server:

1. **Panel notification channels:** `public.init_msg` and the channel objects' `send_msg` / `push_data` signatures vary; check with "Send test alert".
2. **Firewall:** `firewalls.firewalls().AddAcceptPort`; if it fails the UI asks you to open the port manually.
3. **Nginx vhost:** the WSS block is inserted after `#SSL-END`, or after `server_name` if that marker is missing.
4. **Panel database list:** the database created for rules is registered in the panel's Databases page on a best-effort basis.
5. **EMQX:** tested against the documented EMQX 5 config format; settings in `emqx.conf` override dashboard changes. Permission changes apply within one minute (EMQX authorization cache).

## Community

- **Questions and ideas:** [GitHub Discussions](https://github.com/webtechbilisim/aapanel-mqtt-manager/discussions)
- **Bugs and compatibility reports:** [Issues](https://github.com/webtechbilisim/aapanel-mqtt-manager/issues/new/choose)
- **Contributing:** see [CONTRIBUTING.md](CONTRIBUTING.md). Good places to start: [`good first issue`](https://github.com/webtechbilisim/aapanel-mqtt-manager/labels/good%20first%20issue), [`help wanted`](https://github.com/webtechbilisim/aapanel-mqtt-manager/labels/help%20wanted), and device guides under `docs/`.
- **Security:** please report privately, see [SECURITY.md](SECURITY.md).

Everyone participating is expected to follow the [Code of Conduct](CODE_OF_CONDUCT.md).

Maintained by [WebTech Bilişim](https://webtechbilisim.com.tr). Need help with a field installation or a custom integration? Get in touch through our website.

## License

[MIT](LICENSE)
