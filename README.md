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
   mime type, content hash, format-specific metadata) read them from a SQLite
   cache. That cache is keyed by path plus (size, mtime), with metadata keyed by
   content hash for dedupe. Until a fact has been computed, the path is reported
   as *pending* rather than guessed.
4. **Export**: NUL-separated root-relative lists for
   `rsync -a --from0 --files-from=documents.txt /mnt/oldlaptop/ /archive/`.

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

Runtime: Python ≥ 3.11, PyGObject, GTK ≥ 4.14, libadwaita ≥ 1.6, plocate.
Optional: `python3-magic` for content detection.
Build: meson, ninja, blueprint-compiler.

```sh
sudo apt install meson ninja-build blueprint-compiler plocate python3-gi \
    gir1.2-adw-1 python3-magic python3-pytest
meson setup _build
meson compile -C _build
meson test -C _build            # pytest + desktop/metainfo/schema validation
meson devenv -C _build funnelcake   # run uninstalled
meson install -C _build         # default prefix /usr/local; use -Dprefix=~/.local for a user install
```

## Layout

```
src/funnelcake/core/   GTK-free engine (rules, ruletext, locate, cache, facts, detect, hashing, handlers)
src/funnelcake/        Adw.Application and window
src/ui/*.blp           Blueprint UI, compiled into a GResource
data/                  desktop file, metainfo, GSettings schema, D-Bus service, icon
tests/                 pytest for the core
```

## Roadmap

- Background worker that fills in mime/hash/metadata for pending paths and re-evaluates
- Metadata-field rules (assign indexed fields, not just set membership) and handler-backed matchers
- Duplicate finder by content hash; directory-level rollups ("this whole tree is junk")
- Structured rule editor alongside the text one; saving and loading rule projects
- CLI for headless classify/export

## License

GPL-3.0-or-later
