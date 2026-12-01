import pytest
import web.wizard as mod

CASES = [
    ("wiz_step_snapshot", (1,)),
    ("wiz_draft_persist", (1,)),
    ("wiz_validation_version", (1,)),
    ("wiz_submit_assemble", (1,)),
    ("wiz_dependency_reset", (1,)),
    ("wiz_route_guard", (1,)),
    ("load_wizard", (1,)),
    ("build_wizard", (1,)),
    ("render_wizard", (1,)),
    ("validate_wizard", (1,)),
    ("metrics_wizard", (1,)),
    ("audit_wizard", (1,)),
    ("fallback_wizard", (1,)),
    ("determinism_wizard", (1,)),
    ("replay_wizard", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
