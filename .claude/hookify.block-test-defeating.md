---
tool: Edit|Write|MultiEdit
file_path: (^|/)tests/.*\.py$|(^|/)test_[^/]*\.py$
content: (?m)(?:^|[;:])[ \t]*assert[ \t]+True[ \t]*(?:[,;#][^\n]*)?$|(?:^|[;:])[ \t]*assert[ \t]*\([ \t]*True[ \t]*\)[ \t]*(?:[,;#][^\n]*)?$|(?:^|[;:])[ \t]*assert[ \t]+not[ \t]+False[ \t]*(?:[,;#][^\n]*)?$|^[ \t]*@pytest\.mark\.skip(?!if)\b|^[ \t]*@pytest\.mark\.xfail\b|(?:^|[;:])[ \t]*self\.skipTest[ \t]*\(
---
This makes a test pass without checking anything. Mend the code that it tests. A test that cannot run somewhere says so with
`@pytest.mark.skipif(...)` or a guarded `pytest.skip(...)`.
