"""The package root must keep every public name importable.

``jura_connect.__all__`` is a promise: every name listed there has to
be importable from the package root. v0.16.1 dropped
``KIND_WATER_AMOUNT`` from the ``from .profile import (...)`` block
while leaving it in ``__all__``, so ``from jura_connect import
KIND_WATER_AMOUNT`` raised ``ImportError`` and broke the Home
Assistant integration (makefu/jura-connect#32). The invariant below is
pinned structurally, so a future re-export edit cannot drift
``__all__`` and the imports apart again.
"""

from __future__ import annotations

import jura_connect


def test_every_all_name_is_importable():
    for name in jura_connect.__all__:
        assert hasattr(jura_connect, name), (
            f"{name} is in __all__ but not importable from jura_connect"
        )


def test_recipe_param_kinds_are_importable_from_root():
    """The KIND_* identifiers the Home Assistant integration's brew
    schema is built from, plus every kind the profile module encodes,
    must be importable from the package root."""
    from jura_connect import (  # noqa: F401
        KIND_BYPASS,
        KIND_COFFEE_STRENGTH,
        KIND_GRINDER_RATIO,
        KIND_MILK_AMOUNT,
        KIND_MILK_BREAK,
        KIND_MILK_FOAM_AMOUNT,
        KIND_TEMPERATURE,
        KIND_WATER_AMOUNT,
    )

    assert KIND_WATER_AMOUNT == "water_amount"

    from jura_connect import profile

    for kind in profile.RECIPE_PARAM_KINDS:
        const_name = "KIND_" + kind.upper()
        assert hasattr(profile, const_name), (
            f"recipe-param kind {kind!r} has no {const_name} constant in profile"
        )
        assert const_name in jura_connect.__all__, (
            f"{const_name} is not exported from the package root"
        )
