# Connect an ESP32 Temperature Sensor to Your aaPanel Server: A Step-by-Step MQTT Guide

> 🇹🇷 Türkçe sürüm: [esp32-kurulum-rehberi.md](esp32-kurulum-rehberi.md)

With an ESP32, a cheap DHT22 sensor and the aaPanel server you already have, we will build an IoT system that collects readings over an encrypted connection, stores them in a database, alerts you when it gets too hot, and shows live values on your website.

Normally this means installing a broker, setting up TLS certificates, writing user and ACL files and coding a service that moves messages into a database. In this guide we do all of it from the panel with the free, open-source **[aaPanel MQTT Manager](https://github.com/webtechbilisim/aapanel-mqtt-manager)** plugin.

**What we will build:**

```
ESP32 + DHT22 ──mqtts:// (8883, TLS)──► aaPanel server (MQTT Manager)
                                         ├─ Rule 1: store in MySQL
                                         ├─ Rule 2: alert above 30 °C
                                         ├─ Rule 3: webhook to the website → live page
                                         └─ Device offline for 10 min → alert
```

Time: about 45 minutes.

---

## 1. What you need

**Hardware**
- An ESP32 development board (ESP32 DevKit V1 / WROOM-32)
- A DHT22 (AM2302) temperature and humidity sensor
- A 10 kΩ resistor (already on DHT22 breakout modules), a few jumper wires, a USB cable

**Server**
- A VPS with aaPanel (Ubuntu 22.04/24.04 or Debian 12 recommended; 1 GB RAM is enough)
- A site with Nginx and an SSL certificate, e.g. `iot.example.com` (Website → SSL → Let's Encrypt)

**Computer**
- Arduino IDE 2.x

---

## 2. Install the plugin

1. Download `mqtt_manager.zip` from the [releases page](https://github.com/webtechbilisim/aapanel-mqtt-manager/releases/latest).
2. aaPanel → **App Store** → **Import plugin** → select the zip.
3. The installer sets up the Mosquitto broker, the required Python packages and the background monitor service. When it finishes, **MQTT Manager** appears in your app list.

Open the plugin: the **Overview** tab should show "Broker: Running" and "Monitor service: Running".

![MQTT Manager overview](images/ui/en/overview.png)

> Secure defaults: anonymous access is off and the unencrypted port 1883 is only reachable from inside the server. Only the encrypted ports you enable are exposed.

---

## 3. Enable encrypted MQTT (mqtts://)

1. Go to the **TLS & WSS** tab.
2. Pick `iot.example.com` under "Certificate of site" and keep port `8883`.
3. Click **Enable mqtts://**.

The plugin binds your site's Let's Encrypt certificate to the broker. When the panel renews the certificate, the broker picks up the new one automatically.

![TLS & WSS tab](images/ui/en/tls-wss.png)

Then allow **TCP 8883** in your cloud provider's firewall (Hetzner, DigitalOcean, AWS ...). The plugin tries to open the port in aaPanel's own firewall and warns you if it cannot.

On the same tab you can also enable **wss://** for the site. It is not required for this guide, but you need it to connect to MQTT from a browser.

---

## 4. Add the device

1. **Devices** → **Add device**
2. Device name: `esp32-livingroom`, Description: `Living room temperature sensor`
3. Leave Allowed topics empty. The default permission is `readwrite devices/esp32-livingroom/#`: the device can only write to its own area.
4. **Create**

![Add device dialog](images/ui/en/device-add.png)

The next window shows the server address, port, username and **password**. The password is shown only once (the server stores just its hash), so copy it now. "Copy as JSON" copies everything at once.

![Device credentials and QR code](images/ui/en/device-creds.png)

The topics we will use:

| Topic | Direction | Content |
|---|---|---|
| `devices/esp32-livingroom/telemetry` | ESP32 → server | `{"temperature":24.6,"humidity":51.2,"rssi":-61,"uptime":3600}` |
| `devices/esp32-livingroom/status` | ESP32 → server | `online` / `offline` (Last Will, retained) |
| `devices/esp32-livingroom/cmd` | server → ESP32 | `led_on` / `led_off` |

---

## 5. Wire it up

| DHT22 | ESP32 |
|---|---|
| VCC (pin 1) | 3V3 |
| DATA (pin 2) | GPIO 4 (10 kΩ pull-up to 3V3) |
| GND (pin 4) | GND |

The on-board blue LED (GPIO 2) is used for the command test.

---

## 6. Prepare the Arduino IDE

1. Add this URL under **File → Preferences → Additional boards manager URLs**:
   `https://espressif.github.io/arduino-esp32/package_esp32_index.json`
2. Install the "esp32" package (Espressif Systems) in the **Boards Manager** and select **ESP32 Dev Module**.
3. Install these libraries from the **Library Manager**:
   - **PubSubClient** (Nick O'Leary)
   - **DHT sensor library** (Adafruit), with "Adafruit Unified Sensor" if asked
   - **ArduinoJson** (Benoit Blanchon, v7)

### Root certificate

To verify that it is really talking to `iot.example.com`, the ESP32 needs Let's Encrypt's root certificate. Open [letsencrypt.org/certs/isrgrootx1.pem](https://letsencrypt.org/certs/isrgrootx1.pem) and paste its content into the `ROOT_CA` field in the code below. It is valid until 2035, so you do not have to update the ESP32 every time your server certificate renews.

---

## 7. The code

```cpp
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <PubSubClient.h>
#include <DHT.h>
#include <ArduinoJson.h>

// ---- Settings --------------------------------------------------------
const char* WIFI_SSID = "YOUR_WIFI";
const char* WIFI_PASS = "YOUR_WIFI_PASSWORD";

const char* MQTT_HOST = "iot.example.com";       // "Server" in the plugin
const int   MQTT_PORT = 8883;
const char* DEVICE    = "esp32-livingroom";      // username = client ID
const char* MQTT_PASS = "PASSWORD_FROM_THE_PLUGIN";

// Paste the content of https://letsencrypt.org/certs/isrgrootx1.pem here
const char* ROOT_CA = R"PEM(
-----BEGIN CERTIFICATE-----
...
-----END CERTIFICATE-----
)PEM";

const unsigned long SEND_INTERVAL_MS = 30000;   // one reading every 30 seconds
#define DHT_PIN  4
#define LED_PIN  2
// ---------------------------------------------------------------------

DHT dht(DHT_PIN, DHT22);
WiFiClientSecure net;
PubSubClient mqtt(net);

String topicTelemetry, topicStatus, topicCmd;
unsigned long lastSend = 0;

void onMessage(char* topic, byte* payload, unsigned int length) {
  String msg;
  for (unsigned int i = 0; i < length; i++) msg += (char)payload[i];
  Serial.printf("Command [%s]: %s\n", topic, msg.c_str());

  if (topicCmd == topic) {
    if (msg == "led_on")  digitalWrite(LED_PIN, HIGH);
    if (msg == "led_off") digitalWrite(LED_PIN, LOW);
  }
}

void connectWiFi() {
  if (WiFi.status() == WL_CONNECTED) return;
  Serial.printf("Connecting to WiFi: %s", WIFI_SSID);
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
  }
  Serial.printf("\nWiFi connected, IP: %s\n", WiFi.localIP().toString().c_str());
}

void connectMQTT() {
  while (!mqtt.connected()) {
    Serial.print("Connecting to MQTT... ");
    // Last Will: if the connection drops, the broker publishes "offline" (retained)
    if (mqtt.connect(DEVICE, DEVICE, MQTT_PASS, topicStatus.c_str(), 1, true, "offline")) {
      Serial.println("connected");
      mqtt.publish(topicStatus.c_str(), "online", true);
      mqtt.subscribe(topicCmd.c_str(), 1);
    } else {
      // 4 = bad username/password, 5 = not authorised, -2 = server unreachable
      Serial.printf("failed, state %d. Retrying in 5 s.\n", mqtt.state());
      delay(5000);
    }
  }
}

void sendTelemetry() {
  float t = dht.readTemperature();
  float h = dht.readHumidity();
  if (isnan(t) || isnan(h)) {
    Serial.println("Could not read the DHT22, check the wiring");
    return;
  }

  JsonDocument doc;
  doc["temperature"] = round(t * 10) / 10.0;
  doc["humidity"]    = round(h * 10) / 10.0;
  doc["rssi"]        = WiFi.RSSI();
  doc["uptime"]      = millis() / 1000;

  char buf[160];
  size_t n = serializeJson(doc, buf);
  mqtt.publish(topicTelemetry.c_str(), (const uint8_t*)buf, n, false);
  Serial.printf("Sent: %s\n", buf);
}

void setup() {
  Serial.begin(115200);
  pinMode(LED_PIN, OUTPUT);
  dht.begin();

  topicTelemetry = String("devices/") + DEVICE + "/telemetry";
  topicStatus    = String("devices/") + DEVICE + "/status";
  topicCmd       = String("devices/") + DEVICE + "/cmd";

  connectWiFi();
  net.setCACert(ROOT_CA);
  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  mqtt.setCallback(onMessage);
  mqtt.setKeepAlive(30);
  mqtt.setBufferSize(512);
}

void loop() {
  connectWiFi();
  if (!mqtt.connected()) connectMQTT();
  mqtt.loop();

  if (millis() - lastSend >= SEND_INTERVAL_MS || lastSend == 0) {
    lastSend = millis();
    sendTelemetry();
  }
}
```

Upload the sketch and open the **Serial Monitor** at 115200 baud. You should see something like:

```
WiFi connected, IP: 192.168.1.42
Connecting to MQTT... connected
Sent: {"temperature":24.6,"humidity":51.2,"rssi":-61,"uptime":2}
```

---

## 8. Watch it live in the panel

- On the **Devices** tab, `esp32-livingroom` shows a green "online" with last-seen time and IP address.

![Device list](images/ui/en/devices.png)

- On the **Live topics** tab the topic tree builds up as `devices → esp32-livingroom → telemetry` and messages stream in.
- Type `devices/esp32-livingroom/cmd` as topic and `led_on` as payload in the publish box at the bottom and click **Publish**. The ESP32's LED turns on.

![Live topic viewer](images/ui/en/live-topics.png)

---

## 9. Store the readings in MySQL

1. Install MySQL from the App Store if it is not installed yet.
2. MQTT Manager → **Database** → **Create on panel MySQL**. The plugin creates a database and user named `mqtt_data`.

![Database tab](images/ui/en/database.png)

3. **Rules** → **Add rule**:
   - Name: `Store telemetry`
   - Topic filter: `devices/+/telemetry` (thanks to `+`, every device you add later is stored too)
   - Action → **MySQL**: Table `sensor_data`, Extra columns:
     ```
     temperature temperature number
     humidity humidity number
     ```
4. Before saving, you can try the rule with a sample message in the **Test** section at the bottom.

![MySQL storage rule](images/ui/en/rule-mysql.png)

The table and its columns are created with the first message. Query the data in phpMyAdmin:

```sql
SELECT received_at, device, temperature, humidity
FROM sensor_data
WHERE device = 'esp32-livingroom'
ORDER BY id DESC
LIMIT 20;
```

---

## 10. Temperature and offline alerts

**Notification channel:** on the **Settings** tab, tick one of aaPanel's own notification channels (email, Telegram ...) or enter a Telegram bot token and chat ID directly. Try it with **Send test alert**.

![Settings tab: notification channels](images/ui/en/alerts.png)

**Offline alert:** "Offline alert after" on the same tab defaults to 10 minutes. Unplug the ESP32: after 10 minutes you receive "esp32-livingroom is offline", and "back online" once it reconnects. No extra code is needed; the Last Will in the sketch and the broker's connection events are enough.

**Temperature alert:** **Rules** → **Add rule**:
- Name: `Living room too hot`
- Topic filter: `devices/+/telemetry`
- Conditions: `temperature > 30`
- Action → **Alert**: Message `{device}: temperature {json.temperature}°C`, Cooldown `900` (at most one notification every 15 minutes)

![Temperature alert rule and test result](images/ui/en/rule-alert.png)

---

## 11. Show it live on your website

The simplest way to show the data on your site is a webhook: every new reading is sent to a PHP file on the same server, and the page reads from that file. No MQTT password ever reaches the browser.

**1) Webhook receiver.** Create `mqtt-hook.php` in the root of the `iot.example.com` site:

```php
<?php
// MQTT Manager webhook receiver: writes the latest reading to latest.json
$secret = 'PUT-A-LONG-RANDOM-KEY-HERE';

$body = file_get_contents('php://input');
$sig  = $_SERVER['HTTP_X_MQTT_SIGNATURE'] ?? '';
if (!hash_equals('sha256=' . hash_hmac('sha256', $body, $secret), $sig)) {
    http_response_code(403);
    exit('invalid signature');
}

$msg = json_decode($body, true);
if (!is_array($msg['json'] ?? null)) {
    http_response_code(400);
    exit('no json payload');
}

$data = $msg['json'];
$data['device'] = $msg['device'];
$data['time']   = date('c', (int)$msg['ts']);
file_put_contents(__DIR__ . '/latest.json', json_encode($data), LOCK_EX);
http_response_code(204);
```

**2) Rule.** **Rules** → **Add rule**: Topic filter `devices/esp32-livingroom/telemetry`, Action → **Webhook**: URL `https://iot.example.com/mqtt-hook.php`, Secret: the same key as in the PHP file.

**3) Page.** `livingroom.html` in the same folder:

```html
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Living room</title>
  <style>
    body { font-family: system-ui, sans-serif; display: grid; place-items: center; min-height: 100vh; margin: 0; background: #f5f7f6; }
    .card { background: #fff; padding: 32px 40px; border-radius: 12px; box-shadow: 0 2px 12px rgba(0,0,0,.08); text-align: center; }
    .t { font-size: 56px; font-weight: 700; } .h { font-size: 20px; color: #555; } .s { color: #999; margin-top: 12px; font-size: 13px; }
  </style>
</head>
<body>
  <div class="card">
    <div class="t" id="t">--</div>
    <div class="h" id="h">humidity --</div>
    <div class="s" id="s">waiting...</div>
  </div>
  <script>
    async function refresh() {
      try {
        const r = await fetch('latest.json?_=' + Date.now());
        const d = await r.json();
        document.getElementById('t').textContent = d.temperature.toFixed(1) + ' °C';
        document.getElementById('h').textContent = 'humidity ' + d.humidity.toFixed(0) + '%';
        document.getElementById('s').textContent = 'last reading: ' + new Date(d.time).toLocaleTimeString();
      } catch (e) {
        document.getElementById('s').textContent = 'no data';
      }
    }
    refresh();
    setInterval(refresh, 5000);
  </script>
</body>
</html>
```

Open `https://iot.example.com/livingroom.html`: the values update with every reading.

![Rules list](images/ui/en/rules.png)

> For a richer interface: read the history for charts from the `sensor_data` table with PHP, and for real-time updates connect with MQTT.js to `wss://iot.example.com/mqtt`, which you enabled in step 3. Create the account used in the browser with `read` permission only.

---

## 12. Using a Raspberry Pi instead

The same device setup and rules work with a Raspberry Pi. Install the library with `pip install paho-mqtt` and use this example (Raspberry Pi OS already ships the system root certificates, so no extra certificate is needed):

```python
import json, random, ssl, time
import paho.mqtt.client as mqtt

DEVICE, PASSWORD, HOST = "rpi-storage", "PASSWORD_FROM_THE_PLUGIN", "iot.example.com"

client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=DEVICE)
client.username_pw_set(DEVICE, PASSWORD)
client.tls_set(cert_reqs=ssl.CERT_REQUIRED)
client.will_set(f"devices/{DEVICE}/status", "offline", qos=1, retain=True)
client.on_connect = lambda c, u, f, rc, p: c.publish(f"devices/{DEVICE}/status", "online", qos=1, retain=True)
client.connect(HOST, 8883, keepalive=30)
client.loop_start()

while True:
    temperature = round(20 + random.random() * 5, 1)   # replace with your real sensor reading
    client.publish(f"devices/{DEVICE}/telemetry", json.dumps({"temperature": temperature}))
    time.sleep(30)
```

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `state -2` | The server is unreachable. Is port 8883 open in the cloud firewall? Is `MQTT_HOST` correct? Was the root certificate pasted completely? |
| `state 4` or `5` | Wrong username or password, or the device is disabled. Generate a new one with **New password** on the Devices tab. |
| Connects but no messages appear | Is the topic inside the device's allowed area (`devices/esp32-livingroom/...`)? Messages to other topics are silently dropped by the broker. |
| `Could not read the DHT22` | Check the DATA wire and the pull-up resistor. Some modules need 5 V; check your module's label. |
| Nothing is written to MySQL | See the "Last error" column on the Rules tab, and use **test** on the Database tab to check the connection. |
| No notifications | Settings → **Send test alert**. If no panel channel is configured, use the Telegram bot fields directly. |

The plugin's **Logs** tab also shows the broker and monitor logs.

---

## Wrapping up

On a single aaPanel server we set up an encrypted MQTT broker, per-device permissions, database storage, alerts and a live web page with a few clicks. To add another sensor, just create a new device in the panel; the rules cover it automatically thanks to the `devices/+/telemetry` filter.

The plugin is open source: bug reports, ideas and contributions are welcome on [GitHub](https://github.com/webtechbilisim/aapanel-mqtt-manager). If it works on your panel, please [send a compatibility report](https://github.com/webtechbilisim/aapanel-mqtt-manager/issues/new?template=compatibility_report.yml).
