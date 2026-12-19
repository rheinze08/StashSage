"""Build a small, redacted public teaching sample from a verified rings bundle."""
from __future__ import annotations

import argparse
from collections import defaultdict, deque
import gzip
import json
from pathlib import Path
import re
import shutil

from jinja2 import Environment, FileSystemLoader, select_autoescape
import pyarrow as pa
import pyarrow.parquet as pq

from .common import sha256, under, write_json
from .redaction import POLICY_VERSION, REMOVED_FIELDS
from .snapshot import validate_bundle


def _public_item(item):
    # Listing notes, identifiers, icons and extended metadata are not necessary
    # to understand item features. Never copy arbitrary future source fields.
    result = {key: item[key] for key in (
        'name', 'baseType', 'typeLine', 'rarity', 'ilvl', 'identified', 'league',
        'implicitMods', 'explicitMods') if key in item}
    for key in ('properties', 'requirements'):
        if key in item:
            result[key] = [{field: prop[field] for field in ('name', 'values', 'displayMode', 'type')
                            if field in prop} for prop in item[key]]
    return result


_MARKUP = re.compile(r'\[([^\]|]*)\|([^\]]*)\]|\[([^\]]*)\]')


def _plain(text):
    """Render trade-site modifier markup ("[Resistances|Fire Resistance]") as display text."""
    return _MARKUP.sub(lambda m: m.group(2) if m.group(2) is not None else m.group(3), str(text))


def _mod_text(mod):
    return mod.get('description', '') if isinstance(mod, dict) else mod


def _number(value):
    if value is None:
        return ''
    text = f'{float(value):,.1f}'
    return text[:-2] if text.endswith('.0') else text


def _native(amount, currency):
    return f'{_number(amount)} {currency}'.strip()


def _size(count):
    return f'{count / 1024:.0f} KB' if count >= 1024 else f'{count} B'


def _page_context(sample, matrix, preview, metadata, columns):
    prices = [p for p in matrix['price'].to_pylist() if p is not None]
    currencies = defaultdict(int)
    for row in preview:
        currencies[row['currency']] += 1
    rates = metadata.get('currency_conversion', {})
    summary = {'min_display': _number(min(prices)), 'max_display': _number(max(prices)),
               'currencies': [{'currency': c, 'count': n} for c, n in sorted(currencies.items(), key=lambda i: -i[1])],
               'divine_rate': _number(rates.get('divine_to_exalt')), 'chaos_rate': _number(rates.get('chaos_to_exalt'))}
    rows = [{'base': r['base'], 'name': r['name'], 'ilvl': r['ilvl'], 'mods': r['mods'],
             'native': _native(r['amount'], r['currency']), 'exalted': _number(r['price_exalted'])} for r in preview[:12]]
    first, item = preview[0], sample[0]['item']
    mods = [{'text': _plain(_mod_text(m)), 'implicit': True} for m in item.get('implicitMods', [])]
    mods += [{'text': _plain(_mod_text(m)), 'implicit': False} for m in item.get('explicitMods', [])]
    features = [{'name': field.name, 'value': _number(value)}
                for field in matrix.schema if field.name not in ('price', 'stash_name')
                for value in [matrix[field.name][0].as_py()]
                if isinstance(value, (int, float)) and value]
    trace = {'name': first['name'], 'base': first['base'], 'ilvl': first['ilvl'], 'mods': mods,
             'native': _native(first['amount'], first['currency']), 'exalted': _number(first['price_exalted']),
             'features': features}
    descriptions = {'rings-features-sample.parquet': f"{metadata['row_count']} rows by {metadata['column_count']} columns; the model-input feature matrix with the exalted-orb target.",
                    'rings-source-sample.json': 'The same listings in redacted source format: item attributes, modifiers and native asking prices.',
                    'schema.json': 'Column names and types for the Parquet file.'}
    files = [{'name': f['name'], 'size': _size(f['bytes']), 'description': descriptions[f['name']]} for f in metadata['files']]
    summary['league_name'] = str(metadata['league']).replace('-', ' ').title()
    return {'sample': metadata, 'summary': summary, 'rows': rows, 'trace': trace, 'files': files, 'columns': columns,
            'raw_preview': json.dumps(sample[0], ensure_ascii=False, indent=2)}


def build_sample(bundle, destination, *, limit=100):
    if not 1 <= limit <= 500:
        raise ValueError('Public sample must contain between 1 and 500 rows')
    bundle, destination = Path(bundle).resolve(), Path(destination).resolve()
    manifest = validate_bundle(bundle)
    model = next(a for a in manifest['artifacts'] if a['kind'] == 'model' and a['category'] == 'rings')
    table = pq.read_table(under(bundle, model['path']))
    lineage = pq.read_table(under(bundle, model['lineage']))['observation_id'].to_pylist()
    if table.num_rows != len(lineage):
        raise ValueError('Model sample lineage is not aligned')
    observations = {}
    for artifact in manifest['artifacts']:
        if artifact['kind'] == 'observations' and artifact['category'] == 'rings':
            for row in pq.read_table(under(bundle, artifact['path'])).to_pylist():
                observations[row['observation_id']] = row
    groups = defaultdict(deque)
    for index, identity in enumerate(lineage):
        groups[observations[identity]['base']].append(index)
    selected = []
    while len(selected) < limit and any(groups.values()):
        for base in sorted(groups):
            if groups[base] and len(selected) < limit:
                selected.append(groups[base].popleft())
    if not selected:
        raise ValueError('No rings rows available for sampling')
    raw_entries = {a['path']: a for a in manifest['artifacts'] if a['kind'] == 'raw' and a['category'] == 'rings'}
    raw_cache, source_sample, preview = {}, [], []
    for index in selected:
        observation = observations[lineage[index]]
        name = 'raw/' + observation['source_path'] + '.gz'
        if name not in raw_entries:
            raise ValueError('Missing source for sampled matrix row')
        if name not in raw_cache:
            with gzip.open(under(bundle, name), 'rt', encoding='utf-8') as source:
                raw_cache[name] = json.load(source)
        source = raw_cache[name][observation['source_record']]
        price = source.get('listing', {}).get('price', {})
        source_sample.append({'item': _public_item(source['item']), 'listing': {'price': {
            key: price[key] for key in ('amount', 'currency', 'type') if key in price}}})
        preview.append({'base': observation['base'], 'name': observation['name'],
                        'amount': observation['price_native'], 'currency': observation['currency'],
                        'price_exalted': table['price'][index].as_py(), 'ilvl': source['item'].get('ilvl', ''),
                        'mods': len(source['item'].get('implicitMods', [])) + len(source['item'].get('explicitMods', []))})
    destination.mkdir(parents=True, exist_ok=False)
    matrix = table.take(pa.array(selected))
    # Seller stash-tab names are never part of a public sample, even when empty.
    matrix = matrix.drop_columns([c for c in ('stash_name', 'stash_x', 'stash_y') if c in matrix.column_names])
    pq.write_table(matrix, destination / 'rings-features-sample.parquet', compression='snappy')
    # Exact bytes must survive Windows generation and Linux hosting unchanged.
    (destination / 'rings-source-sample.json').write_bytes(
        (json.dumps(source_sample, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8'))
    columns = [{'name': field.name, 'type': str(field.type)} for field in matrix.schema]
    write_json(destination / 'schema.json', {'columns': columns, 'target': 'price', 'target_currency': 'exalted'})
    category = next(c for c in manifest['categories'] if c['category'] == 'rings')
    pricing = json.loads(under(bundle, model['pricing']).read_text(encoding='utf-8')) if model.get('pricing') else {}
    metadata = {'dataset_id': manifest['dataset_id'], 'build_id': manifest['build_id'],
                'league': manifest['league'], 'category': 'rings', 'row_count': len(selected),
                'column_count': matrix.num_columns, 'base_count': len({r['base'] for r in preview}),
                'selection': 'Deterministic base-balanced convenience sample; not representative.',
                'json_policy': 'Source-format item and asking-price fields only. Seller account names, whisper text, stash tab names, trade item identifiers, listing notes and extended metadata removed.',
                'redaction_policy': POLICY_VERSION, 'removed_fields': list(REMOVED_FIELDS),
                'alignment': 'JSON array element N corresponds to Parquet row N (zero based).',
                'target_currency': 'exalted', 'files': []}
    metadata['collection_window'] = {key: category.get(key) for key in ('started_at', 'completed_at')}
    metadata['currency_conversion'] = {key: pricing[key] for key in (
        'chaos_to_exalt', 'divine_to_exalt', 'exalted_to_exalt', 'scrape_captured_at', 'source') if key in pricing}
    for name in ('rings-features-sample.parquet', 'rings-source-sample.json', 'schema.json'):
        path = destination / name
        metadata['files'].append({'name': name, 'bytes': path.stat().st_size, 'sha256': sha256(path)})
    write_json(destination / 'sample.json', metadata)
    assets = Path(__file__).resolve().parents[2] / 'research_service'
    environment = Environment(loader=FileSystemLoader(assets / 'templates'), autoescape=select_autoescape(['html']))
    html = environment.get_template('public_sample.html').render(
        **_page_context(source_sample, matrix, preview, metadata, columns))
    (destination / 'index.html').write_bytes(html.encode('utf-8'))
    shutil.copyfile(assets / 'static' / 'sample.css', destination / 'sample.css')
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('bundle', type=Path)
    parser.add_argument('destination', type=Path)
    parser.add_argument('--rows', type=int, default=100)
    args = parser.parse_args()
    print(build_sample(args.bundle, args.destination, limit=args.rows))


if __name__ == '__main__':
    main()
