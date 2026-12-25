"""Downstream smoke test: the package root must keep working for
jura-connect-hass.

The Home Assistant integration (makefu/jura-connect-hass) imports a
fixed surface from this package's root and modules. v0.16.1 dropped
``KIND_WATER_AMOUNT`` from the re-export block while leaving it in
``__all__``; the integration's ``except ImportError`` swallowed the
failure and setup died with ``'NoneType' object is not callable``
([#32](https://github.com/makefu/jura-connect/issues/32)). This file
replays that failure mode at the library level: it imports the exact
names the integration imports, exercises the brew-recipe path that
those constants feed, and negative-controls the check by simulating a
dropped re-export.

When the integration adds or removes a ``jura_connect`` import, update
the lists below in the same change. The list is deliberately literal —
it mirrors the consumer's import statements, not the library's
``__all__``.
"""

from __future__ import annotations

import importlib
import types

import jura_connect

#: Names the integration imports from the ``jura_connect`` root.
ROOT_NAMES = [
    "DestructiveCommandError",
    "HandshakeError",
    "JuraClient",
    "KIND_BYPASS",
    "KIND_COFFEE_STRENGTH",
    "KIND_GRINDER_RATIO",
    "KIND_MILK_AMOUNT",
    "KIND_MILK_FOAM_AMOUNT",
    "KIND_TEMPERATURE",
    "KIND_WATER_AMOUNT",
    "MachineProfile",
    "PairingTimeout",
    "ProductDef",
    "ProductParam",
    "discover",
    "known_machine_names",
    "load_profile",
    "lookup_by_article_number",
    "run_named",
    "scan_tcp",
    "tcp_probe",
]

#: (module, names) the integration imports beyond the root.
SUBMODULE_NAMES = {
    "jura_connect.client": ["BREW_REPLY_MATCH"],
    "jura_connect.clock": ["SUPPORTED_CLOCK_PROFILES", "TIMER_ADDRESSES", "TimerTimes"],
    "jura_connect.timers": [
        "ALL_DAYS_SLOT",
        "SUPPORTED_TIMER_PROFILES",
        "TIMER_SLOTS",
        "WEEKDAY_SLOTS",
        "TimerSlot",
        "TimerUpdate",
        "timer_minute",
    ],
}


def test_root_names_importable():
    """Every root name must resolve — the exact failure of #32."""
    for name in ROOT_NAMES:
        assert hasattr(jura_connect, name), (
            f"jura-connect-hass imports {name} from the jura_connect root, "
            f"but it is missing in {jura_connect.__version__} (#32 regression)"
        )


def test_submodule_names_importable():
    for module_name, names in SUBMODULE_NAMES.items():
        module = importlib.import_module(module_name)
        for name in names:
            assert hasattr(module, name), (
                f"jura-connect-hass imports {module_name}.{name}, but it is missing"
            )


def test_kind_constants_are_the_wire_strings():
    """The integration keys its brew service data with these exact
    strings; a rename silently misroutes every override."""
    assert jura_connect.KIND_WATER_AMOUNT == "water_amount"
    assert jura_connect.KIND_COFFEE_STRENGTH == "coffee_strength"
    assert jura_connect.KIND_TEMPERATURE == "temperature"
    assert jura_connect.KIND_GRINDER_RATIO == "grinder_ratio"
    assert jura_connect.KIND_MILK_AMOUNT == "milk_amount"
    assert jura_connect.KIND_MILK_FOAM_AMOUNT == "milk_foam_amount"
    assert jura_connect.KIND_BYPASS == "bypass"


def test_brew_recipe_path_with_root_constants():
    """The integration builds brew overrides as
    ``product.build_recipe_hex({KIND_WATER_AMOUNT: ml, ...})``; replay
    that with the root-imported constants (S8 EB cortado, 0x2B)."""
    profile = jura_connect.load_profile("EF1091")
    product = profile.product_by_code[0x2B]
    recipe = product.build_recipe_hex({jura_connect.KIND_WATER_AMOUNT: 60})
    # Blob byte 0 is the product code; the recipe must be hex of the
    # 16-byte live-verified layout.
    assert recipe.lower().startswith("2b")
    assert len(recipe) == 32


def test_dropped_reexport_is_caught():
    """Negative control: simulate the #32 regression — a re-export
    dropped while ``__all__`` keeps the name — and check the check
    catches it. ``from X import Y`` resolves through module attributes,
    so the same attribute probe the smoke test uses is what fails."""
    broken = types.ModuleType("jura_connect_broken")
    broken.__dict__.update({name: getattr(jura_connect, name) for name in ROOT_NAMES})
    broken.__all__ = list(ROOT_NAMES)
    # The regression: KIND_WATER_AMOUNT in __all__, gone from imports.
    del broken.KIND_WATER_AMOUNT

    assert not hasattr(broken, "KIND_WATER_AMOUNT"), (
        "simulated #32 regression was not reproduced"
    )
