from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

import polars as pl


@dataclass
class GateExport:
    records: pl.DataFrame
    usable: pl.DataFrame
    warnings: list[str]


def read_table(path: Path) -> pl.DataFrame:
    with path.open(encoding='utf-8-sig', newline='') as source:
        header = source.readline()
    try:
        separator = csv.Sniffer().sniff(header, delimiters='\t;,').delimiter
    except csv.Error:
        separator = '\t'
    return pl.read_csv(path, separator=separator, infer_schema_length=0)


def gate_file(folder: Path) -> Path | None:
    for name in ('Session.txt', 'Session.csv'):
        path = folder / name
        if path.is_file():
            return path
    return None


def read_gate(path: Path, animal_dtype=pl.Int64, known_animals=None) -> GateExport:
    records = read_table(path).with_row_index('source_row', offset=2)
    required = {'Start', 'End', 'Animal', 'Direction'}
    if missing := required.difference(records.columns):
        raise ValueError(f'{path.name}: missing columns: {", ".join(sorted(missing))}')
    values = records if 'Weight' in records.columns else records.with_columns(pl.lit(None, pl.String).alias('Weight'))
    normalized = values.with_columns(
        pl.col('Animal').cast(animal_dtype, strict=False),
        pl.col('Start', 'End').str.to_datetime('%Y-%m-%d %H:%M:%S%.f', strict=False).dt.cast_time_unit('us'),
        pl.col('Weight').str.replace(',', '.', literal=True).cast(pl.Float64, strict=False),
    )
    valid_time = (pl.col('Start').is_not_null() & pl.col('End').is_not_null()
                  & (pl.col('End') >= pl.col('Start')))
    known = pl.col('Animal').is_not_null()
    if known_animals is not None:
        known = known & pl.col('Animal').is_in(known_animals)
    normalized = normalized.with_columns(
        pl.when(~valid_time).then(pl.lit('invalid interval'))
        .when(~known.fill_null(False)).then(pl.lit('unidentified animal'))
        .when(~pl.col('Direction').is_in(['In', 'Out']).fill_null(False)).then(pl.lit('unknown direction'))
        .otherwise(pl.lit('usable')).alias('import_status'))
    records = records.with_columns(normalized['import_status'])
    notes = []
    for status in ('invalid interval', 'unidentified animal', 'unknown direction'):
        count = normalized.filter(pl.col('import_status') == status).height
        if count:
            notes.append(f'AnimalGate: {count} records with {status}; retained in gate_source_records, excluded from mouse calculations.')
    if 'Tag' in records.columns and records['Tag'].str.contains(r'(?i)e[+-]?\d').fill_null(False).any():
        notes.append('AnimalGate: RFID tags use scientific notation and may have lost precision. Animal labels are used; original tags are retained.')
    invalid_weight = normalized.filter(pl.col('Weight').is_null() | ~pl.col('Weight').is_finite()).height
    if invalid_weight:
        notes.append(f'AnimalGate: {invalid_weight} unavailable weights; passage counts and durations remain available.')
    normalized = normalized.with_columns(
        pl.when(pl.col('Weight').is_finite() & (pl.col('Weight') > 0)).then(pl.col('Weight')).alias('Weight'))
    return GateExport(records, normalized.filter(pl.col('import_status') == 'usable'), notes)


def auxiliary_tables(folder: Path, warnings: list[str]) -> dict[str, pl.DataFrame]:
    result = {}
    for filename, name in [('Log.txt', 'gate_log'), ('AnimalGateSummary.csv', 'gate_reference_summary')]:
        path = folder / filename
        if path.is_file():
            try:
                result[name] = read_table(path).with_row_index('source_row', offset=2)
            except (ValueError, UnicodeError, OSError, pl.exceptions.PolarsError) as exc:
                warnings.append(f'Could not preview {filename}: {exc}. The source file is retained; other tables remain available.')
    return result


def diagnostic_notes(tables: dict[str, pl.DataFrame]) -> list[str]:
    log = tables.get('gate_log')
    if log is None or 'Flag' not in log.columns:
        return []
    count = log.filter(pl.col('Flag') == 'DoorStuck').height
    if not count:
        return []
    return [f'AnimalGate log: {count} DoorStuck messages. Review gate_log before interpreting passage counts and durations; no intervals were automatically excluded.']


def passage_summary(records: pl.DataFrame) -> pl.DataFrame:
    if 'Address' not in records.columns:
        records = records.with_columns(pl.lit('not recorded').alias('Address'))
    return (records.rename({'Animal': 'animal'})
            .with_columns(duration_s=(pl.col('End') - pl.col('Start')).dt.total_milliseconds() / 1000)
            .group_by('animal', 'Address', 'Direction')
            .agg(passages_n=pl.len(), passage_duration_total_s=pl.col('duration_s').sum(),
                 passage_duration_mean_s=pl.col('duration_s').mean()))


def source_table(source: pl.DataFrame, animal_dtype) -> pl.DataFrame:
    renamed = source.rename({column: f'source_{column.lower()}' for column in source.columns
                             if column.lower() in ('group', 'lot', 'phase', 'animal')})
    animal = (source['Animal'].cast(animal_dtype, strict=False) if 'Animal' in source.columns
              else pl.Series('animal', [None] * source.height, dtype=animal_dtype))
    return renamed.with_columns(animal.alias('animal'))
