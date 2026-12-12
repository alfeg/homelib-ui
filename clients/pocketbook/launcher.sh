#!/bin/sh
# Installed as applications/homelib.app; the binary sits next to it as homelib.bin.

# Firmware 6.11.1480's glibc refuses system libraries that request an executable stack,
# and libinkview pulls some in. KOReader's launcher sets the same tunable.
export GLIBC_TUNABLES="${GLIBC_TUNABLES}${GLIBC_TUNABLES:+:}glibc.rtld.execstack=2"
export LC_ALL="en_US.UTF-8"

DIR="$(dirname "$0")"
LOG="$DIR/homelib.log"
BIN="$DIR/homelib.bin"

# Keep the log short: only the latest run, plus enough device facts to debug a crash.
{
    echo "=== $(date)"
    uname -a
    grep -m1 -E "^(Hardware|model name)" /proc/cpuinfo
    ls /lib/ld-linux* /lib/libc.so* 2>/dev/null
    ls /ebrmain/lib/libinkview.so* /usr/lib/libinkview.so* 2>/dev/null
} > "$LOG" 2>&1

# Self-update: the app downloads a verified update as *.new (see src/update.rs); install it
# now, before the binary runs. The previous binary stays as homelib.bin.old for rollback.
# Replacing this script while it runs is safe: mv swaps the directory entry, and sh keeps
# reading the old file it already has open.
if [ -f "$BIN.new" ]; then
    [ -f "$BIN" ] && mv -f "$BIN" "$BIN.old"
    mv -f "$BIN.new" "$BIN"
    chmod +x "$BIN"
    [ -f "$DIR/homelib.app.new" ] && mv -f "$DIR/homelib.app.new" "$DIR/homelib.app" && chmod +x "$DIR/homelib.app"
    touch "$DIR/homelib.updated"
    echo "update installed" >> "$LOG"
fi

start=$(date +%s)
"$BIN" "$@" >> "$LOG" 2>&1
rc=$?
echo "exit code $rc" >> "$LOG"

# First run after an update: if the new binary died within 15 s, put the old one back so
# the app is never left broken (only USB could fix it then). A clean exit keeps the update.
if [ -f "$DIR/homelib.updated" ]; then
    rm -f "$DIR/homelib.updated"
    if [ "$rc" -ne 0 ] && [ $(( $(date +%s) - start )) -lt 15 ] && [ -f "$BIN.old" ]; then
        mv -f "$BIN.old" "$BIN"
        echo "update failed (exit $rc): rolled back to the previous version" >> "$LOG"
    fi
fi
