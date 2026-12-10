"""Live reference hierarchy follows the canonical external-source contract."""
from types import SimpleNamespace

import pytest

from rey_lib.config.applications import Application
from rey_lib.errors.error_utils import ConfigError
from rey_lib.tree import TreeProjection, TreeTraversal, rey_lib_sources
from rey_lib.tree.sources import LIVE_OBJECTS_SOURCE


def refs():
    return {'references': [
        {'id': 'customers', 'application': 'rey_db_admin', 'panel': 'data_workbench',
         'label': 'Customer query', 'modified': False, 'can_close': True},
        {'id': 'orders', 'application': 'rey_db_admin', 'panel': 'data_workbench',
         'label': 'Orders query', 'modified': True, 'can_close': False},
        {'id': 'workflow', 'application': 'workflow_app', 'panel': 'workflow_panel',
         'label': 'Prepare files', 'modified': False, 'can_close': True},
        {'id': 'loader', 'application': 'rey_db_admin', 'panel': 'loader_panel',
         'label': 'Load', 'modified': False, 'can_close': True}], 'selected': 'orders'}


def test_registered_source_requires_a_bound_owner():
    with pytest.raises(ConfigError, match='no bound owner'):
        rey_lib_sources()[LIVE_OBJECTS_SOURCE].children(SimpleNamespace(), {})


def test_panel_type_object_hierarchy_uses_canonical_node_identity():
    state = refs()
    asked = []
    def read(command):
        asked.append(command)
        return state
    projection = TreeProjection()
    root = {'node_key': 'governed-root', 'tree_object_key': LIVE_OBJECTS_SOURCE}
    projection.seed([root])
    traversal = TreeTraversal(None, rey_lib_sources(read))
    panels = traversal.children(None, root, projection)
    assert [row['label'] for row in panels] == ['Data Workbench', 'Loader Panel', 'Workflow Panel']
    assert all(row['node_type'] == 'live_panel' for row in panels)
    objects = traversal.children(None, panels[0], projection)
    assert [row['label'] for row in objects] == ['Customer query', 'Orders query *']
    assert [row['subject_id'] for row in objects] == ['customers', 'orders']
    assert objects[1]['selected'] is True
    assert objects[1]['actionable_in'] == 'modified'
    assert all(row['node_key'] != row['subject_id'] for row in objects)
    assert all(row['parent_node_key'] == panels[0]['node_key'] for row in objects)
    assert all(command == {'command': 'live_references'} for command in asked)


def test_source_returns_unkeyed_records_and_rereads_membership():
    state = refs()
    source = rey_lib_sources(lambda _: state)[LIVE_OBJECTS_SOURCE]
    assert source.state_key({}) is None
    raw = source.children(None, {})
    assert all('node_key' not in row and 'parent_node_key' not in row for row in raw)
    assert all('buttons' not in row and 'panel_controls' not in row for row in raw)
    state['references'] = []
    assert source.children(None, {}) == []


def test_same_panel_collects_objects_across_owning_applications_without_changing_references():
    state = refs()
    state['references'].append({'id': 'source', 'application': 'data_engine', 'panel': 'data_workbench',
                                'label': 'Source query', 'modified': False, 'can_close': True})
    source = rey_lib_sources(lambda _: state)[LIVE_OBJECTS_SOURCE]
    panels = source.children(None, {})
    assert sum(row['label'] == 'Data Workbench' for row in panels) == 1
    assert panels[0]['tree_configuration'] == {'panel': 'data_workbench'}
    children = source.children(None, panels[0])
    assert [row['subject_id'] for row in children] == ['customers', 'orders', 'source']
    assert source.children(None, {'tree_configuration': {'panel': 'ended-panel'}}) == []


def test_live_objects_carry_the_displayed_applications_registered_icons():
    state = refs()
    state['references'].extend([
        {'id': 'data', 'application': 'data_engine', 'panel': 'data_workbench',
         'label': 'Data', 'modified': False, 'can_close': True},
        {'id': 'unmarked', 'application': 'unmarked', 'panel': 'data_workbench',
         'label': 'Unmarked', 'modified': False, 'can_close': True},
        {'id': 'settings', 'application': 'panel_app', 'panel': 'application_panel',
         'label': 'AI settings', 'modified': False, 'can_close': True,
         'subject_reference': {'kind': 'panel', 'subject': 'application.settings',
                               'application_id': 'ai_app'}},
    ])
    ctx = SimpleNamespace(applications=(
        Application(name='rey_db_admin', icon='app.rey_db_admin'),
        Application(name='data_engine', icon='app.data_engine'),
        Application(name='panel_app', icon='app.panel_app'),
        Application(name='ai_app', icon='app.ai_app'),
        Application(name='unmarked'),
    ))
    source = rey_lib_sources(lambda _: state)[LIVE_OBJECTS_SOURCE]
    panels = source.children(ctx, {})
    assert all('icon' not in panel for panel in panels)

    icons = {
        child['subject_id']: child.get('icon')
        for panel in panels
        for child in source.children(ctx, panel)
    }
    assert icons['customers'] == 'app.rey_db_admin'
    assert icons['data'] == 'app.data_engine'
    assert icons['settings'] == 'app.ai_app'
    assert icons['unmarked'] is None


def test_hierarchy_order_is_declared_alphabetically_not_registration_order():
    state = refs()
    state['references'].reverse()
    source = rey_lib_sources(lambda _: state)[LIVE_OBJECTS_SOURCE]
    assert [row['label'] for row in source.children(None, {})] == ['Data Workbench', 'Loader Panel', 'Workflow Panel']
    objects = source.children(None, {'tree_configuration': {'panel': 'data_workbench'}})
    assert [row['label'] for row in objects] == ['Customer query', 'Orders query *']


def test_reordering_live_objects_keeps_the_clicked_key_bound_to_the_same_reference():
    state = refs()
    projection = TreeProjection()
    root = {'node_key': 'governed-root', 'tree_object_key': LIVE_OBJECTS_SOURCE}
    traversal = TreeTraversal(None, rey_lib_sources(lambda _: state))
    def rebuild():
        projection.seed([root])
        panel = next(row for row in traversal.children(None, root, projection)
                     if row['label'] == 'Data Workbench')
        return traversal.children(None, panel, projection)
    first = {row['subject_id']: row['node_key'] for row in rebuild()}
    state['references'].append({'id': 'new', 'application': 'rey_db_admin', 'panel': 'data_workbench',
                                'label': 'A new query', 'modified': False, 'can_close': True})
    state['references'][1]['label'] = 'Renamed orders'
    second = {row['subject_id']: row['node_key'] for row in rebuild()}
    assert second['orders'] == first['orders']
    assert second['customers'] == first['customers']
    assert projection.record(first['orders'])['subject_id'] == 'orders'
    state['references'] = [row for row in state['references'] if row['id'] != 'customers']
    rebuild()
    assert projection.record(first['customers']) is None
    assert projection.record(first['orders'])['subject_id'] == 'orders'
