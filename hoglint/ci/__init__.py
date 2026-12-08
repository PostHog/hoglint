"""`hoglint ci`: the parts of a CI job around a check that every repo would otherwise write itself.

`report` turns the JSON of `check --json` or `compare --json` into annotations on the lines a pull
request changes, a step summary and a readable log. `facts` carries the fact databases from one CI
run to another: `stage` copies them out, `install` checks an untrusted archive of them and moves
them into the cache root. Downloading, uploading and deciding which run may write or read an
archive stay with the workflow. `hoglint help ci` is the page.
"""
