"""The build adviser's VM fakes must stay private to its function view."""

from contextlib import contextmanager, nullcontext

import pytest

from core import sandbox
from core.build.tests import test_synthesised_javac_hardening as native
from core.llm import cc_agent


@pytest.mark.parametrize("failure", [None, RuntimeError, KeyboardInterrupt],
                         ids=["normal", "error", "interrupt"])
def test_actual_flag_fixture_restores_discovery(tmp_path, failure):
    method = native.BuildDetector._cc_suggest_flags
    runner = cc_agent.run_cc_agent
    available = sandbox.check_agent_vm_available
    helper = native.scoped_function_imports
    entered = []

    @contextmanager
    def checked(consumer, functions, imports):
        assert consumer is not native.build_detector
        assert functions == ("_owned_cc_suggest_flags",)
        assert imports == {"core.llm.cc_agent": cc_agent, "core.sandbox": sandbox}
        assert consumer._owned_cc_suggest_flags.__code__ is method.__code__
        with helper(consumer, functions, imports) as private:
            assert getattr(private, "core.llm.cc_agent") is not cc_agent
            assert getattr(private, "core.sandbox") is not sandbox
            entered.append(private)
            yield private
            if failure:
                raise failure("owned body failure")

    expected = pytest.raises(failure, match="owned body failure") if failure else nullcontext()
    with pytest.MonkeyPatch.context() as owner:
        owner.setattr(native, "scoped_function_imports", checked)
        with expected, pytest.MonkeyPatch.context() as body:
            native.test_cc_suggest_flags_passes_read_confinement(tmp_path, body)
    assert len(entered) == 1
    assert native.BuildDetector._cc_suggest_flags is method
    assert cc_agent.run_cc_agent is runner
    assert sandbox.check_agent_vm_available is available
    assert native.scoped_function_imports is helper
