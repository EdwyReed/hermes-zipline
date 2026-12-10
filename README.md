# Hermes Zipline

Thirteen Hermes tools for Zipline v4.8+. Use a vision-capable Hermes route for inline previews.

| Tool | Purpose |
| --- | --- |
| `zipline_upload` | Stream a local file to Zipline and return IDs and share URLs. |
| `zipline_list` | List a file page, with optional search, folder and favorites filters. |
| `zipline_view_image` | Show an EXIF-corrected JPEG preview by file ID. |
| `zipline_view_sheet` | Show up to 50 numbered tiles and a legend with IDs, names, URLs and MIME types. |
| `zipline_download_item` | Stream the original to `dest_path`; return `path`, `size_bytes`, `sha256` and `mime`. |
| `zipline_folders_list` | List folders, optionally with files or filtered by `root` or `parent_id`. |
| `zipline_folder_create` | Create a folder, private by default. |
| `zipline_folder_update` | Change a folder's name, visibility, upload permission or parent. |
| `zipline_folder_delete` | Delete a folder while keeping its files and child folders at root by default. |
| `zipline_folder_add_files` | Move one or more files into a folder, including from another folder. |
| `zipline_folder_remove_files` | Move one or more files from a folder to root without deleting them. |
| `zipline_file_update` | Update supplied metadata on one file. |
| `zipline_delete` | Permanently delete one file by exact ID. |

## Install

```sh
hermes plugins install EdwyReed/hermes-zipline --yes-deps --enable
hermes plugins doctor zipline --ci
```

This targets the selected profile. Use `hermes -p default …` to target the default profile explicitly. The manifest declares `Pillow>=10`; `--yes-deps` consents to dependency preparation without prompting.

## Configure

Add this section to the target profile's `config.yaml` (use `hermes config edit`):

```yaml
zipline:
  endpoint: https://zipline.example.com
  public_domain: https://files.example.com
  token_env: ZIPLINE_TOKEN
  # token_file: secrets/zipline.token
```

- `endpoint` is required and must be an HTTPS origin. It is the only destination for authenticated requests, including downloads and previews. Redirects are refused.
- Put the raw API token in `ZIPLINE_TOKEN` in the Hermes process environment or the profile's `.env`, without a `Bearer` prefix. To use a different variable, set `token_env` to its name.
- Alternatively set `token_file` to a protected file containing only the token. Relative paths resolve from the selected Hermes home; absolute and `~/` paths work too. An unreadable or empty configured token file does not fall back to the environment. Keep the token itself out of YAML and Git.
- `public_domain` is optional and accepts a hostname or HTTPS origin. It overrides the upload domain and expands relative URLs in file lists and sheet legends. Absolute URLs returned by the server are preserved. The plugin never fetches these share URLs.

Start a fresh Hermes session after enabling the plugin. Install and doctor do not contact Zipline or check whether it accepts your token.

## View and download

```text
zipline_list          {"page":1,"perpage":25,"searchField":"originalName","searchQuery":"report"}
zipline_view_image    {"id":"<file-id>","max_px":1280}
zipline_view_sheet    {"ids":["<first-id>","<second-id>"]}
zipline_view_sheet    {"folder_id":"<folder-id>","page":1,"perpage":25,"favorite":true}
zipline_download_item {"id":"<file-id>","dest_path":"/path/to/report.pdf"}
```

`zipline_view_image` rescales only when needed (`max_px` defaults to 1280, allowed range 1–2048). The previews use the first frame of an animated image, with limits of 32 MiB and 25 megapixels per source. Sheets accept either `ids` in display order, or one page with optional `folder_id`, `searchField`/`searchQuery` and `favorite`. Non-image or unavailable files keep their numbered slots with a `preview_error` in the legend. Hermes sends the JPEG as a native tool image; routes without inline tool-image support receive the text metadata or legend instead.

The destination directory must already exist. Downloads refuse overwrite by default and leave an existing destination intact if a transfer fails. `overwrite: true` allows replacing a regular file, not a symlink. Both single-file viewing and downloads accept an optional share `password` for protected files. Passwords are tool inputs and may appear in session history; keep the API token out of tool calls. Zipline still applies expiry and view limits to authenticated raw reads.

## Share and organize

```text
zipline_upload              {"path":"/path/to/report.pdf","deletes_at":"7d","original_name":true}
zipline_folder_create       {"name":"Reports"}
zipline_folders_list        {"root":true,"include_files":true}
zipline_folder_update       {"folder_id":"<folder-id>","name":"Quarterly reports","parent_id":null}
zipline_folder_add_files    {"folder_id":"<folder-id>","file_ids":["<file-id>"]}
zipline_file_update         {"id":"<file-id>","favorite":true,"originalName":"Quarterly report.pdf"}
zipline_folder_remove_files {"folder_id":"<folder-id>","file_ids":["<file-id>"]}
zipline_folder_delete       {"folder_id":"<folder-id>"}
zipline_delete              {"id":"<file-id>"}
```

Uploads also accept `domain`, `max_views`, `password`, `folder` and `format`. The server enforces upload limits. Upload only files intended for sharing.

Folder updates accept `is_public`, `allow_uploads` and `parent_id` (`null` means root). File updates accept `favorite`, `originalName`, `name` (stored name; changes the URL), `type` (MIME only, no conversion), `maxViews` (`0` clears the limit), `password` (`null` or `""` clears it), `tags` (replace all tags with existing tag IDs; `[]` clears them) and `anonymous`.

File moves run one request per ID and return `succeeded` and `failed`; a partial failure does not roll back earlier moves. Read back the affected items before retrying an ambiguous write. Folder deletion preserves files and child folders unless you explicitly pass `delete_files: true`, which permanently deletes the entire subtree and its files. Use exact IDs and confirm the scope before destructive operations.

## Tests

```sh
python3 -m pip install 'Pillow>=10'
python3 -m unittest discover -s tests -v
```

Tests use synthetic credentials, generated images and mocked HTTP. They run without a Hermes installation or a Zipline account.
