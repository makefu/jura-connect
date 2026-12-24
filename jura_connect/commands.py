"""Named-command registry for the WiFi protocol.

Maps user-friendly names (``info``, ``counters``, ``clean``,
``set-pin`` …) onto the underlying wire commands so callers — both
the CLI and library users — never have to remember the hex codes.
The CLI's ``command`` subcommand is a thin shell over :func:`run_named`.

The registry is split into two tiers:

* **Read-only commands** (``info``, ``counters``, ``status``, …) — safe
  to invoke at any time. The CLI lets these through unconditionally.

* **Destructive commands** (``clean``, ``descale``, ``set-pin``, …) —
  these change the machine's physical state, consume supplies, can
  lock you out of the dongle (wrong PIN / WiFi credentials), or kick
  off long-running cycles you cannot abort remotely. They are gated
  behind ``allow_destructive=True`` on :func:`run_named` and the
  matching ``--allow-destructive-commands`` CLI flag. Without the
  flag a :class:`DestructiveCommandError` is raised *before* the
  command reaches the wire.

The ``raw`` command is a single escape hatch that sends an arbitrary
``@…`` frame; it inspects its payload with :func:`match_destructive`
(:data:`DESTRUCTIVE_PREFIXES` plus the exact-match
:data:`DESTRUCTIVE_EXACT`) and is subject to the same gate so the
escape hatch can't be used as an accidental bypass.
"""

from __future__ import annotations

import dataclasses
import datetime
import re
from collections.abc import Callable, Sequence

from . import language, profile, timers
from .client import (
    BARISTA_COUNTER_BANK,
    BREW_REPLY_MATCH,
    DAILY_BARISTA_COUNTER_BANK,
    DAILY_COUNTER_RESET,
    DAILY_PRODUCT_COUNTER_BANK,
    SPECIAL_COUNTER_BANK,
    JuraClient,
)
from .process import (
    NEXT_STEP_COMMAND,
    PROCESS_REPLY_MATCH,
    ProcessCatalogue,
    ProcessError,
    available_processes,
    resolve_accept_command,
)
from .profile import RECIPE_BLOB_BYTES
from .progress import ProgressLog

CommandRunner = Callable[["CommandSpec", JuraClient, "tuple[str, ...]", float], object]


# Wire-level prefixes that mutate the machine. These are the patterns
# both :class:`~jura_connect.simulator.Simulator` refuses-by-default and
# the registry refuses-by-default through the destructive gate.
DESTRUCTIVE_PREFIXES: tuple[bytes, ...] = (
    # The interactive half of a maintenance process: both confirm the
    # step the machine is parked on (WifiCommandProcessAccept) or move
    # it to the next one (WiFiCommandNextProductStep), and both advance
    # a physical cycle that consumes supplies. See docs/PROTOCOL.md
    # §5.11.
    b"@TG:01",  # next step
    b"@TG:04",  # accept (10 of the 89 profiles)
    b"@TG:10",  # accept (78 of the 89 profiles)
    b"@TG:21",  # CappuClean
    b"@TG:23",  # CappuRinse
    b"@TG:24",  # Cleaning
    b"@TG:25",  # Descale
    b"@TG:26",  # FilterChange
    # J.O.E. calls this WifiCommandCancelQualityAssistantStep (bare form
    # skips one step, the 32×F argument skips all). On TT237W it was
    # observed to zero the maintenance counters instead — see the
    # ``skip-quality-step`` danger string. Gated under either reading.
    b"@TG:7E",
    b"@TF:02",  # restart machine
    b"@TF:05",  # zero the <DAILYCOUNTER> banks (irreversible)
    b"@AN:02",  # power off
    b"@TP:",  # start product (brewing)
    b"@HW:",  # write (PIN / SSID / password / dongle name)
    # Coffee timer: schedules an unattended brew. The trailing comma
    # matters — the tuple is byte-prefix matched and the @TM: read
    # space overlaps, so this must catch the *write* form
    # ("@TM:3C,<blob><delay><csum>") without swallowing a plain
    # "@TM:3C" register read. Settings writes are not listed here
    # because they cannot make the machine do anything physical; this
    # one can.
    b"@TM:3C,",
    # Clock/timer writes can cross an unattended event. Commas keep reads ungated.
    b"@TM:05,",
    *(f"@TM:{slot},".encode("ascii") for slot in timers.TIMER_SLOTS),
    # Language download (§5.14). Listed verb by verb on purpose: the
    # reads of the same families — @TT:00 (slot inventory) and @TM:23
    # (max languages) — must stay ungated, and this tuple is matched by
    # byte prefix.
    b"@TS:F1",  # lock the keypad for a language download
    b"@TT:01",  # select the language block that gets overwritten
    b"@TT:02",  # transfer a language record (ASCII)
    b"@TT:03",  # finish the language download
    b"@TT:08",  # transfer a language record (binary)
    b"@TV:81",  # overwrite display line 1
    b"@TV:82",  # overwrite display line 2
    # Dongle firmware OTA (§5.15).
    b"@HB",  # enter dongle bootloader (firmware OTA)
    b"@HO:",  # OTA .dat init packet
    b"@HD:",  # OTA .bin application chunk
    # OTA end — makes the dongle apply the image. Note this is *not* how
    # JuraClient.close() ends a session: that sends an empty frame, the
    # way J.O.E.'s WifiCommandCloseConnection does. See §5.15.
    b"@HE",
    b"@HT:",  # restart the dongle
)

# Destructive wire commands that must be matched *exactly*, not as a
# byte prefix. ``@HU`` starts a milk-cooler firmware update, but ``@HU?``
# is the read-only status/nudge frame :meth:`JuraClient.read_status`
# uses — prefix-matching ``@HU`` would gate that read too.
DESTRUCTIVE_EXACT: tuple[bytes, ...] = (b"@HU",)


def match_destructive(command: str | bytes) -> str | None:
    """Return the destructive pattern ``command`` hits, else ``None``.

    The single place prefix vs. exact matching is decided; the runtime
    gate, the ``raw`` payload inspector and the simulator all go through
    here so they can never disagree about what is dangerous.
    """
    b = (
        command.encode("ascii", errors="replace")
        if isinstance(command, str)
        else command
    )
    b = b.upper()
    for exact in DESTRUCTIVE_EXACT:
        if b == exact:
            return exact.decode("ascii")
    for prefix in DESTRUCTIVE_PREFIXES:
        if b.startswith(prefix):
            return prefix.decode("ascii")
    return None


class CommandError(ValueError):
    """Unknown command name, bad argument, or wrong argument count."""


class DestructiveCommandError(CommandError):
    """Raised when a destructive command is invoked without the explicit gate.

    The exception message embeds the human-readable danger
    description so a CLI can print it directly. Set
    ``allow_destructive=True`` on :func:`run_named` (or pass
    ``--allow-destructive-commands`` on the CLI) to bypass.
    """


@dataclasses.dataclass(slots=True, frozen=True)
class Argument:
    """One positional argument accepted by a :class:`CommandSpec`.

    ``variadic=True`` marks a trailing argument that soaks up zero or
    more values (like ``nargs="*"``). It must be the last argument in a
    :class:`CommandSpec`, and implies ``optional``.
    """

    name: str
    help: str
    optional: bool = False  # if True, the arg may be omitted on the CLI
    variadic: bool = False  # if True, soaks up all remaining values


@dataclasses.dataclass(slots=True, frozen=True)
class CommandSpec:
    """A user-facing command name bound to a wire-level operation."""

    name: str
    description: str
    arguments: tuple[Argument, ...]
    runner: CommandRunner
    destructive: bool = False
    # When ``destructive`` is True, ``danger`` is the human-readable
    # explanation surfaced by :class:`DestructiveCommandError`. Keep it
    # specific: what the command does on the machine *and* what can
    # bite the user (locked out, supplies consumed, irreversible…).
    danger: str | None = None
    # Optional callable that decides destructiveness from the parsed
    # arguments — used by commands that combine a safe read and a
    # destructive write under one name (e.g. ``setting <name>`` reads,
    # ``setting <name> <value>`` writes). Takes the args tuple, returns
    # a danger string when destructive, ``None`` when safe.
    dynamic_danger: Callable[["tuple[str, ...]"], str | None] | None = None
    # Per-invocation option, not a registry declaration: every entry in
    # COMMANDS leaves this False and :meth:`run` hands the runner a copy
    # carrying the caller's value (the same trick the dynamic-danger gate
    # uses). Only the counter-bank runners read it; it asks them to send
    # a bank the machine's XML does not declare. See
    # ``JuraClient.read_counter_bank(probe=...)``.
    probe: bool = False

    def usage(self) -> str:
        if not self.arguments:
            return self.name
        parts = []
        for a in self.arguments:
            if a.variadic:
                parts.append(f"[<{a.name}>...]")
            elif a.optional:
                parts.append(f"[<{a.name}>]")
            else:
                parts.append(f"<{a.name}>")
        return f"{self.name} " + " ".join(parts)

    def run(
        self,
        client: JuraClient,
        args: Sequence[str],
        *,
        timeout: float,
        allow_destructive: bool = False,
        probe: bool = False,
    ) -> CommandResult:
        required = sum(1 for a in self.arguments if not a.optional and not a.variadic)
        has_variadic = any(a.variadic for a in self.arguments)
        upper = float("inf") if has_variadic else len(self.arguments)
        if not required <= len(args) <= upper:
            expected_summary = (
                ", ".join(
                    a.name + ("..." if a.variadic else "?" if a.optional else "")
                    for a in self.arguments
                )
                or "none"
            )
            upper_txt = "∞" if has_variadic else str(len(self.arguments))
            raise CommandError(
                f"{self.name}: expected {required}..{upper_txt} "
                f"argument(s) ({expected_summary}); got {len(args)}"
            )

        # Static gate: the command is destructive by registry declaration.
        if self.destructive and not allow_destructive:
            raise DestructiveCommandError(_format_named_gate(self))

        # Dynamic gate: ``setting <n> <v>`` and ``raw '@TG:24'`` are
        # destructive even though the *command* (setting, raw) is not
        # marked statically. The decision must run before any wire I/O.
        if not allow_destructive:
            if self.dynamic_danger is not None:
                dynamic = self.dynamic_danger(tuple(args))
                if dynamic is not None:
                    raise DestructiveCommandError(
                        _format_named_gate(dataclasses.replace(self, danger=dynamic))
                    )
            if self.name == "raw":
                _ensure_raw_payload_is_safe(args[0])

        spec = dataclasses.replace(self, probe=True) if probe else self
        value = spec.runner(spec, client, tuple(args), timeout)
        return CommandResult(name=self.name, value=value)


@dataclasses.dataclass(slots=True, frozen=True)
class CommandResult:
    """One command's outcome with a uniform pretty-print entry point."""

    name: str
    value: object

    def format(self) -> str:
        formatter = getattr(self.value, "format", None)
        if callable(formatter) and not isinstance(self.value, str):
            return formatter()
        return str(self.value)

    def to_dict(self) -> dict[str, object]:
        """JSON-serialisable representation: ``{"name": ..., "value": ...}``.

        Structured values that expose their own ``to_dict()`` are
        recursed into; plain strings (lock/unlock/raw replies, etc.)
        are passed through verbatim.
        """
        v = self.value
        serialiser = getattr(v, "to_dict", None)
        if callable(serialiser) and not isinstance(v, str):
            value: object = serialiser()
        else:
            value = v
        return {"name": self.name, "value": value}


# --------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------- #


def _ascii_arg(name: str, value: str) -> str:
    if not value:
        raise CommandError(f"{name}: must not be empty")
    if not all(0x20 <= ord(c) < 0x7F for c in value):
        raise CommandError(f"{name}: non-ASCII or control char in {value!r}")
    return value


def _format_named_gate(spec: CommandSpec) -> str:
    danger = spec.danger or (f"{spec.name!r} modifies machine state.")
    return (
        f"'{spec.name}' is a destructive command — {danger}\n"
        "Re-run with --allow-destructive-commands (CLI) or "
        "allow_destructive=True (library) if you really mean it."
    )


def _ensure_raw_payload_is_safe(cmd: str) -> None:
    prefix = match_destructive(cmd)
    if prefix is not None:
        raise DestructiveCommandError(
            f"'raw' targets the destructive wire prefix {prefix!r}.\n"
            "  This can consume cleaning/descaler supplies, lock the\n"
            "  machine into a long-running cycle, persist WiFi or PIN\n"
            "  settings that may make the dongle unreachable until a\n"
            "  factory reset on the machine itself, or overwrite the\n"
            "  dongle's own firmware.\n"
            "Re-run with --allow-destructive-commands if you really mean it."
        )


# --------------------------------------------------------------------- #
# Read-only runners
# --------------------------------------------------------------------- #


def _r_info(_spec, client, _args, timeout):
    return client.read_machine_info(timeout=timeout)


def _r_counters(_spec, client, _args, timeout):
    return client.read_maintenance_counter(timeout=timeout)


def _r_percent(_spec, client, _args, timeout):
    return client.read_maintenance_percent(timeout=timeout)


def _r_status(_spec, client, _args, timeout):
    return client.read_status(timeout=timeout)


def _r_brews(_spec, client, _args, timeout):
    return client.read_product_counters(timeout_per_page=timeout)


def _r_pmode(_spec, client, _args, timeout):
    return client.read_pmode_slots(timeout=timeout)


def _r_lock(_spec, client, _args, _timeout):
    return client.lock_screen()


def _r_unlock(_spec, client, _args, _timeout):
    return client.unlock_screen()


def _r_mem_read(_spec, client, args, timeout):
    addr = _ascii_arg("addr", args[0])
    return client.request(f"@TM:{addr}", match=r"^@tm", timeout=timeout)


def _r_register_read(_spec, client, args, timeout):
    bank = _ascii_arg("bank", args[0])
    return client.request(f"@TR:{bank}", match=r"^@tr", timeout=timeout)


def _r_cancel(_spec, client, _args, timeout):
    """Cancel the product step the machine is currently running.

    ``@TG:FF`` is J.O.E.'s ``WifiCommandCancelProductStep``: the "abort
    this brew / stop the running step" verb, which is why it is *not*
    gated (earlier versions of this library mislabelled it a broad
    reset). The app matches the acknowledgement as ``@tg:FF``; we accept
    any ``@tg`` reply, case-insensitively, because firmware families
    differ in case and trailing payload.
    """
    return client.request("@TG:FF", match=r"(?i)^@tg", timeout=timeout)


def _r_progress(_spec, client, args, timeout):
    """Watch the unsolicited ``@TV:`` stream and decode every frame.

    Read-only: it sends nothing, it only listens. Returns as soon as the
    machine reports ``ENJOY`` (the product is done) or after the watch
    window elapses, whichever comes first.
    """
    seconds = timeout
    if args:
        try:
            seconds = float(args[0])
        except ValueError as exc:
            raise CommandError(
                f"progress: <seconds> must be a number, got {args[0]!r}"
            ) from exc
        if seconds <= 0:
            raise CommandError(f"progress: <seconds> must be > 0, got {args[0]!r}")
    return ProgressLog(frames=tuple(client.follow_progress(timeout=seconds)))


def _r_raw(_spec, client, args, timeout):
    cmd = args[0]
    if not cmd.startswith("@"):
        raise CommandError(f"raw: command must start with '@', got {cmd!r}")
    if not all(0x20 <= ord(c) < 0x7F for c in cmd):
        raise CommandError(f"raw: non-ASCII characters in {cmd!r}")
    # Deliberately matcher-less: the caller invents the command, so
    # nothing here knows what its reply looks like. The matcher-less
    # path means "the machine's next real answer" — it skips the pushed
    # @TF:/@TV: broadcasts and the bare @TB/@TS markers (PROTOCOL.md
    # §5.2), which is exactly what a pass-through wants.
    return client.request(cmd, timeout=timeout)


# --------------------------------------------------------------------- #
# Destructive runners
#
# These stay matcher-less on purpose. Their reply token is not decoded —
# it is echoed to the user verbatim — and it varies across firmware
# families (`@tg:24`, a bare `@tg`, `@an:error` on refusal), so pinning
# a pattern would turn an unexpected-but-informative answer into a
# timeout. The matcher-less path already refuses to bind to a pushed
# frame or a bare @TB/@TS marker (PROTOCOL.md §5.2). `brew` is the
# exception: its reply drives an accept/reject decision, so it matches
# BREW_REPLY_MATCH.
# --------------------------------------------------------------------- #


def _request_or_disconnect(client, cmd, timeout, note):
    """For commands like restart/power-off where the machine drops the
    connection mid-reply. Return ``note`` instead of bubbling the
    ConnectionError so CLI users see something useful."""
    try:
        return client.request(cmd, timeout=timeout)
    except (ConnectionError, OSError):
        return f"({note}: connection closed by machine)"


def _r_clean(_spec, client, _args, timeout):
    return client.request("@TG:24", timeout=timeout)


def _r_descale(_spec, client, _args, timeout):
    return client.request("@TG:25", timeout=timeout)


def _r_filter_change(_spec, client, _args, timeout):
    return client.request("@TG:26", timeout=timeout)


def _r_cappu_clean(_spec, client, _args, timeout):
    return client.request("@TG:21", timeout=timeout)


def _r_cappu_rinse(_spec, client, _args, timeout):
    return client.request("@TG:23", timeout=timeout)


#: Argument J.O.E. appends to ``@TG:7E`` to skip *every* remaining
#: quality-assistant step at once (32 hex F's).
_SKIP_ALL_QUALITY_STEPS = "F" * 32


def _r_skip_quality_step(_spec, client, args, timeout):
    """Send ``@TG:7E`` — one quality-assistant step, or all of them.

    ``scope`` is ``one`` (default, bare ``@TG:7E``) or ``all``
    (``@TG:7E,FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF``), matching J.O.E.'s
    ``WifiCommandCancelQualityAssistantStep``. Both forms are gated:
    the same opcode has been observed zeroing the maintenance counters
    on TT237W.
    """
    scope = (args[0] if args else "one").strip().lower()
    if scope not in ("one", "all"):
        raise CommandError(
            f"skip-quality-step: scope must be 'one' or 'all', got {args[0]!r}"
        )
    cmd = "@TG:7E" if scope == "one" else f"@TG:7E,{_SKIP_ALL_QUALITY_STEPS}"
    return client.request(cmd, timeout=timeout)


def _r_restart(_spec, client, _args, timeout):
    return _request_or_disconnect(client, "@TF:02", timeout, "machine restarting")


def _r_power_off(_spec, client, _args, timeout):
    return _request_or_disconnect(client, "@AN:02", timeout, "machine powering off")


# CLI override alias -> recipe-parameter kind. Two tiers so the help
# text (built from _BREW_KEY_ALIASES) doesn't leak the canonical kind
# names as duplicate keys: friendly aliases first, then every canonical
# kind maps to itself so the full name works too.
_BREW_KEY_ALIASES = {
    "water": profile.KIND_WATER_AMOUNT,
    "ml": profile.KIND_WATER_AMOUNT,
    "strength": profile.KIND_COFFEE_STRENGTH,
    "temp": profile.KIND_TEMPERATURE,
    "milk": profile.KIND_MILK_FOAM_AMOUNT,
    "milk_foam": profile.KIND_MILK_FOAM_AMOUNT,
    "grinder": profile.KIND_GRINDER_RATIO,
    "milk_temp": profile.KIND_MILK_TEMP,
    "foam_temp": profile.KIND_MILK_FOAM_TEMP,
}
_BREW_KEY_TO_KIND = {
    **_BREW_KEY_ALIASES,
    **{kind: kind for kind in profile.RECIPE_PARAM_KINDS},
}

#: A full verbatim recipe blob is 16 bytes = 32 hex chars. Only treat
#: input of at least this length as a raw blob, so short product names
#: that happen to be all-hex ("dec", "feed", "face") stay names.
_VERBATIM_BLOB_MIN_HEX = RECIPE_BLOB_BYTES * 2


def _r_brew(_spec, client, args, timeout):
    """Start a product. Three input forms for ``<product>``:

    * a product name from the machine profile (``espresso``,
      ``hotwater`` — unambiguous prefixes OK) — requires a profile;
    * a 2-hex product code (``0D``) — resolved against the profile;
    * a full recipe blob (32+ hex chars) — sent verbatim, escape hatch
      for firmware variants with a different layout.

    Optional ``param=value`` args override the XML defaults, e.g.
    ``water=220 strength=6 temp=high``. Bare words are preselections
    (``brew espresso double``, ``brew cappuccino extra_shot``) —
    validated against the product's ``<PRESELECTION>`` element and the
    machine's legal ``<COMBINATION>`` rows. Values are validated against
    the profile's catalogue before anything goes on the wire.
    """
    target = _ascii_arg("product", args[0])
    overrides: dict[str, int | str] = {}
    preselections: list[str] = []
    preselect_mask: int | None = None
    for raw in args[1:]:
        key, sep, value = raw.partition("=")
        if not sep or not value:
            # A bare word is a preselection, not a malformed override.
            try:
                preselections.append(profile.canonical_preselection(raw))
            except ValueError as exc:
                raise CommandError(
                    f"brew: {raw!r} is neither a known preselection nor a "
                    f"param=value override (e.g. water=220). {exc}"
                ) from exc
            continue
        key = key.strip().lower()
        if key in ("mask", "preselect_mask"):
            # Raw escape hatch for the preselection mask byte of
            # IntakeF18 machines — UNVERIFIED, see PROTOCOL.md §5.13.
            try:
                preselect_mask = int(value.strip(), 16)
            except ValueError as exc:
                raise CommandError(
                    f"brew: {key} expects a hex byte (e.g. mask=41), got {value!r}"
                ) from exc
            continue
        kind = _BREW_KEY_TO_KIND.get(key)
        if kind is None:
            known = ", ".join(sorted(_BREW_KEY_TO_KIND))
            raise CommandError(f"brew: unknown parameter {key!r}. Known: {known}")
        overrides[kind] = value.strip()

    # A full recipe blob (>= 32 hex chars, even length) is trusted and
    # sent verbatim. Shorter all-hex strings are product codes/names.
    is_blob = (
        bool(re.fullmatch(r"[0-9A-Fa-f]+", target))
        and len(target) % 2 == 0
        and len(target) >= _VERBATIM_BLOB_MIN_HEX
    )
    if is_blob:
        if overrides or preselections or preselect_mask is not None:
            raise CommandError(
                "brew: param=value overrides and preselections cannot be "
                "combined with a raw recipe blob — bake the values into the "
                "blob instead."
            )
        return client.request(f"@TP:{target}", match=BREW_REPLY_MATCH, timeout=timeout)
    if client.profile is None:
        raise CommandError(
            "brew: product names and codes need a machine profile. Pair "
            "with --machine-type <EF_code> (or pass --machine-type to "
            "'command'); see 'jura-connect machine-types'. A full 32-hex "
            "recipe blob is accepted without a profile as an escape hatch."
        )
    try:
        definition = client.resolve_product(target)
        if preselections or preselect_mask is not None:
            plan = client.profile.plan_preselections(
                definition, preselections, mask=preselect_mask
            )
            recipe = plan.build_recipe_hex(overrides)
        else:
            recipe = definition.build_recipe_hex(overrides)
    except ValueError as exc:
        raise CommandError(str(exc)) from exc
    return client.request(f"@TP:{recipe}", match=BREW_REPLY_MATCH, timeout=timeout)


# -- products discovery -------------------------------------------------

#: Recipe kinds whose blob byte is not generally confirmed against hardware.
#: ``KIND_GRINDER_RATIO`` is the one kind with profile-specific
#: exceptions: both endpoint values were physically brewed on a GIGA 6
#: / EF566 (docs/EF566_GRINDER_RATIO.md). Its siblings (EF566V2,
#: EF566UL, EF566ULV2) carry the identical F2 catalogue and can join
#: the set once verified.
_NOT_LIVE_VERIFIED_KINDS = frozenset(
    {
        profile.KIND_BYPASS,
        profile.KIND_GRINDER_RATIO,
        profile.KIND_MILK_BREAK,
        profile.KIND_MILK_FOAM_TEMP,
        profile.KIND_MILK_TEMP,
    }
)
#: Machine codes whose grinder ratio (F2) is live-verified.
_GRINDER_RATIO_LIVE_VERIFIED_CODES = frozenset({"EF566"})
_NOT_LIVE_VERIFIED_CAVEAT = "not live-verified — may misbrew, verify on your hardware"

#: kind -> (unit label, wire-encoding note) for ranged parameters.
_KIND_UNIT: dict[str, tuple[str, str]] = {
    profile.KIND_WATER_AMOUNT: ("ml", "value ÷ 5 = 5 ml wire ticks"),
    profile.KIND_BYPASS: ("ml", "value ÷ 5 = 5 ml wire ticks"),
    profile.KIND_MILK_AMOUNT: ("s", "seconds, sent as-is"),
    profile.KIND_MILK_FOAM_AMOUNT: ("s", "seconds, sent as-is"),
    profile.KIND_MILK_BREAK: ("s", "seconds, sent as-is"),
    profile.KIND_MILK_FOAM_TEMP: (
        "level",
        "high nibble of blob byte 13 (J.O.E. 5.0.1 encoding)",
    ),
    profile.KIND_MILK_TEMP: (
        "level",
        "low nibble of blob byte 13 (J.O.E. 5.0.1 encoding)",
    ),
}


def _cli_keys_for_kind(kind: str) -> tuple[str, ...]:
    """Every ``brew`` param=value key that maps to ``kind`` (short first)."""
    keys = [k for k, v in _BREW_KEY_TO_KIND.items() if v == kind]
    return tuple(sorted(keys, key=lambda k: (len(k), k)))


@dataclasses.dataclass(slots=True, frozen=True)
class ParamInfo:
    """One brewable recipe parameter, described for a CLI user.

    ``cli_keys`` are the ``brew <product> <key>=<value>`` keys that set
    this parameter; ``settable`` is True exactly when it has at least
    one such key. Some product params (e.g. ``milk_amount`` on the S8)
    are reported by the machine XML but are NOT overridable via
    ``brew`` — they carry no CLI key and are shown read-only under
    their kind name. Enumerated params carry ``choices`` (``(name,
    value_hex)`` in menu order); ranged params carry ``minimum`` /
    ``maximum`` / ``step`` with a ``unit`` and ``encoding`` note.
    ``live_verified`` is False for parameters whose wire byte has not
    been confirmed on the selected profile (for example grinder ratio
    outside EF566).
    """

    kind: str
    cli_keys: tuple[str, ...]
    settable: bool  # overridable via `brew` param=value (i.e. has a CLI key)
    default: object  # int|None (ranged) or the default item name (enum)
    default_hex: str | None
    choices: tuple[tuple[str, str], ...]  # (name, value_hex), enum only
    minimum: int | None
    maximum: int | None
    step: int | None
    unit: str | None
    encoding: str | None
    live_verified: bool

    def format(self) -> str:
        # Never emit a blank key column: fall back to the kind name for
        # params with no `brew` CLI alias.
        label = " / ".join(self.cli_keys) if self.settable else self.kind
        if self.choices:
            choices = ", ".join(f"{name}={val}" for name, val in self.choices)
            default = f"{self.default}" if self.default is not None else "-"
            body = f"choices: {choices}"
        else:
            rng = f"{self.minimum}–{self.maximum}" if self.maximum is not None else "?"
            step = f", step {self.step}" if self.step else ""
            unit = f" {self.unit}" if self.unit else ""
            enc = f" ({self.encoding})" if self.encoding else ""
            default = f"{self.default}" if self.default is not None else "-"
            body = f"range {rng}{unit}{step}{enc}"
        if not self.settable:
            annot = "  (read-only: not settable via 'brew')"
        elif not self.live_verified:
            annot = f"  [{_NOT_LIVE_VERIFIED_CAVEAT}]"
        else:
            annot = ""
        return f"    {label:<28} default {default:<8} {body}{annot}"

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "cli_keys": list(self.cli_keys),
            "settable": self.settable,
            "default": self.default,
            "default_hex": self.default_hex,
            "choices": [{"name": n, "value": v} for n, v in self.choices],
            "minimum": self.minimum,
            "maximum": self.maximum,
            "step": self.step,
            "unit": self.unit,
            "encoding": self.encoding,
            "live_verified": self.live_verified,
        }


@dataclasses.dataclass(slots=True, frozen=True)
class ProductInfo:
    """One brewable product, its recipe parameters and preselections.

    ``preselections`` are the bare-word toggles the machine XML declares
    for this product, sorted — ``brew <name> <toggle>``. Some of them
    have no wire encoding on the connected machine's protocol
    generation (J.O.E. shows them and sends nothing); those are listed
    in ``unsendable`` and are refused by ``brew`` rather than silently
    dropped. ``double_code`` / ``double_product`` name the product a
    ``double`` actually brews on an old-T-protocol machine — a
    *different* product, with its own parameters.
    """

    code: int
    name: str  # resolvable snake_case name (what ``brew <name>`` accepts)
    raw_name: str
    params: tuple[ParamInfo, ...]
    preselections: tuple[str, ...] = ()
    unsendable: tuple[str, ...] = ()
    double_code: int | None = None
    double_product: str | None = None

    def _preselect_line(self) -> str:
        if not self.preselections:
            return "    preselections: (none)"
        shown = []
        for name in self.preselections:
            if name in self.unsendable:
                shown.append(f"{name} (declared, but not sendable on this machine)")
            elif name == "double" and self.double_product is not None:
                shown.append(
                    f"double (brews {self.double_product} / 0x{self.double_code:02X})"
                )
            else:
                shown.append(name)
        return f"    preselections: {', '.join(shown)}"

    def format(self) -> str:
        head = f"{self.name}  (0x{self.code:02X})"
        body = [p.format() for p in self.params] or ["    (no adjustable parameters)"]
        return "\n".join([head, *body, self._preselect_line()])

    def to_dict(self) -> dict[str, object]:
        return {
            "code": f"{self.code:02X}",
            "name": self.name,
            "raw_name": self.raw_name,
            "params": [p.to_dict() for p in self.params],
            "preselections": list(self.preselections),
            "unsendable_preselections": list(self.unsendable),
            "double_code": (
                None if self.double_code is None else f"{self.double_code:02X}"
            ),
            "double_product": self.double_product,
        }


@dataclasses.dataclass(slots=True, frozen=True)
class ProductCatalogue:
    """Brewable products of a machine, with allowed parameter values.

    Built from the loaded :class:`~jura_connect.profile.MachineProfile`
    — the same source :meth:`~jura_connect.client.JuraClient.brew` and
    ``resolve_product`` use — so ``name`` is exactly what
    ``brew <name>`` accepts. Only active (brewable) products are listed.
    """

    machine_code: str
    products: tuple[ProductInfo, ...]
    #: Preselection sets the machine allows simultaneously
    #: (``<MULTIPLE_PRESELECTS>``). Empty means one at a time.
    preselect_combinations: tuple[tuple[str, ...], ...] = ()

    def format(self) -> str:
        header = f"{self.machine_code} — {len(self.products)} brewable product(s)"
        blocks = [p.format() for p in self.products]
        if self.preselect_combinations:
            combos = "; ".join("+".join(row) for row in self.preselect_combinations)
        else:
            combos = "(none — one preselection at a time)"
        return "\n\n".join(
            [header, *blocks, f"allowed preselect combinations: {combos}"]
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "machine_code": self.machine_code,
            "products": [p.to_dict() for p in self.products],
            "preselect_combinations": [
                list(row) for row in self.preselect_combinations
            ],
        }


def _param_info(param, *, machine_code: str) -> ParamInfo:
    kind = param.kind
    cli_keys = _cli_keys_for_kind(kind)
    # A param is overridable via `brew` only when it has a CLI key. Some
    # machine-reported params (e.g. milk_amount on the S8) have none.
    settable = bool(cli_keys)
    live = kind not in _NOT_LIVE_VERIFIED_KINDS or (
        kind == profile.KIND_GRINDER_RATIO
        and machine_code in _GRINDER_RATIO_LIVE_VERIFIED_CODES
    )
    unit, encoding = _KIND_UNIT.get(kind, (None, None))
    if param.items:  # enumerated (strength / temperature)
        choices = tuple((it.name, it.value) for it in param.items)
        default_name: str | None = None
        default_hex: str | None = None
        if param.default is not None:
            default_hex = f"{param.default:02X}"
            match = next((it for it in param.items if it.value == default_hex), None)
            default_name = match.name if match is not None else default_hex
        return ParamInfo(
            kind=kind,
            cli_keys=cli_keys,
            settable=settable,
            default=default_name,
            default_hex=default_hex,
            choices=choices,
            minimum=None,
            maximum=None,
            step=None,
            unit=None,
            encoding=None,
            live_verified=live,
        )
    return ParamInfo(
        kind=kind,
        cli_keys=cli_keys,
        settable=settable,
        default=param.default,
        default_hex=None,
        choices=(),
        minimum=param.minimum,
        maximum=param.maximum,
        step=param.step,
        unit=unit,
        encoding=encoding,
        live_verified=live,
    )


def _double_product_name(prof: profile.MachineProfile, code: int | None) -> str | None:
    """Resolvable name of the product a ``double`` preselection brews."""
    if code is None:
        return None
    double = prof.product_by_code.get(code)
    return None if double is None else double.name


def _unsendable_preselections(
    prof: profile.MachineProfile, product: profile.ProductDef
) -> tuple[str, ...]:
    """Preselections the XML declares that this machine cannot express.

    Mirrors the refusals in
    :meth:`~jura_connect.profile.MachineProfile.plan_preselections`, so
    ``products`` never advertises something ``brew`` will reject.
    """
    out = []
    for name in sorted(product.preselections):
        if prof.intake_f18:
            ok = name in profile.PRESELECT_MASK_BITS
        elif name == "double":
            ok = product.double_code in prof.product_by_code
        else:
            ok = name in profile.PRESELECT_LEGACY_BYTES
        if not ok:
            out.append(name)
    return tuple(out)


def _r_products(_spec, client, _args, _timeout):
    prof = client.profile
    if prof is None:
        raise CommandError(
            "products: needs a machine profile. Pair with "
            "--machine-type <EF_code> (or pass --machine-type to "
            "'command'); see 'jura-connect machine-types'."
        )
    products = tuple(
        ProductInfo(
            code=p.code,
            name=p.name,
            raw_name=p.raw_name,
            params=tuple(_param_info(pp, machine_code=prof.code) for pp in p.params),
            preselections=tuple(sorted(p.preselections)),
            unsendable=_unsendable_preselections(prof, p),
            double_code=p.double_code,
            double_product=_double_product_name(prof, p.double_code),
        )
        for p in prof.products
        if p.active
    )
    return ProductCatalogue(
        machine_code=prof.code,
        products=products,
        preselect_combinations=tuple(
            tuple(sorted(row)) for row in prof.preselect_combinations
        ),
    )


# The four @HW: writes and the daily-counter reset below follow the same
# rule as the destructive runners above: reply echoed, not decoded, so no
# matcher. See the block comment there.
def _r_set_pin(_spec, client, args, timeout):
    pin = _ascii_arg("pin", args[0])
    if not pin.isdigit():
        raise CommandError(f"set-pin: PIN must be numeric, got {pin!r}")
    return client.request(f"@HW:01,{pin}", timeout=timeout)


def _r_set_ssid(_spec, client, args, timeout):
    ssid = _ascii_arg("ssid", args[0])
    return client.request(f"@HW:80,{ssid}", timeout=timeout)


def _r_set_password(_spec, client, args, timeout):
    pwd = _ascii_arg("password", args[0])
    return client.request(f"@HW:81,{pwd}", timeout=timeout)


def _r_set_name(_spec, client, args, timeout):
    name = _ascii_arg("name", args[0])
    return client.request(f"@HW:82,{name}", timeout=timeout)


# --------------------------------------------------------------------- #
# Setting (read or write, depending on argv length)
# --------------------------------------------------------------------- #


def _require_profile(client: JuraClient) -> object:
    if client.profile is None:
        raise CommandError(
            "this command needs a MachineProfile. Pair with "
            "--machine-type <EF_code> or pass --machine-type to "
            "'command'. See 'jura-connect machine-types' for the "
            "catalogue."
        )
    return client.profile


def _resolve_setting(profile, name: str):
    """Return the SettingDef for the given user-supplied name.

    Looks up by snake_case identifier first; falls back to a
    case-insensitive substring match so the user can type ``bright``
    instead of ``display_brightness_setting``.
    """
    from .profile import _snake  # local import to dodge cycles

    target = _snake(name)
    catalogue = profile.setting_by_name
    if target in catalogue:
        return catalogue[target]
    # Substring fallback. Bail if ambiguous.
    matches = [s for s in catalogue.values() if target in s.name]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = ", ".join(s.name for s in matches)
        raise CommandError(
            f"setting {name!r} is ambiguous on profile {profile.code}; matches {names}"
        )
    known = ", ".join(sorted(catalogue))
    raise CommandError(
        f"setting {name!r} not known on profile {profile.code}. "
        f"Known: {known or '(none — profile has no MACHINESETTINGS)'}"
    )


def _format_setting_result(definition, raw_value: str) -> str:
    """Render a setting's wire-format value back as a human string.

    For ITEM-driven settings, look the raw hex up in the catalogue and
    surface both the friendly name and the raw hex. For step-sliders,
    parse the hex back into an integer.
    """
    cleaned = raw_value.strip().lstrip(",").upper()
    if definition.kind == "step_slider":
        try:
            n = int(cleaned, 16)
        except ValueError:
            return f"{definition.name} = {cleaned!r} (raw)"
        return f"{definition.name} = {n} (0x{cleaned})"
    item = definition.item_from_hex(cleaned)
    if item is not None:
        return f"{definition.name} = {item.name} (0x{cleaned})"
    return f"{definition.name} = 0x{cleaned} (unknown — not in catalogue)"


def _r_machine_clock(_spec, client, _args, timeout):
    try:
        return client.read_clock(timeout=timeout).isoformat(timespec="minutes")
    except ValueError as exc:
        raise CommandError(str(exc)) from exc


def _local_minute_arg(value: str) -> datetime.time:
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", value):
        raise CommandError("expected local HH:MM, without seconds or timezone")
    try:
        return datetime.time.fromisoformat(value)
    except ValueError as exc:
        raise CommandError(f"expected local HH:MM, got {value!r}") from exc


def _r_set_machine_clock(_spec, client, args, timeout):
    value = _local_minute_arg(args[0])
    try:
        return client.set_clock(value, timeout=timeout)
    except ValueError as exc:
        raise CommandError(str(exc)) from exc


def _r_weekday_timers(_spec, client, _args, timeout):
    try:
        return timers.TimerRead(client.read_weekday_timers(timeout=timeout))
    except ValueError as exc:
        raise CommandError(str(exc)) from exc


def _r_set_weekday_timer(_spec, client, args, timeout):
    value = None if args[1].lower() == "off" else _local_minute_arg(args[1])
    try:
        return client.set_weekday_timer(args[0], value, timeout=timeout)
    except ValueError as exc:
        raise CommandError(str(exc)) from exc


def _r_setting(_spec, client, args, timeout):
    profile = _require_profile(client)
    if not args:
        raise CommandError(
            "setting: expected at least 1 argument (name). "
            "Pass a second argument to write."
        )
    definition = _resolve_setting(profile, args[0])
    if len(args) == 1:
        try:
            raw = client.read_setting(definition.p_argument, timeout=timeout)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        return _format_setting_result(definition, raw)
    # Write path. The destructive gate runs in CommandSpec.run() before
    # we get here, so by this point the user has acknowledged the risk.
    try:
        value_hex = definition.normalise_value(args[1])
    except ValueError as exc:
        raise CommandError(str(exc)) from exc
    try:
        reply = client.write_setting(definition.p_argument, value_hex, timeout=timeout)
    except ValueError as exc:
        raise CommandError(str(exc)) from exc
    if reply.lower().startswith("@an:error"):
        raise CommandError(
            f"setting {definition.name} write was refused by the machine "
            f"(reply: {reply!r}). The value passed client-side validation "
            f"but the firmware rejected it — possibly the setting is "
            f"read-only on this firmware or the catalogue's allowed "
            f"values are stale for your EF code."
        )
    return f"set {definition.name} = 0x{value_hex} (reply: {reply})"


def _r_settings(_spec, client, _args, timeout):
    _require_profile(client)
    try:
        return client.read_all_settings(timeout=timeout)
    except ValueError as exc:
        raise CommandError(str(exc)) from exc


def _r_limits(_spec, client, args, timeout):
    _require_profile(client)
    try:
        return client.read_limit_load(_ascii_arg("product", args[0]), timeout=timeout)
    except ValueError as exc:
        raise CommandError(str(exc)) from exc


# --------------------------------------------------------------------- #
# Counter banks beyond @TR:32 (see docs/PROTOCOL.md §5.5)
# --------------------------------------------------------------------- #


def _read_bank(
    client: JuraClient, bank: str, timeout: float, *, probe: bool = False
) -> object:
    """Read one counter bank, or explain why there is nothing to read.

    ``JuraClient.read_counter_bank`` returns ``None`` both for "your
    machine's profile does not declare this bank" and for "the machine
    answered @tr:00". Neither is an error — most machines have most of
    these banks missing — so the command reports it as text instead of
    raising.

    The two cases are reported apart, because only one of them is
    settled: an undeclared bank was never asked, and the S8 EB proves a
    machine can serve a bank its XML never mentions, so the message
    points at ``--probe``. A bank that answered ``@tr:00`` really is
    absent and there is nothing more to try.
    """
    result = client.read_counter_bank(bank, timeout_per_page=timeout, probe=probe)
    if result is not None:
        return result
    machine = client.profile.code if client.profile is not None else "this machine"
    if (
        not probe
        and client.profile is not None
        and not client.profile.declares_counter_bank(bank)
    ):
        return (
            f"{bank} counter bank: not declared by {machine}, so nothing "
            f"was sent.\nA declaration is a lower bound, not the truth — "
            f"the S8 EB serves @TR:52 without declaring it. Ask the "
            f"machine anyway with --probe (CLI) or probe=True "
            f"(read_counter_bank); see docs/PROTOCOL.md §5.5."
        )
    return f"{machine} does not implement the {bank} counter bank (answered @tr:00)"


def _r_special_counters(spec, client, _args, timeout):
    return _read_bank(client, SPECIAL_COUNTER_BANK, timeout, probe=spec.probe)


def _r_barista_counters(spec, client, _args, timeout):
    return _read_bank(client, BARISTA_COUNTER_BANK, timeout, probe=spec.probe)


def _r_daily_brews(spec, client, _args, timeout):
    return _read_bank(client, DAILY_PRODUCT_COUNTER_BANK, timeout, probe=spec.probe)


def _r_daily_barista_counters(spec, client, _args, timeout):
    return _read_bank(client, DAILY_BARISTA_COUNTER_BANK, timeout, probe=spec.probe)


def _r_reset_daily_counters(_spec, client, _args, timeout):
    return client.request(DAILY_COUNTER_RESET, timeout=timeout)


# --------------------------------------------------------------------- #
# Programmable-recipe (PMode) runners — APK-derived, untested
# --------------------------------------------------------------------- #
#
# The wire prefixes ``@TM:41,`` and ``@TM:42,`` deliberately do NOT go
# into :data:`DESTRUCTIVE_PREFIXES`: that list is matched as a byte
# prefix, and the very same prefixes carry the *reads* (``pmode``,
# ``pmode-product``) — gating them would break the read path. Only the
# payload length tells a read from a write. These commands are gated
# statically instead, exactly like the ``@TM:<arg>,<val><csum>``
# settings write, which is not in the prefix list for the same reason.

#: Shared danger text for both PMode writes.
_PMODE_WRITE_DANGER = (
    "overwrites a user-programmable recipe stored on the machine — the "
    "previous contents of that product's settings (or of that slot) are "
    "gone the moment the machine ACKs, and there is no undo: the "
    "protocol has no read-modify-restore and no factory-default command "
    "for a single slot. Read the current values with 'pmode' / "
    "'pmode-product' first if you want to be able to put them back. The "
    "wire format is derived from the J.O.E. APK and has never been "
    "verified against a real machine."
)

#: A verbatim PMode blob is 17 bytes = 34 hex chars (see
#: :data:`jura_connect.profile.PMODE_BLOB_BYTES`).
_VERBATIM_PMODE_BLOB_HEX = profile.PMODE_BLOB_BYTES * 2


def _pmode_overrides(name: str, args: Sequence[str]) -> dict[str, int | str]:
    """Parse ``param=value`` args with the same keys ``brew`` accepts."""
    overrides: dict[str, int | str] = {}
    for raw in args:
        key, sep, value = raw.partition("=")
        if not sep or not value:
            raise CommandError(
                f"{name}: expected param=value (e.g. water=220), got {raw!r}"
            )
        kind = _BREW_KEY_TO_KIND.get(key.strip().lower())
        if kind is None:
            known = ", ".join(sorted(_BREW_KEY_TO_KIND))
            raise CommandError(f"{name}: unknown parameter {key!r}. Known: {known}")
        overrides[kind] = value.strip()
    return overrides


def _r_pmode_product(_spec, client, args, timeout):
    product = _ascii_arg("product", args[0])
    try:
        stored = client.read_pmode_product(product, timeout=timeout)
    except ValueError as exc:
        raise CommandError(str(exc)) from exc
    if stored is None:
        # @tm:C1 — the same "this firmware doesn't expose it" shape the
        # `pmode` command reports for @tm:C2, not an error.
        return (
            f"pmode-product: the machine answered @tm:C1 for {product!r} "
            "(= 'product programming is not supported'). This firmware "
            "does not expose per-product PMode settings over WiFi."
        )
    return stored


def _r_pmode_set_product(_spec, client, args, timeout):
    overrides = _pmode_overrides("pmode-set-product", args[1:])
    try:
        return client.write_pmode_product(
            _ascii_arg("product", args[0]), overrides, timeout=timeout
        )
    except ValueError as exc:
        raise CommandError(str(exc)) from exc


def _r_pmode_set_slot(_spec, client, args, timeout):
    raw_slot = _ascii_arg("slot", args[0])
    try:
        slot = int(raw_slot, 0)
    except ValueError as exc:
        raise CommandError(
            f"pmode-set-slot: slot must be a decimal or 0x-hex index, got {raw_slot!r}"
        ) from exc
    overrides = _pmode_overrides("pmode-set-slot", args[2:])
    try:
        return client.write_pmode_slot(
            slot, _ascii_arg("product", args[1]), overrides, timeout=timeout
        )
    except ValueError as exc:
        raise CommandError(str(exc)) from exc


# --------------------------------------------------------------------- #
# Interactive maintenance processes (see docs/PROTOCOL.md §5.11)
# --------------------------------------------------------------------- #


def _seconds_arg(name: str, args: tuple[str, ...], default: float) -> float:
    """Parse an optional trailing ``<seconds>`` argument."""
    if not args or not args[0].strip():
        return default
    try:
        seconds = float(args[0])
    except ValueError as exc:
        raise CommandError(
            f"{name}: <seconds> must be a number, got {args[0]!r}"
        ) from exc
    if seconds <= 0:
        raise CommandError(f"{name}: <seconds> must be > 0, got {args[0]!r}")
    return seconds


def _r_processes(_spec, client, _args, _timeout):
    """List the maintenance processes the machine declares (no I/O)."""
    return ProcessCatalogue(
        processes=available_processes(client.profile),
        machine=client.profile.code if client.profile is not None else None,
    )


def _r_process_watch(_spec, client, args, timeout):
    """Decode the machine's pushed state stream. Sends nothing."""
    seconds = _seconds_arg("process-watch", args, timeout)
    return client.watch_process(timeout=seconds)


def _r_process_start(_spec, client, args, timeout):
    """Send one process's ExecuteCommand and hand back the raw reply.

    Deliberately non-strict: a machine that refuses (``@an:error``) is
    reported rather than raised on, so the caller sees what it said.
    """
    try:
        runner = client.process_runner(args[0])
        return runner.start(timeout=timeout, strict=False)
    except ProcessError as exc:
        raise CommandError(str(exc)) from exc


def _r_process_run(_spec, client, args, timeout):
    """Start a process and drive it to the end, confirming every prompt."""
    seconds = _seconds_arg("process-run", args[1:], max(timeout, 900.0))
    try:
        runner = client.process_runner(args[0])
        reply = runner.start(timeout=timeout, strict=False)
        if not runner.started:
            # The machine refused the start; there is no cycle to follow.
            return reply
        return runner.follow(
            timeout=seconds, step_timeout=min(seconds, 120.0), auto_accept=True
        )
    except ProcessError as exc:
        raise CommandError(str(exc)) from exc


def _r_process_accept(_spec, client, args, timeout):
    """Confirm the state the machine is parked on (``@TG:10``/``@TG:04``)."""
    try:
        wire = resolve_accept_command(args[0] if args else None, client.profile)
    except ProcessError as exc:
        raise CommandError(str(exc)) from exc
    return client.request(wire, match=PROCESS_REPLY_MATCH, timeout=timeout)


def _r_process_next(_spec, client, _args, timeout):
    """Advance to the next step (``@TG:01``); ``@tg:00`` means rejected."""
    return client.request(NEXT_STEP_COMMAND, match=PROCESS_REPLY_MATCH, timeout=timeout)


# --------------------------------------------------------------------- #
# Coffee timer runners
# --------------------------------------------------------------------- #

#: ``<when>`` given as a plain number, or a number plus a unit suffix.
#: A bare number means minutes — the unit a human reaches for when they
#: say "coffee in 45".
_WHEN_DELAY_RE = re.compile(r"^(\d+)\s*(s|m|h)?$", re.IGNORECASE)
_WHEN_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600}


def _parse_coffee_timer_when(text: str) -> dict[str, object]:
    """Turn the CLI's ``<when>`` into a :meth:`JuraClient.schedule_brew` kwarg.

    ``"07:30"`` is a wall-clock target; ``"45"`` / ``"45m"`` / ``"2h"``
    / ``"900s"`` are relative delays.
    """
    value = text.strip()
    if ":" in value:
        return {"at": value}
    m = _WHEN_DELAY_RE.match(value)
    if m is None:
        raise CommandError(
            f"coffee-timer: <when> must be a wall-clock time ('07:30') or a "
            f"delay ('45', '45m', '2h', '900s'); got {text!r}"
        )
    return {"delay": int(m.group(1)) * _WHEN_UNIT_SECONDS[(m.group(2) or "m").lower()]}


def _r_coffee_timer(_spec, client, args, timeout):
    """Schedule a product for later. ``<product>`` takes the same three
    forms ``brew`` does (profile name, 2-hex code, or a full recipe blob
    used verbatim); ``<when>`` is a wall-clock time or a relative delay.
    """
    target = _ascii_arg("product", args[0])
    when = _parse_coffee_timer_when(_ascii_arg("when", args[1]))
    overrides: dict[str, int | str] = {}
    for raw in args[2:]:
        key, sep, value = raw.partition("=")
        if not sep or not value:
            raise CommandError(
                f"coffee-timer: expected param=value (e.g. water=220), got {raw!r}"
            )
        kind = _BREW_KEY_TO_KIND.get(key.strip().lower())
        if kind is None:
            known = ", ".join(sorted(_BREW_KEY_TO_KIND))
            raise CommandError(
                f"coffee-timer: unknown parameter {key!r}. Known: {known}"
            )
        overrides[kind] = value.strip()

    is_blob = (
        bool(re.fullmatch(r"[0-9A-Fa-f]+", target))
        and len(target) % 2 == 0
        and len(target) >= _VERBATIM_BLOB_MIN_HEX
    )
    if is_blob and overrides:
        raise CommandError(
            "coffee-timer: param=value overrides cannot be combined with a "
            "raw recipe blob — bake the values into the blob instead."
        )
    if not is_blob and client.profile is None:
        raise CommandError(
            "coffee-timer: product names and codes need a machine profile. "
            "Pair with --machine-type <EF_code> (or pass --machine-type to "
            "'command'); see 'jura-connect machine-types'. A full 32-hex "
            "recipe blob is accepted without a profile as an escape hatch."
        )
    try:
        if is_blob:
            return client.schedule_brew(recipe=target, timeout=timeout, **when)
        return client.schedule_brew(
            target, overrides=overrides, timeout=timeout, **when
        )
    except ValueError as exc:
        raise CommandError(str(exc)) from exc


def _r_coffee_timer_time(_spec, client, args, timeout):
    try:
        return client.send_coffee_timer_time(
            _ascii_arg("time", args[0]), timeout=timeout
        )
    except ValueError as exc:
        raise CommandError(str(exc)) from exc


# --------------------------------------------------------------------- #
# Language-download runners (docs/PROTOCOL.md §5.14)
# --------------------------------------------------------------------- #


def _r_languages(_spec, client, _args, timeout):
    return client.read_language_inventory(timeout=timeout)


def _r_language_lock(_spec, client, _args, timeout):
    return client.language_lock(timeout=timeout)


def _r_language_display(_spec, client, args, timeout):
    line1 = _ascii_arg("line1", args[0])
    line2 = _ascii_arg("line2", args[1]) if len(args) > 1 else ""
    replies = client.set_language_display(line1, line2, timeout=timeout)
    return " ".join(replies)


def _load_language_payload(source: str) -> language.LanguagePayload:
    """Accept a path to an S-record file, or an inline S-record blob.

    Tries the filesystem first — a path is by far the common case, and
    an inline blob is never a readable file name.
    """
    try:
        with open(source, encoding="ascii") as fh:
            text = fh.read()
    except (OSError, ValueError):
        text = source
    try:
        return language.LanguagePayload.from_srec(text, name=source)
    except ValueError as exc:
        raise CommandError(
            f"language-download: {source!r} is neither a readable S-record "
            f"file nor an S-record blob: {exc}"
        ) from exc


def _r_language_download(_spec, client, args, timeout):
    payload = _load_language_payload(args[0])
    block = args[1].upper() if len(args) > 1 else None
    try:
        return client.download_language(payload, block=block, timeout=timeout)
    except language.LanguageDownloadError as exc:
        raise CommandError(str(exc)) from exc


# --------------------------------------------------------------------- #
# Firmware / milk cooler runners
# --------------------------------------------------------------------- #


def _r_milk_cooler_status(_spec, client, _args, timeout):
    return client.read_milk_cooler_status(timeout=timeout)


def _r_milk_cooler_update(_spec, client, _args, timeout):
    # Returns the raw reply (``@hu:ok`` / ``@hu:busy`` / ``@an:error``);
    # the polling loop and the decoded result type live in
    # :mod:`jura_connect.firmware` for library callers who want them.
    return client.request("@HU", match=r"(?i)^(@hu:|@an:error)", timeout=timeout)


def _r_restart_dongle(_spec, client, _args, timeout):
    try:
        return client.request("@HT:3", match=r"(?i)^(@ht|@an:error)", timeout=timeout)
    except (ConnectionError, OSError):
        return "(dongle restarting: connection closed by machine)"


# --------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------- #


_SPECS: tuple[CommandSpec, ...] = (
    # ---- read-only ------------------------------------------------------
    CommandSpec(
        name="info",
        description="full read-only snapshot (status + counters + percent)",
        arguments=(),
        runner=_r_info,
    ),
    CommandSpec(
        name="counters",
        description="maintenance counters (@TG:43)",
        arguments=(),
        runner=_r_counters,
    ),
    CommandSpec(
        name="percent",
        description="maintenance percent indicators (@TG:C0)",
        arguments=(),
        runner=_r_percent,
    ),
    CommandSpec(
        name="status",
        description="parsed status / active alerts (waits for a pushed @TF: frame)",
        arguments=(),
        runner=_r_status,
    ),
    CommandSpec(
        name="brews",
        description="per-product brew counters (@TR:32 paginated; 16 pages)",
        arguments=(),
        runner=_r_brews,
    ),
    CommandSpec(
        name="products",
        description=(
            "list brewable products and their allowed 'brew' param=value "
            "ranges/choices (from the machine profile; no machine I/O)"
        ),
        arguments=(),
        runner=_r_products,
    ),
    CommandSpec(
        name="pmode",
        description="programmable-mode slots (@TM:50 + @TM:42); empty on the S8 EB",
        arguments=(),
        runner=_r_pmode,
    ),
    CommandSpec(
        name="lock",
        description="lock the front-panel display (@TS:01)",
        arguments=(),
        runner=_r_lock,
    ),
    CommandSpec(
        name="unlock",
        description="unlock the front-panel display (@TS:00)",
        arguments=(),
        runner=_r_unlock,
    ),
    CommandSpec(
        name="mem-read",
        description="read a memory/setting slot (@TM:<addr>); firmware-specific",
        arguments=(Argument("addr", "hex slot identifier, e.g. 50"),),
        runner=_r_mem_read,
    ),
    CommandSpec(
        name="register-read",
        description=(
            "read a register bank (@TR:<bank>); firmware-specific — "
            "TT237W answers a page-less bank read with nothing at all, "
            "so this blocks for the full timeout; use "
            "raw '@TR:<bank>,<page>'"
        ),
        arguments=(Argument("bank", "hex bank id, e.g. 32"),),
        runner=_r_register_read,
    ),
    CommandSpec(
        name="cancel",
        description="cancel the running product step (@TG:FF); the 'abort this brew' verb",
        arguments=(),
        runner=_r_cancel,
    ),
    CommandSpec(
        name="raw",
        description="send a verbatim '@…' command; payload checked against the destructive set",
        arguments=(Argument("frame", "command frame, e.g. '@TG:43'"),),
        runner=_r_raw,
    ),
    CommandSpec(
        name="machine-clock",
        description="read the local EF566/EF1065 machine clock (not a coffee timer)",
        arguments=(),
        runner=_r_machine_clock,
    ),
    CommandSpec(
        name="set-machine-clock",
        description="[destructive] set the EF566/EF1065 machine clock to local HH:MM",
        arguments=(Argument("time", "local HH:MM, without seconds or timezone"),),
        runner=_r_set_machine_clock,
        destructive=True,
        danger=(
            "changes the machine clock and can cross scheduled on/off events. "
            "Check the machine date and timer schedule first; the machine's "
            "clock menu can correct it. After an uncertain reply, read back "
            "instead of retrying the write."
        ),
    ),
    CommandSpec(
        name="weekday-timers",
        description="read EF566/EF1065 weekday and all-days switch-on/off timers",
        arguments=(),
        runner=_r_weekday_timers,
    ),
    CommandSpec(
        name="set-weekday-timer",
        description="[destructive] change one EF566/EF1065 weekday switch-on time",
        arguments=(
            Argument("weekday", "monday through sunday"),
            Argument("time", "local HH:MM or off"),
        ),
        runner=_r_set_weekday_timer,
        destructive=True,
        danger=(
            "changes an unattended switch-on time. Switch-off and other days "
            "are preserved. Use the machine's timer menu to restore it; read "
            "back before retrying any uncertain write."
        ),
    ),
    CommandSpec(
        name="setting",
        description=(
            "read or write one machine setting ('hardness', 'language', "
            "'units', 'auto_off', 'brightness', 'milk_rinsing', "
            "'frother_instructions' on the S8 EB / EF1091); the second "
            "arg writes and is gated"
        ),
        arguments=(
            Argument("name", "setting identifier (substring match OK)"),
            Argument("value", "value to write; omit for read", optional=True),
        ),
        runner=_r_setting,
        dynamic_danger=lambda args: (
            None
            if len(args) < 2
            else (
                "writes a machine setting via @TM:<arg>,<val><checksum>. "
                "The value passes client-side validation against the "
                "machine's XML catalogue (kind, range, allowed items), "
                "but Jura's firmware can still refuse it. A bad write to "
                "language or brightness is easily reversed; a bad "
                "auto-off / hardness can survive on the machine after "
                "this CLI exits."
            )
        ),
    ),
    # ---- destructive ----------------------------------------------------
    CommandSpec(
        name="clean",
        description="[destructive] start coffee-system cleaning cycle (@TG:24)",
        arguments=(),
        runner=_r_clean,
        destructive=True,
        danger=(
            "starts a real cleaning cycle (~5 min) that consumes a cleaning "
            "tablet and locks the machine until the cycle finishes. There is "
            "no remote 'abort'."
        ),
    ),
    CommandSpec(
        name="descale",
        description="[destructive] start descaling cycle (@TG:25)",
        arguments=(),
        runner=_r_descale,
        destructive=True,
        danger=(
            "starts a real descaling cycle (30+ min). The machine expects "
            "descaler solution in the water tank — running this without "
            "descaler can damage the boiler. Cannot be aborted remotely."
        ),
    ),
    CommandSpec(
        name="filter-change",
        description="[destructive] run water-filter change procedure (@TG:26)",
        arguments=(),
        runner=_r_filter_change,
        destructive=True,
        danger=(
            "starts the water-filter change procedure; the machine expects "
            "a fresh filter to be installed in the tank."
        ),
    ),
    CommandSpec(
        name="cappu-clean",
        description="[destructive] start cappuccino-system cleaning (@TG:21)",
        arguments=(),
        runner=_r_cappu_clean,
        destructive=True,
        danger=(
            "starts the cappuccino-system cleaning cycle; consumes a milk-"
            "system cleaning tablet and produces hot soapy water at the "
            "cappuccino spout — make sure a container is in place."
        ),
    ),
    CommandSpec(
        name="cappu-rinse",
        description="[destructive] rinse the milk system (@TG:23)",
        arguments=(),
        runner=_r_cappu_rinse,
        destructive=True,
        danger=(
            "rinses the milk system with hot water at the cappuccino spout "
            "— make sure a container is in place."
        ),
    ),
    CommandSpec(
        name="skip-quality-step",
        description=(
            "[destructive] skip a quality-assistant step (@TG:7E); "
            "'all' skips every remaining step. Has also been seen to "
            "zero the maintenance counters"
        ),
        arguments=(
            Argument(
                "scope",
                "'one' (default) sends bare @TG:7E; 'all' sends the "
                "@TG:7E,FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF skip-everything form",
                optional=True,
            ),
        ),
        runner=_r_skip_quality_step,
        destructive=True,
        danger=(
            "@TG:7E has two known readings and we cannot tell them apart "
            "without firing it. In the J.O.E. Android app it is "
            "WifiCommandCancelQualityAssistantStep — it skips one "
            "quality-assistant step ('all' skips every remaining one), "
            "so the machine stops asking for a service it believes is "
            "due. On a TT237W S8 EB an accidental @TG:7E instead zeroed "
            "every maintenance counter (cleaning / descale / filter), "
            "leaving the machine with no record of when it was last "
            "serviced. Both outcomes are irreversible — there is no undo "
            "and no way to restore the previous counter values."
        ),
    ),
    CommandSpec(
        name="restart",
        description="[destructive] reboot the WiFi dongle (@TF:02)",
        arguments=(),
        runner=_r_restart,
        destructive=True,
        danger=(
            "reboots the WiFi dongle, killing the current TCP session. The "
            "machine itself stays on, but you'll need to reconnect and any "
            "in-flight commands are lost."
        ),
    ),
    CommandSpec(
        name="power-off",
        description="[destructive] standby command (@AN:02); likely no-op on WiFi",
        arguments=(),
        runner=_r_power_off,
        destructive=True,
        danger=(
            "tries to put the machine into standby via @AN:02 — but this "
            "is a UART / Bluetooth-era command the J.O.E. Android app "
            "does NOT use over WiFi. Live testing against TT237W "
            "(S8 EB) shows the dongle silently ignores it: the request "
            "lands but the machine stays on. Kept in the registry for "
            "completeness; if it actually starts working on your "
            "firmware, please open an issue with the model + firmware "
            "string."
        ),
    ),
    CommandSpec(
        name="brew",
        description=(
            "[destructive] start brewing a product (@TP:<recipe blob>); "
            "run 'products' to discover valid names and param=value ranges"
        ),
        arguments=(
            Argument(
                "product",
                "profile product name ('espresso', 'hotwater'…; prefix "
                "OK), 2-hex product code, or a full recipe blob (32+ hex). "
                "Run 'products' to list valid names",
            ),
            Argument(
                "param=value|preselection",
                "recipe override(s): water=<ml> strength=<level> "
                "temp=<low|normal|high> milk=<s> milk_break=<s> "
                "bypass=<ml> milk_temp=<level> foam_temp=<level> "
                "(milk temperatures only on Z10-class profiles); "
                "defaults come from the machine XML. Bare "
                "words are preselections (double, extra_shot, powder, "
                "cold_brew, light_brew, sweet_foam); mask=<hex> forces "
                "the raw preselection mask byte. Run 'products' for "
                "each product's allowed values and preselections",
                optional=True,
                variadic=True,
            ),
        ),
        runner=_r_brew,
        destructive=True,
        danger=(
            "immediately starts brewing the given product. The machine "
            "will draw water, run the grinder, and dispense at the "
            "spout — make sure a suitable cup is in place; there is no "
            "remote abort. Quantities are validated against the machine "
            "XML, but a wrong product still wastes beans, water, or milk."
        ),
    ),
    CommandSpec(
        name="set-pin",
        description="[destructive] write a new front-panel PIN (@HW:01,<pin>)",
        arguments=(Argument("pin", "new numeric PIN, e.g. 1234"),),
        runner=_r_set_pin,
        destructive=True,
        danger=(
            "writes a new front-panel PIN. Forgetting or mistyping the "
            "value can lock you out of the machine's UI until a factory "
            "reset on the machine itself."
        ),
    ),
    CommandSpec(
        name="set-ssid",
        description="[destructive] write a new WiFi SSID for the dongle (@HW:80,<ssid>)",
        arguments=(Argument("ssid", "new WiFi network name"),),
        runner=_r_set_ssid,
        destructive=True,
        danger=(
            "writes a new WiFi SSID. If the network does not exist, or the "
            "SSID is typed wrong, the dongle goes offline and the only "
            "recovery is a factory reset on the machine itself — you cannot "
            "fix it from this side."
        ),
    ),
    CommandSpec(
        name="set-password",
        description="[destructive] write a new WiFi password (@HW:81,<pwd>)",
        arguments=(Argument("password", "new WiFi password"),),
        runner=_r_set_password,
        destructive=True,
        danger=(
            "writes a new WiFi password. A wrong value leaves the dongle "
            "unable to associate and only recoverable via a factory reset "
            "on the machine itself."
        ),
    ),
    CommandSpec(
        name="set-name",
        description="[destructive] rename the dongle (@HW:82,<name>)",
        arguments=(Argument("name", "new dongle name (shown in discovery)"),),
        runner=_r_set_name,
        destructive=True,
        danger=(
            "renames the dongle. Persistent across reboots; cosmetic only "
            "but still a write to the device, so behind the gate by default."
        ),
    ),
    # ---- read-only (appended) -------------------------------------------
    CommandSpec(
        name="progress",
        description=(
            "watch the machine's @TV: product-progress stream and decode "
            "it (read-only; stops on the ENJOY frame or after <seconds>)"
        ),
        arguments=(
            Argument(
                "seconds",
                "how long to watch before giving up; defaults to the command timeout",
                optional=True,
            ),
        ),
        runner=_r_progress,
    ),
    # ---- counter banks beyond @TR:32 ------------------------------------
    CommandSpec(
        name="special-counters",
        description=(
            "special counter bank (@TR:52 paginated; 4 pages) — cold brew, "
            "sweet foam & friends; declared by 14 of the 89 profiles"
        ),
        arguments=(),
        runner=_r_special_counters,
    ),
    CommandSpec(
        name="barista-counters",
        description=(
            "barista counter bank (@TR:34 paginated) — declared by 4 "
            "profiles; not read by the J.O.E. app, so untested on hardware"
        ),
        arguments=(),
        runner=_r_barista_counters,
    ),
    CommandSpec(
        name="daily-brews",
        description=(
            "per-product brew counters since the last daily reset "
            "(@TR:42 paginated); not read by the J.O.E. app"
        ),
        arguments=(),
        runner=_r_daily_brews,
    ),
    CommandSpec(
        name="daily-barista-counters",
        description=(
            "barista counters since the last daily reset (@TR:44 "
            "paginated); not read by the J.O.E. app"
        ),
        arguments=(),
        runner=_r_daily_barista_counters,
    ),
    CommandSpec(
        name="reset-daily-counters",
        description="[destructive] zero the daily counter banks (@TF:05)",
        arguments=(),
        runner=_r_reset_daily_counters,
        destructive=True,
        danger=(
            "irreversibly zeroes every <DAILYCOUNTER> bank (@TR:42..@TR:45 "
            "— today's brews per product). The machine keeps its lifetime "
            "counters, but the daily numbers are gone with no undo: read "
            "'daily-brews' first if you want to keep them. The command is "
            "the XML's own Reset verb; no J.O.E. code path sends it, so "
            "what a real machine does with it has never been observed."
        ),
    ),
    # ---- read-only, appended ------------------------------------------
    CommandSpec(
        name="settings",
        description=(
            "read every machine setting; tries the XML's batch bank "
            "(@TM:00,FC) and falls back to one @TM:<arg> per setting — "
            "the S8 EB rejects the bank, so the fallback is the normal "
            "path there"
        ),
        arguments=(),
        runner=_r_settings,
    ),
    CommandSpec(
        name="limits",
        description=(
            "live per-product parameter limits (@TM:60); the ranges the "
            "machine allows right now, as opposed to the XML's static ones"
        ),
        arguments=(Argument("product", "product name or 2-hex code"),),
        runner=_r_limits,
    ),
    # ---- programmable recipes (PMode) -----------------------------------
    CommandSpec(
        name="pmode-product",
        description=(
            "read one product's stored programmable-recipe settings "
            "(@TM:41,<code>); the S8 EB refuses it (@tm:C1), so the "
            "populated decode stays APK-derived and untested"
        ),
        arguments=(Argument("product", "profile product name or 2-hex code"),),
        runner=_r_pmode_product,
    ),
    CommandSpec(
        name="pmode-set-product",
        description=(
            "[destructive] overwrite a product's programmable-recipe "
            "settings (@TM:41,<blob>)"
        ),
        arguments=(
            Argument(
                "product",
                "profile product name, 2-hex code, or a full "
                f"{_VERBATIM_PMODE_BLOB_HEX}-hex blob sent verbatim",
            ),
            Argument(
                "param=value",
                "recipe override(s), same keys as 'brew'; defaults come "
                "from the machine XML",
                optional=True,
                variadic=True,
            ),
        ),
        runner=_r_pmode_set_product,
        destructive=True,
        danger=_PMODE_WRITE_DANGER,
    ),
    CommandSpec(
        name="pmode-set-slot",
        description=(
            "[destructive] assign a product (with settings) to a "
            "programmable-recipe slot (@TM:42,<slot>,<blob>)"
        ),
        arguments=(
            Argument("slot", "slot index, decimal or 0x-prefixed hex"),
            Argument(
                "product",
                "profile product name, 2-hex code, or a full "
                f"{_VERBATIM_PMODE_BLOB_HEX}-hex blob sent verbatim",
            ),
            Argument(
                "param=value",
                "recipe override(s), same keys as 'brew'",
                optional=True,
                variadic=True,
            ),
        ),
        runner=_r_pmode_set_slot,
        destructive=True,
        danger=_PMODE_WRITE_DANGER,
    ),
    # ---- interactive processes ----
    CommandSpec(
        name="processes",
        description=(
            "list the maintenance processes this machine declares "
            "(from the machine profile; no machine I/O)"
        ),
        arguments=(),
        runner=_r_processes,
    ),
    CommandSpec(
        name="process-watch",
        description=(
            "decode the machine's pushed maintenance-state stream "
            "(read-only; names each @TV: state via the machine XML)"
        ),
        arguments=(
            Argument(
                "seconds",
                "how long to watch before giving up; defaults to the command timeout",
                optional=True,
            ),
        ),
        runner=_r_process_watch,
    ),
    CommandSpec(
        name="process-start",
        description=(
            "[destructive] start a maintenance process and return the "
            "machine's acknowledgement (run 'processes' for the names)"
        ),
        arguments=(
            Argument(
                "process",
                "cleaning, descale, filter_change, cappu_clean, "
                "cappu_rinse, coffee_rinse",
            ),
        ),
        runner=_r_process_start,
        destructive=True,
        danger=(
            "starts a real maintenance cycle on the machine. Depending on "
            "the process this consumes a cleaning tablet or descaler, runs "
            "for minutes with the machine locked, and dispenses hot liquid "
            "— put a container under the spouts first. The machine then "
            "waits for confirmations ('process-accept'); leaving it parked "
            "mid-cycle can only be undone at the machine or with 'cancel'."
        ),
    ),
    CommandSpec(
        name="process-run",
        description=(
            "[destructive] start a maintenance process and follow its "
            "state machine to the end, confirming every prompt"
        ),
        arguments=(
            Argument("process", "cleaning, descale, filter_change, …"),
            Argument(
                "seconds",
                "overall deadline for the run; defaults to 900",
                optional=True,
            ),
        ),
        runner=_r_process_run,
        destructive=True,
        danger=(
            "starts a real maintenance cycle AND auto-confirms every step "
            "it asks for, unattended. Every confirmation advances the "
            "physical cycle — tablets and descaler are consumed, hot "
            "liquid is dispensed, and there is no undo. Only run this with "
            "the machine physically prepared (tray emptied, tablet in, "
            "container under the spout)."
        ),
    ),
    CommandSpec(
        name="process-accept",
        description=(
            "[destructive] confirm the maintenance step the machine is "
            "waiting on (@TG:10 / @TG:04, whichever its XML declares)"
        ),
        arguments=(
            Argument(
                "command",
                "accept command (@TG:10 / @TG:04) or the hex state code to "
                "confirm; omit to use what the machine profile declares",
                optional=True,
            ),
        ),
        runner=_r_process_accept,
        destructive=True,
        danger=(
            "confirms the step a running maintenance cycle is parked on, "
            "which advances the physical cycle: the machine will start "
            "pumping, grinding or dispensing on the next step. Supplies "
            "already in the machine (cleaning tablet, descaler) are "
            "consumed by that step and cannot be recovered."
        ),
    ),
    CommandSpec(
        name="process-next",
        description=(
            "[destructive] advance the machine to the next step (@TG:01); "
            "answers @tg:00 when there was nothing to advance"
        ),
        arguments=(),
        runner=_r_process_next,
        destructive=True,
        danger=(
            "advances whatever step the machine is currently on. During a "
            "maintenance cycle that starts the next physical step (rinse, "
            "pump, dispense) and consumes the supplies it needs; during a "
            "product it moves the brew on. There is no way to step back."
        ),
    ),
    # ---- coffee timer ----
    CommandSpec(
        name="coffee-timer-time",
        description=(
            "tell the machine the wall-clock time a coffee timer refers to "
            "(@TV:84); APK-derived, untested on hardware"
        ),
        arguments=(Argument("time", "wall-clock time, 'HH:MM'"),),
        runner=_r_coffee_timer_time,
    ),
    CommandSpec(
        name="coffee-timer",
        description=(
            "[destructive] schedule a product for later (@TM:3C + @TV:84); "
            "APK-derived, untested on hardware"
        ),
        arguments=(
            Argument(
                "product",
                "profile product name ('espresso'; prefix OK), 2-hex "
                "product code, or a full recipe blob (32+ hex). Run "
                "'products' to list valid names",
            ),
            Argument(
                "when",
                "wall-clock target ('07:30', rolls to tomorrow once past) "
                "or a delay ('45' minutes, '45m', '2h', '900s'); 1 minute "
                "to 16 hours out",
            ),
            Argument(
                "param=value",
                "recipe override(s), same keys as 'brew': water=<ml> "
                "strength=<level> temp=<low|normal|high> milk=<s>",
                optional=True,
                variadic=True,
            ),
        ),
        runner=_r_coffee_timer,
        destructive=True,
        danger=(
            "schedules an unattended brew: the machine pours later, on "
            "its own, with nobody present. At the scheduled moment it heats up, "
            "grinds and dispenses whether or not a cup is under the "
            "spout — expect coffee on the drip tray, or over the "
            "counter if the tray is full. There is no cancel command "
            "in this library yet: once accepted, the only way to stop "
            "it is at the machine itself. The wire format is derived "
            "from the J.O.E. APK and has never been confirmed on real "
            "hardware, so the machine may also brew something other "
            "than what you asked for."
        ),
    ),
    # ---- language download ----------------------------------------------
    CommandSpec(
        name="languages",
        description=(
            "list the machine's language slots (@TT:00) and its "
            "language-download support (@TM:23 + profile capabilities)"
        ),
        arguments=(),
        runner=_r_languages,
    ),
    CommandSpec(
        name="language-lock",
        description="[destructive] lock the keypad for a language download (@TS:F1)",
        arguments=(),
        runner=_r_language_lock,
        destructive=True,
        danger=(
            "locks the machine's keypad for a language download. Unlike "
            "the plain 'lock', this puts the machine into download mode; "
            "if the session dies before 'unlock' (@TS:00) the display "
            "stays locked until the machine is power-cycled."
        ),
    ),
    CommandSpec(
        name="language-display",
        description=(
            "[destructive] overwrite the two display lines shown during a "
            "language download (@TV:81 / @TV:82)"
        ),
        arguments=(
            Argument("line1", "first display line, truncated to 19 chars"),
            Argument("line2", "second display line", optional=True),
        ),
        runner=_r_language_display,
        destructive=True,
        danger=(
            "overwrites what the machine is showing on its own display. "
            "Harmless but visible to whoever is standing at the machine; "
            "send it again with a blank line to clear it."
        ),
    ),
    CommandSpec(
        name="language-download",
        description=(
            "[destructive] push a language image into the machine "
            "(@TS:F1 / @TT:01 / @TT:02 or @TT:08 / @TT:03); takes an "
            "S-record file or blob. APK-derived, never hardware-tested"
        ),
        arguments=(
            Argument("source", "path to an S-record file, or an inline S-record blob"),
            Argument(
                "block",
                "language slot to overwrite (2 hex chars); defaults to the "
                "profile's LanguageDownloadBlock capability",
                optional=True,
            ),
        ),
        runner=_r_language_download,
        destructive=True,
        danger=(
            "rewrites one of the machine's UI language slots and locks its "
            "keypad for the whole transfer (minutes). A transfer that "
            "aborts part-way leaves that slot half-written, so the machine "
            "may show garbage until a full, successful download replaces "
            "it — and if the run dies before the trailing @TS:00, the "
            "display stays locked until a power cycle. The wire format is "
            "derived from the J.O.E. APK and has never been run against "
            "real hardware."
        ),
    ),
    # ---- firmware / milk cooler ----------------------------------------
    #
    # The firmware OTA sequence itself (@HB -> @HO: -> @HD: -> @HE) is
    # deliberately NOT registered here: a named command can only perform
    # one step, and a half-applied image leaves the dongle in bootloader
    # mode with no remote recovery. It lives in jura_connect.firmware as
    # a library-only sequencer. See docs/PROTOCOL.md §5.15.
    CommandSpec(
        name="milk-cooler-status",
        description=(
            "milk cooler (Cool Control) firmware-update state (@HU?); "
            "'@hu:800' = no cooler connected"
        ),
        arguments=(),
        runner=_r_milk_cooler_status,
    ),
    CommandSpec(
        name="milk-cooler-update",
        description="[destructive] start a milk-cooler firmware update (@HU)",
        arguments=(),
        runner=_r_milk_cooler_update,
        destructive=True,
        danger=(
            "starts a firmware update of the connected milk cooler (Cool "
            "Control). APK-derived and never tested on hardware by this "
            "project. The cooler is unusable while the update runs and "
            "cannot be aborted remotely; an interrupted update (cooler "
            "unplugged, dongle rebooted, session lost) can leave it "
            "needing a service visit. Poll 'milk-cooler-status' for "
            "progress rather than re-issuing this."
        ),
    ),
    CommandSpec(
        name="restart-dongle",
        description="[destructive] restart the WiFi dongle (@HT:3)",
        arguments=(),
        runner=_r_restart_dongle,
        destructive=True,
        danger=(
            "reboots the WiFi dongle itself. The TCP session dies with it "
            "and in-flight commands are lost — that part is recoverable by "
            "reconnecting. What is NOT recoverable: issuing this while the "
            "dongle sits in bootloader mode after a failed firmware "
            "transfer, which can bring it back with no working firmware "
            "and no way in except physical service. APK-derived, never "
            "tested on hardware by this project."
        ),
    ),
)

COMMANDS: dict[str, CommandSpec] = {spec.name: spec for spec in _SPECS}


def list_commands() -> list[CommandSpec]:
    """Return every registered command in declaration order."""
    return list(_SPECS)


def get_command(name: str) -> CommandSpec:
    """Look up one command by name; raises :class:`CommandError` if absent."""
    try:
        return COMMANDS[name]
    except KeyError as exc:
        known = ", ".join(sorted(COMMANDS))
        raise CommandError(f"unknown command {name!r}. Known: {known}") from exc


def run_named(
    client: JuraClient,
    name: str,
    args: Sequence[str] = (),
    *,
    timeout: float = 6.0,
    allow_destructive: bool = False,
    probe: bool = False,
) -> CommandResult:
    """Dispatch a named command on an already-handshaken ``client``.

    Destructive commands (and ``raw`` with a destructive payload) raise
    :class:`DestructiveCommandError` unless ``allow_destructive=True``
    is passed explicitly — the safety gate that backs the CLI's
    ``--allow-destructive-commands`` flag.

    ``probe=True`` (the CLI's ``--probe``) lets the counter-bank
    commands request a bank the machine's XML does not declare, which
    is a read either way. Every other command ignores it.
    """
    return get_command(name).run(
        client,
        args,
        timeout=timeout,
        allow_destructive=allow_destructive,
        probe=probe,
    )
