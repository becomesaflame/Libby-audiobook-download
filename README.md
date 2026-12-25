# Libby Audiobook Downloader

## What it does

This downloads audiobooks from a Libby account (libbyapp.com). It signs in with a library card, reads a public Goodreads "Want to Read" shelf, and for each title either borrows the audiobook, places a hold, or waits and checks again later. Borrowed audiobooks are saved as `Part_NN.mp3` files in a folder for that book, then the loan is returned.

The browser is a visible (headed) Chrome or Chromium window driven by Playwright with stealth settings, so the site sees an automated session. On a server it opens on a virtual display (Xvfb), so nothing appears on your screen.

> **Use your own card, and keep the files to yourself.** Automating Libby may conflict with the OverDrive and Libby terms, and it can get a card's web access limited. Use only your own card. Downloads are for your own personal listening. Do not share, upload, or redistribute them. This project is not affiliated with or endorsed by Libby, OverDrive, or any library.

After the first pass, schedule it. The default is a scheduler that runs one pass at a time: a **systemd timer** (`deploy/systemd/libby-downloader.service` and `libby-downloader.timer`) or a **cron** job (`deploy/cron/libby-downloader.cron`), both calling `scripts/libby-start.sh --once` every 6 hours. Each `--once` run does one sync pass and exits, so nothing stays running between passes. On a host that has neither systemd nor cron, the older long-running loop (`--foreground`, or `--ensure` from an hourly scheduler) still works. All of these are described under "Scheduling" below. Cloning the repo is enough for any of them; nothing in the scripts is tied to a particular machine, display, or network share.

An empty shelf is a normal shelf, not an error. The log never shows your full card number or your PIN: the card appears only as its last four digits, and the PIN is reported only as `PIN: set` so you can see it was found without it being written to the log.

## Requirements

* Linux, **Python 3.10 or newer** (the pinned Playwright, requests and urllib3 need it; the script exits with a clear message on an older Python), and `python3-venv`. Debian 12 and Ubuntu 22.04 and later ship 3.10+.
* The packages in `requirements.txt` (`playwright==1.66.0`, `requests==2.34.2`, `playwright-stealth==2.0.3`)
* A browser: **Google Chrome**. It is the only browser a full download has been tested on, and the install step below installs it. If you cannot install Chrome, Playwright's own Chromium is a fallback; see "Which browser" below.
* `xvfb` (`sudo apt install xvfb` on Debian and Ubuntu), unless you already have a display and set `LIBBY_XVFB=0`
* `rsync` and `ssh` only if you turn on the optional copy hook
* A public Goodreads profile and a public shelf. Private shelves are not supported. The official Goodreads API has been closed to new keys since December 2020, and the old shelf RSS feed returns 404.

## Get the code

```bash
git clone https://github.com/becomesaflame/Libby-audiobook-download.git && cd Libby-audiobook-download
```

The rest of these steps assume you are in that directory.

## Install

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python -m playwright install --with-deps chrome
```

This installs **Google Chrome**. On Debian and Ubuntu, `--with-deps` uses apt and may ask for sudo. You can also install Chrome by hand:

```bash
wget https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
sudo apt install ./google-chrome-stable_current_amd64.deb
```

If you cannot install Chrome, install Playwright's Chromium instead and read "Which browser" below first:

```bash
python -m playwright install --with-deps chromium
```

If the system libraries are already installed, you can leave out `--with-deps`. The browser goes into Playwright's normal cache (``/.cache/ms-playwright`), and the scripts use that same cache. Nothing is downloaded a second time unless you set `PLAYWRIGHT_BROWSERS_PATH` yourself.

### Which browser

By default (`BROWSER_CHANNEL` is `auto`) the downloader uses **Google Chrome when it is installed and Playwright's bundled Chromium when it is not**. If you installed Chrome in the step above, it uses Chrome. The first line of each log says which browser it picked. Pick one yourself with `BROWSER_CHANNEL` in `libby_config.json` or `LIBBY_BROWSER_CHANNEL` in the environment: `auto`, `chrome`, `chromium`, or another Playwright channel such as `msedge`.

**Chrome is the recommended browser.** It is the one this project was developed and run against, and the only one a full download has been tested on. The downloader plays each audiobook in the page and captures the parts, and that depends on the audio and video codecs the browser ships.

**Playwright's Chromium is a fallback**, for machines where Chrome cannot be installed. On current builds it decodes the codecs Libby uses, but full downloads on it have not been tested. To use it, install it with `python -m playwright install --with-deps chromium`. With `auto`, it is used only when Chrome is not installed. To force it, set `BROWSER_CHANNEL` to `chromium`.

If the chosen browser is missing, the run prints the matching install command and how to switch (`BROWSER_CHANNEL`) instead of a raw Playwright error.

## Configuration

```bash
cp libby_config.example.json libby_config.json
chmod 600 libby_config.json
```

Edit `libby_config.json` and replace every placeholder. `chmod 600` keeps it readable only by your user, because the file holds your card number and PIN. The file is gitignored. Do not commit it.

| Key | Meaning |
| --- | --- |
| `LIBRARY_CARD_NUMBER` | Your card number. Logs show the last 4 digits only. |
| `LIBBY_PASSWORD` | Your PIN. It is never written to the log; the log only says `PIN: set` when one is configured. |
| `LIBRARY` | The library name Libby shows. |
| `LIBBY_LIBRARY_KEY` | The slug in `https://libbyapp.com/library/<key>`. Optional. When it is omitted, `--sync` reads it from the signed-in Libby page, then from `libby_sync_state.json`, then looks the library up on OverDrive by the `LIBRARY` name. If none of those yield a key, `--sync` stops (exit 2) and asks you to set this. A search URL is never built without a key. |
| `BROWSER_CHANNEL` | `auto` (default), `chrome`, `chromium`, or another Playwright channel. See "Which browser". The environment variable `LIBBY_BROWSER_CHANNEL` overrides it. |
| `LIBRARY_SEARCH_RESULT_INDEX` | Which search hit to use when a run asks. `0` is the first. |
| `LIBRARY_CARD_USAGE_OPTION_INDEX` | Which "Where do you use your library card?" choice to click. `0` is the first. If Libby does not show that page, sign-in continues with the card number or PIN form, or goes to the shelf if already signed in. An interactive run can record this for you. |
| `AUDIOBOOKS_ROOT` | Folder where downloaded audiobooks are saved. Example: `/mnt/nas/audiobooks`. Interactive first-run setup asks for it and saves it here. If nothing sets it, `./Libby_Audiobook_Downloads` is used. |
| `GOODREADS_USER_ID` | The number in `https://www.goodreads.com/user/show/<id>`. A profile URL is also accepted. |
| `GOODREADS_SHELF` | Shelf name. Default `to-read`. |
| `LIBBY_RECHECK_DAYS` | Days before a title the library does not carry is searched again. Default 30. The `--recheck-days` flag and the `LIBBY_RECHECK_DAYS` environment variable override it. |
| `LIBBY_EDITION_OVERRIDES` | Fallback map of a title key (title and author joined with a vertical bar, or the title alone) to an OverDrive media id. The book's own record in the sync state is used first. |
| `LIBBY_HOLD_LIMIT` / `LIBBY_LOAN_LIMIT` | Account caps. Default 10. |
| `LIBBY_RESERVE_HOLDS` / `LIBBY_RESERVE_LOANS` | Slots left unused. Default 1 each. |
| `LIBBY_LEDGER_FILE` | Path to the finished-book ledger. Empty uses `.libby-downloaded.json` in the output root. The `--ledger PATH` flag overrides it for one run. |
| `LIBBY_EXISTING_BOOK_ROOTS` | Extra folders of books you already have. A complete folder there counts as finished. Each sync pass rescans these folders and records newly found books in the ledger. |
| `LIBBY_EXISTING_BOOKS_FILE` | Optional file reread on every sync pass. Each line is a book folder path, or `Title \| Author`. A JSON list of `{title, author, path}` objects is also accepted. Use this when the library list is produced elsewhere. |
| `LIBBY_EXTERNAL_SCAN_COMMAND` | Optional command run on every sync pass. Its standard output uses the same format as `LIBBY_EXISTING_BOOKS_FILE`. Use this to refresh a remote library (for example over SSH or rclone) without putting a host name in this repo. A failed command is logged and the pass continues. |
| `LIBBY_HISTORY_CHECK` | Read Libby's Timeline before a new borrow or hold. `true` by default. Set `false` to skip it. |

Download folder precedence:

1. `--audiobooks-root` (this run only)
2. `LIBBY_AUDIOBOOKS_ROOT` (environment)
3. `AUDIOBOOKS_ROOT` in `libby_config.json`
4. `./Libby_Audiobook_Downloads` when none of those are set

A flag or environment override is used for that run only. It is never written into `libby_config.json`. Configs from older versions that use other names for this folder keep working without changes.

Script settings (display, virtualenv, sleeps, the copy hook) live in the environment or in `scripts/libby-sync.env`. The three that decide where things go:

| Variable | Default |
| --- | --- |
| `LIBBY_HOME` | The repository directory. Logs (`logs/`), `libby-start.pid`, `xvfb.pid` and `pushed_books.txt` live here, so the user running the loop must be able to write to it. |
| `LIBBY_VENV` | `$LIBBY_HOME/.venv`, which is the `.venv` the Install step made. `scripts/ensure_env.sh` creates it when it is missing and installs the requirements, but **never deletes an existing one**: a broken virtualenv is reported and left for you to fix. `LIBBY_PYTHON` overrides the interpreter. `LIBBY_SKIP_ENSURE_ENV=1` skips the check. |
| `PLAYWRIGHT_BROWSERS_PATH` | Unset, so Playwright's default cache (``/.cache/ms-playwright`) is used. |

The rest are explained inside the example file. Copy `scripts/libby-sync.env.example` and uncomment what you need. That file is gitignored. If it names a push host, lock it the same way the config is locked:

```bash
chmod 600 scripts/libby-sync.env
```

## First run

With the virtualenv activated:

```bash
python libby_download.py --list-goodreads
python libby_download.py --sync --dry-run --limit 3
```

`--list-goodreads` only reads the public shelf. Exit `0` means the profile count was met, `2` means config is missing or unreadable, `3` means Goodreads could not be read, `4` means the harvest was short of the profile count.

`--sync --dry-run --limit 3` signs in to Libby and walks the first three Want to Read titles **without changing anything**: it does not borrow, place holds, cancel, return or download, and it writes no state, ledger or book files. For every title it logs what a real pass would do (borrow, place holds on which editions, wait, skip as already finished or in your history, not carried, deferred because a loan or hold slot is reserved) and which edition it would pick. The log is `libby_dry_run.log`. It needs a display like a real pass: if `DISPLAY` is not set (an SSH session, say) it starts its own private Xvfb, so it works over plain SSH once `xvfb` is installed.

> **A real `--sync` borrows audiobooks and places holds on your Libby account** (up to your hold and loan limits, minus the reserved slots), downloads them, and returns the loans. Read the dry-run log first. `--limit` must be 1 or more; `--limit 0` is an error, not "unlimited".

When the dry run looks right, run the first live pass:

```bash
python libby_download.py --sync --limit 3
```

Three Want to Read titles, then stop. When that looks right, set up the schedule (a systemd timer or cron, see "Scheduling") and drop the limit.

An interactive `python libby_download.py` (no flags) still signs in and asks which shelf audiobook to download. That path can also prompt for the card, PIN, library, and card-usage choice and save them. Interactive and `--title` runs log to `libby_interactive.log` and `libby_cli.log`; `--sync` logs to `libby_run.log`; all `*.log` files are gitignored.

## Scheduling

Pick one. A systemd timer or cron is the normal choice on a Linux machine; both run `scripts/libby-start.sh --once`, which does one sync pass and exits with that pass's exit code.

`scripts/libby-start.sh --once`:

* Starts Xvfb on `LIBBY_DISPLAY` (default `:99`) if needed, checks the virtualenv and browser, runs one watched sync pass, runs the optional copy hook (`scripts/push_done.sh`) when a push destination is configured, stops the Xvfb it started, and exits.
* Takes a run lock (`libby-run.lock` in `LIBBY_HOME`). If the previous pass is still running when the next one is due, or the loop is running, the new run logs `another Libby run holds the lock; skipping this pass` and exits 0. Background processes such as Xvfb do not inherit the lock, so it is released as soon as the run ends.
* The stall watchdog still applies: a pass that writes nothing for `LIBBY_STALL_SECONDS` (default 1200) is killed and the run exits 5.
* Writes to stdout, so systemd sends it to the journal and cron can redirect it to a file.
* `scripts/libby-start.sh --stop`, or a plain `kill` of its pid, stops a running `--once` pass, its browser and its Xvfb, and releases the book claims.

### systemd timer (recommended on Linux servers)

Install the `xvfb` package. The clone, virtualenv, and `libby_config.json` are the steps above. Copy the service and the timer, and replace `YOUR_USER` and every `/path/to/Libby-audiobook-download` in `libby-downloader.service`:

```bash
sudo cp deploy/systemd/libby-downloader.service deploy/systemd/libby-downloader.timer /etc/systemd/system/
sudoedit /etc/systemd/system/libby-downloader.service
sudo systemctl daemon-reload
sudo systemctl enable --now libby-downloader.timer
systemctl list-timers libby-downloader.timer
journalctl -u libby-downloader.service -f
```

Enable the **timer**, not the service. The timer starts `libby-downloader.service` every 6 hours (`OnCalendar=*-*-* 00/6:00:00`), up to 15 minutes later (`RandomizedDelaySec=15min`), and runs a missed pass soon after the machine comes back if it was off or asleep at the scheduled time (`Persistent=true`). To run a pass right away, `sudo systemctl start libby-downloader.service`.

The service's `User` must be an account that can read **and write** the repository directory (or `LIBBY_HOME`), and the virtualenv, Playwright's browser cache and Chrome (if you use it) must be installed for that user.

The service is `Type=oneshot` with `ExecStart=scripts/libby-start.sh --once`, so systemd waits for the pass to finish and records its exit code. `TimeoutStartSec=infinity` lets a long pass finish; the stall watchdog still kills a hung pass. `ExecStopPost` runs `scripts/libby-start.sh --stop` after the pass, which does nothing after a normal end and cleans up if the pass was stopped or killed. The unit waits for `network-online.target` and reads `scripts/libby-sync.env` when that file exists (`EnvironmentFile=-...`). It does not start a desktop session. `libby-start.sh` launches Xvfb on `LIBBY_DISPLAY`. Do not point `DISPLAY` at a session the machine parks when it is idle.

User units work too: put both files in `~/.config/systemd/user/`, remove the `User=` line, and use `systemctl --user`. For passes to run while you are logged out, enable lingering (`loginctl enable-linger`).

### cron

Install the `xvfb` package. Add the line from `deploy/cron/libby-downloader.cron` to the crontab of the user that owns the repository, with the path replaced:

```bash
crontab -e
```

```cron
0 */6 * * * /path/to/Libby-audiobook-download/scripts/libby-start.sh --once >>/path/to/Libby-audiobook-download/logs/libby-start.log 2>&1
```

That runs one pass at 00:00, 06:00, 12:00 and 18:00. Create the `logs/` folder first, or drop the redirection and let cron mail the output. cron starts jobs with a small `PATH`; if `Xvfb` is installed somewhere unusual, set `PATH=` at the top of the crontab. For a system crontab in `/etc/cron.d/`, put the user name between the schedule and the command, as the comment in the example file shows.

### Without systemd or cron: the long-running loop

Use this only when the machine has no systemd and no cron, and something else wakes up now and then (for example an hourly job on a managed host). The loop is a long-lived process that sleeps between passes. Its sleeps count only time the machine is awake, so on a host that suspends or pauses when idle the gap between passes can stretch well past the configured sleep. A timer or cron job does not have that problem.

An hourly job only needs to start the loop if it is not already running:

```bash
/path/to/Libby-audiobook-download/scripts/libby-start.sh --ensure
```

`--ensure` takes a lock, checks the pid file, and does nothing if the loop is already up or a `--once` pass is running. The loop itself sleeps between passes (`LIBBY_SLEEP_OK`, default 6 hours, or `LIBBY_SLEEP_FAIL`, default 10 minutes, after a failed pass). The hourly call is what brings it back after a reboot. To run the loop in the foreground instead, use `scripts/libby-start.sh --foreground`.

The script starts Xvfb on `LIBBY_DISPLAY` (default `:99`) and stops it again when the loop stops. Logs from `--ensure` go to `$LIBBY_HOME/logs/libby-start.log`. `LIBBY_HOME` defaults to the repo directory.

If you run the loop under systemd, `deploy/systemd/libby-downloader-loop.service` is the unit for it (`Type=simple`, `ExecStart=... --foreground`, `Restart=on-failure`). Do not enable it together with the timer.

## Updating

From the repo, with the same virtualenv:

```bash
git pull
. .venv/bin/activate
pip install -r requirements.txt
```

If the Playwright version in `requirements.txt` changed, install the browser again. Use the Chrome command below, or the Chromium one if you use the Chromium fallback:

```bash
python -m playwright install --with-deps chrome
# fallback only:
# python -m playwright install --with-deps chromium
```

Then let the next scheduled pass use the new code. Nothing needs restarting with the timer or cron, because each pass starts fresh. To run a pass right away, `sudo systemctl start libby-downloader.service`, or run `scripts/libby-start.sh --once` yourself.

If you use the loop instead, restart it. On the loop unit:

```bash
sudo systemctl restart libby-downloader-loop.service
```

To stop a loop started with `--ensure` or `--foreground` (on a managed host, or by hand):

```bash
scripts/libby-start.sh --stop
```

`--stop` ends the loop, the pass it is running, that pass's browser, and the Xvfb the loop started, and releases the book claims the pass held. It is safe to run when nothing is running. A plain `kill "$(cat libby-start.pid)"` does the same cleanup, because the loop traps the signal. Claims left by a pass that was killed with `kill -9` are cleaned up by the 24-hour stale-claim rule.

The next hourly `scripts/libby-start.sh --ensure` starts a new loop. To start one immediately, run `--ensure` after `--stop`. With the timer or cron, `--stop` only ends a pass that is running now; the next scheduled run starts a new pass. To stop scheduled runs, disable the timer (`sudo systemctl disable --now libby-downloader.timer`) or remove the cron line.

`libby_config.json`, `libby_sync_state.json`, `scripts/libby-sync.env`, and `locks/` are gitignored, so a pull leaves them in place.

## How sync behaves

```bash
python libby_download.py --sync
```

There is no prompt and no confirm flag. For each Want to Read title:

1. Skip it when the state file says it was downloaded and the loan was returned. A completed record stays finished even if the files were moved. See [Avoiding re-downloads](#avoiding-re-downloads).
2. If it is already borrowed, download it (when the files are not already verified) and return the loan.
3. If it is already on hold and still waiting, leave that hold. Do not place a duplicate, and do not cancel it.
4. If the hold is ready, or the audiobook is available now, borrow it, download it, and return it.
5. If the library carries it but it is not available, place a hold. A hold is placed only when current holds are below `LIBBY_HOLD_LIMIT - LIBBY_RESERVE_HOLDS` (one slot stays free). A borrow happens only when current loans are below `LIBBY_LOAN_LIMIT - LIBBY_RESERVE_LOANS`.
6. If the library does not carry it, record `last_checked` and skip it until `LIBBY_RECHECK_DAYS` (default 30, or `--recheck-days`). The next search borrows it if it is available, or places a hold if it is carried but unavailable.

A shelf loan or hold is decided before the not-owned timer. A failed search, a timeout, or a page that is still loading does not start that timer. Only a confirmed "not carried" result does.

A short download is left checked out so the next run can retry. If the files verify but the return fails, the next run only retries the return.

Holds and borrows click Libby's own confirm button. That is the site finishing the action, not an operator prompt.

Search opens `https://libbyapp.com/search/<library-key>/search/query-<text>/format-audiobook/page-1`. Before that, the OverDrive media API can say whether the audiobook is owned and available. Borrowing and holds still happen in Libby. Results are read from the search-route tile list after the page has settled. A matching tile is acted on in place: Borrow, Place Hold, or Notify Me. Notify Me, or no audiobook tile once the search has settled, counts as not carried.

### Automatic mode

`--sync` is automatic. When several audiobook editions match one title and author, a recorded edition or `LIBBY_EDITION_OVERRIDES` still pins one edition. Otherwise the edition policy applies: borrow the first edition that is available now, or else place a hold on every edition that fits in the hold reserve, and cancel the other holds once one is granted. The loan reserve still defers a borrow that would use the free loan slot. Each of these decisions is a log line starting with `[edition]`, with the title and the OverDrive id. A book that is already finished is not borrowed or held again. See [Avoiding re-downloads](#avoiding-re-downloads).

### Interactive mode

`python libby_download.py` with no flags is interactive mode. It lists the audiobooks on your loans and downloads the one you pick. It uses your real screen when one is reachable, and a private screen otherwise. `--display`, `--private-display`, and `--headless` force that choice. It appends to `libby_interactive.log`. It is safe to run while the sync loop is running: a per-book claim under `locks/` makes the loop skip a book interactive mode is handling. If the book is already in the state file, the ledger, or a complete folder, it prints a `[ledger]` warning and still downloads.

### CLI mode

CLI mode is for an edition you borrowed yourself. It never borrows or places a hold. It checks that your pick is already on loan, then downloads it, verifies it, and returns it.

```bash
python libby_download.py --title "Title" --author "Author" --list-only
python libby_download.py --title "Title" --author "Author" --pick N
python libby_download.py --title "Title" --author "Author" --media-id ID
```

It uses your real screen when one is reachable, and a private screen otherwise. `--display`, `--private-display`, and `--headless` force that choice. It appends to `libby_cli.log`. It is safe to run while the sync loop is running: a per-book claim under `locks/` makes the loop skip a book CLI mode is handling. If the book is already known, including on Libby's Timeline, it prints a `[ledger]` warning and still downloads.

### Choosing an edition

When more than one audiobook matches, automatic mode uses the edition policy unless a pick is already recorded. Precedence is the book's own record in `libby_sync_state.json`, then `LIBBY_EDITION_OVERRIDES`, then that policy. A CLI mode download overrides an automatic pick by writing that record. Set or clear a record without signing in:

```bash
python libby_download.py --set-edition "The Unwanteds" --author "Lisa McMann" --media-id 534859
python libby_download.py --clear-edition "The Unwanteds" --author "Lisa McMann"
```

State is `libby_sync_state.json` next to the script (gitignored). It is rewritten after each title. Exit codes: `0` every title was handled, `1` one or more titles failed or sign-in did not finish, `2` config is incomplete, `3` Goodreads could not be read.

The widget harvest walks several sort orders, then a few random samples, until the public profile count is met or it has made 40 requests. Requests are one second apart. Pass `--limit N` to process only the first N titles.

Diagnostic screenshots (`./debug`) and page snapshots (`./snapshots/*.png`, `*.html`) are written only when `LIBBY_DEBUG=1` is set; they are off by default, and never go into the audiobooks folder. Each downloaded part logs one line with its part number, size and HTTP status; signed CDN URLs and response headers are not logged. Verbose per-part lines (out-of-order triggers, seek-search probes, Next Chapter button state) also appear only with `LIBBY_DEBUG=1`. Part files land in `{Author}/{Series}/{#}_{Title}/Part_NN.mp3` (or `{Author}/{Title}/` when there is no series). A cover image is saved in the same folder when OverDrive has one.

## Avoiding re-downloads

Automatic mode does not borrow, download, and return the same book twice. Before any new borrow or hold, a book counts as finished when any of these is true, in this order:

1. **State file.** The title is under `completed` in `libby_sync_state.json`. That record stays finished if the files were moved or deleted.
2. **Ledger.** `.libby-downloaded.json` in the output root lists every book this tool downloaded, including ones from CLI mode and interactive mode. It is merged into the state file at the start of each pass. The path is `--ledger`, then `LIBBY_LEDGER_FILE`, then the output root. A book is recorded only after the download verifies. Entries match on title and author, and on the OverDrive id when one was stored.
3. **Existing folder.** A complete `Author/[Series/]Title` folder with audio files, in the output root or in any folder named by `LIBBY_EXISTING_BOOK_ROOTS`, counts as done. A gap in the `Part_NN` files does not. In the output root, a folder that still has `.libby-downloading` is not done, even when `Part_01` through `Part_NN` are contiguous: that marker is written before a download starts and removed only after the parts verify. A failed download recorded in the sync state is treated the same way until the book has a verified completion. Books already in `completed` or in the ledger stay finished.
4. **Libby history.** The Timeline at `libbyapp.com/timeline` is read once per pass. A title borrowed before as an audiobook is not borrowed or held again. The log line starts with `[history]`, and the book is stored under `skipped` with reason `history`. The Timeline has borrows only, no returns and no media ids, and a title match can be wrong, so this is a backstop. If it cannot be read, that pass skips the check. A loan already on the shelf, or a hold that is ready, is not blocked by history. Set `LIBBY_HISTORY_CHECK` to `false` to turn it off.
5. **Attempts cap.** Each failed download counts. After 3 failures the book is not borrowed again (`skip_attempts`).

A loan already on the shelf for a finished book is returned only when this script borrowed it (the sync state records that borrow). A loan you borrowed yourself is left in place. Holds on a finished book are left in place unless this script placed them as edition holds for a download it finished.

To download a book again on purpose:

```bash
python libby_download.py --forget-book "Title" --author "Author"
```

That removes it from the ledger and from the state file's completed, skipped, error, attempts, and deferred records, and marks it allowed. The allowed mark also beats an existing folder. The mark is cleared once the book has been downloaded again.

Restart the loop after you update. A pass that was already running does not read the ledger.

## Optional NAS copy

Verified book folders can be copied somewhere else after a pass. Nothing is copied unless you set a destination. Nothing is deleted, and files that already exist at the destination are left as they are.

Either set a generic rsync target:

```bash
LIBBY_RSYNC_TARGET=user@host:/mnt/nas/audiobooks
```

or set both of:

```bash
LIBBY_PUSH_HOST=nas-host
LIBBY_PUSH_DEST=/mnt/nas/audiobooks
```

`LIBBY_PUSH_SOURCE` defaults to the audiobooks folder (`LIBBY_AUDIOBOOKS_ROOT` or `AUDIOBOOKS_ROOT`). During the sleep between passes the loop runs the copy again every `LIBBY_PUSH_INTERVAL` seconds (default 120) so a book that failed to copy is retried without a second service. With `--once` (the timer or cron) the copy runs once at the end of each pass, and a copy that failed is retried at the end of the next pass. A folder is marked in `pushed_books.txt` only after the destination listing matches.

## Troubleshooting

* **No passes are running on schedule.** With the systemd timer, check `systemctl list-timers libby-downloader.timer`, `systemctl status libby-downloader.service` and `journalctl -u libby-downloader.service`. With cron, read `logs/libby-start.log` and check `crontab -l`. If the log says `another Libby run holds the lock; skipping this pass`, an earlier pass or the loop was still running.
* **The loop is not running.** On a host without systemd or cron, run `scripts/libby-start.sh --ensure` and read `$LIBBY_HOME/logs/libby-start.log`. With the loop unit, use `systemctl status libby-downloader-loop.service` and `journalctl -u libby-downloader-loop.service`.
* **A pass sits and then dies with `WATCHDOG`.** The pass did not write anything for `LIBBY_STALL_SECONDS` (default 1200). The next scheduled run tries again; the loop retries after `LIBBY_SLEEP_FAIL`.
* **`Xvfb is not installed`.** Install the `xvfb` package, or set `LIBBY_XVFB=0` and `DISPLAY` to a display you control.
* **`--sync` exits 2 about the library key.** Set `LIBBY_LIBRARY_KEY` to the slug in your Libby library URL.
* **The browser does not start.** The log says which browser was chosen and prints the install command for it. Install Google Chrome with `python -m playwright install --with-deps chrome` (see "Install" and "Which browser"). If you cannot install Chrome, install Playwright's Chromium with `python -m playwright install --with-deps chromium` instead; full downloads on it are untested. Or set `BROWSER_CHANNEL` to pick a browser.
* **`--sync` from SSH or cron says no display.** It starts a private Xvfb on `:67` or higher by itself (`LIBBY_PRIVATE_DISPLAY_START` raises that first number, e.g. `70`; `:66` is never used); if that fails, install `xvfb` or set `DISPLAY` to a display you control.
* **A pass was killed and a book is "claimed".** `scripts/libby-start.sh --stop` releases claims. Anything older than 24 hours is treated as stale anyway.
* **Every title fails at search.** The search URL must contain the library key. A spinner or a missing results list is a retry, not "not owned."
* **Goodreads exits 3 or 4.** The shelf and the profile have to be public. Run `--list-goodreads` again; a short harvest is safe to repeat.
* **Holds or loans are not placed near the cap.** One hold slot and one loan slot are left free on purpose (`LIBBY_RESERVE_HOLDS`, `LIBBY_RESERVE_LOANS`).
* **Chrome opens where you can see it.** The browser is only headless when you pass `--headless` to interactive or `--title` mode. A sync pass is always headed. On a server, that window is on the Xvfb display, not on your laptop.
* **Selectors.** Libby changes its pages. Search, hold, borrow, and return controls are marked `LIVE TEST` in `libby_download.py`.

## License

MIT. Copyright (c) 2026 Spark. See [LICENSE](LICENSE).
