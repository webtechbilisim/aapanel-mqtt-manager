# Contributing to aaPanel MQTT Manager

Thanks for helping! This project is maintained by [WebTech Bilişim](https://webtechbilisim.com.tr) and the community. Contributions of every size are welcome: bug reports, compatibility reports, docs, translations, device guides and code.

The community language is **English** (issues, pull requests, code, commit messages). Guides in other languages are welcome under `docs/`.

## Ways to help

- **Report whether the plugin works on your panel.** aaPanel's internal APIs change between versions, and real-world reports are the most valuable thing you can give. Use the [compatibility report](../../issues/new?template=compatibility_report.yml) template; results go into the table in the README.
- **Report a bug** with the [bug report](../../issues/new?template=bug_report.yml) template. Include the panel version, OS, broker and the logs from the plugin's **Logs** tab.
- **Suggest a feature** with the [feature request](../../issues/new?template=feature_request.yml) template, or start a thread in [Discussions → Ideas](../../discussions/categories/ideas) first if it is a bigger change.
- **Ask a question** in [Discussions → Q&A](../../discussions/categories/q-a). Please keep issues for bugs and concrete tasks.
- **Pick up an issue** labelled [`good first issue`](../../labels/good%20first%20issue) or [`help wanted`](../../labels/help%20wanted). Comment on it first so nobody duplicates work.
- **Write a device guide** (ESP32, Raspberry Pi, Arduino, Shelly, Tasmota, Node-RED ...) under `docs/`.

## Development setup

You do not need an aaPanel server to work on most of the code: the logic is split so it can be tested anywhere.

```bash
git clone https://github.com/webtechbilisim/aapanel-mqtt-manager.git
cd aapanel-mqtt-manager
python -m unittest discover -s tests    # Python 3.7+
python build.py                         # builds dist/mqtt_manager.zip
```

The tests need no extra packages (paho-mqtt is stubbed when missing).

On a test server, `mqtt_manager/selftest.py` checks a running installation end to end (auth, ACL, monitor, rules, TLS, WSS, MySQL). See [docs/testing.md](docs/testing.md).

To try your changes on a real panel, build the zip and import it under **App Store → Import plugin**, or copy `mqtt_manager/` to `/www/server/panel/plugin/mqtt_manager/` and run `bash install.sh install`. A throwaway VPS with a fresh aaPanel is strongly recommended: the plugin edits Nginx and broker configuration.

### Previewing the UI without aaPanel

`tools/ui-preview/` runs `mqtt_manager/index.html` in a browser with a mocked API and demo data:

```bash
python -m http.server 8000
# open http://localhost:8000/tools/ui-preview/?tab=devices   (add &lang=en for English demo data)
```

After UI changes, regenerate the screenshots used in the docs with `python tools/ui-preview/screenshots.py` (needs Chrome or Edge). The GitHub cover image comes from `tools/cover/cover.html` (`python tools/cover/render.py`).

### Code map

| File | Responsibility | Imports aaPanel? |
|---|---|---|
| `mqtt_core.py` | config, validation, topic matching, broker file generation, log/event parsing, SQLite schema | no |
| `rules.py` | rule validation, conditions, templates, MySQL writer, webhooks, rule engine | no |
| `emqx.py` | EMQX config, HTTP auth/ACL decisions and endpoint | no |
| `notifier.py` | alert channels | lazily |
| `monitor.py` | background service (systemd) | no |
| `mqtt_manager_main.py` | panel API class + CLI | yes (`public`) |
| `index.html` | panel UI (jQuery + layer, provided by the panel) | – |

Keep logic in the pure modules and cover it with tests. `mqtt_manager_main.py` should stay a thin layer over them.

## Coding guidelines

- **Python 3.7 compatible**: aaPanel ships its own Python. No walrus operator, no `dict | dict`, no `match`, no `list[str]` annotations.
- **Standard library first.** The only runtime dependencies are `paho-mqtt` and `PyMySQL`. Adding one needs a good reason and an update to `install.sh`.
- **Secure by default.** New listeners bind to `127.0.0.1` unless the user opts in. Validate everything that ends up in a config file, SQL statement or shell command. Escape everything rendered in `index.html` with `mqm.esc()`; device payloads are untrusted.
- **Never break existing installs.** Config keys get defaults in `DEFAULT_CONFIG`; schema changes use `CREATE ... IF NOT EXISTS` / additive migrations.
- **Shell scripts** must pass `shellcheck -S warning` and use LF line endings (enforced by `.gitattributes`).
- **UI text** is English and short.
- Follow the existing style (PEP 8, 120 columns).

## Pull requests

1. Fork the repo and create a branch from `main` (`fix/emqx-ws-path`, `feat/influxdb-action`, ...).
2. Keep a PR focused on one change. Add or update tests for any logic change.
3. Run `python -m unittest discover -s tests` and `python build.py` before pushing.
4. Update `README.md` / `docs/` when behaviour changes, and add a line under **Unreleased** in `CHANGELOG.md`.
5. Open the PR and fill in the template. CI must be green before review.

Commit messages: short imperative subject line (`Fix WSS block insertion when #SSL-END is missing`), optional body explaining why.

By contributing you agree that your contribution is licensed under the [MIT License](LICENSE).

## Releases (maintainers)

1. Move the **Unreleased** entries in `CHANGELOG.md` under the new version.
2. Bump `VERSION` in `mqtt_manager/mqtt_manager_main.py` and `versions` in `mqtt_manager/info.json` (CI checks they match).
3. Tag and push: `git tag -a v0.3.0 -m v0.3.0 && git push origin v0.3.0`. The release workflow builds `mqtt_manager.zip` and attaches it to the GitHub release.

## Code of Conduct

This project follows our [Code of Conduct](CODE_OF_CONDUCT.md). Please read it before participating.
