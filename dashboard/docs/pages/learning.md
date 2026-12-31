# Learning

Learning is at `/vault/learning`, a page of the built-in plugin Vault
(sd:15850), in the pack's `plugins/vault/`. Turned off in Settings, under
Plugins, its page and its reads answer 404 after a restart, and Notes shows no
daily note and no Vault section. The rows and settings stay.

`GET /api/vault/learning` lists the vault's learning rows as one list
(sd:15772). A book is a row whose `content-type` is `book`, `article` or
`course`; it shows its author, else its publisher, else the URL's host. A
video is a row whose `content-type` is `youtube` or `video`, or any row
titled `YYYY-MM-DD - YouTube - <channel> - <title>`; it shows its title less
that prefix, its channel and its date. The state is the row's stage in its
kind's words, such as to read or watching. State, Category, Kind, the Area
pick and the search bar narrow the list, and `?kind=video` opens it on one
kind.

A row `sd db records documents` moved (pack sd:6262) carries
`fields.document-type`, `books` or `videos`. It counts as that kind, whatever
its content type, and it leaves Tasks and Today.

Details shows the row's facts with Open link and Open item, which moves the
stage in Tasks. Add book and Add video (pack sd:7081) file a row for a URL
through the writing plugin's Run action, which the read names in `add`
(sd:16366); with no such plugin neither shows.

`GET /api/vault/areas` is the vault tile, `sd_tile.py vault`: the areas and
the inbox. The Notes page draws it as its Vault section.

## In Help (100)

- Learning, at `/vault/learning`, built in as Vault, off on a new install, and turned on or off in Settings, under Plugins: the vault's books, articles, courses and videos in one list; Kind picks one of them. Off, Notes shows no daily note and no Vault section.
