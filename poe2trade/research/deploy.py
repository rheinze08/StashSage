"""R2-only operator workflow behind Research-Data.ps1; no SQL dependency."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from html import escape
import os
from pathlib import Path
import re

from .common import digest, read_json, write_json
from .snapshot import prepare_dataset, validate_bundle
from .storage import configured_store, publish_bundle


def setup(path):
    path = Path(path)
    if not path.exists():
        template = Path(__file__).resolve().parents[2] / '.env.research.example'
        path.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive creation protects an existing credential file.
        with path.open('x', encoding='utf-8') as target:
            target.write(template.read_text(encoding='utf-8'))
    print(f'Paste your four R2 values into {path.resolve()}')


def load_config(path):
    path = Path(path)
    if not path.is_file():
        raise ValueError('Run .\\Research-Data.ps1 Setup first.')
    values = {}
    for number, line in enumerate(path.read_text(encoding='utf-8-sig').splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        key, separator, value = line.partition('=')
        key, value = key.strip(), value.strip()
        if not separator or not (key.startswith('RESEARCH_') or key in {
                'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_DEFAULT_REGION'}):
            raise ValueError(f'Unsupported configuration entry on line {number}')
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        values[key] = value
    for key in ('RESEARCH_BUCKET', 'RESEARCH_S3_ENDPOINT', 'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY'):
        if not values.get(key) or 'PASTE_' in values[key]:
            raise ValueError(f'Fill in {key} in {path.name}')
    os.environ.update(values)
    os.environ.setdefault('AWS_DEFAULT_REGION', 'auto')
    # An unrelated AWS session token invalidates R2's long-lived S3 credentials.
    os.environ.pop('AWS_SESSION_TOKEN', None)
    return values


def upload_bundle(bundle, store, state):
    receipt = publish_bundle(bundle, store, Path(state) / 'uploads')
    write_json(Path(state) / 'last-upload.json', {'bundle': str(Path(bundle).resolve())})
    return receipt


def retract_build(build_id, store, state):
    """Delete every object of one published build from the bucket and record the retraction.

    Used for takedown requests and for replacing builds made before a redaction
    policy change. The local bundle is left alone; delete it separately if needed.
    """
    build_id = str(build_id)
    if not re.fullmatch(r'[0-9a-f]{64}', build_id):
        raise ValueError('A retraction needs the 64-character build identifier')
    prefix = f'datasets/{build_id}/'
    keys = []
    for page in store.client.get_paginator('list_objects_v2').paginate(Bucket=store.bucket, Prefix=prefix):
        keys.extend(o['Key'] for o in page.get('Contents', []) if o['Key'].startswith(prefix))
    for start in range(0, len(keys), 1000):
        batch = keys[start:start + 1000]
        store.client.delete_objects(Bucket=store.bucket, Delete={'Objects': [{'Key': k} for k in batch], 'Quiet': True})
    receipt = {'schema_version': 1, 'build_id': build_id, 'destination': store.identity,
               'state': 'retracted', 'deleted': len(keys),
               'retracted_at': datetime.now(timezone.utc).isoformat()}
    uploads = Path(state) / 'uploads'
    uploads.mkdir(parents=True, exist_ok=True)
    write_json(uploads / (digest([build_id, store.identity]) + '.json'), receipt)
    return receipt


def share_bundle(bundle, store, destination, *, expires=900, include_raw=False):
    if not 30 <= expires <= 604800:
        raise ValueError('Link lifetime must be between 30 seconds and 7 days')
    manifest = validate_bundle(bundle)
    entries = [entry for entry in manifest['artifacts']
               if entry.get('access') == 'research' or include_raw]
    if not entries:
        raise ValueError('No shareable files in this bundle')
    links = []
    for entry in entries:
        key = f"datasets/{manifest['build_id']}/{entry['path']}"
        if not store.verify(key, entry['sha256'], entry['bytes']):
            raise ValueError('Upload this bundle to the configured bucket before sharing')
    # Verification can take minutes; sign together after every file is verified.
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires)
    for entry in entries:
        key = f"datasets/{manifest['build_id']}/{entry['path']}"
        links.append((entry, store.download_url(key, expires=expires)))
    rows = ''.join(f'<tr><td><a href="{escape(url, quote=True)}">{escape(entry["path"])}</a></td>'
                   f'<td>{entry["bytes"]:,}</td><td><code>{escape(entry["sha256"])}</code></td></tr>'
                   for entry, url in links)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text('<!doctype html><html lang="en"><meta charset="utf-8">'
                           '<meta name="viewport" content="width=device-width, initial-scale=1">'
                           '<title>StashSage research downloads</title>'
                           '<style>body{font:16px system-ui;max-width:1100px;margin:40px auto;padding:16px}'
                           'td,th{text-align:left;padding:10px;border-bottom:1px solid #ddd}'
                           'code{font-size:11px;overflow-wrap:anywhere}</style>'
                           f'<h1>Research downloads</h1><p>Build: {escape(manifest["build_id"])}</p>'
                           f'<p>Links expire by {expires_at.isoformat()} (UTC). '
                           'Anyone with this page can download until expiry. '
                           'Ask the sender for a fresh page after that time.</p>'
                           '<p>These data describe sampled asking prices, not completed sales.</p>'
                           '<table><tr><th>File</th><th>Bytes</th><th>SHA-256</th></tr>'
                           + rows + '</table></html>', encoding='utf-8')
    return destination


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['setup', 'check', 'upload', 'share', 'retract'])
    parser.add_argument('--config', type=Path, default=Path('.env.research'))
    parser.add_argument('--bundle', type=Path)
    parser.add_argument('--expires', type=int, default=900)
    parser.add_argument('--include-raw', action='store_true')
    parser.add_argument('--raw-only', action='store_true')
    parser.add_argument('--build-id')
    args = parser.parse_args(argv)
    try:
        if args.action == 'setup':
            setup(args.config)
            return 0
        config = load_config(args.config)
        store = configured_store()
        state = Path('output/research')
        if args.action == 'check':
            store.client.list_objects_v2(Bucket=store.bucket, MaxKeys=1)
            print('R2 connection and bucket listing succeeded. Upload checks write access.')
            return 0
        if args.action == 'retract':
            if not args.build_id:
                raise ValueError('Supply -BuildId for the build to delete from the bucket')
            receipt = retract_build(args.build_id, store, state)
            print(f"Deleted {receipt['deleted']} objects for build {args.build_id} from the bucket.")
            return 0
        bundle = args.bundle
        if args.action == 'upload':
            if bundle is None:
                categories = config.get('RESEARCH_CATEGORIES', 'rings').split()
                root = Path(config.get('RESEARCH_OUTPUT_ROOT', 'poe2trade/utils/scraper/output'))
                dataset = config.get('RESEARCH_DATASET_ID', '')
                if not dataset or not config.get('RESEARCH_LEAGUE'):
                    raise ValueError('Set RESEARCH_DATASET_ID and RESEARCH_LEAGUE in .env.research')
                if categories == ['all']:
                    from .common import token
                    from .snapshot import CATEGORIES
                    token(dataset)
                    categories = sorted('tablets' if p.name == 'Tablet' else 'waystones' if p.name == 'Waystone' else p.name
                                        for p in (root / 'sweeps' / dataset).iterdir()
                                        if p.is_dir() and not p.name.startswith('.'))
                    categories = [category for category in categories if category in CATEGORIES]
                if not categories:
                    raise ValueError('No categories selected in the named sweep')
                print('Preparing verified snapshot (source scrape is preserved)...', flush=True)
                bundle = prepare_dataset(root, state / 'datasets', dataset_id=dataset,
                                         league=config['RESEARCH_LEAGUE'], categories=categories,
                                         features=not args.raw_only)
            print(f'Uploading and checking remote hashes: {bundle}', flush=True)
            upload_bundle(bundle, store, state)
            print('Upload verified. Run .\\Research-Data.ps1 Share to make a download page.')
        else:
            if bundle is None:
                saved = state / 'last-upload.json'
                if not saved.exists():
                    raise ValueError('Upload first, or supply -Bundle PATH')
                bundle = Path(read_json(saved)['bundle'])
            destination = share_bundle(bundle, store, Path('output/research-downloads.html'),
                                       expires=args.expires, include_raw=args.include_raw)
            print(f'Send this file to the recipient: {destination.resolve()}')
            print(f'Links expire in {timedelta(seconds=args.expires)}. Run Share again for fresh links.')
        return 0
    except ValueError as exc:
        print(str(exc))
        return 1
    except Exception as exc:
        # Provider errors can contain credential material or signed URLs.
        print(f'Research operation failed ({type(exc).__name__}). Check config, permissions and completion evidence.')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
