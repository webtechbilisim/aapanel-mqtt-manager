#!/bin/bash
# Installs EMQX 5 from the official EMQX package repository.
# Started in the background by the plugin (Broker tab); output goes to
# /www/server/mqtt_manager/logs/emqx_install.log
PATH=/bin:/sbin:/usr/bin:/usr/sbin:/usr/local/bin:/usr/local/sbin
export PATH
data_path=/www/server/mqtt_manager

set -e
echo "[$(date '+%F %T')] Installing EMQX..."

mem_mb=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
echo "Memory: ${mem_mb} MB"
if [ "$mem_mb" -lt 900 ]; then
    echo "WARNING: EMQX needs at least 1 GB RAM; it may not start on this server."
fi

if command -v apt-get >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -y
    apt-get install -y curl ca-certificates
    curl -fsSL https://assets.emqx.com/scripts/install-emqx-deb.sh | bash
    apt-get install -y emqx
elif command -v dnf >/dev/null 2>&1 || command -v yum >/dev/null 2>&1; then
    pm=$(command -v dnf || command -v yum)
    $pm install -y curl
    curl -fsSL https://assets.emqx.com/scripts/install-emqx-rpm.sh | bash
    $pm install -y emqx
else
    echo "Unsupported package manager."
    exit 1
fi

# do not start yet: the plugin writes emqx.conf and starts it when you switch
systemctl stop emqx >/dev/null 2>&1 || true
systemctl disable emqx >/dev/null 2>&1 || true
touch $data_path/.emqx_installed_by_plugin

echo "[$(date '+%F %T')] EMQX installed: $(emqx ctl status 2>/dev/null | head -n1 || echo ok)"
echo "DONE. Go to the Broker tab and click 'Switch to EMQX'."
