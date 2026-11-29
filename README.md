# Funnelcake

A GNOME app for sorting an old filesystem, such as a backup of a previous laptop,
into the files worth keeping. You build up a list of rules that tag files
and folders (`documents`, `media`, `repo`, `settings`, `junk`, …) with
ordinary widgets: there is no rule language to learn. The app re-evaluates
**live as you edit** and shows what each edit added to or removed from each
tag, and which files each rule picks. Then you export a tag's file list and
copy just those files into long-term storage.

## How it works

1. **Index**: `updatedb` builds a private plocate database for the chosen root,
   under `~/.cache/funnelcake/`. No root access needed, and the system database
   isn't touched. Paths are made relative to the scan root, so the same rules
   work on any backup wherever it is mounted.
2. **Rules**: an ordered list, run once from top to bottom, each rule over
   the whole index before the next (see [Rules](#rules)). Path conditions are
   memoized, so an edit re-matches only the condition that changed.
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
5. **Diffs**: *Added* and *Removed* compare each tag against the **saved ruleset**, or
   optionally your previous edit. Both are evaluated against the same facts,
   so facts arriving in the background never show up as changes you made.
6. **Files**:
   - `*.ruleset.toml` (or `.json`/`.yaml`): rules plus root paths, hand-editable.
   - `*.fileset.xz.json`: a portable snapshot with rules, roots, `fscache`
     and `mdcache` (each indexed by root+path and by content hash+size), and
     the output tags. Opening one imports its caches, so a re-scan is instant.
   - Exported file lists are NUL-separated and root-relative, for
     `rsync -a --from0 --files-from=documents.files0 /mnt/oldlaptop/ /archive/`.

## Rules

Every file and folder carries a set of tags, empty at the start of each
evaluation. Each row in the rule list reads as a sentence, e.g.

> Folders named `.git` → ＋ **#repo** to its folder and everything inside

- **Conditions** pick items from the rule's scope: name or path (glob or
  regex, *anchored* or matching *anywhere*), mime type, size, or whether
  rules above already tagged them. Globs support `**`, `[...]` and
  `{a,b}`. A rule can be limited to files, folders, or both; its conditions
  must all match, or any of them.
- **Actions** add tags, remove tags, clear all tags, or **stop** (no later
  rule matches or touches those items). Each applies to the matched item,
  its folder (`..`) or another relative path, and to *itself*, *everything
  inside*, or both. So a file named `CACHEDIR.TAG` can tag its whole folder
  `cache`.
- **Subrules** run right after their rule, only inside what it matched; a
  matched folder's anchored subrule paths start at that folder. **Groups**
  are `{ }` blocks for organizing and switching off rules together.

Drag rows by their handle to reorder: drop on a row's top or bottom edge to
place it before or after, or on its middle to make it a subrule. Selecting
a rule opens it in the side panel and lists the files it affected (or
matched); with nothing selected, the results show one tab per tag plus
*Untagged*. Ctrl+Z undoes; Delete removes the selected rule.

Rulesets saved by earlier versions (`+set`/`-set` text rules) are converted
when opened.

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
src/funnelcake/core/   GTK-free engine: program (rules + evaluator), describe, ruleset, examples, fileset, locate, store, scheduler, session, detect, hashing, handlers
src/funnelcake/        Adw.Application, main window, rule list, rule editor, worker monitor
src/ui/*.blp           Blueprint UI, compiled into a GResource
data/                  desktop files, metainfo, GSettings schema, D-Bus service, icon
tests/                 pytest for the core
```

## Roadmap

- **Metadata and expressions:** extractors (`file`, `identify`, audio
  tags) cached per file; rules that test and set properties; `if`/`else`
  and variables; an expression editor that offers only valid tokens
- **Path actions:** move, copy and rename-by-template, always as a
  previewed plan you apply explicitly; path functions (common subpath,
  relative path)
- **Later:** user-defined functions, plugins (git status, make targets,
  newer-than), looking inside archives
- Duplicate finder by content hash; multiple roots per session; CLI

## License

GPL-3.0-or-later
