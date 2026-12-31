# Studio

Studio is a plugin's page: its code and its own document are in the plugin's repository.

The dashboard core keeps one part, the file route `/studio/files/<repo key>/<path in the repository>` (sd:16367).
It answers a `Range`, so a player can seek in a film; a plugin's raw route answers whole bytes only.
`sd_dashboard/studio.py` holds its rules: it serves only a file that a `project.json` names now, and anything else is a 404.

## In Help (140)

- Studio, at `/songs/studio` from the Studio plugin: the creative projects and their files.
