# Explicit object ownership checks

C5 placement under Rey #2714, child of #2691. Saved Queries #1908 and #1912
identify the accepted Astroid detector and its 27 independent contract cases.
The detector receives explicit approved ownership statements. Unresolved class
identity and mandatory semantic review produce a non-passing verdict. The
authoritative contract source for permanent estate enforcement remains an
integration requirement under #2691.

Run on demand using the existing Python environment with Astroid 4.4.1 and
pytest. From the rey_lib repository root, create a disposable copy with the
historical CI-16 inputs identified by commit. Keeping the separate import root
preserves the accepted `native` package and avoids collisions with the Workflow
test package.

```sh
placement_dir=$(mktemp -d)
cp -R testing/ownership/native "$placement_dir/native"
mkdir -p "$placement_dir/archives/before" "$placement_dir/archives/after"
git archive 3613301 rey_lib | tar -x -C "$placement_dir/archives/before"
git archive 998e95d rey_lib | tar -x -C "$placement_dir/archives/after"
PYTHONPATH="$placement_dir" PYTHONDONTWRITEBYTECODE=1 \
  python -m pytest -p no:cacheprovider -q \
  "$placement_dir/native/test_owned_behaviour_detector.py"
```

The placement run reported 27 passed, including the historical pre-fix
rejection and corrected snapshot acceptance. The repository's Git history
provides the replay source inputs.
