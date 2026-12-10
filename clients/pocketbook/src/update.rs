//! Self-update over the same tunnel the books come through.
//!
//! The server publishes `/pocketbook/version.json` (a static file next to the SPA):
//!
//! ```json
//! { "version": "0.2.0",
//!   "files": [ { "name": "homelib.bin", "path": "/pocketbook/homelib.bin", "size": 1234, "sha256": "…" },
//!              { "name": "homelib.app", "path": "/pocketbook/launcher.sh",  "size": 567,  "sha256": "…" } ] }
//! ```
//!
//! A newer version is downloaded next to the app as `<name>.new`, each file checked against
//! its size and sha256. Nothing running is replaced: the launcher (`homelib.app`) swaps the
//! `.new` files in on the next start, keeps the previous binary as `homelib.bin.old` and
//! puts it back if the new one fails straight away.

use std::{
    fs::{self, File},
    io::{self, BufWriter, Write},
    path::Path,
};

use homelib_client::Client;
use serde::Deserialize;
use sha2::{Digest, Sha256};

pub const MANIFEST: &str = "/pocketbook/version.json";
pub const CURRENT: &str = env!("CARGO_PKG_VERSION");

/// Files the app may write. Anything else in a manifest is ignored, so a bad manifest
/// cannot make the app overwrite arbitrary paths.
const ALLOWED: [&str; 2] = ["homelib.bin", "homelib.app"];

#[derive(Debug, Clone, Deserialize)]
pub struct Manifest {
    pub version: String,
    #[serde(default)]
    pub files: Vec<FileEntry>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct FileEntry {
    pub name: String,
    pub path: String,
    pub size: u64,
    pub sha256: String,
}

/// The published manifest, if the server has one. 404 = no updates published.
pub fn fetch_manifest(client: &Client) -> io::Result<Option<Manifest>> {
    let resp = client.get(MANIFEST)?;
    match resp.status {
        200 => serde_json::from_slice(&resp.body).map(Some).map_err(io::Error::other),
        404 => Ok(None),
        s => Err(io::Error::other(format!("HTTP {s} for {MANIFEST}"))),
    }
}

/// `a` is a later version than `b` (dotted numbers; a non-numeric part counts as 0).
pub fn is_newer(a: &str, b: &str) -> bool {
    let parse = |v: &str| -> Vec<u64> {
        v.trim().trim_start_matches('v').split(['.', '-', '+']).map(|p| p.parse().unwrap_or(0)).collect()
    };
    let (a, b) = (parse(a), parse(b));
    for i in 0..a.len().max(b.len()) {
        let (x, y) = (a.get(i).copied().unwrap_or(0), b.get(i).copied().unwrap_or(0));
        if x != y {
            return x > y;
        }
    }
    false
}

/// An update was already downloaded and waits for a restart.
pub fn staged(dir: &Path) -> bool {
    dir.join("homelib.bin.new").exists()
}

/// Download every allowed file of `m` into `dir` as `<name>.new`, verified. On any error
/// the partial files are removed and nothing is staged.
pub fn stage(client: &Client, m: &Manifest, dir: &Path) -> Result<(), String> {
    let files: Vec<&FileEntry> = m.files.iter().filter(|f| ALLOWED.contains(&f.name.as_str())).collect();
    if !files.iter().any(|f| f.name == "homelib.bin") {
        return Err("в обновлении нет homelib.bin".into());
    }
    let mut done = Vec::new();
    for f in &files {
        match fetch_verified(client, f, dir) {
            Ok(part) => done.push((part, dir.join(format!("{}.new", f.name)))),
            Err(e) => {
                for (part, _) in &done {
                    let _ = fs::remove_file(part);
                }
                return Err(format!("{}: {e}", f.name));
            }
        }
    }
    // The binary goes last: the launcher keys the swap on homelib.bin.new.
    done.sort_by_key(|(_, new)| new.ends_with("homelib.bin.new"));
    for (part, new) in done {
        fs::rename(&part, &new).map_err(|e| format!("{}: {e}", new.display()))?;
    }
    Ok(())
}

fn fetch_verified(client: &Client, f: &FileEntry, dir: &Path) -> io::Result<std::path::PathBuf> {
    let part = dir.join(format!("{}.part", f.name));
    let result = (|| {
        let mut out = HashingWriter { inner: BufWriter::new(File::create(&part)?), hash: Sha256::new(), len: 0 };
        let head = client.get_to(&f.path, &mut out)?;
        out.inner.flush()?;
        if head.status != 200 {
            return Err(io::Error::other(format!("HTTP {}", head.status)));
        }
        if out.len != f.size {
            return Err(io::Error::other(format!("размер {} вместо {}", out.len, f.size)));
        }
        let got = hex(&out.hash.finalize());
        if !got.eq_ignore_ascii_case(f.sha256.trim()) {
            return Err(io::Error::other("контрольная сумма не совпала"));
        }
        Ok(())
    })();
    match result {
        Ok(()) => Ok(part),
        Err(e) => {
            let _ = fs::remove_file(&part);
            Err(e)
        }
    }
}

struct HashingWriter<W: Write> {
    inner: W,
    hash: Sha256,
    len: u64,
}

impl<W: Write> Write for HashingWriter<W> {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        let n = self.inner.write(buf)?;
        self.hash.update(&buf[..n]);
        self.len += n as u64;
        Ok(n)
    }
    fn flush(&mut self) -> io::Result<()> {
        self.inner.flush()
    }
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn version_order() {
        assert!(is_newer("0.2.0", "0.1.0"));
        assert!(is_newer("0.10.0", "0.9.9"));
        assert!(is_newer("1.0", "0.99.1"));
        assert!(!is_newer("0.1.0", "0.1.0"));
        assert!(!is_newer("0.1.0", "0.2.0"));
        assert!(!is_newer("0.1", "0.1.0"));
    }

    #[test]
    fn manifest_parses() {
        let m: Manifest = serde_json::from_str(
            r#"{"version":"0.2.0","files":[{"name":"homelib.bin","path":"/pocketbook/homelib.bin","size":3,"sha256":"ab"}]}"#,
        )
        .unwrap();
        assert_eq!(m.version, "0.2.0");
        assert_eq!(m.files[0].size, 3);
    }
}
