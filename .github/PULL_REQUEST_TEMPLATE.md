## Summary

<!-- What does this PR change, and why? -->

## Type of change

- [ ] Bug fix
- [ ] New feature / command
- [ ] Refactor / cleanup
- [ ] Documentation
- [ ] Other: ___

## Checklist

- [ ] `make test` passes (CI runs it on Windows and Linux)
- [ ] Ran `make format` and `make lint`
- [ ] New command registered in `command_map.py` and exported from `handlers/__init__.py` (no `@safe_command` decorator; it's applied at registration)
- [ ] New command reachable from `/menu` and documented in `docs/COMMANDS.md`
- [ ] File access goes through `FileManager._is_safe_path()`
- [ ] Anything that acts on the PC for an agent asks first with Approve / Decline buttons, and never picks "Always allow"
- [ ] No secrets or credentials committed
- [ ] Windows-only and heavy imports are inside the function that needs them
- [ ] `CHANGELOG.md` has a line in plain user words under the next version (or the PR has the `no-changelog` label)

## Testing

<!-- How did you test it? On Windows? Which commands or buttons? -->

## Related issues

<!-- Closes #… -->
