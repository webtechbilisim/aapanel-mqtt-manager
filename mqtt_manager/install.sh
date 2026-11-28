#!/bin/bash
# aaPanel MQTT Manager - install / uninstall
# aaPanel runs: bash install.sh install | bash install.sh uninstall
PATH=/bin:/sbin:/usr/bin:/usr/sbin:/usr/local/bin:/usr/local/sbin:~/bin
export PATH

plugin_name=mqtt_manager
install_path=/www/server/panel/plugin/$plugin_name
data_path=/www/server/mqtt_manager
service_name=aapanel-mqtt-monitor
marker=$data_path/.mosquitto_installed_by_plugin

if [ -x /www/server/panel/pyenv/bin/python ]; then
    panel_python=/www/server/panel/pyenv/bin/python
    panel_pip=/www/server/panel/pyenv/bin/pip
else
    panel_python=$(command -v python3)
    panel_pip="$panel_python -m pip"
fi

progress() { echo "$1"; echo "$1" > /tmp/panelShell.pl 2>/dev/null; }

install_mosquitto() {
    if command -v mosquitto >/dev/null 2>&1; then
        echo "Mosquitto already installed: $(mosquitto -h 2>&1 | head -n1)"
        mosquitto -h 2>&1 | head -n1 | grep -q "version 1\." && { echo "Mosquitto 2.x is required (found 1.x)."; return 1; }
        return 0
    fi
    mkdir -p $data_path
    if command -v apt-get >/dev/null 2>&1; then
        export DEBIAN_FRONTEND=noninteractive
        apt-get update -y
        apt-get install -y mosquitto mosquitto-clients
    elif command -v dnf >/dev/null 2>&1; then
        dnf install -y epel-release || true
        dnf install -y mosquitto
    elif command -v yum >/dev/null 2>&1; then
        yum install -y epel-release || true
        yum install -y mosquitto
    else
        echo "Unsupported package manager. Install mosquitto manually and reinstall the plugin."
        return 1
    fi
    command -v mosquitto >/dev/null 2>&1 || return 1
    touch $marker
}

Install() {
    progress "Installing Mosquitto..."
    install_mosquitto || { echo "Mosquitto installation failed"; exit 1; }

    progress "Installing paho-mqtt and PyMySQL into the panel Python..."
    $panel_pip install -q "paho-mqtt>=1.6,<3" "PyMySQL>=1.0" || { echo "pip install failed"; exit 1; }

    progress "Preparing data directory..."
    mkdir -p $data_path/certs $data_path/logs $data_path/data
    chmod 750 $data_path
    id mosquitto >/dev/null 2>&1 && chown -R mosquitto:mosquitto $data_path/logs $data_path/data

    progress "Writing broker configuration..."
    # keep the broker the user chose before a reinstall (data survives uninstall)
    if [ "$($panel_python $install_path/mqtt_manager_main.py broker 2>/dev/null)" = "emqx" ] && command -v emqx >/dev/null 2>&1; then
        systemctl stop mosquitto >/dev/null 2>&1; systemctl disable mosquitto >/dev/null 2>&1
    fi
    $panel_python $install_path/mqtt_manager_main.py init || { echo "Broker configuration failed, see $data_path/logs/mosquitto.log"; exit 1; }
    systemctl enable "$($panel_python $install_path/mqtt_manager_main.py broker)" >/dev/null 2>&1

    progress "Installing monitor service..."
    cat > /etc/systemd/system/$service_name.service <<EOF
[Unit]
Description=aaPanel MQTT Manager monitor
After=network.target mosquitto.service emqx.service

[Service]
Type=simple
ExecStart=$panel_python $install_path/monitor.py
Restart=always
RestartSec=5
User=root

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable $service_name >/dev/null 2>&1
    systemctl restart $service_name

    echo 'Successify'
}

Uninstall() {
    systemctl stop $service_name >/dev/null 2>&1
    systemctl disable $service_name >/dev/null 2>&1
    rm -f /etc/systemd/system/$service_name.service
    systemctl daemon-reload

    # remove the Nginx WSS block and restore the original mosquitto.conf
    [ -f $install_path/mqtt_manager_main.py ] && $panel_python $install_path/mqtt_manager_main.py cleanup

    if [ -f $marker ]; then
        # we installed Mosquitto, so stop it; the package itself is left in place
        systemctl stop mosquitto >/dev/null 2>&1
        systemctl disable mosquitto >/dev/null 2>&1
    else
        systemctl restart mosquitto >/dev/null 2>&1
    fi
    if [ -f $data_path/.emqx_installed_by_plugin ]; then
        systemctl stop emqx >/dev/null 2>&1
        systemctl disable emqx >/dev/null 2>&1
    fi

    # device data is kept so a reinstall restores all devices
    echo "Device data kept in $data_path (delete it manually to remove all devices)."
    rm -rf $install_path
    echo 'Successify'
}

action=$1
if [ "${action}" == 'install' ]; then
    Install
elif [ "${action}" == 'uninstall' ]; then
    Uninstall
else
    echo "Usage: bash install.sh install|uninstall"
fi
