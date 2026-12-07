# Generates a few spoken "radio traffic" WAV clips (16 kHz mono) with Windows text-to-speech,
# used by `run.py --simulate` so the pipeline can be tested end-to-end without the scanner.
Add-Type -AssemblyName System.Speech
$out = Join-Path $PSScriptRoot "sim_audio"
New-Item -ItemType Directory -Force $out | Out-Null
$lines = @(
  "Dispatch to unit two twelve, respond to a traffic accident at Main Street and Fifth Avenue, two vehicles, no injuries reported.",
  "Two twelve copy, en route from the north end, show me responding.",
  "Engine seven on scene, we have a working structure fire, two story residential, requesting a second alarm.",
  "Medic four, be advised patient is a sixty year old male, chest pain, conscious and breathing, ETA to Mercy Hospital eight minutes.",
  "Unit three oh five, run a plate for me, Charlie Adam Tom seven one nine, blue sedan, heading eastbound on Highway nine.",
  "Three oh five, plate returns clear, registered owner out of Springfield, no wants.",
  "All units, be on the lookout for a white pickup truck last seen leaving the gas station on Route twenty, possible shoplifting.",
  "Fire dispatch to Ladder two, cancel your response, Engine seven reports fire is under control."
)
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$i = 1
foreach ($l in $lines) {
  $path = Join-Path $out ("clip{0:D2}.wav" -f $i)
  $synth.SetOutputToWaveFile($path, $fmt)
  $synth.Rate = 2
  $synth.Speak($l)
  $synth.SetOutputToNull()
  Write-Host "wrote $path"
  $i++
}
$synth.Dispose()
