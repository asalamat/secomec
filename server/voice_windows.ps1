param([ValidateSet('describe', 'speak', 'transcribe')][string]$Operation)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)

if ($Operation -eq 'transcribe') {
    $request = [Console]::In.ReadToEnd() | ConvertFrom-Json
    $recognizers = [System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers()
    $recognizer = $recognizers | Where-Object { $_.Culture.Name -eq [System.Globalization.CultureInfo]::CurrentUICulture.Name } | Select-Object -First 1
    if (-not $recognizer) { $recognizer = $recognizers | Select-Object -First 1 }
    if (-not $recognizer) { throw 'No Windows speech recognizer is installed.' }
    $stream = [System.IO.MemoryStream]::new([Convert]::FromBase64String($request.audio))
    $engine = [System.Speech.Recognition.SpeechRecognitionEngine]::new($recognizer)
    try {
        $engine.LoadGrammar([System.Speech.Recognition.DictationGrammar]::new())
        $engine.SetInputToWaveStream($stream)
        $result = [System.Collections.Generic.List[string]]::new()
        Register-ObjectEvent -InputObject $engine -EventName SpeechRecognized -SourceIdentifier SocomecSpeechPhrase | Out-Null
        Register-ObjectEvent -InputObject $engine -EventName RecognizeCompleted -SourceIdentifier SocomecSpeechDone | Out-Null
        try {
            $engine.RecognizeAsync([System.Speech.Recognition.RecognizeMode]::Multiple)
            while ($true) {
                $speechEvent = Wait-Event -Timeout 75
                if (-not $speechEvent) { throw 'Windows speech recognition timed out.' }
                Remove-Event -EventIdentifier $speechEvent.EventIdentifier
                if ($speechEvent.SourceIdentifier -eq 'SocomecSpeechDone') {
                    if ($speechEvent.SourceEventArgs.Error) { throw $speechEvent.SourceEventArgs.Error }
                    break
                }
                $phrase = $speechEvent.SourceEventArgs.Result.Text
                if ($phrase) { $result.Add($phrase) }
            }
        } finally {
            Unregister-Event -SourceIdentifier SocomecSpeechPhrase -ErrorAction SilentlyContinue
            Unregister-Event -SourceIdentifier SocomecSpeechDone -ErrorAction SilentlyContinue
        }
        @{ text = $result -join ' ' } | ConvertTo-Json -Compress
    } finally {
        $engine.Dispose()
        $stream.Dispose()
    }
    exit
}

$synth = [System.Speech.Synthesis.SpeechSynthesizer]::new()
try {
    $voices = @($synth.GetInstalledVoices() | Where-Object Enabled | ForEach-Object { $_.VoiceInfo.Name })
    if ($Operation -eq 'describe') {
        @{ voices = $voices; recognition = [System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers().Count -gt 0 } | ConvertTo-Json -Compress
    } else {
        $request = [Console]::In.ReadToEnd() | ConvertFrom-Json
        if ($request.voice -and $voices -contains $request.voice) { $synth.SelectVoice($request.voice) }
        $synth.Rate = [Math]::Max(-10, [Math]::Min(10, [int][Math]::Round(10 * [Math]::Log([double]$request.speed, 2))))
        $stream = [System.IO.MemoryStream]::new()
        try {
            $synth.SetOutputToWaveStream($stream)
            $synth.Speak([string]$request.text)
            $synth.SetOutputToNull()
            $audio = $stream.ToArray()
            $stdout = [Console]::OpenStandardOutput()
            $stdout.Write($audio, 0, $audio.Length)
            $stdout.Flush()
        } finally {
            $stream.Dispose()
        }
    }
} finally {
    $synth.Dispose()
}
