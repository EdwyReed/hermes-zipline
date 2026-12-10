---
name: zipline
description: Use to share, view, download or organize files on Zipline.
---

# Zipline

- Use `zipline_list` to find exact file IDs. Start at page 1; narrow with `searchField` and `searchQuery`, `folder_id`, or `favorite: true`. Rows are in `page`.
- Use `zipline_view_image` with an `id` for a single preview. Use `zipline_view_sheet` with ordered `ids`, or with `folder_id` and/or page and search filters, for up to 50 files. Read the numbered legend to map tiles to IDs and URLs; check `preview_error` before describing a tile. A text-only result with a legend does not mean you saw the pixels.
- Use `zipline_download_item` with an `id` and `dest_path` to obtain the original bytes. Leave `overwrite` off unless replacing the destination is authorized. Do not fetch a share URL when the authenticated tool is available.
- Use `zipline_upload` with a local `path` when the user asks to share that exact file. The URL may be public. Never upload secrets or credential files. Return the URL and retain the file ID for later operations.
- Use `zipline_folders_list` to find folder IDs, `zipline_folder_create` to create a private folder by default, and `zipline_folder_update` to change it. `zipline_folder_add_files` moves files into a folder; `zipline_folder_remove_files` moves them out to root. Check `succeeded` and `failed` before retrying a batch.
- Use `zipline_file_update` for metadata. Send only fields the user wants changed. `tags` replaces the whole tag set, `password: null` clears protection, and changing `name` can break an existing public URL.
- Use `zipline_delete` or `zipline_folder_delete` only for an authorized exact ID. Folder deletion keeps files and child folders at root by default; `delete_files: true` permanently deletes the entire subtree. Do not enable that flag without authorization covering the contents.
- After an ambiguous write, read back the item or check the listing before retrying. If tools are unavailable, ask the operator to configure a token for the selected Hermes profile. Do not fetch or expose it yourself.
