# Security Policy

This plugin runs as root on internet-facing servers and manages broker credentials, TLS certificates and Nginx configuration. We take security reports seriously.

## Supported versions

| Version | Supported |
|---|---|
| latest release | ✅ |
| older releases | ❌ (please upgrade) |

## Reporting a vulnerability

**Please do not open a public issue for security problems.**

Report privately through GitHub: **[Security → Report a vulnerability](https://github.com/webtechbilisim/aapanel-mqtt-manager/security/advisories/new)**.

Please include:
- the plugin version, aaPanel version, OS and broker (Mosquitto / EMQX)
- a description of the issue and its impact
- steps to reproduce or a proof of concept
- any suggested fix

What to expect:
- acknowledgement within **3 working days**
- an initial assessment within **7 days**
- a fix and a coordinated disclosure date agreed with you; credit in the release notes if you wish

## Scope

In scope: everything in this repository, for example authentication / ACL bypass, injection into generated config files or SQL, XSS in the panel UI, credential leaks, privilege escalation through the plugin's files or services.

Out of scope: vulnerabilities in aaPanel itself, Mosquitto, EMQX or MySQL (report those upstream), and setups where the user explicitly enabled unencrypted public access (port 1883).

## Hardening tips for users

- Keep `mqtts://` (8883) and `wss://` as the only public endpoints; leave plain 1883 local.
- Give each device only the topics it needs.
- Use a webhook secret for every webhook rule and verify the `X-MQTT-Signature` header.
- Keep aaPanel, the OS and the plugin up to date.
