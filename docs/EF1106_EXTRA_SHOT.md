# Z10 EB / EF1106 extra shot

## Scope and evidence

JURA Z10 EB Aluminium Black, article 15609, bundled EF1106 XML 4.6,
`IntakeF18=true`. The original XML does not declare `xtrashot` for
these products. [Issue #26](https://github.com/makefu/jura-connect/issues/26)
and [PR #28](https://github.com/makefu/jura-connect/pull/28) established
Flat White support on this machine. The follow-up hardware session on
2026-12-24 used jura-connect 0.16.1 and covered the remaining three
milk drinks, with a complete repeat recording of Flat White.

The developer-facing names and codes are:

| Drink | CLI name | Code | Tested command arguments |
| --- | --- | --- | --- |
| Flat White | flat_white | 0x2E | brew flat_white extra_shot |
| Caffè Latte | milkcoffee | 0x05 | brew milkcoffee mask=02 |
| Cappuccino | cappuccino | 0x04 | brew cappuccino mask=02 |
| Latte Macchiato | latte_macchiato | 0x07 | brew latte_macchiato mask=02 |

All four completed drinks showed two separate coffee extraction phases,
with the coffee-strength display recurring between them. The owner
emptied the grounds container before each test; the resulting photos
are consistent with two pucks, although fragments cannot be counted
reliably. The response and counter changes alone do not prove two
extractions.

## Physical test log (2026-12-24)

| Test | Total counter | Drink counter | Video | Grounds photo |
| --- | --- | --- | --- | --- |
| Flat White V02 | 28 → 29 | 6 → 7 | partial recording | retained by owner |
| Caffè Latte V01 | 29 → 30 | 8 → 9 | 8698.mp4 | 8701.jpg |
| Cappuccino V01 | 30 → 31 | 3 → 4 | 8702.mp4 | 8705.jpg |
| Latte Macchiato V01 (interrupted: ran out of beans) | 31 → 32 | 4 → 5 | excluded | excluded |
| Latte Macchiato V02 | 32 → 33 | 5 → 6 | 8708.mp4 | 8710.jpg |
| Flat White V03 | 33 → 34 | 7 → 8 | 8712.mp4 | 8715.jpg |

Espresso and Espresso Doppio remained at zero throughout. The
interrupted Macchiato test demonstrates that a counter increment does
not prove a completed beverage. The successful repeat is the evidence
for that product.

Selected visual observations from the recordings (approximate seconds
from each video's start, not exact machine event times):

| Drink | First coffee flow | Strength display again | Second coffee phase |
| --- | --- | --- | --- |
| Caffè Latte V01 | 20 | 40 | 60 |
| Cappuccino V01 | 60 | 70 | 90 |
| Latte Macchiato V02 | 83–86 | 98–101 | 113–116 |
| Flat White V03 | 20 | 36 | 48–52 |

For Flat White V03 the 114.8-second recording shows an empty glass and
start menu, both coffee phases, milk delivery and a return to the
menu. The display showed 60 ml coffee and 14 seconds of milk. Latte
Macchiato V02 reached the normal completion screen. These observations
were reviewed visually; audio was not independently analysed. Original
media are retained by the owner and can be supplied separately on
request; they are not included in the repository.

## Recipe encoding

The original 0.15.0 Flat White comparison from issue #26 was:

```text
2E00050C0E020100010000000000000004000000  normal (mask=00)
2E00050C0E020100010000000000000004000002  extra shot (mask=02)
```

The following default recipes were regenerated offline from the
0.16.1 EF1106 profile for the three additional drinks:

| Product | Normal (explicit mask=00) | Extra shot (mask=02) |
| --- | --- | --- |
| Cappuccino | 0400080C000E0100010000000000000004000000 | 0400080C000E0100010000000000000004000002 |
| Milkcoffee | 0500051204020100010000000000000004000000 | 0500051204020100010000000000000004000002 |
| Latte Macchiato | 0700080904160200010014000000000004000000 | 0700080904160200010014000000000004000002 |

Only zero-based offset 19 differs for each pair. These are locally
generated recipe bytes, not independent packet captures. The 20-byte
form with explicit zero mask also worked for Flat White; whether that
form is required for a normal brew remains open.

The loader's hardware override table adds `xtrashot` only for these four
products on EF1106 4.6 with `intake_f18` enabled, allowing the named
`extra_shot` toggle and exposing it in `products`. No original XML,
encoding, or destructive-command gate is changed.

## Compatibility matrix

| Product | Z10 EA EF545 XML 1.7 | Z10 EB EF1106 XML 4.6 | Z10 EC EF1208 XML 1.1 |
| --- | --- | --- | --- |
| Cappuccino (04) | XML declares | Hardware observed | Not declared / not tested |
| Caffè Latte (05) | XML declares | Hardware observed | Not declared / not tested |
| Latte Macchiato (07) | XML declares | Hardware observed | Not declared / not tested |
| Flat White (2E) | XML declares | Hardware observed | Not declared / not tested |

EA declarations are not new physical tests. EC, other profile versions,
other products and additional preselection combinations are not enabled
by this report. Actual coffee volume, per-shot water split and bean
weight were not measured. The original protocol derivation is in
[PROTOCOL.md §5.13](PROTOCOL.md).
