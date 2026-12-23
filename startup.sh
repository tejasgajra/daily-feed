#!/bin/sh
# Turn Daily Reads on or off at login.
#   ./startup.sh --on      start at every login, and start it now
#   ./startup.sh --off     stop it now and don't start at login
#   ./startup.sh --status  show whether it is on and running
set -e
DIR=$(cd "$(dirname "$0")" && pwd)
ENTRY="$HOME/.config/autostart/daily-reads.desktop"
CMD="/usr/bin/python3 $DIR/daily.py --serve"
PORT=$(sed -n 's/^port *= *\([0-9]*\).*/\1/p' "$DIR/config.toml")

running() { pgrep -f "^$CMD\$" >/dev/null; }

case "$1" in
  --on)
    mkdir -p "$HOME/.config/autostart" "$DIR/data"
    cat > "$ENTRY" <<EOF
[Desktop Entry]
Type=Application
Name=Daily Reads
Comment=Builds the daily newspaper, serves it on port $PORT and opens it once a day
Exec=/bin/sh -c "exec $CMD >> '$DIR/data/server.log' 2>&1"
Terminal=false
X-GNOME-Autostart-enabled=true
EOF
    if running; then
      echo "On. Daily Reads starts at login, and it is already running: http://localhost:$PORT"
    else
      nohup $CMD >> "$DIR/data/server.log" 2>&1 &
      echo "On. Daily Reads starts at login, and it is running now: http://localhost:$PORT"
    fi
    ;;
  --off)
    rm -f "$ENTRY"
    if running; then pkill -f "^$CMD\$"; fi
    echo "Off. Daily Reads is stopped and won't start at login. Turn it back on with: $0 --on"
    ;;
  --status)
    [ -f "$ENTRY" ] && echo "Starts at login: yes" || echo "Starts at login: no"
    running && echo "Running now: yes, http://localhost:$PORT" || echo "Running now: no"
    ;;
  *)
    echo "Usage: $0 --on | --off | --status" >&2
    exit 1
    ;;
esac
