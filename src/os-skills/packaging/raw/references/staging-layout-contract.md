# Release staging layout contract

`release_catalog.py stage` copies released Skill directories into an empty
destination. The destination and every computed target must stay outside all
released Skill directories so staging cannot copy output back into its source
tree.

| `--layout` | Target for `category/skill` |
|------------|-----------------------------|
| `flat` | `<destination>/skill` |
| `source` | `<destination>/category/skill` |

A destination or target equal to, inside, or resolving through `..` or a
symlink into a released Skill is rejected before `mkdir` or `copytree`.
Rejections exit `1` with the `os-skills release catalog:` prefix; symlink loops
are reported as a filesystem error without a traceback.
