---
name: zipline
description: Use to share, list or remove files hosted on Zipline.
---

# Zipline

- Use `zipline_upload` with a local `path` when the user asks to share that file. A returned URL may be publicly accessible. Never upload secrets, credential files or other private material without authorization. Return the URL and keep the returned file ID for later operations.
- Use `zipline_list` for file IDs and metadata. Start at page 1; pass `searchField` and `searchQuery` to narrow results. The server returns the rows under `page` and may include `pages` and `total`. `favorite: true` requests favorites only.
- Call `zipline_delete` only with the user's authorization to permanently delete that exact file. If the target is ambiguous, list matching files and ask before deleting. Use the `id`, not the public URL.
- After a transport failure on an upload or delete, check the listing before retrying; the server may have applied the change. If the tools are unavailable, ask the operator to configure a token for the current Hermes profile. Do not fetch or expose it yourself.
