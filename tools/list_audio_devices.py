"""List audio input devices so you can pick the one the scanner's RECORD/EXT SP jack is wired to.

    .venv\\Scripts\\python tools\\list_audio_devices.py

Put a unique part of the device name into config.yaml -> audio.device (or its index).
"""
import sounddevice as sd

apis = sd.query_hostapis()
default_in = sd.default.device[0]
print(f"{'idx':>3}  {'in':>2}  {'rate':>6}  name  [host api]")
for i, d in enumerate(sd.query_devices()):
    if d["max_input_channels"] <= 0:
        continue
    mark = "*" if i == default_in else " "
    print(f"{i:>3}{mark} {d['max_input_channels']:>2}  {int(d['default_samplerate']):>6}  {d['name']}  [{apis[d['hostapi']]['name']}]")
print("\n* = system default input.  Prefer the WASAPI or MME entry for your line-in / USB sound card.")
