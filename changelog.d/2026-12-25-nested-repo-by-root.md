## 2026-12-25 - a nested repository links to the project at its folder (#908)

- A nested repository is now linked to the project registered at that folder, whatever its name. An unrelated project that only shares the folder name is no longer linked, and an old wrong link is replaced on the next scan.
- A scan that finds nothing changed still saves the umbrella project when its stored `CONTAINS_REPO` links disagree with the repositories bound under its folders: a link missing for a child that has a project row, a link pointing at another project, or a link pointing at a project whose identity belongs under another root.
- The watcher, project ingest and uploaded observations check this before skipping an unchanged scan, and a folder-by-folder save of an unchanged umbrella no longer skips its project rows when those links are wrong. An umbrella whose links are right is still skipped as before (#908).
