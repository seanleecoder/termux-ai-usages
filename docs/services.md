# Running in the background on Termux

[Back to the README](../README.md)

`ai-usages run` stops when its terminal closes. This page covers a supervised
service that keeps it running and restarts it after an exit, and starting at boot.

## Supervise with Termux services

Install `termux-services` (`pkg install termux-services`, then restart Termux) and
run the notifier under its supervisor. The service records its PID at startup, its exit
status, and foreground errors in `$PREFIX/var/log/sv/ai-usages/current`.

In a Termux shell with the service supervisor running, prepare a disabled
service. Adjust the checkout path, the absolute state path, and the CLI paths
in `run` to match your setup. Add any custom provider config paths and poll
options there too. The Claude and agy status lines read
`AI_USAGES_STATE` from their own environment, so if you change the state path,
set the same absolute path there too (see [Configuration](../README.md#configuration)).

```sh
(
    set -eu
    umask 077
    service="$PREFIX/var/service/ai-usages"
    if [ -e "$service" ] || [ -L "$service" ]; then
        printf 'Service already exists at %s\n' "$service" >&2
        exit 1
    fi
    mkdir -p "$PREFIX/var/service"
    stage=$(mktemp -d "$PREFIX/var/ai-usages.XXXXXX")
    mkdir "$stage/log"
    touch "$stage/down"

    cat > "$stage/run" <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
exec 2>&1
umask 077
export PATH="$HOME/.local/bin:$HOME/.npm-global/bin:$HOME/.bun/bin:/data/data/com.termux/files/usr/bin"
export AI_USAGES_STATE="$HOME/.local/state/ai-usages"
mkdir -p "$AI_USAGES_STATE" && cd "$AI_USAGES_STATE" || exit 1
printf 'started pid=%s\n' "$$"
exec "$HOME/termux-ai-usages/ai-usages" run
EOF

    cat > "$stage/finish" <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
exec 2>&1
printf 'exited code=%s wait_status=%s\n' "$1" "$2"
EOF

    cat > "$stage/log/run" <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
umask 077
export LOGDIR=/data/data/com.termux/files/usr/var/log
exec /data/data/com.termux/files/usr/share/termux-services/svlogger
EOF

    chmod 700 "$stage/run" "$stage/finish" "$stage/log/run"
    if ! mv -nT "$stage" "$service" || [ -d "$stage" ]; then
        printf 'Could not install the service at %s. The staged files are at %s\n' \
            "$service" "$stage" >&2
        exit 1
    fi
)
```

Stop any other running notifier first, and remove any Termux:Boot script that runs
`ai-usages start` from an earlier version. Once `sv status ai-usages` reports that
the service is down, use `sv up ai-usages` to start it for a trial. Check that the snapshot and Android
notification update before using `sv-enable ai-usages` to start it
automatically whenever the Termux supervisor starts.

### Optional dedicated D-Bus session

If live CLI polls leave a new `dbus-daemon` running each time, check whether
the service has a session bus. Interactive shell settings may never reach
the supervisor. With Termux's `dbus-daemon` and `dbus-send` installed, run
one private bus under its own supervisor. Keep the notifier as the direct
child of runit. In a Termux test, stopping a `dbus-run-session` wrapper left
both its child and its bus running.

Create a new service once, with the supervisor running:

```sh
(
    set -eu
    umask 077
    bus="$PREFIX/var/service/ai-usages-bus"
    stage=$(mktemp -d "$PREFIX/var/bus.XXXXXX")
    cat > "$stage/run" <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
set -eu
umask 077
exec /data/data/com.termux/files/usr/bin/dbus-daemon --session --nofork --nopidfile --address="unix:path=$PWD/bus"
EOF
    chmod 700 "$stage/run"
    mv -nT "$stage" "$bus"
    test ! -d "$stage"
)
```

Wait for `sv status ai-usages-bus` to show a running service. Back up
`$PREFIX/var/service/ai-usages/run` outside the service tree. Insert these
lines before the startup message in that file:

```sh
export DBUS_SESSION_BUS_ADDRESS="unix:path=/data/data/com.termux/files/usr/var/service/ai-usages-bus/bus"
dbus-send --session --print-reply --reply-timeout=2000 --dest=org.freedesktop.DBus / org.freedesktop.DBus.GetId >/dev/null || exit 1
```

Run `sv restart ai-usages`. The probe lets runit retry if the bus is still
starting. Check fresh provider timestamps and watch for new private daemons
over several live polls and a restart. To undo, restore the original run
file, restart the notifier, then run `sv-disable ai-usages-bus`.

### Managing the notifier

The supervisor itself starts when a Termux login shell opens, so after a
reboot the service stays down until you open Termux. To start it at boot
instead, see [Start at boot](#start-at-boot).

Use `sv down ai-usages` to stop it for the current supervisor session, or
`sv-disable ai-usages` to keep it down across supervisor restarts.

To remove it, run `sv-disable ai-usages`, wait until `sv status ai-usages` reports
it down, and remove `$PREFIX/var/service/ai-usages`. Remove
`~/.termux/boot/start-services` only if you added it just for ai-usages.

`ai-usages run` exits with status 1 at once if another notifier holds the
state directory's lock (`ai-usages is already running or busy starting or
stopping`) or Termux:API is missing (`termux-notification not found`). The
supervisor then starts it again about once a second, so the service log fills
with `started` and `exited code=1` lines. Stop it with `sv down ai-usages`,
then fix the cause.

If the notification goes stale, compare `sv status ai-usages`, the timestamp
of `snapshot.json` in the state directory, and the service log. An `exited`
line records how the notifier process ended. A snapshot that advances while
the card stays stale points to the notification delivery path.

## Start at boot

Install the Termux:Boot app (from the same source as Termux) and open it once.
Termux:Boot runs every script in `~/.termux/boot/`.

To start the [supervised notifier](#supervise-with-termux-services), start the
Termux supervisor. The service's `run` script already sets PATH. This
also starts every other enabled Termux service. If you already start the
supervisor at boot, you need no new script.

```sh
(
    set -eu
    boot="$HOME/.termux/boot/start-services"
    if [ -e "$boot" ] || [ -L "$boot" ]; then
        printf 'Boot script already exists at %s\n' "$boot" >&2
        exit 1
    fi
    mkdir -p "$HOME/.termux/boot"
    cat > "$boot" <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
export PREFIX="${PREFIX:-/data/data/com.termux/files/usr}"
. "$PREFIX/etc/profile.d/start-services.sh"
EOF
    chmod +x "$boot"
)
```

The boot script takes no wake lock, as the loop itself does not. Set
Termux's battery usage to Unrestricted so Android does not stop what it
starts once the boot task returns.
