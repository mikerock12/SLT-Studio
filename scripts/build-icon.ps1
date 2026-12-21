# O mesmo monograma hexagonal do cabeçalho em oito resoluções para o Windows.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
$images = foreach ($size in 16,20,24,32,48,64,128,256) {
    $bitmap = [Drawing.Bitmap]::new($size,$size)
    $graphics = [Drawing.Graphics]::FromImage($bitmap)
    $graphics.SmoothingMode = 'AntiAlias'
    $graphics.ScaleTransform(($size / 64.0),($size / 64.0))
    $bg = [Drawing.SolidBrush]::new([Drawing.ColorTranslator]::FromHtml('#101b2c'))
    $mint = [Drawing.SolidBrush]::new([Drawing.ColorTranslator]::FromHtml('#34d399'))
    $pen = [Drawing.Pen]::new([Drawing.ColorTranslator]::FromHtml('#38bdf8'), 6)
    $pen.LineJoin = 'Round'
    $pen.StartCap = 'Round'
    $graphics.FillEllipse($bg,0,0,64,64)
    $graphics.DrawLines($pen,[Drawing.Point[]]@(
        [Drawing.Point]::new(48,19),[Drawing.Point]::new(32,10),[Drawing.Point]::new(13,21),
        [Drawing.Point]::new(13,43),[Drawing.Point]::new(32,54),[Drawing.Point]::new(51,43),
        [Drawing.Point]::new(51,31),[Drawing.Point]::new(28,31)))
    $graphics.FillEllipse($mint,19,24,14,14)
    $stream = [IO.MemoryStream]::new()
    $bitmap.Save($stream,[Drawing.Imaging.ImageFormat]::Png)
    [PSCustomObject]@{Size=$size; Data=$stream.ToArray()}
    foreach ($resource in $stream,$graphics,$bitmap,$bg,$mint,$pen) { $resource.Dispose() }
}
$out = [IO.BinaryWriter]::new([IO.File]::Create("$PSScriptRoot\studio.ico"))
try {
    $out.Write([uint16]0)
    $out.Write([uint16]1)
    $out.Write([uint16]$images.Count)
    $offset = 6 + $images.Count * 16
    foreach ($img in $images) {
        $out.Write([byte]($img.Size % 256))
        $out.Write([byte]($img.Size % 256))
        $out.Write([uint16]0)
        $out.Write([uint16]1)
        $out.Write([uint16]32)
        $out.Write([int]$img.Data.Length)
        $out.Write([int]$offset)
        $offset += $img.Data.Length
    }
    foreach ($img in $images) { $out.Write([byte[]]$img.Data) }
} finally { $out.Dispose() }
