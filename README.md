# Funnelcake

A GNOME app for sorting an old filesystem, such as a backup of a previous laptop,
into the files worth keeping. You write rules that assign every file and
directory to sets like `documents`, `media`, `projects`, `settings` or `junk`.
The app re-evaluates them **live as you type** and shows what each edit added to
or removed from each set. It also shows what each individual rule contributes. Then
you export a set's file list and copy just those files into long-term storage.

## How it works

1. **Index**: `updatedb` builds a private plocate database for the chosen root,
   under `~/.cache/funnelcake/`. No root access needed, and the system database
   isn't touched. Paths are made relative to the scan root, so the same rules
   work on any backup wherever it is mounted.
2. **Rules**: an ordered list of `+set` / `-set` rules. Later rules override
   earlier ones, like `.gitignore`. Each rule's matches are memoized, so an edit
   re-matches only the rule that changed.
3. **Facts**: path rules are instant. Rules that need content facts (libmagic
   mime type, content hash, format-specific metadata) read them from an
   in-memory table backed by a per-root SQLite store. Rows are keyed by path
   and verified against (size, mtime), with metadata keyed by content
   hash + size for dedupe. Until a fact is known, the path is reported as
   *pending* rather than guessed.
4. **Background workers**: a prioritized thread pool computes pending
   facts. Facts the current rules wait on come first, then a verification
   sweep. Results stream back and update only the affected paths in the
   memoized matches, so the results view fills in live. **Worker Monitor**
   (Ctrl+M) shows queue depth and per-phase throughput. Turn on **Developer
   Mode** in the main menu to also see a per-thread timeline and each
   worker's current job.
5. **Diffs**: *Added* and *Removed* compare against the **saved ruleset**, or
   optionally your previous edit. Both are evaluated against the same facts,
   so facts arriving in the background never show up as changes you made.
6. **Files**:
   - `*.ruleset.toml` (or `.json`/`.yaml`): rules plus root paths, hand-editable.
   - `*.fileset.xz.json`: a portable snapshot with rules, roots, `fscache`
     and `mdcache` (each indexed by root+path and by content hash+size), and
     the output sets. Opening one imports its caches, so a re-scan is instant.
   - Exported set lists are NUL-separated and root-relative, for
     `rsync -a --from0 --files-from=documents.files0 /mnt/oldlaptop/ /archive/`.

## Rule syntax

```
# (+|-)SET MATCHER ARG [& MATCHER ARG ...]     ! negates a matcher
+junk      regex  '/(\.cache|node_modules)(/|$)'
+documents name   '*.pdf'
+documents glob   '/home/*/Documents/**'
-documents under  /home/alice/Documents/scans-of-receipts
+media     mime   'image/*' & size>= 50K
```

Matchers: `glob` (full path, `**` crosses directories), `name` (basename glob),
`regex`, `under` (directory subtree), `mime`, `size>=`, `size<`.

## Building

Runtime: Python ≥ 3.11, PyGObject, GTK ≥ 4.14, libadwaita ≥ 1.6, plocate,
libmagic (`libmagic1`, called through ctypes, so no Python binding is needed).
Optional: PyYAML for `.ruleset.yaml`.
Build: meson, ninja, blueprint-compiler.

```sh
sudo apt install meson ninja-build blueprint-compiler plocate python3-gi \
    gir1.2-adw-1 libmagic1 python3-pytest
meson setup _build
meson compile -C _build
meson test -C _build            # pytest + desktop/metainfo/schema validation
meson devenv -C _build funnelcake   # run uninstalled
meson setup _build --prefix ~/.local --reconfigure && meson install -C _build   # user install, no sudo
```

## Backup drives

The backup-drive automounter that used to live here is now its own project,
[systemd-crypt-automount](https://github.com/un1tz3r0/systemd-crypt-automount).
Its **Scan with Funnelcake** button opens a mounted backup here.

## Layout

```
src/funnelcake/core/   GTK-free engine: rules, ruletext, ruleset, fileset, locate, store, scheduler, session, detect, hashing, handlers
src/funnelcake/        Adw.Application, main window, worker monitor
src/ui/*.blp           Blueprint UI, compiled into a GResource
data/                  desktop files, metainfo, GSettings schema, D-Bus service, icon
tests/                 pytest for the core
```

## Roadmap

- **Next:** detectors (home dir, venv, git repo, project, cache, downloads)
  that anchor scoped rules and emit metadata fields (git remote, GitHub
  repo info, browser download provenance), plus a graphical structured rule
  editor built on them
- Extractor-backed matchers and indexed metadata fields
- Duplicate finder by content hash; directory-level rollups ("this whole tree is junk")
- Multiple roots per session
- CLI for headless classify/export

## License

GPL-3.0-or-later
