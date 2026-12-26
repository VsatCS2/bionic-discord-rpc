# Rich Presence art

Upload these files in your Discord application:
**Developer Portal → your app → Rich Presence → Art Assets → Add Image(s)**,
using the file name (without `.png`) as the asset name.

| File | Asset name | Size | Purpose |
| --- | --- | --- | --- |
| `bionic.png` | `bionic` | 1024×1024 | large icon |
| `cloud.png` | `cloud` | 512×512 | badge for cloud inference models |
| `local.png` | `local` | 512×512 | badge for local GGUF models |

The keys `bionic`, `cloud` and `local` already match the defaults in
`config.json`. Missing assets are harmless — Discord just hides them.

Regenerate the art (requires Pillow + numpy):

```bash
python make_icons.py
```
