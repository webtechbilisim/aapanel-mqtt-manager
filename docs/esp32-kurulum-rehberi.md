# ESP32 ile Sıcaklık Sensörünü aaPanel Sunucunuza Bağlayın: Adım Adım MQTT Rehberi

> 🇬🇧 English version: [esp32-setup-guide.md](esp32-setup-guide.md)

Bir ESP32, 10 liralık bir DHT22 sensörü ve zaten elinizde olan aaPanel sunucusuyla; verileri şifreli bağlantıyla toplayan, veritabanına kaydeden, sıcaklık yükselince Telegram'dan haber veren ve web sitenizde canlı gösteren bir IoT sistemi kuracağız.

Normalde bunun için broker kurmak, TLS sertifikası ayarlamak, kullanıcı ve ACL dosyası yazmak, mesajları veritabanına aktaran bir servis kodlamak gerekir. Bu rehberde hepsini ücretsiz ve açık kaynak **[aaPanel MQTT Manager](https://github.com/webtechbilisim/aapanel-mqtt-manager)** eklentisiyle panelden yapacağız.

**Kurulacak yapı:**

```
ESP32 + DHT22 ──mqtts://(8883, TLS)──► aaPanel sunucu (MQTT Manager)
                                         ├─ Kural 1: MySQL'e kaydet
                                         ├─ Kural 2: 30°C üstünde Telegram uyarısı
                                         ├─ Kural 3: Web sitesine webhook → canlı sayfa
                                         └─ Cihaz 10 dk çevrimdışı → uyarı
```

Süre: yaklaşık 45 dakika.

---

## 1. Gerekenler

**Donanım**
- ESP32 geliştirme kartı (ESP32 DevKit V1 / WROOM-32)
- DHT22 (AM2302) sıcaklık ve nem sensörü
- 10 kΩ direnç (modül şeklindeki DHT22'lerde zaten vardır), birkaç jumper kablo, USB kablo

**Sunucu**
- aaPanel kurulu bir VPS (Ubuntu 22.04/24.04 veya Debian 12 önerilir, 1 GB RAM yeterli)
- Nginx ve SSL sertifikası olan bir site, örneğin `iot.ornek.com` (Website → SSL → Let's Encrypt)

**Bilgisayar**
- Arduino IDE 2.x

---

## 2. Eklentiyi kurun

1. [Releases sayfasından](https://github.com/webtechbilisim/aapanel-mqtt-manager/releases/latest) `mqtt_manager.zip` dosyasını indirin.
2. aaPanel → **App Store** → **Import plugin** → zip dosyasını seçin.
3. Kurulum Mosquitto broker'ını, gerekli Python paketlerini ve arka plan izleme servisini kurar. Bittiğinde **MQTT Manager** uygulama listesinde görünür.

Eklentiyi açtığınızda **Overview** sekmesinde "Broker: Running" ve "Monitor service: Running" görmelisiniz.

![MQTT Manager genel bakış ekranı](images/ui/tr/overview.png)

> Güvenli varsayılanlar: anonim bağlantı kapalıdır, şifresiz 1883 portu yalnızca sunucunun içinden erişilebilir. Dışarıya yalnızca sizin açtığınız şifreli portlar açılır.

---

## 3. Şifreli bağlantıyı (mqtts://) açın

1. **TLS & WSS** sekmesine gidin.
2. "Certificate of site" listesinden `iot.ornek.com`'u seçin, port `8883` kalsın.
3. **Enable mqtts://** butonuna tıklayın.

Eklenti sitenizin Let's Encrypt sertifikasını broker'a bağlar. Panel sertifikayı yenilediğinde broker da yeni sertifikayı otomatik alır.

![TLS & WSS sekmesi](images/ui/tr/tls-wss.png)

Ardından bulut sağlayıcınızın panelinde (Hetzner, DigitalOcean, AWS vb.) **TCP 8883** portuna izin verin. aaPanel'in kendi güvenlik duvarında port otomatik açılmaya çalışılır, açılamazsa eklenti sizi uyarır.

Aynı sekmede **wss://** için de siteyi seçip etkinleştirebilirsiniz. Bu rehberde zorunlu değil, ama tarayıcıdan MQTT'ye bağlanmak isterseniz gerekir.

---

## 4. Cihazı ekleyin

1. **Devices** → **Add device**
2. Device name: `esp32-salon`, Description: `Salon sıcaklık sensörü`
3. Allowed topics boş kalsın. Varsayılan izin `readwrite devices/esp32-salon/#` olur; cihaz yalnızca kendi alanına yazabilir.
4. **Create**

![Cihaz ekleme penceresi](images/ui/tr/device-add.png)

Açılan pencerede sunucu adresi, port, kullanıcı adı ve **şifre** görünür. Şifre yalnızca bir kez gösterilir (sunucuda sadece hash'i saklanır), şimdi kopyalayın. "Copy as JSON" butonu tüm bilgileri tek seferde kopyalar.

![Cihaz kimlik bilgileri ve QR kod](images/ui/tr/device-creds.png)

Kullanacağımız topic'ler:

| Topic | Yön | İçerik |
|---|---|---|
| `devices/esp32-salon/telemetry` | ESP32 → sunucu | `{"temperature":24.6,"humidity":51.2,"rssi":-61,"uptime":3600}` |
| `devices/esp32-salon/status` | ESP32 → sunucu | `online` / `offline` (Last Will, retained) |
| `devices/esp32-salon/cmd` | sunucu → ESP32 | `led_on` / `led_off` |

---

## 5. Devreyi kurun

| DHT22 | ESP32 |
|---|---|
| VCC (1. bacak) | 3V3 |
| DATA (2. bacak) | GPIO 4 (10 kΩ ile 3V3'e pull-up) |
| GND (4. bacak) | GND |

Kart üzerindeki mavi LED (GPIO 2) komut testinde kullanılacak.

---

## 6. Arduino IDE'yi hazırlayın

1. **File → Preferences → Additional boards manager URLs** alanına ekleyin:
   `https://espressif.github.io/arduino-esp32/package_esp32_index.json`
2. **Boards Manager**'da "esp32" (Espressif Systems) paketini kurun. Kart olarak **ESP32 Dev Module** seçin.
3. **Library Manager**'dan şu kütüphaneleri kurun:
   - **PubSubClient** (Nick O'Leary)
   - **DHT sensor library** (Adafruit), istenirse "Adafruit Unified Sensor" ile birlikte
   - **ArduinoJson** (Benoit Blanchon, v7)

### Kök sertifika

ESP32'nin sunucunuzun gerçekten `iot.ornek.com` olduğunu doğrulaması için Let's Encrypt'in kök sertifikası gerekir. [letsencrypt.org/certs/isrgrootx1.pem](https://letsencrypt.org/certs/isrgrootx1.pem) adresindeki dosyayı açın ve içeriğini aşağıdaki koddaki `ROOT_CA` alanına yapıştırın. Bu sertifika 2035'e kadar geçerlidir; sunucu sertifikanız her yenilendiğinde ESP32'yi güncellemeniz gerekmez.

---

## 7. Kod

```cpp
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <PubSubClient.h>
#include <DHT.h>
#include <ArduinoJson.h>

// ---- Ayarlar ---------------------------------------------------------
const char* WIFI_SSID = "WIFI_ADINIZ";
const char* WIFI_PASS = "WIFI_SIFRENIZ";

const char* MQTT_HOST = "iot.ornek.com";     // eklentideki "Server"
const int   MQTT_PORT = 8883;
const char* DEVICE    = "esp32-salon";       // kullanıcı adı = client ID
const char* MQTT_PASS = "EKLENTININ_URETTIGI_SIFRE";

// https://letsencrypt.org/certs/isrgrootx1.pem içeriğini buraya yapıştırın
const char* ROOT_CA = R"PEM(
-----BEGIN CERTIFICATE-----
...
-----END CERTIFICATE-----
)PEM";

const unsigned long SEND_INTERVAL_MS = 30000;   // 30 saniyede bir ölçüm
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
  Serial.printf("Komut geldi [%s]: %s\n", topic, msg.c_str());

  if (topicCmd == topic) {
    if (msg == "led_on")  digitalWrite(LED_PIN, HIGH);
    if (msg == "led_off") digitalWrite(LED_PIN, LOW);
  }
}

void connectWiFi() {
  if (WiFi.status() == WL_CONNECTED) return;
  Serial.printf("WiFi'ye bağlanılıyor: %s", WIFI_SSID);
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  while (WiFi.status() != WL_CONNECTED) {
    delay(500);
    Serial.print(".");
  }
  Serial.printf("\nWiFi bağlı, IP: %s\n", WiFi.localIP().toString().c_str());
}

void connectMQTT() {
  while (!mqtt.connected()) {
    Serial.print("MQTT'ye bağlanılıyor... ");
    // Last Will: bağlantı koparsa broker "offline" yayınlar (retained)
    if (mqtt.connect(DEVICE, DEVICE, MQTT_PASS, topicStatus.c_str(), 1, true, "offline")) {
      Serial.println("bağlandı");
      mqtt.publish(topicStatus.c_str(), "online", true);
      mqtt.subscribe(topicCmd.c_str(), 1);
    } else {
      // 4 = hatalı kullanıcı/şifre, 5 = yetkisiz, -2 = sunucuya ulaşılamadı
      Serial.printf("hata, durum kodu %d. 5 sn sonra tekrar.\n", mqtt.state());
      delay(5000);
    }
  }
}

void sendTelemetry() {
  float t = dht.readTemperature();
  float h = dht.readHumidity();
  if (isnan(t) || isnan(h)) {
    Serial.println("DHT22 okunamadı, kabloları kontrol edin");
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
  Serial.printf("Gönderildi: %s\n", buf);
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

Kodu yükleyin ve **Serial Monitor**'ü 115200 baud ile açın. Şuna benzer bir çıktı görmelisiniz:

```
WiFi bağlı, IP: 192.168.1.42
MQTT'ye bağlanılıyor... bağlandı
Gönderildi: {"temperature":24.6,"humidity":51.2,"rssi":-61,"uptime":2}
```

---

## 8. Panelden canlı izleyin

- **Devices** sekmesinde `esp32-salon` yeşil "online" olarak görünür; son görülme zamanı ve IP adresi de yazar.

![Cihaz listesi](images/ui/tr/devices.png)
- **Live topics** sekmesinde topic ağacı `devices → esp32-salon → telemetry` olarak oluşur ve mesajlar canlı akar.
- Alttaki yayın kutusuna topic olarak `devices/esp32-salon/cmd`, payload olarak `led_on` yazıp **Publish** butonuna basın. ESP32'nin LED'i yanar.

![Canlı topic izleyici](images/ui/tr/live-topics.png)

---

## 9. Verileri MySQL'e kaydedin

1. Panelde MySQL kurulu değilse App Store'dan kurun.
2. MQTT Manager → **Database** → **Create on panel MySQL**. Eklenti `mqtt_data` adında bir veritabanı ve kullanıcı oluşturur.

![Database sekmesi](images/ui/tr/database.png)
3. **Rules** → **Add rule**:
   - Name: `Telemetri kaydı`
   - Topic filter: `devices/+/telemetry` (`+` sayesinde ileride eklediğiniz tüm cihazlar da kaydedilir)
   - Action → **MySQL**: Table `sensor_data`, Extra columns:
     ```
     temperature temperature number
     humidity humidity number
     ```
4. Kaydetmeden önce alttaki **Test** bölümünde örnek bir mesajla kuralı deneyebilirsiniz.

![MySQL kaydı kuralı](images/ui/tr/rule-mysql.png)

Tablo ve sütunlar ilk mesajda otomatik oluşur. phpMyAdmin'de verileri doğrudan sorgulayabilirsiniz:

```sql
SELECT received_at, device, temperature, humidity
FROM sensor_data
WHERE device = 'esp32-salon'
ORDER BY id DESC
LIMIT 20;
```

---

## 10. Sıcaklık ve çevrimdışı uyarıları

**Bildirim kanalı:** **Settings** sekmesinde aaPanel'in kendi bildirim kanallarından birini (e-posta, Telegram vb.) işaretleyin ya da doğrudan bir Telegram bot token'ı ve chat ID girin. **Send test alert** ile deneyin.

![Settings sekmesi: bildirim kanalları](images/ui/tr/alerts.png)

**Çevrimdışı uyarısı:** Aynı sekmede "Offline alert after" süresi varsayılan olarak 10 dakikadır. ESP32'nin fişini çekin; 10 dakika sonra "esp32-salon is offline" bildirimi gelir, geri takınca "back online" bildirimi gelir. Bunun için ek kod gerekmez; koddaki Last Will mesajı ve broker'ın bağlantı olayları yeterlidir.

**Sıcaklık uyarısı:** **Rules** → **Add rule**:
- Name: `Salon çok sıcak`
- Topic filter: `devices/+/telemetry`
- Conditions: `temperature > 30`
- Action → **Alert**: Message `{device}: sıcaklık {json.temperature}°C`, Cooldown `900` (en fazla 15 dakikada bir bildirim)

![Sıcaklık uyarısı kuralı ve test sonucu](images/ui/tr/rule-alert.png)

---

## 11. Web sitenizde canlı yayınlayın

Verileri sitenizde göstermenin en basit yolu webhook'tur: her yeni ölçüm aynı sunucudaki bir PHP dosyasına gönderilir, sayfa da bu dosyadan okur. Tarayıcıya hiçbir MQTT şifresi gitmez.

**1) Webhook alıcısı.** `iot.ornek.com` sitesinin kök dizinine `mqtt-hook.php` dosyasını oluşturun:

```php
<?php
// MQTT Manager webhook alıcısı: son ölçümü latest.json dosyasına yazar
$secret = 'BURAYA-UZUN-RASTGELE-BIR-ANAHTAR';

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

**2) Kural.** **Rules** → **Add rule**: Topic filter `devices/esp32-salon/telemetry`, Action → **Webhook**: URL `https://iot.ornek.com/mqtt-hook.php`, Secret: PHP dosyasındaki anahtarın aynısı.

**3) Sayfa.** Aynı dizine `salon.html`:

```html
<!doctype html>
<html lang="tr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Salon</title>
  <style>
    body { font-family: system-ui, sans-serif; display: grid; place-items: center; min-height: 100vh; margin: 0; background: #f5f7f6; }
    .card { background: #fff; padding: 32px 40px; border-radius: 12px; box-shadow: 0 2px 12px rgba(0,0,0,.08); text-align: center; }
    .t { font-size: 56px; font-weight: 700; } .h { font-size: 20px; color: #555; } .s { color: #999; margin-top: 12px; font-size: 13px; }
  </style>
</head>
<body>
  <div class="card">
    <div class="t" id="t">--</div>
    <div class="h" id="h">nem --</div>
    <div class="s" id="s">bekleniyor...</div>
  </div>
  <script>
    async function refresh() {
      try {
        const r = await fetch('latest.json?_=' + Date.now());
        const d = await r.json();
        document.getElementById('t').textContent = d.temperature.toFixed(1) + ' °C';
        document.getElementById('h').textContent = 'nem %' + d.humidity.toFixed(0);
        document.getElementById('s').textContent = 'son ölçüm: ' + new Date(d.time).toLocaleTimeString('tr-TR');
      } catch (e) {
        document.getElementById('s').textContent = 'veri yok';
      }
    }
    refresh();
    setInterval(refresh, 5000);
  </script>
</body>
</html>
```

`https://iot.ornek.com/salon.html` adresini açın; değerler her ölçümde güncellenir.

![Kurallar listesi](images/ui/tr/rules.png)

> Daha gelişmiş bir arayüz için: geçmiş grafikleri `sensor_data` tablosundan PHP ile okuyabilir, gerçek zamanlı güncelleme için de 3. adımda etkinleştirdiğiniz `wss://iot.ornek.com/mqtt` adresine MQTT.js ile bağlanabilirsiniz. Tarayıcıda kullanacağınız hesabı yalnızca `read` izniyle oluşturun.

---

## 12. Raspberry Pi kullanıyorsanız

Aynı cihaz kaydı ve kurallar Raspberry Pi ile de çalışır. `pip install paho-mqtt` ile kütüphaneyi kurup şu örneği kullanın (Raspberry Pi OS sistem sertifikalarını zaten içerdiği için ayrıca kök sertifika gerekmez):

```python
import json, random, ssl, time
import paho.mqtt.client as mqtt

DEVICE, PASSWORD, HOST = "rpi-depo", "EKLENTININ_URETTIGI_SIFRE", "iot.ornek.com"

client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=DEVICE)
client.username_pw_set(DEVICE, PASSWORD)
client.tls_set(cert_reqs=ssl.CERT_REQUIRED)
client.will_set(f"devices/{DEVICE}/status", "offline", qos=1, retain=True)
client.on_connect = lambda c, u, f, rc, p: c.publish(f"devices/{DEVICE}/status", "online", qos=1, retain=True)
client.connect(HOST, 8883, keepalive=30)
client.loop_start()

while True:
    temperature = round(20 + random.random() * 5, 1)   # gerçek sensör okumanızı buraya koyun
    client.publish(f"devices/{DEVICE}/telemetry", json.dumps({"temperature": temperature}))
    time.sleep(30)
```

---

## Sorun giderme

| Belirti | Neden ve çözüm |
|---|---|
| `durum kodu -2` | Sunucuya ulaşılamıyor. 8883 portu bulut güvenlik duvarında açık mı? `MQTT_HOST` doğru mu? Kök sertifika eksiksiz yapıştırıldı mı? |
| `durum kodu 4` veya `5` | Kullanıcı adı veya şifre hatalı ya da cihaz devre dışı. Devices sekmesinden **New password** ile yeni şifre üretin. |
| Bağlanıyor ama mesaj görünmüyor | Topic cihazın izinli alanında mı (`devices/esp32-salon/...`)? İzin dışı topic'lere yazılan mesajlar broker tarafından sessizce reddedilir. |
| `DHT22 okunamadı` | DATA kablosu ve pull-up direnci. Bazı modüller 5V ister; modülünüzün etiketine bakın. |
| MySQL'e yazılmıyor | Rules sekmesindeki "Last error" sütununa bakın. Database sekmesinde **test** ile bağlantıyı kontrol edin. |
| Bildirim gelmiyor | Settings → **Send test alert**. Panel kanalı ayarlı değilse doğrudan Telegram bot alanlarını kullanın. |

Panelin **Logs** sekmesinde broker ve izleme servisi logları da bulunur.

---

## Sonuç

Tek bir aaPanel sunucusunda; şifreli MQTT broker'ı, cihaz bazlı yetkilendirmeyi, veritabanı kaydını, uyarıları ve web yayınını birkaç tıklamayla kurduk. Yeni bir sensör eklemek için tek yapmanız gereken panelden yeni bir cihaz oluşturmak; kurallar `devices/+/telemetry` filtresi sayesinde onu da otomatik kapsar.

Eklenti açık kaynaklıdır: hata bildirimlerinizi, önerilerinizi ve katkılarınızı [GitHub'da](https://github.com/webtechbilisim/aapanel-mqtt-manager) bekliyoruz.
