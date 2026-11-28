# Third-party libraries

These files are bundled unmodified so the plugin UI works without loading code from a CDN.

| File | Library | Version | License | Source |
|---|---|---|---|---|
| `qrcode.min.js` | [qrcodejs](https://github.com/davidshimjs/qrcodejs) by Shim Sangmin | 1.0.0 | MIT | https://cdnjs.cloudflare.com/ajax/libs/qrcodejs/1.0.0/qrcode.min.js |
| `mqtt.min.js` | [MQTT.js](https://github.com/mqttjs/MQTT.js) | 5.10.1 | MIT | https://unpkg.com/mqtt@5.10.1/dist/mqtt.min.js |

SHA-256:

```
c541ef06327885a8415bca8df6071e14189b4855336def4f36db54bde8484f36  qrcode.min.js
b088a7f9045df4e478dbc378f41125066e43d9c602755ee4c5cda0f3e9380ba0  mqtt.min.js
```

To update, download the new versions from the same sources, replace the files, update this table and the hashes, and check the QR code and the direct live viewer in `tools/ui-preview/`.
