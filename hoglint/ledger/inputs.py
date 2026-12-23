"""What a run reads besides its policy: its sources and its side inputs, and the files of one git
tree, read by blob id with no checkout.

A staged run captures the index once with `git write-tree`, and every later read uses that tree:
the sources, the policy and the side inputs. `TreeFiles` writes chosen files of a snapshot's
listing (listing.py), a git tree's or the working tree's, into directories.

Side inputs are the files a run reads besides its sources and its policy files: what providers
and coverage adapters declare (`inputs` in plugins.py), the files layout rules ask about, and
the ledger. `RunPatterns` holds their path patterns, which depend on the config alone, so they are
known before a run.
"""

from __future__ import annotations

import re
import hashlib
import tempfile
from collections.abc import Callable, Iterable
from functools import cached_property
from os.path import commonprefix
from pathlib import Path

from hoglint.config.model import Config
from hoglint.config.schema import required_file
from hoglint.globs import CAPTURE_RE, Braces, alternatives, literal_ends, tokens, translate
from hoglint.ledger.cache import INPUTS, INPUTS_STORE, RunStores, write_atomic
from hoglint.ledger.envelope import ConfigInputs, EngineError
from hoglint.ledger.listing import SOURCE_SUFFIXES, Listing, Listings
from hoglint.plugins import REGISTRY, declared_inputs

SOURCE_INPUTS = tuple(f"**/*{suffix}" for suffix in SOURCE_SUFFIXES)
INPUTS_DIGEST_CHARS = 40
PATTERN_DIGEST_CHARS = 16
# What an inputs digest hashes; a cached digest of another layout is never read.
DIGEST_LAYOUT = "l3"
# A stored digest of any other form is damaged, so it is a miss.
STORED_DIGEST = re.compile(f"[0-9a-f]{{{INPUTS_DIGEST_CHARS}}}")


def longest_literal(pattern: str) -> str:
    """A contiguous run every match contains. The slash of an optional **/ belongs to the token."""
    best = ""
    start = 0
    for token in tokens(pattern, Braces.LITERAL):
        if not token.literal:
            best = max(best, pattern[start : token.start], key=len)
            start = token.end
    return max(best, pattern[start:], key=len)


class InputPatterns:
    """Path patterns as one regex: `**` spans directories, `*` and `?` stay in one segment. A
    path may hold any character, a newline included, as discovery takes it."""

    def __init__(self, patterns: Iterable[str]) -> None:
        self.patterns = tuple(sorted(set(patterns)))
        regex = "|".join(f"(?:{translate(pattern, Braces.LITERAL)})" for pattern in self.patterns)
        self.regex = re.compile(regex, re.DOTALL)
        # Keep the suffix test even when some globs end in a wildcard. For those
        # globs, a shared part of a required literal can also rule out a path.
        # An empty shared part admits every path to the exact regex.
        ends: list[str] = []
        literals: list[str] = []
        for pattern in self.patterns:
            _, end = literal_ends(pattern, Braces.LITERAL)
            if end:
                ends.append(end)
            else:
                literals.append(longest_literal(pattern))
        self.ends = tuple(ends)
        self.required = commonprefix(literals) if literals else None

    def matches(self, path: str) -> bool:
        if not path.endswith(self.ends) and (self.required is None or self.required not in path):
            return False
        return self.regex.fullmatch(path) is not None

    def digest(self) -> str:
        return hashlib.sha256("\0".join(self.patterns).encode()).hexdigest()[:PATTERN_DIGEST_CHARS]


class RunPatterns:
    """The path patterns of everything a run of `config` reads but its policy files. A command
    keeps one per config object (`RunLoads.patterns`), so every reader of a run's patterns
    reads the same ones."""

    def __init__(self, config: Config) -> None:
        self.config = config

    def declared(self) -> tuple[str, ...]:
        """What each provider and coverage adapter declares: the files a plugin reads, a level's
        claiming input too."""
        patterns: set[str] = set()
        for spec in self.config.providers.values():
            patterns.update(declared_inputs(REGISTRY.providers.get(spec.use), dict(spec.options)))
        for spec in self.config.rules.values():
            if spec.primitive == "coverage":
                adapter = REGISTRY.coverage_adapters.get(str(spec.input("adapter")))
                options = {key: value for key, value in spec.inputs if key != "adapter"}
                patterns.update(declared_inputs(adapter, options))
        for level in self.config.levels.values():
            if level.claimed_by:
                adapter = REGISTRY.coverage_adapters.get(str(level.claim_option("adapter")))
                options = {key: value for key, value in level.claimed_by if key != "adapter"}
                patterns.update(declared_inputs(adapter, options))
        return tuple(sorted(patterns))

    def side(self) -> tuple[str, ...]:
        """What each provider and coverage adapter declares, and the paths layout rules ask
        about, each `{a,b}` alternative of them. A layout rule asks only whether a path exists, so
        its patterns cover every file under such a path too."""
        patterns = set(self.declared())
        for spec in self.config.rules.values():
            if spec.primitive == "layout" and spec.within:
                within = CAPTURE_RE.sub("*", spec.within)
                for name in (*spec.files, *spec.absent):
                    for choice in alternatives(required_file(name)[0]):
                        path = f"{within}/{choice.strip('/')}"
                        patterns.update((path, f"{path}/**"))
        return tuple(sorted(patterns))

    @cached_property
    def patterns(self) -> InputPatterns:
        """Sources, side inputs, the ledger and the policy's data files (a rule's `classify` file,
        a pack's policy files). A run reads those data files from its snapshot, so they are in its
        key, and an uncommitted edit to one makes a run of the working tree, not of HEAD's tree."""
        policy_files = ConfigInputs.of(self.config).policy_paths()
        return InputPatterns((*SOURCE_INPUTS, *self.side(), self.config.ledger.file, *policy_files))

    @cached_property
    def plugin_patterns(self) -> InputPatterns:
        return InputPatterns(self.declared())


class InputDigests:
    """The `inputs` part of a summary key: a digest of (path, mode, blob oid) over every file of a
    git tree that the run's input patterns match, sorted by path. A link's blob is the one it
    leads to, and an unreadable link has none (D41). A tree is immutable, so the digest of each
    (tree, patterns) pair is kept under `<cache>/inputs`, and a tree seen before needs no listing.
    That file is a cache: one that does not read is computed again."""

    def __init__(self, cache: Path, stores: RunStores | None = None, listings: Listings | None = None) -> None:
        self.root = cache / INPUTS
        self.stores = stores or RunStores.current()
        self.listings = listings or Listings()
        self.known: dict[tuple[str, str], tuple[str, bool]] = {}

    @staticmethod
    def compute(listing: Listing, patterns: InputPatterns) -> str:
        # inherit relies on only the path, mode and followed blob of matching files.
        hasher = hashlib.sha256()
        for path in sorted((path for path in listing.modes if patterns.matches(path)), key=str.encode):
            hasher.update(f"{path}\0{listing.modes[path]}\0{listing.blob(path) or ''}\0".encode())
        return hasher.hexdigest()[:INPUTS_DIGEST_CHARS]

    def of(self, repo: Path, tree: str, patterns: InputPatterns) -> str:
        """The digest for `tree`; empty when there is no tree."""
        if not tree:
            return ""
        if not self.stores.on(INPUTS_STORE.name):
            return self.compute(self.listings.tree(repo, tree), patterns)
        key = (tree, patterns.digest())
        found = self.known.get(key)
        if found is None:
            self.stores.opened(INPUTS_STORE.name)
            found = self.read(key)
            if found is None:
                listing = self.listings.tree(repo, tree)
                found = self.compute(listing, patterns), any(map(patterns.matches, listing.link_oids))
                self.keep(key, found)
            self.known[key] = found
        return found[0]

    def inherit(self, head: str, tree: str, patterns: InputPatterns, changed: set[str]) -> bool:
        """Reuse HEAD only when no input changed. A matching link could have a changed
        target outside the patterns. Keep the answer for when this tree becomes HEAD."""
        if not self.stores.on(INPUTS_STORE.name):
            return False
        pattern = patterns.digest()
        found = self.known.get((head, pattern))
        if found is None or found[1] or any(map(patterns.matches, changed)):
            return False
        key = tree, pattern
        if key not in self.known:
            self.known[key] = found
            self.keep(key, found)
        return True

    def path(self, key: tuple[str, str]) -> Path:
        return self.root / f"{key[0]}-{key[1]}-{DIGEST_LAYOUT}"

    def read(self, key: tuple[str, str]) -> tuple[str, bool] | None:
        path = self.path(key)
        try:
            body, checksum = path.read_text(encoding="ascii").splitlines()
            digest, links = body.split()
        except (OSError, ValueError):
            return None
        if not STORED_DIGEST.fullmatch(digest) or links not in ("0", "1"):
            return None
        if hashlib.sha256(f"{path.name} {body}".encode()).hexdigest() != checksum:
            return None
        return digest, links == "1"

    def keep(self, key: tuple[str, str], found: tuple[str, bool]) -> None:
        path = self.path(key)
        digest, links = found
        body = f"{digest} {int(links)}"
        checksum = hashlib.sha256(f"{path.name} {body}".encode()).hexdigest()
        try:
            write_atomic(path, f"{body}\n{checksum}".encode())
        except OSError:
            return


class TreeFiles:
    """Files of one snapshot, written into directories on request: a git tree, or the working
    tree as git sees it (D40), so a plugin of a working tree run never reads an ignored file or a
    file behind a skip-worktree bit. As a run's `RunFiles` (plugins.py) it writes one directory per
    plugin, each holding exactly the files the plugin declares, into `work_dir`, and answers
    whether a path exists only for a path `asked` matches: the run's input patterns, so the
    answer is in the run's key. The first plugin directory reads the bytes of every file
    `declared` matches (what the run's plugins declare) in one call; the later ones only write."""

    def __init__(
        self,
        listing: Listing | Callable[[], Listing],
        work_dir: Path | None = None,
        asked: InputPatterns | None = None,
        declared: InputPatterns | None = None,
        stores: RunStores | None = None,
    ) -> None:
        self._listing = listing
        self.work_dir = work_dir
        self.asked = asked
        self.declared = declared
        self.stores = stores or RunStores.of_environment()
        self.plugin_roots: dict[tuple[str, ...], Path] = {}

    @cached_property
    def listing(self) -> Listing:
        """A stored line report may need no plugin files at all."""
        return self._listing if isinstance(self._listing, Listing) else self._listing()

    @cached_property
    def declared_bytes(self) -> dict[str, bytes]:
        if self.declared is None:
            return {}
        declared = self.declared
        return self.listing.read(path for path in self.listing.modes if declared.matches(path))

    def write(self, target: Path, paths: Iterable[str]) -> None:
        """Writes the paths the snapshot holds and can read under `target`; the others are left out."""
        self.listing.write(target, paths)

    def scratch(self, prefix: str) -> Path:
        return Path(tempfile.mkdtemp(prefix=prefix, dir=self.work_dir)).resolve()

    @cached_property
    def root(self) -> Path:
        """An empty directory that stands for the snapshot, which a message may name."""
        return self.scratch("tree-")

    def plugin_root(self, patterns: tuple[str, ...]) -> Path:
        found = self.plugin_roots.get(patterns)
        if found is not None:
            return found
        root = self.scratch("plugin-")
        wanted = InputPatterns(patterns)
        paths = [path for path in self.listing.modes if wanted.matches(path)]
        unreadable = self.listing.write(root, paths, self.declared_bytes)
        if unreadable:
            more = f" and {len(unreadable) - 1} more" if len(unreadable) > 1 else ""
            raise OSError(
                f"cannot read {unreadable[0]}{more}: a link that leads nowhere in the snapshot, or a lost file"
            )
        self.plugin_roots[patterns] = root
        return root

    def logical(self, text: str) -> str:
        """`text` with each scratch directory this run wrote named by the snapshot's own paths:
        a message names `products/x/turbo.json`, never the directory a run happened to write."""
        roots = list(self.plugin_roots.values())
        if "root" in vars(self):  # the snapshot's directory, only when the run made it
            roots.append(self.root)
        for root in roots:
            text = text.replace(f"{root}/", "").replace(str(root), ".")
        return text

    def file(self, path: str) -> Path | None:
        """Where the snapshot holds the file `path`, written into a directory of its own; None
        when it holds no such file. An absolute path is a file of its own policy root
        (`PolicyFiles.anchored`), read as it is."""
        root = self.root if Path(path).is_absolute() else self.plugin_root((path,))
        found = root / path
        return found if found.is_file() else None

    def inputs_key(self, patterns: tuple[str, ...]) -> str:
        """The inputs digest (`InputDigests.compute`) of the files `patterns` match: what a plugin
        that declares `patterns` reads. Empty when one of the files has no blob (its bytes are on
        disk, or it is a link that leads nowhere), so no blob id names its content."""
        wanted = InputPatterns(patterns)
        if any(self.listing.blob(path) is None for path in self.listing.modes if wanted.matches(path)):
            return ""
        return InputDigests.compute(self.listing, wanted)

    def holds(self, path: str) -> bool:
        """Whether the snapshot holds `path`. A path no input pattern matches is not in the run's
        key, so the question is an engine error: its plugin or rule must declare the path."""
        if self.asked is not None and not self.asked.matches(path):
            raise EngineError(f"the run asked whether {path} exists, but no source or declared input pattern covers it")
        return self.listing.holds(path)
