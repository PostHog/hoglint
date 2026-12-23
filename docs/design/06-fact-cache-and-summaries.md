# 6. The fact cache and stored run summaries

> Design record by topic, compiled Nov 11, 2026, from the decision log and the research.
> Current as of Dec 23, 2026, through D325. The checksum per index row and what a damaged index costs (D325) are the latest change. Before it: what the index stores of the settings that name a model (D314), when its counts stand for HEAD's (D317, D319), and what a patch keeps of a refreshed file (D319), `compare` keeping each freed graph's core names for the retarget check (D310), saying when head code stands in for the base scan (D311) and peaking lower (D312), and what the index stores of the pack symbol facts' inputs (D302 to D307).

## As it stands

- One cache root per machine serves every worktree: `hoglint` under `XDG_CACHE_HOME`, else `~/.cache/hoglint`.
- Facts are keyed by extractor build and blob id, in one SQLite database per facts id that every worktree shares.
- A stored body or record frame that fails its checksum, or does not decode, is a miss, and the file is extracted again. A record made again this way is stored anew, also when the link opens the database for one read at a time (D325).
- A run summary is reused only on an exact key: the input set digest, engine id, policy hash and framework digest.
- A working-tree run never writes the summary store; a staged run reads every input from the index.
- A run where a producer, a provider or a reader failed is never stored, and such a stored summary is a miss (D163).
- The pack memo reuses a pack item's output when every read the item made answers the same again. A build whose capture publishes (a first run, the quick check) or linked from a stored root reuses through pack subscriptions and stores item frames too; every other build uses frames, as on main, a hand-off the bound sent cold included (D279, D291, D292). Two processes that open a new memo store at once both keep it: its setup tries again while SQLite reports it locked (D299).
- The general prune limits stale data to 1 GB and keeps what a run read since yesterday.
- The change store, `changes/v1.sqlite`, holds roots of verified answer pages (D256). Only a quick check's first run records a root, and the quick checks' patches publish new ones; plain `check --index`, `compare` and `scan` never write it (D273). The full checks the quick check sends read the nearest root within reach (400 changed and 400 selected sources, D280) and store no summary when they linked from one, so a stored summary is always a cold run's; `compare`'s head links cold (D277). A machine that never ran a quick check never opens it.
- The change store is capped at 2 GB per cache root (owner, D268) and keeps up to eight roots per worktree, plus the root of each index of the quick check while the index lives, with no count bound (D282). A root that leaves, whatever removes it, queues its pages for reclaim (D283). A transaction or checkpoint can use extra space. The idle prune can remove the database and sidecars together after 30 days.
- The quick check's index, `focused/v2.sqlite`, sits beside it: one index per repository, analysis settings and policy, shared by the worktrees on that policy, kept across days and paired by digest with its root (D267, D268, D276). The policy part holds the bytes of the data files the policy names, but the ledger and the exceptions file (D290). Rewording a rule's `doc`, `why`, `ways` or `example` keeps it. A first run builds it, one per clone at a time (D286), and two checks that set up a new sidecar at once both reach that lock (D294); a first run deletes the indexes not patched for 30 days, with their roots in the change store that were written before that cutoff (D282, D293); one that cannot be read, such as a locked one, costs a full check (D270), and a damaged one is deleted and costs a first run (D325). On PostHog the sidecar was 9.6 MB after one first run (D268), and 208 MB for nine indexes after one first run and one quick check each, about 23 MB per index (measured, D282). Since D297 an index also stores, per file, what the pack read for its symbol facts and the digests of it: 0.27 MB more per index on PostHog (measured); the version moved with it, so each index is built once more after the upgrade. Since D302 to D307 the stored reads are 14% larger (208 KB against 182 KB compressed per key on PostHog, measured), the index also stores which fact keys each pack wrote (D304), and the version moved again. Since D314 it also stores the names of the settings that migrations name a model with, and the version moved a third time. Since D325 each row of `counts`, `pairs`, `files`, `handouts` and `offers` carries a checksum of its other cells. The tables changed, so the file is `v2.sqlite`.
- Staged summaries can include a line index and declaration names for retarget checks (D263, D266). Both come only with rule images, which run only under the change core's test seam, so product summaries carry neither (D278). Missing evidence triggers a full read or a fresh link.
- An engine install (`engines/<version>-py<X.Y>`) and an extractor (`extractors/<native id>`) are pruned whole, by the last use each use marks (`.last-used`), under the same bound; one goes in a single rename, so a reader never finds part of one (Dec 8 review, wave 2).
- `summary import` refuses a summary whose envelope fields are no plain names, since the store joins them into a path (D187, Dec 8).
- Only `facts/` may be copied to another machine; `extractors/` and `engines/` hold executables and are never copied.
- CI can publish run summaries with `hoglint summary export`; a pull request's `compare` reads the base's summary or scans the base on a miss.
- Every stored summary lists its group edges, so a summary `check` stores serves `compare` as its head or its base: a push of a tree the pre-commit hook judged runs no scan (D176).
- `compare` stores its scan of base code under the head's engine and policy, so a repeat push of a policy or pin change runs no scan and checks out nothing (D184).
- A `compare` that finds nothing stored frees each graph before its next link, unless that link reads it, keeps each freed graph's core names for the retarget check (D310), and keeps the head's run result only for a level a group claims. Head code under the base policy runs before the base; when the two keys are equal, its summary is the base, and `base.source` says so (D311). Four links then peak about 0.4 GB over one full check, two links about 0.2 GB (measured on PostHog, D298, D312).
- `hook warm` stores the merge base's summary and then HEAD's, in the background after a commit, a checkout, a rewrite or a merge, so a push reads both and scans neither (D216, D252).
- Fact bodies stay uncompressed. The 1 GB general prune limit excludes `changes/` and `focused/`, which prune themselves.

The fact cache, the run summaries and the pack memo are per machine, shared by all worktrees, under one cache root: `hoglint` under `XDG_CACHE_HOME`, which defaults to `.cache` in the home directory (D3, D10, D19).

## Decided

**D224 (Dec 15, 2026).** Cache policy syntax by text, kind, parser code and Python version in the shell. Keep repository-local path hints in a separate store. A hint only selects paths to query from the current Git tree. Retry a complete listing on links or missing dependencies. Persist an inherited digest under the new tree only when no matching input changed and the old tree has no matching links.

**Facts are keyed by (extractor build id, blob oid)** (architect, D4).
A snapshot is a list of (path, blob id): the index, a commit, or the working tree.
There are no checkouts.

A release changes the version of `hoglint-native` in Cargo.lock even when the extractor stays the same.
For the facts id alone, the Rust and Python source hashers omit the version lines of the two workspace packages in Cargo's generated lockfile.
Dependency versions, sources, checksums and edges still count. The native and engine ids still cover the whole lockfile.
The first release with this key starts a new namespace. Later version-only releases can reuse it.

**One fact database per facts id** (D19): SQLite in WAL mode, insert-or-ignore, shared by all worktrees.
- Each entry holds the record as JSON for the Python packs, compressed with lz4 one key at a time (since layout 4).
  It also holds a binary body for the link, uncompressed (D57 as it stands).
- Entry ids are never given out twice (layout 5, `AUTOINCREMENT`): a key whose rows were lost from outside is a miss, never another entry's facts. A write that breaks a constraint can only come from outside, so the database is moved aside like a corrupt one.
- Each body, and each frame of a record, has a checksum (layout 6): the first 8 bytes of the sha256 of the entry's extract config id, its oid and the bytes.
  A body that fails its checksum, or that does not decode, is a miss: the file is extracted again and its entry stored anew (principle 3, D28).
  A frame that fails its checksum is a record the database cannot give, so the file is extracted again and the record repaired.
  The decoder also refuses a count of items larger than the bytes left, so a damaged body cannot make it allocate without bound.
  A checksum finds damage, not a forged entry: whoever can write the file can write a matching checksum.
- Size for the PostHog monorepo: 321 MB at 461ef834c48 (Nov 11).
  It was 465-483 MB before phase N6.
- The bound is 1 GB.
  The prune keeps the current database and the one other opened most recently, removes empty directories, and never trims a row that a run read since the day before.

**One cached artifact type above facts: the run summary** (architect, D3; refined in D16 and D34).
- Key: (input set digest, engine id, policy hash, framework digest).
  The input set is (path, blob oid) over the discovered sources, the declared side inputs, the ledger and the policy's data files (a rule's `classify` file, a pack's policy files).
  A run reads those data files from its snapshot, as every other input, and a `classify` file the snapshot lacks is a config error (D189, Dec 8: a working-tree run read it from an empty scratch root, so `check` and `check --index` stored two answers under one key).
  A run of a git tree reads them from its policy root instead, as it reads the policy: a plain check's HEAD baseline judges HEAD's tree under the working tree's policy, so it reads the working tree's files, which the policy digest hashes (D205, Dec 8: it read HEAD's, and a new `classify` file made the check exit 2).
  D34 replaced the whole-repo tree oid with this digest.
- Readers: the `check` baseline (new findings against inherited ones), the base and head of `compare`, the run memo, `query`, `explain`, and a summary published by CI.
- Only an exact key match counts.
  A corrupt or mismatched entry is a miss.
- A staged run reads every input from the index (D33).
  Only a tree run writes the store (D40).
  A working-tree snapshot is the index's blobs plus what `git status` reports; nothing else on disk is an input.
- A symlink inside the tree is read as its target (D41).
  An unreadable source always blocks, and a summary that holds one is never stored (D32 amended).
  Unreadable means the engine has no facts of it: a file it cannot read, one that does not decode or parse, or one nested deeper than 1,000 syntax levels (D199, D201, Dec 8). `[discovery] exclude` keeps a file broken on purpose out.
- Plugins declare the distributions they import.
  The framework digest covers the `.py` RECORD rows of those distributions on an intact install.
  Native extensions, package data and transitive imports are not covered.
  The supported contract is "declared distributions, intact installs" (D32, scoped down).
- The engine id is a digest of the engine sources, never of a platform binary.
  Paths come from git, never from the file system (D14, portability).
  The cross-platform gate passed at 461ef834c48 on macOS arm64, Linux arm64 and Linux amd64.

**The pack memo keeps each pack step's items with the reads they made** (stage S3 in `08-fast-hook.md`; `hoglint/core/memo.py`, `hoglint/native/memo_store.py`).
- One SQLite file per engine id and layout in `memo/` under the cache root; layout 5 since Nov 16.
- A later run reuses an item's output when every read the item made has the same answer again.
  That run may be on another tree, so a read names what it asked by values with one meaning in every tree: paths, module and symbol names, content keys.
- A lookup at a site (`value-lookup`, `chain-lookup`) names the site by its def index and line, which have a meaning only in one content of the file.
  So its key also holds the file's content key: where the file has other content, the read is a change and the link is not asked.
  The lookup also notes the file read, so an item that looked up a site of a file with no content key is not stored.
- A read that cannot be answered again (its file gone, a def index the file does not have, any error) is a change, and the item runs again: never a crash, never "unchanged" (architect, Nov 16).
- A step whose items are not stored (apps, relations, get-model) runs outside the tracer's frames unless stats count its reads: no check reads what it would note (D183).
  The link answers a def index that a file does not have with an error, not a panic.

**`compare` reuses the summaries `check` stores** (the driver's brief, Dec 7; D176).
- What prompted it: `check` stored its summaries without group edges (`with_triples = False`), which `compare` lists, so the summary the hook left behind never served `compare`: every `compare` scanned the base again and ran the head again (timing job, Dec 7: 66 s CPU right after a pre-commit of the same tree, 36 s when only the base was stored).
- Decided: every summary a run stores lists its group edges. `compare` takes its head from the store, as the run memo does for `check` (same key, the same ledger read, no extractor failure), when its couplings serve the change's renames; else it runs the head and stores the summary. Its exit code reads the summary, so a stored head and a run decide alike. A level a group claims needs the head's run result for the files it stops watching, so with one the head always runs.
- Mine: the group edges are walked in the link (`Link.group_edges`), with the labeler's group of each graph module and of each module an edge sits in (a pack can site one in a third-party module), over the Python walk, because the Python walk made an `Edge` object of each of the 1.78 million edges: 15.9 s CPU on PostHog with its external packages installed, against 0.29 s for the link's walk, with the same 9,428 edges. They add about 34 KB (zstd) to a summary of about 935 KB. No Python walk remains (D168: no Python copy of Rust logic); a test checks the link's triples on the model repository against triples read from the sources, with an edge sited outside the graph too.
- Mine: `compare` says where a stored head came from in one line (`head summary: the stored summary <key>`, JSON `head.source`), as it does for the base; a run says nothing. Proven: a push right after a pre-commit runs neither the head nor the base, and prints the same text and JSON, with the same exit, as the same `compare` in an empty store, apart from those lines (`tests/rules/test_compare_reuse.py`).
- Measured on PostHog (master, `compare --base <master> --head <sha> --base-engine current`, the commit judged by the pre-commit hook first, 2 runs each, load 3 to 6): right after the pre-commit 6.2 s CPU and 6.7 s wall, both summaries stored, the same for a second push and for a 3-commit branch; after a pull (base not stored) 25.9 s CPU and 21.8 s wall, the head stored and the base scanned. Before (7197b52, without `--head`, clean working tree): 64 s CPU and 54 s wall in both states, 3.5 GB max RSS against 0.8 GB warm and 1.7 GB after a pull.
**A reuse `compare` checks out no commit** (the driver's brief, Dec 7; D178).
- What prompted it: with both summaries stored, `compare --head` still took 6.2 s CPU on PostHog. A cProfile of the warm push case put 6.1 s wall in `git worktree add` of the base and 2.5 s in its removal; reading the two summaries and the report took about 0.4 s.
- Mine: the base's policy files and its engine lock are written alone into a scratch directory (`CompareBase`), as `--head` does for the head, and the base commit is checked out only when something reads its code (a base run, an evaluation under the head's policy, a claimed level) or an engine package inside the repo. A base without a config reads its ledger from the checkout, as before. Runs read the same checkout as before, so no row moves.
- Measured on PostHog, the warm push case (a pre-commit, its commit, then `compare --base <master> --head <sha> --base-engine current`), 2 runs each, alternating, load 4 to 9: 6.3 and 6.5 s CPU (8.1 and 9.6 s wall, 0.8 GB max RSS) before; 1.2 and 1.1 s CPU (2.0 and 1.4 s wall, 0.2 GB) after. The same compare in an empty store printed the same text and JSON, apart from the provenance lines, with the same exit.

**`compare` stores base code under the head's engine and policy** (the driver's brief for 0.3.6, Dec 7; D184).
- What prompted it: a branch that changes the policy or the engine pin paid a checkout of the base and a full run of base code under the head's engine and policy on every push, about 30 s on PostHog, because that run was never stored.
- Decided: the run is stored and read back under its key: the base tree's inputs digest under the head's patterns, the head's engine id, policy digest and framework digest. The store's rules hold: a run with a failed producer or an unread source is not stored, writes are atomic, a corrupt entry is a miss. A level a group claims still evaluates base code for its unwatched files, as before.
- Mine: the inputs digest is marked (`BASE_UNDER_HEAD`), over the plain digest, because this run reads no ledger and no exceptions. Unmarked, a policy edit on the base commit gives the head's summary the same key, and `compare` read the head's summary, ledger and exceptions applied, as base code under the head's policy. A test fails without the mark.
- Proven: a second push of a policy change runs nothing and checks out no commit, and prints the same text and JSON, with the same exit, as the same `compare` in an empty store, apart from the provenance lines (`tests/rules/test_compare_reuse.py`).
- Measured on PostHog (master 440bd111437, a branch that adds one preset rule, `--base-engine current`, 2 runs each, load 3 to 6): the second push 35.0 and 33.5 s CPU (31.6 s wall) before, 1.6 and 1.7 s CPU (1.6 and 1.7 s wall) after; with `--json-out` 36.0 and 35.3 s before, 3.1 s after. The first push stays at about 103 s CPU and 59 s wall: it also runs the head under the base's policy (`head_base`), which it stores. Same text, JSON and exit in all pairs.
- Limit: the first push of each new merge base pays the full run, as any base scan does.

**`compare` frees each graph once it stops reading it** (driver, Dec 22; D298).
- What prompted it: a `compare` that found nothing stored kept every graph it linked, and the head's run result, for the whole command. On PostHog four links (a branch that changes `[discovery]`) peaked 4.91 GB over one full check of the same head, two links 1.65 GB, about 1.63 GB per kept graph. A rule fixed before that measurement (free the graphs if four links peak 1.5 GB or more over a full check) fired.
- Decided: each `compare` link runs `alone`. Before it links, the runner and the graph source let go of every graph they hold and collect, unless the source holds the graph this link reads. The collection is needed because a judged rule context sits in reference cycles with its graph while a native run keeps the collector off. The head's run result is kept only for a level a group claims, and `head.from_store` is a field set where the head is made, so it says whether a stored summary stood in for the head, not whether a result object was kept. Head code under the base policy runs before the base scan, and when its key equals the base's, its summary is the base, so the base still links once.
- Mine (driver): no trim of the allocator after a free, because the trim is glibc only and its cost was not timed alone.
- Mine (builder): release when the next link misses, over right after each step, because head code under the base policy may read the head's graph by key, and only the link knows its key.
- Mine (builder): keep the last scan's graph through the report, because a release costs 0.17 to 0.28 s and lowers no peak when nothing links after it.
- Measured on PostHog (the Dec 15 day start, nothing stored, 3 runs per arm, against the code before in the same hour): four links 2.85 GB, +1.04 GB over a full check; two links 2.30 GB, +0.49 GB. Wall +0.77 s on four links and −0.35 s on two, neither resolved. One of six runs peaked at +1.48 GB, from free pages that glibc kept. The same exit and report in every run. A warm push frees nothing and pays nothing.
- Limit until D310: the retarget check's cores were freed with the rest, so a `compare` whose grown lines need retarget admission linked one or two cores again (counted on the model repository: one with the same policy, two with a policy change).
- Decided since (D310, driver, Dec 22): before it lets the graphs go, the runner keeps each graph's declared names and modules by core key, and retarget admission reads those before it links a core. Mine (builder): the names and modules, over keeping the two retarget snapshots' graphs out of the release, because those graphs would stay alive through the next links. Mine (builder): no declaration names in the summaries, because outside the test seam none carries them (D278), every summary would grow by the whole symbol list, and a base that a pinned engine scanned gives no core names of this engine. Cost (estimate): 30 to 60 MB per released graph on PostHog until the command ends; not visible in the measurement below.
- Decided since (D311, driver, Dec 22): when head code is base code, `base.source` says that its summary stands in for the base scan, and `base.from_store` is that summary's provenance.
- Measured since (D312, the same setup, 3 runs per arm against the tree before in the same hour): four links 2.29 GB, +0.41 GB over a full check, and two links 2.05 GB, +0.17 GB, with no spread over 9 runs; walls 0.3 to 0.5 s shorter. The drop sits in the round's Python changes and the cleanup's Rust change, which change what the links allocate, so glibc reuses freed pages between links; the shared thread pool adds about 60 MB. Not shown on another glibc or on macOS.

- Limit: a change with Python file renames needs the couplings of the renamed modules, which a summary `check` stores does not hold, so its head runs.

**A consuming repo's main-branch CI can publish run summaries under the same key, from an existing CI job, with no new workflow** (owner, Nov 9; D14).
A PR's `compare` then restores the merge base's summary, and runs the full base scan on a miss.

**A missing baseline is computed inline; there is no background job** (architect, D39).
The target is Ruff-like speed from the tool itself, not a job that hides a second run (owner, Nov 10).
The push departs from it: `hook warm` stores the merge base's summary (D216, Dec 9) and HEAD's (D252, owner, Dec 21) in the background, because the quick pre-commit hook stores no head and a push would run it.

**The change store and the quick check's index** (owner, D268; driver, D270, D273, D275 to D279, D282, D283, D285, D286, D290 to D294, D297, D299, D302 to D305, D313, D314, D317, D319, D325).
- The owner kept the index across days (Dec 20: "option B, with the multi-day measurement first") and set the change store's cap at 2 GB (Dec 18: "2 GB, then measure").
- At 500 MB a four-day replay lost its index: one index key held about 225 MB, the cap fit two, and 21 of 22 index builds on one day failed with "database or disk is full". At 2 GB no build failed, and the store held 1.3 GB with 6 index keys after four days (D268).
- A first run that found no room in a store sends its key's checks to the full check for an hour, over draining the store's reclaim, which took 18.5 s to free 32 MB (D268). Only that failure backs off, because only a store with no room fails the same way on every try; a busy store is free at the next commit, which tries a first run again (D285). A quick check that raises records nothing: an hour of full checks cost about 9 s per check (estimate), the crash costs its own commit about 2 s (D275).
- The policy is in the index key, over policy digests per rule and per section: one shared index flip-flopped between worktrees on different presets, five first runs in two days of replays (D276). Each policy keeps an index, about 23 MB on PostHog (measured), and the 30-day prune of idle indexes stays. The policy's data files are in the key by their bytes, so a changed `classify` file that no quick check staged cannot leave old rows served (D290).
- An index's root has no count bound in the change store, over a larger bound, because the roots of live policies would evict each other at any bound: nine policies committing in turn in one clone paid four "no root" first runs in a second round under eight roots per checkout, and none without the bound (D282). The 30-day prune of idle indexes deletes their roots too, but only those written before its cutoff: another clone's first run may have written a fresh root under the same identity a moment before, while the sidecar still held the key's idle index (D293). Byte pressure still evicts the oldest root.
- A first run that replaces an index's root queues the old root's pages for reclaim, as every other removal does. Before, those pages stayed as orphans: a later root that held one failed its insert, so patches failed and every check of that key installed every view again, and a first run's save rebuilt the store, which dropped every other index's root. A replay of Dec 15 took 37 s less over 62 checks with the fix (D283).
- Only a quick check's first run records: when every full staged check recorded, full checks were 61% to 70% slower (D273). A run that read a root stores no summary, because partial equals cold is proven on small selections only (D277).
- Pack subscriptions only in builds with a capture, whose steps store item frames too: subscriptions on every staged build cost a plain `check --index` about 1.4 s when it runs two analyses, and the narrowing alone left a first run with no frames (D279). Measured since: that check is +0.58 s over main on two analyses, about its gap with the stores off (+0.51 s), so no subscription cost is left there. A hand-off that linked from a root keeps subscriptions: without them, hand-offs from the root were 3.16 s slower on the mean (D291). One that the bound sent cold builds without them: with them it was 1.3 to 2.8 s slower than cold, without them 0.03 to 0.23 s (D292).
- `focused/` and `answers/rules` are registered stores; one first run per clone builds at a time, under `focused/build-<digest of the git common dir>.lock`, whatever its policy (D270, D286).
- The sidecar and the change store run their setup (journal mode and schema) through one helper that tries again on a locked database until the store's busy timeout, because SQLite turns a second connection's switch to WAL down at once, without waiting: two checks that set up a new sidecar together lost one to "database is locked" in 40 of 40 pairs, and 0 of 40 with the retry (D294). The pack memo store goes through the same helper with its own busy timeout of 10 s: before, two processes that opened a new memo store at once failed in 20 of 20 pairs, and the loser ran every pack item without the memo (D299).
- The index stores, per file, what the pack read for its symbol facts and a digest of each part of it, so a quick check can tell whether a commit moves a fact without running the pack (D297). The stored reads, the largest of these lookups (208 KB compressed on PostHog since the reads keep the modules the link cannot find, D305), are decoded only when a quick check patches. The index also stores the names of the settings that loader calls read (D302) and that migrations name a model with (D314), and which fact keys each pack wrote, so a quick check can tell a fact that no digest covers (D304). Only a first run stores these names, so a commit with a loader call in a file whose staged blob the index lacks goes to one (D313).
- The index's counts stand for HEAD's only while it holds each commit file as HEAD has it. A first run builds the index from the staged tree, so on the retry of its commit they do not. Worktrees share the index, so a count can also come from a file that another worktree's check judged beside its own change; the ledger tells when such a count is short. In both cases a line that looks stale goes to a run that reads HEAD (D317, D319).
- A damaged index is deleted, over a repair of its row, because a first run writes every row anyway. A value that does not decode, a value of another shape and a row whose checksum does not hold take the one path of a store that SQLite calls corrupt. The bodies of the blob map and the lookups rest on zlib's checksum, and the symbol page's parts on their own digests (D324), so only the plain rows got a column (D325).
- A patch keeps the higher of the old and the new count of a refreshed file's lines of a rule that reads pack-only edges or attributes (D325), because the quick link holds none. A count that is too high is safe there, as the full check decides every stale or dropped line of such a rule (D319).

**A run with an extractor failure is never stored** (driver, D163).
`SummaryStore.put` refuses a summary with any item of extractor cause, and `get` reads one, written by an older engine, as a miss, so `Baselines.prepare`, `head_scan` and every other reader skip it.
A producer can fail for a reason outside the key (memory, a full disk, a bug in a wrapper), and the key cannot tell: a stored HEAD summary of such a run turned the next healthy check's inherited unknowns into introduced ones (exit 2).
`RunMemo` already refused such summaries on read; the baselines did not.

## What may be copied to another machine

A CI job may seed a run with a cache root that another machine filled.
Only `facts/` is a portable store.

| Under the cache root | Copy to another machine | Why |
|---|---|---|
| `facts/` | Yes | Data only. The file name holds the facts id and the table layout. A row's key holds the extract config id and the blob oid, or the sha256 of a third-party file's bytes, which mean the same on every machine and platform. A damaged row is a miss. Copy a database while no run has it open, or copy it with SQLite's backup (`VACUUM INTO`): a copy made during a write can be torn. |
| `memo/`, `summaries/`, `inputs/`, `packs/`, `answers/` | Not as a portable store | Data, and a damaged entry is a miss. But an entry holds what the run that wrote it declared it read, and a later run checks those reads, not the entry against the sources. The keys of `answers/site-packages` hold directory inodes and times, which seldom match on another machine. Run summaries go to other machines as `hoglint summary export` files (D14), not as a copy of `summaries/`. |
| `changes/` | Keep local | The roots refer to the checkout and engine that wrote them. A quick check's next first run rebuilds the store. |
| `focused/` | Keep local | The index names the repository by its git directory and pairs with a root in this machine's `changes/`. A copy without its root is a first run. |
| `extractors/`, `engines/` | Never | Executable content. `extractors/` holds `hoglint-facts` binaries by native id, and a lookup runs the stored binary to read its id. `engines/` holds the Hoglint versions that base commits pin, and `compare` runs them. A file there runs with the rights of the user. Each machine fills them from its own installs. |

A checksum finds damage, not the writer.
A copied store is only as trustworthy as the run that wrote it.
Restore one only from a writer you trust, such as a main-branch CI run that no pull request can write to; otherwise run cold.
`hoglint ci facts stage` and `install` do the copy and the checks of an untrusted archive; the workflow keeps the transfer and the provenance (`hoglint help ci`).

## Why

**D224 (Dec 15, 2026).** Source edits can invalidate summaries while leaving policy syntax unchanged. A stored path list saves a full listing on a hit. Disabling the answer cache also disables hints, the inputs store, digest inheritance and HEAD ledger reuse so cold checks exercise the full reads.

- Content keys: a cache hit reads no file, and staged mode reads the right policy.
- One summary type serves five readers, and an exact key cannot drift from a clean run.
- D28: an adversarial review showed that one editor save could poison a machine-wide fact entry for good.
- The checksums (layout 6): a store restored from a CI cache can hold a body that is damaged but passes the length check.
  Before them, a body that did not decode failed the run, and a body with one changed string decoded to the facts of other bytes.
  A record frame with one changed literal byte decompressed to its length, so a pack read wrong text.
- D33 and D34: staged runs read side inputs from the working tree, and one untracked file anywhere stopped the summary store, so misses were common.
  A miss cost 25.0 s and 2.33 GB; a hit cost 8.3 s and 1.40 GB (same minute, Nov 10).
- D40: a working-tree run stored under HEAD's key what `git status` cannot see (ignored `__pycache__`, sparse checkouts, skip-worktree bits).
- The JSON records stay: the binary body is a reduced projection for the link, not a copy.
  It lacks 66 % of the bytes the packs read.
- lz4 per key: zstd level 3 would give 63 MB for the records, at three times the decode time.
  lz4 is pure Rust and faster.
  Whole-record lz4 cost +0.045 s per warm check in the Django pack; per-key frames brought it back to the base.
- The content key in a lookup's read (layout 5): before it, the key held only the path, the def index and the line.
  A cache filled from one tree and then used for an older tree asked a stored def index of a file with fewer defs, and the run crashed.
  In the same pair, most stored lookups at a def index of a changed file still held: they answered about whatever def had that index now.
  Each of those items also held the read of its file, which had changed, so none was reused; the read alone did not say that.
- The 1 GB bound: the prune keeps two engine versions, and one version is 305-321 MB.
  So 500 MB could not hold them, and the size trim removed rows that the next check needs.

## Considered and rejected

**D224 (Dec 15, 2026).** A repository path cannot identify a parsed answer because staged bytes can change in place. Only the expendable list of paths to try uses that key.

| Idea | Why rejected | Who, when | Source |
|---|---|---|---|
| About 29,000 small fact files | Replaced by one database | Architect, D19, Nov 9 | `docs/history/decision-log.md` |
| A mapped, position-independent fact store (D37) | Peak 1.25 to 1.11 GB for +1 s CPU per check; a full version about 3,000 lines for at most 0.24 GB | Architect withdrew it, D56 | `docs/research/spike-n5.md` |
| Drop the JSON records table ("one copy") | The premise was wrong: the body is a reduced projection; a new lossless format is several hundred lines in the gate path | Architect, Nov 10 | `docs/history/decision-log-3.md` |
| Compress the binary bodies with lz4 | 305 to 209 MB for +0.09-0.11 s CPU per warm check | Architect, Nov 10 | `docs/history/decision-log-3.md` |
| List site-packages from RECORD instead of a walk | A stale RECORD or an unlisted file differs silently; the walk stays (0.11 s) | Reverted in N6; architect | `docs/history/decision-log-3.md` |
| Never store dirty files | Hides the race instead of detecting it | Architect, D28 | `docs/history/decision-log-2.md` |
| Never store a working-tree run (a reviewer's smaller fix) | Leaves two meanings of "working tree" in two engines | Architect, D40 | `docs/history/decision-log-2.md` |
| Fetch main-branch summaries over the network locally | Costs about the same as computing; needs auth | Architect, D14 | `docs/history/decision-log.md` |
| A background warm from git hooks on a baseline miss | The target is Ruff-like speed, with no job (owner, Nov 10). Taken up for the push: D216 warms the merge base, D252 the head | Architect, D39; owner, D252 | `docs/history/decision-log-2.md`, `docs/history/decision-log-3.md` |
| A stronger database (Redis-like) under Hoglint | Storage is about 0.1 s of a 3.75 s check | Brainstorm only, Nov 10 | `docs/history/decision-log-3.md` |
| Trim the allocator (`malloc_trim`) after `compare` frees a graph | glibc only, and its cost was not timed alone; the free alone meets the 1.5 GB rule (+1.04 GB on four links) | Driver, D298, Dec 22 | `docs/history/decision-log-3.md` |
| Free each of `compare`'s graphs right after its step | Head code under the base policy may read the head's graph by key, and only the link knows its key, so that graph would be linked twice | Builder, D298, Dec 22 | `docs/history/decision-log-3.md` |
| Declaration names in `compare`'s summaries for the retarget check | Outside the test seam no summary carries them; every summary would grow by the whole symbol list, and a base that a pinned engine scanned gives no core names of this engine | Builder, D310, Dec 22 | `docs/history/decision-log-3.md` |
| Keep the two retarget snapshots' graphs out of `compare`'s release | One or two whole graphs would stay alive through the next links on every missed warm; the names and modules are all the retarget check reads | Builder, D310, Dec 22 | `docs/history/decision-log-3.md` |

## What would change the answer

- Compressing the bodies comes back if a later design reads bodies for changed files only.
- A local fetch of summaries: revisit if a measured baseline in a fresh worktree takes more than about 5 s.
- One cache per machine on a busy laptop pays 1-2 s of disk reads when pages are evicted (15 of 26 base runs in the N5 spike).

## Open

- **The two cache trade-offs** (bodies uncompressed, the 1 GB bound): open since Nov 11.
  The bound is the owner's to change.
  The change store's 2 GB is apart from it (D268); "then measure" waits for a developer's machine.
- **A mark for a read Python-engine namespace** is deferred until the next change that moves the facts id.
- No reason is recorded for keeping exactly two engine versions in the prune.
- A contradiction in the notes, settled: one log entry gives 305 MB (layout 3); the later measurement after layout 4 gives 321 MB.
  321 MB is current.

## Sources

`docs/history/decision-log.md` (D3, D4, D10, D14, D16, D19); `docs/history/decision-log-2.md` (D28, D32-D34, D37, D40, D41); `docs/history/decision-log-3.md` (D56, D57, D252, D256, D266 to D320); `docs/research/spike-n5.md`; not published (the progress log).
