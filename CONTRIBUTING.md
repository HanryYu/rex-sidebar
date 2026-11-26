# Contributing

Open an issue for changes that affect the installation layout, Rex actions, or a coding CLI's launch contract. Include the Rex host OS, CLI version, what changed on the screen, and steps to reproduce. Leave out real conversation logs and credentials.

Run these checks from the repository root:

```sh
cargo test --manifest-path workspace/native-panel/Cargo.toml --locked
python3 -B -m unittest discover -s tests
for test in tests/*.lua; do lua "$test"; done
```

For changes to layout or terminal input, also try the surface in Rex. Use a disposable checkout and configuration. Don't start a service from a contributor's real project just to test command discovery.

Keep commits focused. Use a short imperative subject with a scope, for example `fix(workspace): keep the active hunk visible`. Put the behavior change and relevant verification in the body when they aren't obvious from the diff. Separate large mechanical imports from behavior changes.
