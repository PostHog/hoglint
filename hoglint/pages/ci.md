# hoglint in CI

`hoglint ci` holds the steps around a check that every CI workflow would otherwise write itself.
`hoglint ci report` shows a check's verdict on the pull request.
`hoglint ci facts` carries the fact databases from a trusted run to later runs, so a pull request does not extract every file again.
Both need no config and no engine, and run where `hoglint` is installed.

## `hoglint ci report`

    hoglint ci report <json file> --stderr <file> --status <exit> [--base <rev>] [--format github]

The CI step runs `hoglint compare --base <rev> --json` on a pull request, else `hoglint check --json`, with stdout and stderr in files, and keeps the exit code.
It then hands the two files and the exit code to `hoglint ci report`.
Pass the same `--base` to both: the report reads the diff from the merge base of `--base` and `HEAD` to `HEAD` at zero context, as compare does, in the repo of `--repo` (default: the current directory), to find the lines the pull request adds or edits.
Without `--base`, no line counts as changed.

What it prints, with `--format github` (the default and, for now, the only format):

- The log, in a collapsed group: the headline, compare's base, every section and problem, every new finding and unknown, and the advisory rows on changed lines. Nothing is cut. Then the checker's stderr. The runner reads no workflow command from the echo, so a path or a string literal in a row cannot run one.
- The step summary, appended to `$GITHUB_STEP_SUMMARY` when it is set: what the exit means; the problems that block and have no row (a stale ledger line, a failed base scan), each with its ways out; what the pull request adds that blocks, that only reports, and that a person reviews; and the rows on other lines, which block as well. A new row whose `blocking` is false (with `check --lines`, a new finding off the staged lines; an extractor unknown; every row on exit 3) is listed apart, under the rows that do not block in this run. A long section shows its first 50 rows and a count; the log holds them all.
- The annotations: a warning on each changed line that holds a new finding or a new unknown that blocks, with the rule's `why` and `ways`, and a notice with the same words for one that does not block in this run; a notice on each changed line that holds an advisory row (a finding or an unknown of an advisory rule), with the rule's `ways`. A rule with no `ways` gets a line that names `hoglint explain <rule>`.

The advice under an advisory row is the rule's `ways` in the policy, the same text `hoglint explain <rule>` prints. A preset that wants other words for its advisory rows in CI changes the rule's `ways`.

When the JSON file holds no object of format 1 or 4 (hoglint could not run, or the step's timeout killed it), the summary shows the first line of stderr, and there is no annotation.

Exit code: always 0. The checker's own exit decides the CI step, so the step exits with the code it kept. When the report cannot read its input or the diff, it says so in one line and still exits 0.

## Checking without persistent state

On a cache miss, `compare` computes both sides without recording change answers.
The same applies to `scan` and checks of the working tree. Only eligible staged checks record.
Use a fresh job-local directory for `XDG_CACHE_HOME` and discard it at job exit.
Set `HOGLINT_NO_ANSWER_CACHE=1` and `HOGLINT_PACK_MEMO=off` to skip recording change answers and pack items.
Facts and summaries can still be written inside the temporary directory.
Keep that directory out of cache uploads so no store survives the job.

## `hoglint ci facts`

Hoglint keeps per-file facts in one SQLite database per engine build, `<cache root>/facts/<facts id>-l<layout>.sqlite`.
A row is keyed by the extract config id and the file's git blob id, so a database from an older tree still answers for every unchanged file.
`facts/` is the only store that may be copied to another machine.
The cache root is `$XDG_CACHE_HOME/hoglint`, else `~/.cache/hoglint`.

    hoglint ci facts stage <dir> [--format github]

Copies each fact database of the cache root into `<dir>/facts/`, with SQLite's backup API: a consistent copy, the pages still in the write-ahead log included, as one file.
Upload `<dir>` as it is.
Run it after a check that passed, so the databases hold what that tree's check extracted.
Exit 0 when it staged a database; 1 with one line when the cache root holds none, so the workflow can skip the upload.

    hoglint ci facts install <archive> <staging dir> [--format github]

Takes a zip of a staged directory and treats it as untrusted:

- Every member must be a regular file named `facts/<database name>`, each name once, and the members must unpack to at most 4 GiB together. Otherwise nothing is used. A link, a directory, a path outside `facts/` and any other file reject the whole archive.
- The zip is unpacked into `<staging dir>/facts/` only, never into the workspace or the cache root. Use an empty directory outside both.
- Each database is copied to a temporary name in the cache root's `facts/`, must pass `PRAGMA quick_check` there, and is then linked to its name, which fails when the name exists. A copy that stops half way leaves no live database, and a database another process created meanwhile stays.
- A database that fails is dropped, and the next run extracts its facts again.
- A database the cache root already has, or whose `-wal` or `-shm` file it has, is never replaced.

Exit code: always 0. A failed install costs a cold scan, never the run, and says so in one line; with `--format github` that line is a workflow warning.

## What the workflow keeps for itself

- Downloading and uploading the archive, and the credentials for it.
- Provenance: which run may write the archive and which may read it. A checksum finds damage, not a forged database, so trust comes from the writer. Install only an archive that a run on the main branch wrote, which no pull request can write to; never one a pull request run wrote. Otherwise run cold.
- Timeouts, for the check and for the transfer. A check that a timeout kills prints no JSON, and `hoglint ci report` says so.
- Which comparison to run: `compare --base <rev>` on a pull request, `check` on the main branch, and the base revision itself.
- What the step's exit code means for the run, such as treating exit 3 as a transient failure to retry.

## Example (GitHub Actions)

    status=0
    hoglint compare --base HEAD^1 --json > "$RUNNER_TEMP/hoglint.json" 2> "$RUNNER_TEMP/hoglint.err" || status=$?
    hoglint ci report "$RUNNER_TEMP/hoglint.json" --stderr "$RUNNER_TEMP/hoglint.err" --status "$status" --base HEAD^1
    exit "$status"
