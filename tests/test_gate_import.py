import io
import zipfile
from pathlib import Path

import polars as pl
import pytest

from intellicage.gate_io import read_gate, read_table
from intellicage.io import load_dataset
from intellicage.metadata import group_hint
from intellicage.pipeline import DEFAULT_SETTINGS, build_tables
from intellicage.project import Project, discover
from intellicage.selection import select_data


@pytest.fixture
def gate_folder(tmp_path):
    folder = tmp_path / 'gate'
    folder.mkdir()
    pl.DataFrame({
        'SessionId': ['0', '1', '2', '3'], 'Animal': ['mouse-A', None, 'mouse-A', 'mouse-B'],
        'Start': ['2026-04-17 10:00:00.000', '2026-04-17 10:00:01.000',
                  '2026-04-17 11:00:00.000', 'invalid'],
        'End': ['2026-04-17 10:00:10.000', '2026-04-17 10:00:03.000',
                '2026-04-17 11:00:05.000', '2026-04-17 12:00:00.000'],
        'Address': ['2', '2', '3', '2'], 'Direction': ['In', 'In', 'Out', 'In'],
        'Weight': ['-1', '-1', '28.5', 'bad'], 'Group': ['Default'] * 4,
        'Tag': ['992000000000001', None, '992000000000001', '992000000000002'],
    }).write_csv(folder / 'Session.txt', separator='\t')
    (folder / 'Log.txt').write_text('DateTime\tAnimal\tPhase\tFlag\n2026-04-17 10:00:00.000\t\tWait\tDoorStuck\n')
    (folder / 'AnimalGateSummary.csv').write_text('\ufeffAnimal;Address;TotalVisit;TotalVisitDuration\nmouse-A;2;1;10,0\n')
    return folder


def test_unidentified_and_invalid_records_are_preserved(gate_folder):
    result = read_gate(gate_folder / 'Session.txt', pl.String)
    assert result.records.height == 4
    assert result.records['source_row'].to_list() == [2, 3, 4, 5]
    assert result.records['import_status'].to_list() == ['usable', 'unidentified animal', 'usable', 'invalid interval']
    assert result.usable.height == 2
    assert result.usable['Weight'].to_list() == [None, 28.5]
    assert len(result.warnings) == 3


def test_gate_only_project_has_no_invented_visit_measurements(gate_folder):
    project = Project({'datasets': [{'path': str(gate_folder), 'group': 'control', 'phase': 'phase 1'}]})
    assert project.tables['mouse_summary'].columns == ['group', 'lot', 'phase', 'animal']
    assert project.tables['gate_source_records'].height == 4
    assert project.tables['gate_log']['source_animal'].null_count() == 1
    assert project.tables['gate_reference_summary']['TotalVisitDuration'].to_list() == ['10,0']
    assert project.tables['gate_passages']['passage_duration_total_s'].sum() == 15
    assert project.tables['gate_passages']['passages_n'].sum() == 2
    assert len(project.analyses) == 6
    for analysis in project.analyses:
        assert project.result(analysis['name'])['figure'] is not None
    assert discover(gate_folder)[0]['path'] == str(gate_folder)
    assert group_hint(gate_folder) == 'Default'


def test_csv_fallback_preserves_tags_and_project_inputs(gate_folder, tmp_path):
    text = read_table(gate_folder / 'Session.txt')
    text.with_columns(pl.lit('9,92E+14').alias('Tag')).write_csv(gate_folder / 'Session.csv', separator=';')
    (gate_folder / 'Session.txt').unlink()
    (gate_folder / 'unrelated.txt').write_text('private unrelated file')
    project = Project({'datasets': [{'path': str(gate_folder), 'group': 'control', 'phase': 'phase 1'}]})
    assert any('lost precision' in note for note in project.datasets[0].warnings)
    saved = project.save()
    with zipfile.ZipFile(io.BytesIO(saved)) as archive:
        assert 'inputs/0/Session.csv' in archive.namelist()
        assert 'inputs/0/unrelated.txt' not in archive.namelist()
    opened = Project.open(saved, tmp_path / 'opened')
    assert opened.tables['gate_passages'].sort('Address').equals(project.tables['gate_passages'].sort('Address'))
    assert opened.tables['gate_source_records']['Tag'].to_list() == ['9,92E+14'] * 4


def test_missing_weight_does_not_remove_passages(gate_folder):
    path = gate_folder / 'Session.txt'
    read_table(path).drop('Weight').write_csv(path, separator='\t')
    result = read_gate(path, pl.String)
    assert result.usable.height == 2
    assert result.usable['Weight'].null_count() == 2
    assert any('4 unavailable weights' in note for note in result.warnings)


def test_unknown_direction_and_animal_are_not_attributed(gate_folder):
    path = gate_folder / 'Session.txt'
    read_table(path).with_columns(pl.lit('sideways').alias('Direction')).write_csv(path, separator='\t')
    result = read_gate(path, pl.String, ['mouse-A'])
    assert result.usable.is_empty()
    assert 'unknown direction' in result.records['import_status']


def test_gate_failure_does_not_disable_visits(export_factory):
    folder = export_factory()
    path = folder / 'AnimalGate/Session.txt'
    read_table(path).drop('Direction').write_csv(path, separator='\t')
    ds = load_dataset(folder, group='a')
    assert ds.gate_sessions is None
    assert any('Visit and nosepoke analyses remain available' in note for note in ds.warnings)
    assert build_tables([ds], DEFAULT_SETTINGS)['mouse_summary'].height == 3


def test_unreadable_optional_gate_keeps_visit_calculations(export_factory):
    folder = export_factory()
    (folder / 'AnimalGate/Session.txt').write_bytes(b'\xff\xfe\xff')
    ds = load_dataset(folder, group='a')
    assert ds.gate_sessions is None
    assert ds.visits.height == 12
    assert any('source preview unavailable' in note for note in ds.warnings)


def test_unknown_gate_animal_does_not_inflate_mouse_counts(export_factory):
    folder = export_factory()
    path = folder / 'AnimalGate/Session.txt'
    read_table(path).with_columns(pl.lit('999').alias('Animal')).write_csv(path, separator='\t')
    ds = load_dataset(folder, group='a')
    assert ds.gate_sessions.is_empty()
    assert ds.source_tables['gate_source_records'].height == 12
    assert any('unidentified animal' in note for note in ds.warnings)


def test_text_and_leading_zero_mouse_ids_survive_calculation_and_selection(export_factory):
    folder = export_factory()
    mapping = {'1': 'mouse-A', '2': '001', '3': 'mouse-C'}
    for name in ['Animal.txt', 'Visit.txt', 'Nosepoke.txt', 'AnimalGate/Session.txt']:
        path = folder / name
        read_table(path).with_columns(pl.col('Animal').replace_strict(mapping)).write_csv(path, separator='\t')
    ds = load_dataset(folder, group='control')
    assert ds.animals['Animal'].to_list() == ['mouse-A', '001', 'mouse-C']
    table = build_tables([ds], DEFAULT_SETTINGS)['mouse_summary']
    selected = select_data(table, {}, ['control'], {'exclude_mice': [{'group': 'control', 'lot': '', 'animal': '001'}]})
    assert set(selected['animal']) == {'mouse-A', 'mouse-C'}
    assert table['visits_n'].sum() == 12


def test_empty_gate_time_bounds_have_a_clear_error(gate_folder):
    path = gate_folder / 'Session.txt'
    read_table(path).with_columns(pl.lit('bad').alias('Start')).write_csv(path, separator='\t')
    with pytest.raises(ValueError, match='no usable AnimalGate time interval'):
        load_dataset(gate_folder, group='a')


def test_unreadable_optional_log_keeps_passage_calculations(gate_folder):
    (gate_folder / 'Log.txt').write_bytes(b'\xff\xfe\xff')
    ds = load_dataset(gate_folder, group='a')
    assert ds.gate_sessions.height == 2
    assert any('Could not preview Log.txt' in note for note in ds.warnings)


def test_passages_without_device_address_are_still_counted(gate_folder):
    path = gate_folder / 'Session.txt'
    read_table(path).drop('Address').write_csv(path, separator='\t')
    ds = load_dataset(gate_folder, group='a')
    table = build_tables([ds], DEFAULT_SETTINGS)['gate_passages']
    assert set(table['Address']) == {'not recorded'}
    assert table['passages_n'].sum() == 2


@pytest.mark.asyncio
async def test_gate_only_folder_opens_in_the_existing_interface(gate_folder, wait_until):
    from intellicage.interface import Explorer
    from tests.ui_simulation import user_simulation

    pages = []

    async def root():
        page = Explorer(None, local=True, native=True)
        pages.append(page)
        await page.install(Project({'datasets': [{'path': str(gate_folder), 'group': 'control', 'phase': 'phase 1'}]}))

    async with user_simulation(root) as user:
        await user.open('/')
        page = pages[0]
        await wait_until(lambda: not page.busy and any(page.graph_area.descendants()))
        assert 'gate_log' in page.table_select.options
        assert 'gate_reference_summary' in page.table_select.options
        assert len(page.project.analyses) == 6
        await user.should_see('1 records with unidentified animal')
        await user.should_see('1 DoorStuck messages')
