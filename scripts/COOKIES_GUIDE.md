# Cookies Extraction Guide (YouTube)

This project can use a `cookies.txt` (Netscape format) to access restricted or age-gated videos with yt-dlp.

## When you need cookies
- Age-restricted videos (`Sign in to confirm your age`)
- Private or unlisted content you have access to
- Members-only content
- Region-restricted content

> **Account risk:** yt-dlp warns that bulk downloading while authenticated can get an account
> restricted or banned. Use a throwaway account if you are processing a large channel.

## Where to place cookies
- Save as `config/cookies.txt` (default path configured in `src/config/settings.py`)
- Override via `.env` → `COOKIES_FILE=./config/cookies.txt`

## Which cookies must be present

YouTube's session cookies are **HttpOnly**. The pipeline's preflight `cookies_auth` check
requires at least one of:

- `__Secure-1PSID`
- `__Secure-3PSID`
- `LOGIN_INFO`

If none are present, the file authenticates as nobody and age-restricted downloads fail — even
though the file is valid Netscape format and looks fine.

This is why **you cannot extract usable cookies from the browser console**. JavaScript's
`document.cookie` cannot read HttpOnly cookies, so it only ever yields `SID`, `APISID`,
`SAPISID`, `__Secure-1PAPISID`, `__Secure-3PAPISID` and `SIDCC` — none of which are sufficient.

## Method A: Private window + browser extension (recommended)

YouTube rotates session cookies on any open YouTube tab, so an export taken from a normal
browsing session usually stops working shortly afterwards. Exporting from a private window that
is never reopened avoids the rotation.

1. Install a Netscape-format cookie exporter, e.g. **"Get cookies.txt LOCALLY"**.
2. Open a new **private/incognito window** and log in to YouTube.
3. In that same tab, navigate to `https://www.youtube.com/robots.txt`. This must be the only
   private tab open — a live YouTube page will rotate your cookies.
4. Export `youtube.com` cookies and save as `config/cookies.txt`.
5. **Close the private window without logging out.** Logging out invalidates the cookies you
   just exported.

Prefer Firefox. Chrome 127+ uses App-Bound Encryption on macOS, which breaks cookie extraction
from Chrome profiles.

## Method B: Reuse an existing yt-dlp cookies file

If you already maintain a working `cookies.txt` for yt-dlp elsewhere, copy it to
`config/cookies.txt`. Confirm it contains one of the session cookies listed above.

## Method C: Selenium extractor (convenience, less reliable)

`scripts/extract_cookies_selenium.py` drives Chrome via WebDriver, so unlike the browser console
it *can* capture HttpOnly cookies:

```bash
./venv/bin/python scripts/extract_cookies_selenium.py --output config/cookies.txt --wait 60
```

Or let the pipeline invoke it when the cookie file is missing:

```bash
./run_pipeline.sh --channel_url "https://www.youtube.com/@username" --cookies_first --wait 60
```

Caveats:
- It waits on the live `youtube.com` homepage, so the exported cookies are exposed to the
  rotation problem Method A avoids.
- It does not use a private browsing context.
- `--cookies_first` only runs the extractor when `config/cookies.txt` is **missing or empty**.
  It will not refresh an existing file, so it cannot repair a bad export.

## Verify your cookies

Check that the pipeline's own preflight is happy:

```bash
./venv/bin/python -c "
from pathlib import Path
from src.pipeline.preflight import _check_cookies_auth_names
r = _check_cookies_auth_names(Path('config/cookies.txt'))
print(f'[{r.status.value.upper()}] {r.detail}')
"
```

Then confirm yt-dlp can actually reach an age-restricted video:

```bash
./venv/bin/yt-dlp --cookies config/cookies.txt --skip-download --print title "https://www.youtube.com/watch?v=VIDEO_ID"
```

A printed title means the cookies work. Note that a *regular* public video will succeed even
with unauthenticated cookies, so test against a restricted one.

## Security notes
- `config/cookies.txt` is gitignored. Never commit real cookies.
- Cookies grant full YouTube access as your account — treat the file as a credential.
- Cookies expire. If downloads start failing with sign-in errors, re-export via Method A.

## Troubleshooting
- **`Sign in to confirm your age` despite having cookies:** almost always missing session
  cookies. Run the verify step above.
- **Worked briefly, then stopped:** cookies were rotated. Re-export using the private-window
  method and close the window afterwards.
- **Wrong domain:** ensure `.youtube.com` (not `www.youtube.com`).
- **File encoding:** save as plain text UTF-8, tab-separated.
