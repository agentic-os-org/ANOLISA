# Raw OS Skills package

The raw package is built from the Git-tracked files below each directory in
`packaging/released-skills.txt`. A local draft is ignored by the raw payload
inventory, including a draft named `SKILL.md` below a released Skill. A tracked
nested `SKILL.md` remains invalid because every released directory has one
Skill root. Symbolic links and non-regular filesystem entries remain invalid
regardless of their tracking state.

`check_payload()` is the raw packaging check: it compares payload entries with
`git ls-files`, so untracked drafts are ignored. The `paths` and `stage`
commands keep strict full-tree validation because `stage` copies each released
directory with `shutil.copytree` and `make install` copies it with `cp -pr`;
an untracked nested `SKILL.md` would otherwise be copied into the staged or
installed payload.
