### EF566 / EF1065 machine clock (GIGA 6, GIGA 10)

The machine's own clock can be read with `client.read_clock()` and its date
with `client.read_clock_date()`. `client.read_clock_timers()` returns eight
validated on/off pairs (Monday through Sunday, then all-days) for callers
that need to guard a clock correction against scheduled events.

`client.set_clock(datetime.time(7, 20))` sends one local HH:MM value, requiring
a keypad lock and confirmed release. Seconds and timezone-aware values are
rejected before any I/O. The caller owns timezone/DST conversion, ready-state,
same-date and timer-window checks, and delayed readback/continued-running
verification. An ACK confirms receipt, not application; do not repeat a write
after an uncertain result. The date and timers are never written. The machine's
settings menu remains available. There is no network time service in this API.

Named commands: `machine-clock` (read) and `set-machine-clock 07:20` (requires
`--allow-destructive-commands`). The raw clock-write form is gated too.

**Hardware evidence is limited to one GIGA 6 / EF566.** On 6 November 2026,
a clock initially one hour ahead was corrected backwards and its continued
running verified; the date and all eight timer slots stayed unchanged.

**One GIGA 10 (EA) / EF1065 behaves the same.** On 8 December 2026 its clock,
date and timer block were read, then `set_clock` moved the clock two minutes
back and then to the correct local minute. Both writes were acknowledged with
`@tm:05`. The read straight after release still showed the old value and the
read 3 seconds later the new one, matching the delayed application above. A minute
later the clock had kept running and the date and all eight timer slots were
unchanged. Its WiFi is unreachable while the machine is switched off.

Other models, including the maintainer's EF1091, are deliberately rejected.
An actual scheduled DST transition has not been observed on hardware; a
consumer such as Home Assistant can trigger this API when its UTC offset changes.

## Observed wire format

These slots were observed through the WiFi dongle of one EF566 on 5–6 November
2026. They are not declarations from the J.O.E. machine-settings XML and must
not be assumed to work on other profiles.

- `@TM:05`: `22 HH MM`, binary hours/minutes (not BCD). Example payload
  `220714` means 07:20. Write frame `@TM:05,2207143E`; ACK `@tm:05`.
- `@TM:06`: `23 YY MM DD`, year = 2000 + YY. `231A0B06` is 2026-11-06.
  Only reading the date has been validated; there is no date-write API.
- `14`–`1B`: eight `24 HH MM HH MM` on/off pairs; `80 00` disables a pair.
  The clock API reads these for consumer-side timer guards, never writes them.

Wrap the clock write in `@TS:01` / `@TS:00` and require the release ACK.
Application can lag the write ACK. Successful hardware verification read after
release at 0/3/6/10 seconds and confirmed continued running after a minute.
Earlier immediate-read tests saw stale values and did not establish failure
of the write itself. Host time conversion and automatic DST policy belong to
the caller; the wire takes minute-precision local wall time.

`set_clock(..., before_write=guard)` optionally runs a caller-provided check
after keypad locking and immediately before the single write. Raising from
the guard prevents that write and still runs the keypad-release transaction.
The callback should be quick and must not start another machine operation.

## Failure contract and supported variants

`SUPPORTED_CLOCK_PROFILES` shares the timer profile allowlist. Only EF566 and
EF1065 are verified. Variants such as EF566V2 are rejected pending hardware
evidence.
`SettingRejectedError` means an explicit lock/write rejection — `@an:error` or the
canonical `@tm:00` rejection token for a non-`00` argument;
`SettingUncertainError` means an unexpected acknowledgement or failed release.
All three error types (`SettingRejectedError`, `SettingUncertainError`,
`UnsupportedProfileError`) are exported from `jura_connect`.
Transport timeouts remain `TimeoutError`. A failed guard or primary operation
retains its original exception when releasing the keypad also fails; that
secondary failure is attached with `Exception.add_note()`. Named-command runners
wrap library validation/protocol errors in `CommandError`, preserving timeouts.
Read back before retrying any write whose application is uncertain. Timer raw
writes, including lowercase frames, use the same destructive gate; bare reads
stay ungated. The shared `timers.TimerSlot` codec owns the timer layout.
The simulator clears keypad and language lock state when it processes release,
even when the configured release response is rejected or silently lost.
