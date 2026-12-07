from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import polars as pl

from .gate_io import auxiliary_tables, diagnostic_notes, gate_file, read_gate, read_table

TS_FMT = "%Y-%m-%d %H:%M:%S%.3f"


def _read_tsv(path: Path, ints=(), floats=(), required=()) -> pl.DataFrame:
    df = pl.read_csv(path, separator="\t", infer_schema_length=0, encoding="utf8-lossy")
    if missing := set(required).difference(df.columns):
        raise ValueError(f"{path.name}: missing columns: {', '.join(sorted(missing))}")
    return df.with_columns(
        *[pl.col(c).cast(pl.Int64, strict=False) for c in ints if c in df.columns],
        *[pl.col(c).cast(pl.Float64, strict=False) for c in floats if c in df.columns],
    )


def _ts(*cols: str) -> pl.Expr:
    return pl.concat_str(cols, separator=" ").str.to_datetime(TS_FMT, strict=False).dt.cast_time_unit("us")


@dataclass
class Dataset:
    path: Path
    group: str
    lot: str
    phase: str
    start: datetime
    end: datetime
    animals: pl.DataFrame
    visits: pl.DataFrame
    nosepokes: pl.DataFrame
    gate_sessions: pl.DataFrame | None
    learning: bool
    sessions: pl.DataFrame | None = None
    warnings: list[str] = field(default_factory=list)
    source_tables: dict[str, pl.DataFrame] = field(default_factory=dict)
    visits_available: bool = True

    def tag(self, df: pl.DataFrame) -> pl.DataFrame:
        return df.select(pl.lit(self.group).alias("group"), pl.lit(self.lot).alias("lot"),
                         pl.lit(self.phase).alias("phase"), pl.all())

    def input_files(self) -> list[Path]:
        if self.visits_available:
            return sorted(p for p in self.path.rglob('*') if p.suffix.lower() in ('.txt', '.csv'))
        names = ('Session.txt', 'Session.csv', 'Log.txt', 'AnimalGateSummary.csv')
        return [self.path / name for name in names if (self.path / name).is_file()]


def load_dataset(path: str | Path, *, group: str, lot: str = "", phase: str = "", learning: bool | None = None,
                 exclude_animals: list[int] | None = None) -> Dataset:
    path = Path(path).expanduser()
    if not (path / "Visit.txt").exists():
        if gate_file(path):
            return load_gate_dataset(path, group=group, lot=lot, phase=phase, exclude_animals=exclude_animals)
        raise FileNotFoundError(f"{path} does not look like an IntelliCage export (no Visit.txt)")

    sessions = _read_tsv(path / "Sessions.txt", required=["SessionStart", "SessionEnd"]).with_columns(
        start=pl.col("SessionStart").str.to_datetime(strict=False),
        end=pl.col("SessionEnd").str.to_datetime(strict=False))
    animals = _read_tsv(path / "Animal.txt", required=["Animal"])
    numeric_ids = animals['Animal'].cast(pl.Int64, strict=False)
    animal_dtype = pl.Int64 if numeric_ids.is_not_null().all() and numeric_ids.cast(pl.String).equals(animals['Animal']) else pl.String
    animals = animals.with_columns(pl.col('Animal').cast(animal_dtype, strict=False))
    visits = _read_tsv(
        path / "Visit.txt", required=["StartDate", "StartTime", "EndDate", "EndTime", "VisitID"],
        ints=["VisitID", "Cage", "Corner", "PlaceError", "SideErrors", "NosepokeNumber", "LickNumber",
              "Session"],
        floats=["NosepokeDuration", "LickDuration", "LickContactTime", "VisitDuration"],
    ).with_columns(pl.col('Animal').cast(animal_dtype, strict=False), start=_ts("StartDate", "StartTime"), end=_ts("EndDate", "EndTime"))
    nosepokes = _read_tsv(
        path / "Nosepoke.txt", required=["StartDate", "StartTime", "EndDate", "EndTime"],
        ints=["VisitID", "NosepokeOrder", "Cage", "Corner", "Side", "SideError", "LickNumber"],
        floats=["LickDuration", "LickContactTime", "NosepokeDuration"],
    ).with_columns(pl.col('Animal').cast(animal_dtype, strict=False), start=_ts("StartDate", "StartTime"), end=_ts("EndDate", "EndTime"))
    gate_path = gate_file(path / 'AnimalGate')
    gate, notes, sources = None, [], {}
    if gate_path:
        try:
            imported = read_gate(gate_path, animal_dtype, animals['Animal'].to_list())
            gate, notes = imported.usable, imported.warnings
            sources = {'gate_source_records': imported.records}
        except (ValueError, UnicodeError, OSError, pl.exceptions.PolarsError) as exc:
            notes.append(f'AnimalGate analysis unavailable: {exc}. Visit and nosepoke analyses remain available.')
            try:
                sources['gate_source_records'] = read_table(gate_path)
            except (ValueError, UnicodeError, OSError, pl.exceptions.PolarsError):
                notes.append('AnimalGate source preview unavailable; the original file is retained.')
        sources.update(auxiliary_tables(gate_path.parent, notes))
        notes.extend(diagnostic_notes(sources))

    # validate the fields used by every calculation
    required = {
        "visits": (visits, ["Animal", "Corner", "VisitDuration", "NosepokeNumber", "LickNumber", "LickDuration",
                              "LickContactTime", "start", "end"]),
        "nosepokes": (nosepokes, ["Animal", "VisitID", "NosepokeDuration", "LickNumber", "LickDuration",
                                    "SideCondition", "start", "end"]),
        "sessions": (sessions, ["start", "end"]),
    }
    for name, (frame, columns) in required.items():
        missing = set(columns).difference(frame.columns)
        if missing:
            raise ValueError(f"{path.name}: {name} missing columns: {', '.join(sorted(missing))}")
        for column in columns:
            if frame[column].null_count():
                raise ValueError(f"{path.name}: {name}.{column} contains missing or invalid values")
        for column, dtype in frame.schema.items():
            if dtype.is_float() and not frame[column].drop_nulls().is_finite().all():
                raise ValueError(f"{path.name}: {name}.{column} contains non-finite values")
        for column in columns:
            if frame.schema[column].is_numeric() and any(word in column for word in ('Duration', 'Number', 'ContactTime')):
                if frame.filter(pl.col(column) < 0).height:
                    raise ValueError(f"{path.name}: {name}.{column} contains negative values")
        if frame.filter(pl.col("end") < pl.col("start")).height:
            raise ValueError(f"{path.name}: {name} contains negative time intervals")
    if sessions.is_empty() or sessions["end"].max() <= sessions["start"].min():
        raise ValueError(f"{path.name}: no positive recording interval")
    if visits.filter(~pl.col("Corner").is_in([1, 2, 3, 4])).height:
        raise ValueError(f"{path.name}: corner ids must be 1, 2, 3 or 4")
    if animals['Animal'].null_count() or animals['Animal'].n_unique() != animals.height:
        raise ValueError(f'{path.name}: Animal.txt must contain unique, valid animal ids')
    if visits['VisitID'].n_unique() != visits.height:
        raise ValueError(f'{path.name}: duplicate visit ids')
    if nosepokes.filter(~pl.col('VisitID').is_in(visits['VisitID'].to_list())).height:
        raise ValueError(f'{path.name}: nosepokes refer to missing visits')
    known = animals["Animal"].to_list()
    if visits.filter(~pl.col("Animal").is_in(known)).height or nosepokes.filter(~pl.col("Animal").is_in(known)).height:
        raise ValueError(f"{path.name}: events refer to animals missing from Animal.txt")

    if exclude_animals:
        keep = ~pl.col("Animal").is_in(exclude_animals)
        animals, visits, nosepokes = animals.filter(keep), visits.filter(keep), nosepokes.filter(keep)
        gate = gate.filter(keep) if gate is not None else None

    if learning is None:
        learning = nosepokes["SideCondition"].is_in(["Correct", "Incorrect"]).any()

    silent = animals.filter(~pl.col("Animal").is_in(visits["Animal"].unique().to_list()))["Animal"].to_list()
    if silent:
        notes.append(f"No visits recorded for animals: {', '.join(map(str, silent))}")
    if visits["NosepokeNumber"].sum() != nosepokes.height:
        notes.append("Visit nosepoke totals differ from Nosepoke.txt; check the export filters")
    if visits["LickNumber"].sum() != nosepokes["LickNumber"].sum():
        notes.append("Visit lick totals differ from Nosepoke.txt; check the export filters")
    return Dataset(
        path=path, group=group, lot=lot, phase=phase,
        start=sessions["start"].min(), end=sessions["end"].max(),
        animals=animals, visits=visits, nosepokes=nosepokes, gate_sessions=gate, learning=bool(learning),
        sessions=sessions, warnings=notes, source_tables=sources,
    )


def load_gate_dataset(path: Path, *, group: str, lot: str, phase: str, exclude_animals=None) -> Dataset:
    imported = read_gate(gate_file(path), animal_dtype=pl.String)
    gate = imported.usable
    if exclude_animals:
        gate = gate.filter(~pl.col('Animal').is_in([str(value) for value in exclude_animals]))
    animals = gate.select('Animal').unique().sort('Animal')
    starts = imported.records['Start'].str.to_datetime('%Y-%m-%d %H:%M:%S%.f', strict=False)
    ends = imported.records['End'].str.to_datetime('%Y-%m-%d %H:%M:%S%.f', strict=False)
    start, end = starts.min(), ends.max()
    if start is None or end is None or end <= start:
        raise ValueError(f'{path.name}: no usable AnimalGate time interval')
    sources = {'gate_source_records': imported.records, **auxiliary_tables(path, imported.warnings)}
    notes = [*imported.warnings, *diagnostic_notes(sources),
             'AnimalGate-only export: visits, nosepokes and recording coverage are unavailable. Passage durations are not time spent inside the IntelliCage.']
    return Dataset(
        path=path, group=group, lot=lot, phase=phase, start=start, end=end,
        animals=animals, visits=pl.DataFrame(), nosepokes=pl.DataFrame(),
        gate_sessions=gate, learning=False, warnings=notes,
        visits_available=False, source_tables=sources,
    )
