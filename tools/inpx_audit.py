#!/usr/bin/env python3
"""Audit a local INPX library against the files on disk.

Answers "is this library broken?" without TorrServe: every INPX row must point at an
archive that exists and an entry inside it whose size matches the INPX SIZE field.

    python3 -I inpx_audit.py <library-dir> [--md5] [--crc] [--json report.json]

Default run reads only the INPX and each archive's central directory (seconds).
--md5  hashes every archive against the *.md5 list shipped with the collection (reads all bytes).
--crc  inflates every entry and checks its CRC32 (reads all bytes; catches damage inside a zip
       even when no md5 list exists).
--fix OUT  writes a corrected copy of the INPX: stale SIZE fields are updated, and rows that
       describe a different book than the archive holds are rebuilt from that book's FB2
       <title-info> (FILE, LIBID and DATE are kept). Every other line is copied byte for byte.
--add-orphans  with --fix, also adds rows for archive entries the INPX does not list
       (skipping those whose FB2 has no book-title).
--inpx PATH  audit this INPX instead of the one in <library-dir> (e.g. to re-check a fixed one).
"""
import argparse, hashlib, html, json, os, re, sys, time, zipfile, zlib
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

# Default INPX layout when the archive carries no structure.info.
DEFAULT_FIELDS = 'AUTHOR;GENRE;TITLE;SERIES;SERNO;FILE;SIZE;LIBID;DEL;EXT;DATE;LANG;LIBRATE;KEYWORDS'


def read_inpx(path):
    """Returns (rows, field index). Each row keeps its raw fields so --fix can rewrite it."""
    rows = []
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        fields = DEFAULT_FIELDS
        if 'structure.info' in names:
            fields = z.read('structure.info').decode('utf-8-sig').strip()
        idx = {f.upper(): i for i, f in enumerate(fields.strip(';').split(';'))}
        for name in names:
            if not name.endswith('.inp'):
                continue
            archive = name[:-4] + '.zip'
            for n, line in enumerate(z.read(name).decode('utf-8', 'replace').split('\n'), 1):
                f = line.rstrip('\r').split('\x04')
                if len(f) <= idx['EXT']:
                    if line.strip():
                        rows.append({'archive': archive, 'inp': name, 'line': n, 'bad': True})
                    continue
                size = f[idx['SIZE']]
                rows.append({
                    'archive': archive, 'inp': name, 'line': n, 'parts': f,
                    'entry': f"{f[idx['FILE']]}.{f[idx['EXT']]}",
                    'size': int(size) if size.isdigit() else None,
                    'deleted': f[idx['DEL']] == '1',
                    'libid': f[idx['LIBID']],
                    'title': f[idx['TITLE']],
                })
    return rows, idx


def norm(s):
    return re.sub(r'\W+', '', (s or '').lower().replace('ё', 'е'))


def fb2_description(z, info):
    """INPX-relevant fields from an fb2 entry's <title-info>, or None if it has none."""
    head = b''
    try:
        with z.open(info) as fh:
            # <description> precedes the body, so it is almost always in the first chunk.
            while b'</title-info>' not in head and len(head) < (1 << 20):
                chunk = fh.read(65536)
                if not chunk:
                    break
                head += chunk
    except (zipfile.BadZipFile, zlib.error, OSError):
        return None
    m = re.search(rb'encoding=["\']([^"\']+)', head[:200])
    try:
        text = head.decode(m.group(1).decode() if m else 'utf-8', 'replace')
    except LookupError:
        text = head.decode('utf-8', 'replace')
    ti = re.search(r'<title-info>(.*?)</title-info>', text, re.S)
    if not ti:
        return None
    ti = ti.group(1)

    def tag(name, src=ti):
        t = re.search(rf'<{name}>([^<]*)</{name}>', src)
        return html.unescape(t.group(1)).strip() if t else ''

    authors = []
    for a in re.findall(r'<author>(.*?)</author>', ti, re.S):
        last, first, middle = tag('last-name', a), tag('first-name', a), tag('middle-name', a)
        if not (last or first):
            last = tag('nickname', a)
        authors.append(f'{last},{first},{middle}')

    seq = re.search(r'<sequence\b([^>]*)>', ti)

    def seq_attr(key):
        v = re.search(rf'{key}="([^"]*)"', seq.group(1)) if seq else None
        return html.unescape(v.group(1)).strip() if v else ''

    return {
        'title': tag('book-title'),
        'authors': authors,
        'genres': [g.strip() for g in re.findall(r'<genre[^>]*>([^<]*)</genre>', ti) if g.strip()],
        'series': seq_attr('name'),
        'serno': seq_attr('number'),
        'lang': tag('lang'),
        'keywords': tag('keywords'),
    }


def row_from_fb2(parts, idx, d, size):
    """Rewrite the descriptive fields of an INPX row from FB2 metadata; FILE/LIBID/DATE stay."""
    parts = list(parts)

    def clean(s):
        return re.sub(r'[\x04\r\n]+', ' ', s)

    parts[idx['AUTHOR']] = clean(''.join(a + ':' for a in d['authors']))
    parts[idx['GENRE']] = clean(''.join(g + ':' for g in d['genres']))
    parts[idx['TITLE']] = clean(d['title'])
    parts[idx['SERIES']] = clean(d['series'])
    parts[idx['SERNO']] = d['serno'] if d['serno'].isdigit() else ''
    parts[idx['SIZE']] = str(size)
    parts[idx['DEL']] = '0'
    if d['lang']:
        parts[idx['LANG']] = clean(d['lang'])
    if 'KEYWORDS' in idx and idx['KEYWORDS'] < len(parts):
        parts[idx['KEYWORDS']] = clean(d['keywords'])
    return parts


def write_fixed_inpx(src, out, replace, append):
    """Copy src to out, swapping replaced lines and appending new ones per .inp entry.

    replace: {(inp, line_no): row text}; append: {inp: [row text, ...]}.
    Untouched lines are copied as raw bytes, so nothing else changes."""
    touched = {k[0] for k in replace} | set(append)
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = zin.read(info)
            if info.filename in touched:
                lines = data.split(b'\n')
                for n in range(1, len(lines) + 1):
                    new = replace.get((info.filename, n))
                    if new is not None:
                        lines[n - 1] = new.encode('utf-8') + b'\r'
                extra = [t.encode('utf-8') + b'\r' for t in append.get(info.filename, [])]
                if extra:
                    # Keep the trailing empty element (file ends with a newline) last.
                    tail = [lines.pop()] if lines and lines[-1] == b'' else []
                    lines += extra + tail
                data = b'\n'.join(lines)
            out_info = zipfile.ZipInfo(info.filename, info.date_time)
            out_info.compress_type = zipfile.ZIP_DEFLATED
            zout.writestr(out_info, data)


def md5_of(path):
    h = hashlib.md5()
    with open(path, 'rb') as fh:
        while chunk := fh.read(8 << 20):
            h.update(chunk)
    return h.hexdigest()


def crc_check(path):
    """Inflate every entry; return names whose CRC fails or that cannot be read."""
    bad = []
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            try:
                with z.open(info) as fh:
                    while fh.read(8 << 20):
                        pass
            except (zipfile.BadZipFile, zlib.error, EOFError, OSError) as e:
                bad.append(f'{info.filename}: {e}')
    return bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('root')
    ap.add_argument('--md5', action='store_true')
    ap.add_argument('--crc', action='store_true')
    ap.add_argument('--json')
    ap.add_argument('--workers', type=int, default=4)
    ap.add_argument('--inpx', help='INPX to audit instead of the one in <root>')
    ap.add_argument('--fix', metavar='OUT', help='write a corrected INPX here')
    ap.add_argument('--add-orphans', action='store_true')
    args = ap.parse_args()
    root = args.root
    report = {}
    problems = 0

    if args.inpx:
        inpx_path = args.inpx
    else:
        inpx = [f for f in os.listdir(root) if f.lower().endswith('.inpx')]
        if len(inpx) != 1:
            sys.exit(f'expected one .inpx in {root}, found {inpx}')
        inpx_path = os.path.join(root, inpx[0])
    t = time.perf_counter()
    rows, idx = read_inpx(inpx_path)
    bad_rows = [r for r in rows if r.get('bad')]
    rows = [r for r in rows if not r.get('bad')]
    print(f'INPX {os.path.basename(inpx_path)}: {len(rows)} rows, {len(bad_rows)} malformed, {time.perf_counter() - t:.1f}s')
    problems += len(bad_rows)
    report['malformed_rows'] = bad_rows[:1000]

    # Same archive+entry listed twice: harmless for reading, but the index must not key on it.
    dupes = [k for k, c in Counter((r['archive'], r['entry']) for r in rows).items() if c > 1]
    dup_ids = sum(1 for c in Counter(r['libid'] for r in rows).values() if c > 1)
    print(f'duplicate archive/entry rows: {len(dupes)}; duplicate LIBIDs: {dup_ids}')
    report['duplicate_entries'] = [list(d) for d in dupes[:1000]]

    by_archive = defaultdict(list)
    for r in rows:
        by_archive[r['archive']].append(r)
    on_disk = {f for f in os.listdir(root) if f.lower().endswith('.zip')}
    missing_archives = sorted(set(by_archive) - on_disk)
    extra_archives = sorted(on_disk - set(by_archive))
    print(f'archives: {len(by_archive)} in INPX, {len(on_disk)} on disk, '
          f'missing {len(missing_archives)}, not in INPX {len(extra_archives)}')
    problems += len(missing_archives)
    report['missing_archives'] = missing_archives
    report['archives_not_in_inpx'] = extra_archives

    # Central directory check: entry present and uncompressed size matches INPX SIZE.
    t = time.perf_counter()
    missing, missing_deleted, size_mismatch, orphans, unreadable = [], [], [], [], []
    replace, append = {}, defaultdict(list)
    for archive in sorted(set(by_archive) & on_disk):
        try:
            z = zipfile.ZipFile(os.path.join(root, archive))
            infos = {i.filename: i for i in z.infolist()}
        except (zipfile.BadZipFile, OSError) as e:
            unreadable.append(f'{archive}: {e}')
            continue
        listed = set()
        for r in by_archive[archive]:
            listed.add(r['entry'])
            info = infos.get(r['entry'])
            if info is None:
                (missing_deleted if r['deleted'] else missing).append(f"{archive}/{r['entry']}")
            elif r['size'] is not None and info.file_size != r['size']:
                # A re-edited book changes size but keeps its title; a different title means
                # the INPX row describes some other book than the one in the archive.
                desc = fb2_description(z, info) if r['entry'].endswith('.fb2') else None
                actual = desc['title'] if desc else None
                # INPX titles often append the original ("X / The X"), so containment, not equality.
                a, b = norm(actual), norm(r['title'])
                kind = 'DIFFERENT BOOK' if actual is not None and a not in b and b not in a else 'resized'
                size_mismatch.append(f"{archive}/{r['entry']}: inpx {r['size']} zip {info.file_size} "
                                     f"[{kind}] inpx '{r['title']}' fb2 '{actual}'")
                parts = list(r['parts'])
                if kind == 'DIFFERENT BOOK':
                    parts = row_from_fb2(parts, idx, desc, info.file_size)
                else:
                    parts[idx['SIZE']] = str(info.file_size)
                replace[(r['inp'], r['line'])] = '\x04'.join(parts)
        for n in infos:
            if n in listed or n.endswith('/'):
                continue
            orphans.append(f'{archive}/{n}')
            stem, _, ext = n.rpartition('.')
            desc = fb2_description(z, infos[n]) if args.add_orphans and ext == 'fb2' else None
            # No title means nothing to show or search by: leave it out rather than index a blank.
            if desc and desc['title']:
                # Same width as the real rows of this .inp; FILE, EXT and DATE come from the zip.
                sample = by_archive[archive][0]
                parts = [''] * len(sample['parts'])
                parts[idx['FILE']], parts[idx['EXT']] = stem, ext
                y, mo, d = infos[n].date_time[:3]
                parts[idx['DATE']] = f'{y:04d}-{mo:02d}-{d:02d}'
                append[sample['inp']].append('\x04'.join(row_from_fb2(parts, idx, desc, infos[n].file_size)))
        z.close()
    different = sum('[DIFFERENT BOOK]' in s for s in size_mismatch)
    print(f'central directories read in {time.perf_counter() - t:.1f}s')
    print(f'unreadable archives: {len(unreadable)}')
    print(f'entries missing: {len(missing)} (plus {len(missing_deleted)} rows flagged deleted)')
    print(f'size mismatches: {len(size_mismatch)} ({different} are a different book, '
          f'{len(size_mismatch) - different} same title resized)')
    print(f'zip entries not in INPX: {len(orphans)}')
    # Resized-but-same-book is a stale SIZE field, not breakage; only count real problems.
    problems += len(unreadable) + len(missing) + different
    report.update(unreadable_archives=unreadable, missing_entries=missing,
                  missing_deleted_entries=missing_deleted[:1000],
                  size_mismatches=size_mismatch, orphan_entries=orphans[:1000])

    if args.md5:
        md5_files = [f for f in os.listdir(root) if f.lower().endswith('.md5')]
        expected = {}
        for mf in md5_files:
            for line in open(os.path.join(root, mf), encoding='utf-8', errors='replace'):
                parts = line.strip().split(None, 1)
                if len(parts) == 2:
                    expected[parts[1].lstrip('*')] = parts[0].lower()
        targets = sorted(n for n in expected if os.path.exists(os.path.join(root, n)))
        absent = sorted(n for n in expected if n not in targets)
        unlisted = sorted(on_disk - set(expected))
        t = time.perf_counter()
        with ThreadPoolExecutor(args.workers) as pool:
            got = dict(zip(targets, pool.map(lambda n: md5_of(os.path.join(root, n)), targets)))
        bad_md5 = [n for n in targets if got[n] != expected[n]]
        print(f'md5: {len(targets)} checked in {time.perf_counter() - t:.0f}s, mismatched {len(bad_md5)}, '
              f'listed but absent {len(absent)}, zips with no md5 {len(unlisted)}')
        problems += len(bad_md5)
        report.update(md5_mismatches=bad_md5, md5_listed_absent=absent, md5_unlisted=unlisted)

    if args.crc:
        t = time.perf_counter()
        targets = sorted(set(by_archive) & on_disk)
        with ThreadPoolExecutor(args.workers) as pool:
            results = dict(zip(targets, pool.map(lambda n: crc_check(os.path.join(root, n)), targets)))
        bad_crc = [b for a in targets for b in (f'{a}/{x}' for x in results[a])]
        print(f'crc: {len(targets)} archives inflated in {time.perf_counter() - t:.0f}s, bad entries {len(bad_crc)}')
        problems += len(bad_crc)
        report['crc_failures'] = bad_crc

    for key in ('missing_archives', 'unreadable_archives', 'missing_entries', 'size_mismatches',
                'md5_mismatches', 'crc_failures'):
        for item in report.get(key, [])[:10]:
            print(f'  {key}: {item}')

    if args.fix:
        write_fixed_inpx(inpx_path, args.fix, replace, append)
        print(f'fixed INPX written to {args.fix}: {len(replace)} rows rewritten, '
              f'{sum(map(len, append.values()))} rows added')

    if args.json:
        with open(args.json, 'w', encoding='utf-8') as fh:
            json.dump(report, fh, ensure_ascii=False, indent=1)
    print('RESULT:', 'OK' if problems == 0 else f'{problems} problems')
    sys.exit(0 if problems == 0 else 1)


if __name__ == '__main__':
    main()
