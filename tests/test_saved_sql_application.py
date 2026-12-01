"""Applied metadata uses the existing SQL object/save owner, never execution."""
import pytest
from rey_lib.db.database_query import DatabaseQuery
from rey_lib.errors.error_utils import DatabaseError,ConfigError
from rey_lib.control.control import Control
from tests.test_query_autosave import SavedQueries


def saved(applied):
    store=SavedQueries();store.rows[1]={'saved_query_id':1,'name':'SQL','sql_statement':'SELECT 1','sql_dialect':'postgres','applied':applied,'plan':'Existing evidence','backlog_ids':[]}
    return store,DatabaseQuery.from_saved(store,1)


def test_historical_unknown_is_preserved_and_no_save_on_open():
    store,q=saved(None)
    assert q.applied is None and q.projection()['settings']['applied'] is None
    assert not store.calls


def test_verification_is_explicit_metadata_save_and_retains_text_and_evidence():
    store,q=saved(False)
    q.update(applied=True,plan='Existing evidence\nOwner confirmed verification')
    q.save(store)
    assert store.rows[1]['applied'] is True
    assert store.rows[1]['sql_statement']=='SELECT 1'
    assert q.saved_query_id==1
    assert 'Owner confirmed' in store.rows[1]['plan']
    count=len(store.calls);q.save(store);assert len(store.calls)==count


@pytest.mark.parametrize('change',[{'statement':'SELECT 2'},{'sql_dialect':'mysql'}])
def test_revisions_invalidate_prior_application_without_discarding_evidence(change):
    store,q=saved(True);q.update(**change)
    assert q.applied is False and q.plan=='Existing evidence'
    q.save(store);assert store.rows[1]['applied'] is False


def test_selection_and_reading_edits_do_not_change_application():
    store,q=saved(True);q.update(selection='SELECT 1',rows_per_page=40)
    assert q.applied is True
    q.save(store);assert not store.calls


def test_revert_to_original_exact_text_restores_its_known_application():
    store,q=saved(True);q.update(statement='SELECT 2');q.update(statement='SELECT 1')
    assert q.applied is True
    q.save(store);assert not store.calls


@pytest.mark.parametrize('value',[0,1,'true',[],{}])
def test_applied_is_not_coerced_from_non_boolean_values(value):
    store,q=saved(None)
    with pytest.raises(DatabaseError):q.update(applied=value)
    assert not store.calls


def test_control_refuses_an_unacknowledged_application_update(monkeypatch):
    monkeypatch.setattr('rey_lib.db.connection.ConnectionOwner.configuration_connection',lambda self,ctx:object())
    c=Control.__new__(Control);c._ctx=object();c._signed_in_stored=lambda *a,**k:{'saved_query_id':1,'sql_statement':'SELECT 1','sql_dialect':'postgres','applied':False}
    with pytest.raises(ConfigError,match='applied'):
        c.save_query(1,'SQL','SELECT 1','postgres',applied=True)


@pytest.mark.parametrize('value',[0,1,'true'])
def test_malformed_applied_acknowledgement_is_not_treated_as_boolean(value,monkeypatch):
    monkeypatch.setattr('rey_lib.db.connection.ConnectionOwner.configuration_connection',lambda self,ctx:object())
    c=Control.__new__(Control);c._ctx=object();c._signed_in_stored=lambda *a,**k:{'saved_query_id':1,'sql_statement':'SELECT 1','sql_dialect':'postgres','applied':value}
    with pytest.raises(ConfigError,match='applied'):
        c.save_query(1,'SQL','SELECT 1','postgres')
