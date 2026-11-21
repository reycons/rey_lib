from types import SimpleNamespace
from rey_lib.config.applications import Application
from rey_lib.inferred_architecture.object_map import ObjectMap


def test_application_retains_its_own_canonical_object_map(monkeypatch):
    calls = []
    def build(application, control):
        calls.append((application, control))
        return SimpleNamespace(projection=lambda:{'subject':{'application':application}})
    monkeypatch.setattr(ObjectMap, 'for_application', staticmethod(build))
    ctx = SimpleNamespace(shared_control=object())
    first, second = Application(name='first'), Application(name='second')
    assert 'map' not in first.projection()
    assert first.application_map(ctx) is first.application_map(ctx)
    assert first.application_map(ctx) is not second.application_map(ctx)
    assert [app for app, _ in calls] == ['first', 'second']
    # The map's flow reads are the shared Control's governed reads (#1360).
    assert [control for _, control in calls] == [ctx.shared_control, ctx.shared_control]
    assert first.projection()['map']['subject']['application'] == 'first'
    assert second.projection()['map']['subject']['application'] == 'second'
