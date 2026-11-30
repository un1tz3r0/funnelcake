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

### Metadata fields

A **Metadata** condition tests a field such as `audio.artist`,
`image.taken`, `video.duration` or `file.modified`: is set, is, contains,
starts/ends with, glob or regex for text; `<`, `≥`, … for numbers; before,
after or within for dates (`2015`, `2015-06`, `2015-06-30`). Fields come from
extractors, which run in the background only for files a rule is waiting
on, and are cached per file until it changes:

| Namespace | Extractor | Fields include |
|-----------|-----------|----------------|
| `file`    | stat, libmagic | name, extension, size, modified, mime, description |
| `image`   | Pillow, then ImageMagick `identify` | width, height, format, taken, camera make/model, has GPS |
| `audio`   | mutagen | title, artist, album, album artist, genre, date, track, disc, duration, bitrate |
| `video`   | ffprobe | duration, width, height, codecs, frame rate, container, created |
| `text`    | built in | lines, words, encoding |

Double-click a file in the results to see all its fields, which extractor
produced each one, and whether it could be written back to the file (✎), or
why not (read-only file or mount). Writing fields back will come with the
plan-and-apply step: nothing is ever written while you edit rules.

### Expressions, variables and If blocks

Where a fixed condition isn't enough, an **Expression** condition, an
**If** block or a **Set Field** action takes an expression built from
chips: fields, values, tags, functions and operators, nested as needed,
e.g. `year(image.taken) < 2015` or the template
`Music/{safe_name(default(audio.artist, "Unknown"))}/{pad(audio.track, 2)} {file.name}`.
Click any chip, or an empty `…` slot, to choose what goes there from a
searchable list; only choices whose type fits the slot are offered, so
every expression you can build is valid. Picking an operator wraps the
chip you clicked; clicking an operator lets you change it.

- **Functions** cover text (lower, replace, regex_find, safe_name, pad, …),
  numbers, dates (year, month, format_date), paths (basename, parent,
  common_path, relative_path), lists, logic (if, default) and provenance:
  `is_set`, `source` (which extractor or rule a value came from),
  `backing` (*file*, *rule*, *write* when a rule set a field that can be
  written back, or *inherited*), `writable`, `inherited`, `origin` and
  `inheritable`. These take a field or a tag.
- **this** is the file or folder the expression is evaluated for, and
  **… of …** evaluates part of an expression at another node:
  `audio.album of parent(this)`, `tagged #repo of from[0]`.
- **Set Field** gives a field the value of an expression, computed for each
  matched item, and applied to it or to a relative path. `var.*` fields are
  variables: kept per file by Funnelcake, never written anywhere. Rules
  further down see the new values, and selecting the rule lists each file's
  value. Setting a field an extractor can write back (✎) only *plans* the
  write: files change only when a plan is applied.
- **If** blocks run their rules for the items where the expression is true,
  and an optional **else** branch for the rest.

### Inheritance

An Add Tags or Set Field action can **pass on** what it sets: **down**
into a folder's contents, **up** to the folders an item is in, or both,
optionally limited to a number of levels and by an **only while**
expression. Nothing is copied: whenever a tag or field is read (by a later
rule, the results, or the details view) Funnelcake looks for the nearest
item that passes it on, the way CSS inherits styles.

- An item's own value always beats an inherited one, and the nearest
  source wins. A folder that takes values from below gets every distinct
  value, with where each came from.
- The *only while* expression is tested at each item the value would pass
  to. Where it is false, that item and everything beyond it don't inherit.
  Besides `this` it can use `direction` (*down* or *up*), `depth` (levels
  from the origin), `from[n]` (the items passed through, nearest first:
  `from[0]` is the one it would come from) and `origin`. For example,
  `#code` passed down *only while* `not tagged #repo` stops at nested
  repositories, which have their own.
- Removing a tag from an item also hides the inherited copy there, from
  every source before the removal.
- Inherited tags show as pale chips with ⤓; rules list how many more items
  inherit from them.

Activating a file in the results opens its **details**: every field with
its source, every tag with where it came from (the rule, or the item it was
inherited from), and a **History** of what each rule did to it in the last
evaluation, top to bottom: matched, tags added and removed, fields set,
what it inherited and from where, and what it passes on.

### Extractor plugins

Add file formats by dropping a `.py` file into
`~/.local/share/funnelcake/plugins/`, or by shipping a package with an entry
point in the `funnelcake.extractors` group:

```python
from funnelcake.core.extractors import Extractor, Field

class Ebooks(Extractor):
    name = 'epub-meta'               # shown as the provenance of its values
    namespace = 'book'               # rules use book.title, book.author
    version = 1                      # bump to invalidate cached results
    mime_types = ('application/epub+zip',)
    fields = {'title': Field('str', 'Title', writable=True),
              'author': Field('str', 'Author', writable=True)}

    def extract(self, path):         # runs in worker threads
        return {'title': ..., 'author': ...}

    def write(self, path, changes):  # optional: enables write-back
        ...

EXTRACTORS = [Ebooks]                # for plugin files
```

Several extractors can serve one namespace; they are tried in `priority`
order and the first that succeeds wins. See
`src/funnelcake/core/extractors.py` for the full API, including
`can_write` (permission checks) and helpers for running command-line
tools. Plugins that fail to load are reported when the app starts.

Rulesets saved by earlier versions (`+set`/`-set` text rules) are converted
when opened.

## Building

Runtime: Python ≥ 3.11, PyGObject, GTK ≥ 4.14, libadwaita ≥ 1.7, plocate,
libmagic (`libmagic1`, called through ctypes, so no Python binding is needed).
Optional: PyYAML for `.ruleset.yaml`; for metadata, Pillow (`python3-pil`), mutagen
(`python3-mutagen`), ImageMagick and ffmpeg (`ffprobe`). Missing ones just
mean fewer fields.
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
src/funnelcake/core/   GTK-free engine: program (rules + evaluator), expr (expressions + functions), describe, ruleset, examples, extractors (+ builtin_extractors), fileset, locate, store, scheduler, session, detect, hashing
src/funnelcake/        Adw.Application, main window, rule list, rule editor, expression chips, file details, worker monitor
src/ui/*.blp           Blueprint UI, compiled into a GResource
data/                  desktop files, metainfo, GSettings schema, D-Bus service, icon
tests/                 pytest for the core
```

## Roadmap

- **Plan and apply:** metadata write-back and move, copy and
  rename-by-template, always as a previewed plan you apply explicitly; path
  functions (common subpath, relative path)
- **Later:** user-defined functions, plugins (git status, make targets,
  newer-than), looking inside archives
- Duplicate finder by content hash; multiple roots per session; CLI

## License

GPL-3.0-or-later
