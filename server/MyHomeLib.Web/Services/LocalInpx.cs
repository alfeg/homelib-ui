using MyHomeLib.Web.Models;

namespace MyHomeLib.Web.Services;

/// <summary>
/// The operator's alternative INPX (<see cref="LibraryConfig.InpxPath"/>), used in place of
/// the one inside the torrent. Books are still fetched from the torrent: the alternative file
/// only changes what is listed, which is how a corrected INPX fixes rows that point at the
/// wrong book without touching the 500 GB of archives.
/// </summary>
public static class LocalInpx
{
    /// <summary>
    /// Reads the alternative INPX, or returns null when none is configured. A configured but
    /// missing file falls back to the torrent's INPX when there is a magnet to fall back to —
    /// a mount that went away should cost the corrections, not the whole library.
    /// </summary>
    public static async Task<(byte[] Data, string FileName)?> TryReadAsync(
        LibraryConfig config, ILogger logger, CancellationToken ct)
    {
        var path = config.InpxPath;
        if (string.IsNullOrWhiteSpace(path))
            return null;

        if (File.Exists(path))
            return (await File.ReadAllBytesAsync(path, ct), Path.GetFileName(path));

        if (string.IsNullOrWhiteSpace(config.MagnetUri))
            throw new FileNotFoundException($"Library:InpxPath points at a missing file: {path}");

        logger.LogWarning("[Library] Library:InpxPath {Path} does not exist; using the INPX from the torrent", path);
        return null;
    }
}
