#!/usr/bin/env bash
set -euo pipefail

root=
if [[ $# == 2 && $1 == --root && $2 == /* && $2 != / && -d $2 ]]; then
    root=$(realpath -- "$2")
    if [[ $root == / ]]; then
        echo "Staging directory cannot resolve to /" >&2
        exit 2
    fi
elif [[ $# != 0 ]]; then
    echo "Usage: $0 [--root EXISTING_ABSOLUTE_STAGING_DIRECTORY]" >&2
    exit 2
elif [[ $EUID != 0 ]]; then
    echo "Run this installer as root (sudo)." >&2
    exit 1
fi

source_dir=$(dirname -- "$(realpath -- "${BASH_SOURCE[0]}")")
app=day-trader-daily
app_dir="$root/opt/$app"
config_dir="$root/etc/$app"
unit_dir="$root/etc/systemd/system"

if [[ -z $root ]]; then
    if [[ ! -x /usr/bin/python3 ]]; then
        echo "Install python3 before running this installer." >&2
        exit 1
    fi
    if ! id "$app" >/dev/null 2>&1; then
        useradd --system --user-group --home-dir "/var/lib/$app" \
            --shell /usr/sbin/nologin "$app"
    fi
fi

install -d -m 0755 "$app_dir/vm" "$unit_dir"
install -d -m 0700 "$config_dir"
install -m 0644 "$source_dir"/../{rsi2_bot,breakout20_bot,daily_common,ticket}.py "$app_dir"
install -m 0644 "$source_dir/run_daily.py" "$app_dir/vm"
install -m 0644 "$source_dir/$app.service" "$source_dir/$app.timer" "$unit_dir"

env_file="$config_dir/alpaca.env"
if [[ ! -e $env_file ]]; then
    install -m 0600 "$source_dir/alpaca.env.example" "$env_file"
fi
chmod 0600 "$env_file"

if [[ -z $root ]]; then
    chown root:root "$env_file"
    systemctl daemon-reload
    systemctl enable --now "$app.timer"
    echo "Installed $app. Configure $env_file before running the service."
else
    echo "Staged $app in $root (no user or systemd changes)."
fi
