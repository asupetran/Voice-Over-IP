#!/usr/bin/env python3
"""Generate a ~20 s continuous synth tone (tone.wav) for testing UDP packet loss.

The tone never goes quiet (apart from a short fade in/out), so any dropped
packet shows up as an audible gap/click instead of being masked by silence.
"""
import math
import struct
import wave

SAMPLE_RATE = 44100 # Hz
DURATION = 20.0     # seconds
FREQ = 220.0
AMPLITUDE = 0.6
FADE = 0.05
OUTFILE = "tone.wav"

HARMONICS = [(1, 1.0), (2, 0.5), (3, 0.33), (4, 0.25), (5, 0.2)]
NORM = sum(level for _, level in HARMONICS)

def main():
    n = int(SAMPLE_RATE * DURATION)
    fade_n = int(SAMPLE_RATE * FADE)
    frames = bytearray()

    for i in range(n):
        t = i / SAMPLE_RATE
        s = sum(level * math.sin(2 * math.pi * FREQ * h * t) for h, level in HARMONICS)
        s /= NORM

        # Short linear fade at the very start and end only
        if i < fade_n:
            s *= i / fade_n
        elif i > n - fade_n:
            s *= (n - i) / fade_n

        frames += struct.pack("<h", int(s * AMPLITUDE * 32767))

    with wave.open(OUTFILE, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(bytes(frames))

    print(f"Wrote {OUTFILE}: {DURATION:.0f} s, {SAMPLE_RATE} Hz, 16-bit mono")

if __name__ == "__main__":
    main()
