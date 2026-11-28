# Testing the plugin on a real aaPanel server

aaPanel's internal APIs differ between versions, so every real-world test helps. This page takes about 20 minutes. Use a **throwaway VPS** if you can: the plugin edits Nginx and broker configuration.

When you are done, please [open a compatibility report](https://github.com/webtechbilisim/aapanel-mqtt-manager/issues/new?template=compatibility_report.yml), even if everything worked.

## 1. Prepare

- A VPS with aaPanel 7 or 8 (Ubuntu 22.04/24.04, Debian 12 or AlmaLinux/Rocky 9; x86_64 or arm64), 1 GB RAM (2 GB if you also test EMQX)
- Plugin 0.2.2 or newer (0.2.0 and 0.2.1 are broken on Mosquitto, see the CHANGELOG)
- Nginx and MySQL installed from the App Store
- A site with a Let's Encrypt certificate, e.g. `iot.example.com`
- TCP 8883 allowed in your cloud firewall

## 2. Install

Download `mqtt_manager.zip` from the [latest release](https://github.com/webtechbilisim/aapanel-mqtt-manager/releases/latest) and import it under **App Store → Import plugin**.

## 3. Enable the features you want to test

In the plugin:

1. **TLS & WSS** → enable `mqtts://` with your site's certificate, then enable `wss://` on the same site.
2. **Database** → **Create on panel MySQL**.
3. **Settings** tab (called *Alerts & settings* before 0.2.3) → tick a panel notification channel (or fill in a Telegram bot), **Send test alert**.

## 4. Run the self-test

SSH into the server and run:

```bash
/www/server/panel/pyenv/bin/python /www/server/panel/plugin/mqtt_manager/selftest.py
```

It creates a temporary device and rule, then checks:

| Check | What it proves |
|---|---|
| services, monitor connected | broker and monitor are running and talking to each other |
| wrong password rejected / device login | authentication works |
| publish/subscribe own topic | the device ACL allows its own area |
| ACL blocks foreign topics | the device cannot write outside its area |
| monitor sees device online / offline | connection tracking (Mosquitto log or EMQX events) |
| rule engine (republish) | rules are loaded and executed |
| TLS certificate, mqtts:// login | the panel certificate is served on 8883 and accepted |
| wss:// handshake | the Nginx proxy reaches the broker's WebSocket listener |
| MySQL connection | rule storage is reachable |
| alert channels | which channels are configured (`--send-alert` actually sends one) |

Everything it created is removed at the end (`--keep` leaves it in place for debugging). The last part of the output is a Markdown table: **paste it into the compatibility report**.

## 5. Manual checks

The self-test runs on the server itself. These need a real client or the panel UI:

- [ ] **External device:** add a device and connect from another machine or an ESP32 (see the [ESP32 guide](esp32-setup-guide.md), Turkish: [esp32-kurulum-rehberi.md](esp32-kurulum-rehberi.md)):
  ```bash
  mosquitto_pub -h iot.example.com -p 8883 --capath /etc/ssl/certs -i DEVICE -u DEVICE -P 'PASSWORD' -t devices/DEVICE/test -m hello
  ```
- [ ] **Live topics:** the message appears in the tree; publishing from the panel reaches the device. Try the **Direct (MQTT.js / WSS)** mode too.
- [ ] **QR code** is shown in the credentials window.
- [ ] **Offline alert:** disconnect a device and wait for the configured minutes; a notification and a "back online" message arrive.
- [ ] **MySQL rule:** create a rule with a MySQL action; the table appears in phpMyAdmin with rows.
- [ ] **Webhook rule:** point a rule at a small PHP script on the same server and check the `X-MQTT-Signature` header.
- [ ] **Panel firewall:** port 8883 appears in aaPanel's Security page after enabling TLS.
- [ ] **EMQX (optional, 2 GB RAM):** Broker tab → Install EMQX → Switch to EMQX, run the self-test again, switch back.
- [ ] **Uninstall / reinstall:** devices are still there after reinstalling.

## 6. Report

[Open a compatibility report](https://github.com/webtechbilisim/aapanel-mqtt-manager/issues/new?template=compatibility_report.yml) with the self-test table and your manual results. If something failed, add the broker and monitor logs from the plugin's **Logs** tab (remove passwords and addresses).

Thank you!
