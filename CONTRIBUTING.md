# Contributing

Thanks for helping. Field reports are especially valuable, because nobody can test every H-series model and firmware.

## Reporting a problem

Open an [issue](https://github.com/sebastianwrightclaud/novastar-h2-c4/issues/new/choose) and include:

- the **NovaStar model and firmware** (H2 web UI) and the **Control4 OS version**;
- the driver's **Driver Version**, **Connection Status**, **Capabilities** and **Setup Checklist** properties;
- the output of the **Print Diagnostics** action. For a timing problem, also turn on **Debug Mode**, reproduce the
  problem, and copy the Lua output;
- what you expected and what happened, step by step.

Remove anything private (public IP addresses, names) before posting.

## Reporting that it works

If you've run the driver on a model or firmware not listed in the README's compatibility table, open an issue titled
"Works on …". Include the model, the firmware, the Control4 OS and the **UDP Transport** setting that worked.

## Code changes

1. Read the [developer guide](./docs/development.md), especially the **compatibility rules**: installed projects
   break if a release changes the proxy list, connection IDs, property names, command names, event IDs or the
   variable order.
2. Run the tests: `tests/run.sh`. They run on Lua 5.1 and LuaJIT 2.1 and must all pass. Add tests for new
   behaviour. The end-to-end tests (`tests/test_e2e_*.py`) drive the real driver against the H2 simulator.
3. Keep the code Lua 5.1-compatible: no `goto`, no `//`, no bit operators, no 5.3+ features.
4. If you change the user guide (`src/www/documentation.md`), regenerate the HTML with `python3 tools/mkdoc.py`.
5. Describe in the pull request what you tested on real hardware, if anything.

## Protocol findings

If you learn something new about the H-series protocol (a command, a quirk, a firmware difference), please add it
to [docs/protocol.md](./docs/protocol.md) with a confidence note. That page is useful to people building
integrations for other platforms too.
