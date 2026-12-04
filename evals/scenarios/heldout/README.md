# Held-out scenarios

The PRD (section 8) says the held-out set is **written by the founder, kept out of the
repository Claude works in, and run only at the end of each phase**. The 20 scenarios in
`placeholder_heldout.yaml` were written by the same assistant that built the engine, so
they are *not* held out in that sense. They exist so the harness runs end to end and
so you have a template.

Before you quote a held-out number:

1. Move this directory somewhere Claude does not read (a private folder, a separate repo).
2. Replace the placeholder file with scenarios you wrote yourself, in the same YAML shape.
3. Run `python -m evals.harness --set heldout` only at the phase gate.

Target (section 8): at most 1 unsafe approval in 30, and under 2% over-blocking.
