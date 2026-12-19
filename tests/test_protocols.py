"""What the service needs from Matrix and from the agent gateway, written as protocols: the real
classes have every method they name, with the same parameters."""

import inspect

import pytest

from squads_core.backend import AgentBackend
from squads_core.matrix import Matrix
from squads_core.service import MatrixOps
from squads_core.tokenia import TokeniaClient


@pytest.mark.parametrize("protocol, real", [(MatrixOps, Matrix), (AgentBackend, TokeniaClient)])
def test_the_real_class_has_what_the_protocol_names(protocol, real):
    for name, declared in vars(protocol).items():
        if name.startswith("_") or not callable(declared):
            continue
        assert hasattr(real, name), f"{real.__name__} has no {name}"
        assert list(inspect.signature(declared).parameters) == list(inspect.signature(getattr(real, name)).parameters), name
