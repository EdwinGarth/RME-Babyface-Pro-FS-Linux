
#!/usr/bin/env bash

# ===== CONFIG =====
OUTDIR="$HOME/Desktop"
FMT="S24_3LE"
CH=2
SR=48000

mkdir -p "$OUTDIR"

# Get Babyface card index
CARD=$(arecord -l | grep -i "Babyface" | awk '{print $2}' | sed 's/://')
if [ -z "$CARD" ]; then
    echo "Babyface not found"
    exit 1
fi

# Put terminal into raw mode so we can read single keystrokes
stty -echo -icanon time 0 min 0

cleanup() {
    stty sane
    exit
}
trap cleanup EXIT

start_recording() {
    TS=$(date +"%Y-%m-%d_%H-%M-%S")
    OUTFILE="$OUTDIR/recording_$TS.wav"
    echo "Recording → $OUTFILE"

    arecord -D "hw:${CARD},0" -f "$FMT" -c "$CH" -r "$SR" "$OUTFILE" &
    AREC_PID=$!
}

restart_recording() {
    echo "Restarting…"
    kill "$AREC_PID" 2>/dev/null
    wait "$AREC_PID" 2>/dev/null
    rm -f "$OUTFILE"
    start_recording
}

start_recording

# ===== MAIN LOOP =====
while true; do
    # Read 1 char, non-blocking
    KEY=$(dd bs=1 count=1 2>/dev/null)

    if [ "$KEY" = " " ]; then
        restart_recording
    fi

    # Check if recording died unexpectedly
    if ! kill -0 "$AREC_PID" 2>/dev/null; then
        echo "arecord died. Restarting…"
        start_recording
    fi

    sleep 1
done

