# Hermes Zipline

Three Hermes tools for Zipline v4.8+, with no Python packages to install:

| Tool | Purpose |
| --- | --- |
| `zipline_upload` | Stream one local file to Zipline and return the upload receipt (`files` with IDs and URLs). |
| `zipline_list` | List a page of files, optionally filtered by search or favorites. |
| `zipline_delete` | Permanently delete a file by its Zipline ID. |

## Install

```sh
hermes plugins install EdwyReed/hermes-zipline --enable
hermes plugins doctor zipline --ci
```

This targets the currently selected profile. Add `-p default` to target the default profile explicitly.

## Configure

Add this section to the target profile's `config.yaml` (use `hermes config edit`):

```yaml
zipline:
  endpoint: https://zipline.example.com
  public_domain: https://files.example.com
  token_env: ZIPLINE_TOKEN
  # token_file: secrets/zipline.token
```

- `endpoint` is required and must use HTTPS. It is the only destination for authenticated API requests; redirects are refused.
- Set the raw API token in `ZIPLINE_TOKEN` in the Hermes process environment (or the profile's `.env`). To use a different environment variable, set `token_env` to its name. Do not prefix the token with `Bearer`.
- Alternatively, set `token_file` to a protected file containing only the token. Relative paths resolve from the selected Hermes home; absolute and `~/` paths also work. A nonempty `token_file` takes precedence: an unreadable or empty file does not fall back to the environment. Keep the token itself out of YAML and Git.
- `public_domain` is optional and accepts a hostname or HTTPS origin. Zipline receives the hostname as its upload-domain override, while list results with relative URLs use the configured origin. If omitted, uploads use the server's domain selection and list URLs are left as returned.

Tools are available in a fresh Hermes session once the plugin is enabled and the profile has a usable token. Install/doctor do not contact Zipline or verify that the server accepts your token.

## Examples

```text
zipline_upload {"path":"/path/to/report.pdf","deletes_at":"7d","original_name":true}
zipline_list   {"page":1,"perpage":25,"searchField":"originalName","searchQuery":"report"}
zipline_delete {"id":"<file-id-from-upload-or-list>"}
```

Uploads also accept `domain`, `max_views`, `password`, `folder` and `format`. The server enforces its file-size and upload policies. Upload only files intended for sharing; deleting a file is permanent. After an ambiguous transport failure, check the listing before repeating a write.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The tests use synthetic credentials and mocked HTTP; no Hermes installation or Zipline account is needed to run them.
