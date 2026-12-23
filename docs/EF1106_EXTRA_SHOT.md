# Z10 EB / EF1106 Flat White extra shot

In [issue #26](https://github.com/makefu/jura-connect/issues/26),
a Z10 EB Aluminium Black owner (article 15609, profile EF1106
4.6, jura-connect 0.15.0) reported that both
`brew flat_white mask=00` and `brew flat_white mask=02` returned
`@tp`. The latter produced two observed extraction phases and grounds
consistent with two pucks. Two brews (one of each kind) advanced the
Flat White counter by two, without advancing the espresso counter.

The locally generated recipes were:

```text
2E00050C0E020100010000000000000004000000  normal (mask=00)
2E00050C0E020100010000000000000004000002  extra shot (mask=02)
```

Only offset 19 differs. This is a hardware observation, not an
independent packet capture. The original XML does not declare
`xtrashot` for EF1106. The loader therefore adds that preselection
only for the Flat White (0x2E) in EF1106 profile 4.6 with IntakeF18
enabled, permitting `brew flat_white extra_shot` and exposing it in
`products`. No source XML is modified. Other products, EF1208 (Z10 EC)
and combinations with extra shot are not verified or enabled by this
override.

The original protocol derivation is in [PROTOCOL.md §5.13](PROTOCOL.md). This hardware report qualifies the unverified status for this single preselection only. The 20-byte form with an explicit zero mask also worked; whether this form is required for a normal brew is still open.
