## What does this change?

<!-- A short description. Link the issue it fixes: "Fixes #123" -->

## Why?

<!-- The problem or use case behind the change. -->

## How was it tested?

- [ ] `python -m unittest discover -s tests` passes
- [ ] `python build.py` builds the zip
- [ ] Tested on a real aaPanel server (version / OS / broker: ...)

## Checklist

- [ ] Python 3.7 compatible, no new dependencies (or explained above)
- [ ] User input is validated; anything rendered in `index.html` is escaped with `mqm.esc()`
- [ ] Tests added or updated for logic changes
- [ ] `README.md` / `docs/` updated if behaviour changed
- [ ] Line added under **Unreleased** in `CHANGELOG.md`
