// Mocked plugin API with demo data, so the UI can be previewed without aaPanel.
// It intercepts $.ajax calls to /plugin?action=a&name=mqtt_manager&s=<method>.
(function () {
  var now = Math.floor(Date.now() / 1000);
  var LANG = new URLSearchParams(location.search).get('lang') === 'en' ? 'en' : 'tr';
  // Demo names per language
  var T = function (tr, en) { return LANG === 'en' ? en : tr; };
  var HOST = T('iot.ornek.com', 'iot.example.com');
  var D1 = T('esp32-salon', 'esp32-livingroom'), D2 = T('esp32-mutfak', 'esp32-kitchen'),
      D3 = T('rpi-depo', 'rpi-storage'), D4 = T('web-salon', 'web-livingroom');

  var devices = [
    { id: 1, username: D1, description: T('Salon sıcaklık sensörü', 'Living room temperature sensor'), status: 'online', enabled: 1, last_seen: now - 12,
      last_ip: '88.247.31.12', client_id: D1, alerted: 0, needs_password_reset: false,
      topics: [{ access: 'readwrite', topic: 'devices/' + D1 + '/#' }] },
    { id: 2, username: D2, description: T('Mutfak sıcaklık sensörü', 'Kitchen temperature sensor'), status: 'offline', enabled: 1, last_seen: now - 1500,
      last_ip: '88.247.31.12', client_id: D2, alerted: 1, needs_password_reset: false,
      topics: [{ access: 'readwrite', topic: 'devices/' + D2 + '/#' }] },
    { id: 3, username: D3, description: T('Depo nem ölçümü (Raspberry Pi)', 'Storage room humidity (Raspberry Pi)'), status: 'online', enabled: 1, last_seen: now - 40,
      last_ip: '176.88.140.7', client_id: D3, alerted: 0, needs_password_reset: false,
      topics: [{ access: 'readwrite', topic: 'devices/' + D3 + '/#' }, { access: 'read', topic: 'broadcast/#' }] },
    { id: 4, username: D4, description: T('Web sayfası (salt okunur)', 'Website (read-only)'), status: 'unknown', enabled: 1, last_seen: 0,
      last_ip: '', client_id: D4, alerted: 0, needs_password_reset: false,
      topics: [{ access: 'read', topic: 'devices/' + D1 + '/#' }] }
  ];

  var rules = [
    { id: 1, name: T('Telemetri kaydı', 'Store telemetry'), enabled: 1, topic: 'devices/+/telemetry', conditions: [],
      actions: [{ type: 'mysql', table: 'sensor_data', columns: [
        { name: 'temperature', path: 'temperature', type: 'number' }, { name: 'humidity', path: 'humidity', type: 'number' }] }],
      stats: { matched: 1284, errors: 0, last_match: now - 12 } },
    { id: 2, name: T('Salon çok sıcak', 'Living room too hot'), enabled: 1, topic: 'devices/+/telemetry',
      conditions: [{ path: 'temperature', op: '>', value: '30' }],
      actions: [{ type: 'alert', message: T('{device}: sıcaklık {json.temperature}°C', '{device}: temperature {json.temperature}°C'), cooldown: 900 }],
      stats: { matched: 3, errors: 0, last_match: now - 5400 } },
    { id: 3, name: T('Web sayfasına aktar', 'Push to website'), enabled: 1, topic: 'devices/' + D1 + '/telemetry', conditions: [],
      actions: [{ type: 'webhook', url: 'https://' + HOST + '/mqtt-hook.php', secret: '••••••••' }],
      stats: { matched: 642, errors: 0, last_match: now - 12 } }
  ];

  var topicRows = [
    ['devices/' + D1 + '/status', 'online', 1], ['devices/' + D1 + '/telemetry', '{"temperature":24.6,"humidity":51.2,"rssi":-61,"uptime":86400}', 0],
    ['devices/' + D1 + '/cmd', 'led_off', 0],
    ['devices/' + D2 + '/status', 'offline', 1], ['devices/' + D2 + '/telemetry', '{"temperature":27.9,"humidity":44.0,"rssi":-70,"uptime":3600}', 0],
    ['devices/' + D3 + '/status', 'online', 1], ['devices/' + D3 + '/telemetry', '{"temperature":18.2,"humidity":63.5}', 0],
    ['broadcast/ota', '{"version":"1.4.2"}', 1]
  ];

  function tree(rows) {
    var root = { children: {} };
    rows.forEach(function (r) {
      var node = root, parts = r[0].split('/');
      parts.forEach(function (p, i) {
        node = node.children[p] = node.children[p] || { name: p, children: {} };
        if (i === parts.length - 1) node.data = { topic: r[0], payload: r[1], retain: r[2], qos: 0, count: 10, updated_at: now };
      });
    });
    var fin = function (n) { return Object.keys(n.children).sort().map(function (k) { var c = n.children[k]; return { name: c.name, data: c.data, children: fin(c) }; }); };
    return fin(root);
  }

  var msgId = 100;
  var messages = [
    ['devices/' + D1 + '/telemetry', '{"temperature":24.6,"humidity":51.2,"rssi":-61,"uptime":86400}', 0, 12],
    ['devices/' + D3 + '/telemetry', '{"temperature":18.2,"humidity":63.5}', 0, 40],
    ['devices/' + D1 + '/telemetry', '{"temperature":24.5,"humidity":51.4,"rssi":-62,"uptime":86370}', 0, 42],
    ['devices/' + D1 + '/cmd', 'led_off', 0, 95],
    ['devices/' + D1 + '/telemetry', '{"temperature":24.5,"humidity":51.3,"rssi":-60,"uptime":86340}', 0, 72],
    ['devices/' + D2 + '/status', 'offline', 1, 1500]
  ].map(function (m) { return { id: msgId--, topic: m[0], payload: m[1], retain: m[2], qos: 0, binary: false, ts: now - m[3] }; });

  var settings = {
    broker: 'mosquitto', tls_enabled: true, tls_site: HOST, tls_port: 8883, plain_public: false, plain_port: 1883,
    ws_enabled: true, ws_site: HOST, ws_path: '/mqtt', ws_port: 9001, emqx_ws_port: 8083, offline_minutes: 10,
    alert_panel_channels: ['mail'], alert_webhook: '', alert_telegram_token: '', alert_telegram_chat: '',
    capture_messages: true, message_buffer: 300,
    mysql: { host: '127.0.0.1', port: 3306, user: 'mqtt_data', password: '********', database: 'mqtt_data', managed: true },
    available_panel_channels: ['mail', 'tg', 'dingding', 'feishu', 'weixin'],
    sites: [{ name: HOST, ssl: true, nginx: true }, { name: T('www.ornek.com', 'www.example.com'), ssl: true, nginx: true }, { name: T('test.ornek.com', 'test.example.com'), ssl: false, nginx: true }]
  };

  var events = [
    ['online', D1, ''], ['offline_alert', D2, '10 min'], ['offline', D2, ''],
    ['rule_saved', '', T('Web sayfasına aktar', 'Push to website')], ['device_added', D4, ''], ['online', D3, ''],
    ['device_added', D3, ''], ['rule_saved', '', T('Salon çok sıcak', 'Living room too hot')], ['rule_saved', '', T('Telemetri kaydı', 'Store telemetry')], ['device_added', D1, '']
  ].map(function (e, i) { return { ts: now - 60 - i * 1800, kind: e[0], username: e[1], detail: e[2] }; });

  window.DEMO_CREDS = {
    username: D1, password: 'k7Rm2xQp9vTzW4hYc3NfBs8d', client_id: D1, host: HOST, port: 8883, tls: true,
    url: 'mqtts://' + HOST + ':8883', ws_url: 'wss://' + HOST + '/mqtt', base_topic: 'devices/' + D1,
    status_topic: 'devices/' + D1 + '/status', lwt: { topic: 'devices/' + D1 + '/status', payload: 'offline', retain: true }
  };

  var api = {
    get_overview: function () {
      return { status: true, plugin_version: '0.2.4', broker: 'mosquitto', broker_running: true, monitor_running: true,
        version: 'mosquitto version 2.0.18', devices_total: devices.length, devices_online: 2, rules_active: rules.length,
        endpoints: ['mqtts://' + HOST + ':8883', 'wss://' + HOST + '/mqtt'], tls_enabled: true, ws_enabled: true, plain_public: false,
        stats: { sys: { 'clients/connected': '3', 'load/messages/received/1min': '7.8', uptime: '1209600 seconds' } }, events: events };
    },
    list_devices: function () { return { status: true, data: devices, offline_minutes: 10, now: now }; },
    add_device: function () { return { status: true, msg: 'Device created', data: window.DEMO_CREDS }; },
    reset_password: function () { return { status: true, msg: 'Password reset', data: window.DEMO_CREDS }; },
    get_topics: function () { return { status: true, data: tree(topicRows), total: topicRows.length, now: now }; },
    get_messages: function (d) { return { status: true, data: Number(d.after) ? [] : messages, capture: true }; },
    get_viewer_credentials: function () { return { status: false, msg: 'Preview: direct mode needs a real broker.' }; },
    list_rules: function () { return { status: true, data: rules, mysql_ready: true, now: now }; },
    test_rule: function () {
      return { status: true, data: { matched: true, reason: '', conditions: [{ ok: true, label: 'temperature > 30' }],
        actions: [{ type: 'alert', message: T('demo: sıcaklık 31.5°C', 'demo: temperature 31.5°C') }] } };
    },
    get_settings: function () { return { status: true, data: settings }; },
    get_broker_status: function () {
      return { status: true, broker: 'mosquitto', emqx_installed: false, mosquitto_installed: true, emqx_installing: false, install_log: '' };
    },
    get_logs: function (d) {
      var lines = d.log === 'monitor'
        ? ['INFO Monitor starting (broker mosquitto, data dir /www/server/mqtt_manager)', 'INFO Loaded 3 active rule(s)', 'INFO Connected to broker (mosquitto)',
           'INFO alert [MQTT] ' + D2 + ' is offline via panel:mail: sent']
        : [(now - 3600) + ': mosquitto version 2.0.18 running', (now - 600) + ": New client connected from 88.247.31.12:51234 as " + D1 + " (p2, c1, k30, u'" + D1 + "').",
           (now - 1500) + ': Client ' + D2 + ' has exceeded timeout, disconnecting.'];
      return { status: true, msg: lines.join('\n') };
    }
  };

  var realAjax = $.ajax;
  $.ajax = function (opts) {
    var m = /\/plugin\?action=a&name=mqtt_manager&s=(\w+)/.exec(opts.url || '');
    if (!m) return realAjax.apply(this, arguments);
    var fn = api[m[1]];
    var res = fn ? fn(opts.data || {}) : { status: true, msg: 'Preview: ' + m[1] + ' is not executed' };
    setTimeout(function () { opts.success && opts.success(JSON.parse(JSON.stringify(res))); }, 30);
    return { abort: function () {} };
  };

  // Dialogs that the screenshot script can open with ?modal=<name>
  window.PREVIEW_MODALS = {
    addDevice: function () { mqm.deviceForm(); $('#mqm-dname').val(D1); $('#mqm-ddesc').val(T('Salon sıcaklık sensörü', 'Living room temperature sensor')); },
    creds: function () { mqm.showCreds(window.DEMO_CREDS); },
    ruleMysql: function () { mqm.ruleForm(1); },
    ruleAlert: function () {
      mqm.ruleForm(2);
      setTimeout(function () { $('#mqm-r-ttopic').val('devices/' + D1 + '/telemetry'); $('#mqm-r-test').click(); }, 200);
    }
  };
})();
