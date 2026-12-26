# Rocko Torrent

## GGUF safety

- Inspect a GGUF file with the app's `gguf_safety_scan` tool before handoff.
- Supply an absolute path to a regular `.gguf` file. The scanner accepts GGUF versions 2 and 3 and caps file size, string size, array counts, and metadata entries.
- Treat `suspicious` and `rejected` results as a stop signal. Review reported metadata keys and findings without rendering or evaluating template strings.
- The scanner uses only Python's standard library and does not install, download, import, or execute file contents.
