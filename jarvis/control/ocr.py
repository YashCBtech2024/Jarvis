"""Text in a picture, read by the OCR engine that is part of Windows (local, no download)."""
from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .win32 import ControlError

_SCRIPT = r"""
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null=[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]
$null=[Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics,ContentType=WindowsRuntime]
$null=[Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime]
$as=([System.WindowsRuntimeSystemExtensions].GetMethods()|?{$_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'})[0]
function Aw($t,$r){$x=$as.MakeGenericMethod($r).Invoke($null,@($t));$null=$x.Wait(15000);$x.Result}
$f=Aw ([Windows.Storage.StorageFile]::GetFileFromPathAsync($env:JARVIS_OCR_FILE)) ([Windows.Storage.StorageFile])
$s=Aw ($f.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$d=Aw ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($s)) ([Windows.Graphics.Imaging.BitmapDecoder])
$b=Aw ($d.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$e=[Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if(-not $e){throw 'no OCR language is installed in Windows'}
$o=Aw ($e.RecognizeAsync($b)) ([Windows.Media.Ocr.OcrResult])
$l=@($o.Lines|%{$w=@($_.Words);$x=($w|%{$_.BoundingRect.X}|measure -Min).Minimum;$y=($w|%{$_.BoundingRect.Y}|measure -Min).Minimum;$r=($w|%{$_.BoundingRect.X+$_.BoundingRect.Width}|measure -Max).Maximum;$m=($w|%{$_.BoundingRect.Y+$_.BoundingRect.Height}|measure -Max).Maximum;,@($_.Text,[int]$x,[int]$y,[int]$r,[int]$m)})
$s.Dispose()
ConvertTo-Json -Compress -Depth 4 @{lines=$l}
"""


@dataclass
class Line:
    text: str
    rect: tuple[int, int, int, int]          # image pixels


def read(png: Path, tick=lambda: None, timeout: float = 25.0) -> list[Line]:
    env = {**os.environ, "JARVIS_OCR_FILE": str(Path(png).resolve())}
    proc = subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _SCRIPT], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                            creationflags=0x08000000)
    end = time.monotonic() + timeout
    try:
        while True:
            tick()
            try:
                out, err = proc.communicate(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() > end:
                    raise ControlError("reading the text on the screen took too long") from None
    finally:
        if proc.poll() is None:
            proc.kill()
    if proc.returncode:
        raise ControlError("Windows OCR failed: " + err.decode("utf-8", "replace").strip().splitlines()[0][:200])
    data = json.loads(out.decode("utf-8", "replace") or "{}").get("lines") or []
    if data and isinstance(data[0], str):     # PowerShell flattens a single line
        data = [data]
    return [Line(str(x[0]), tuple(int(v) for v in x[1:5])) for x in data if len(x) >= 5]
