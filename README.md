# Libby Audiobook Downloader Script

This Python script automates the process of logging into Libby (libbyapp.com), navigating to your bookshelf, selecting an audiobook, and downloading its audio parts. It uses Playwright for browser automation.

## Features

* Automated login to Libby.
* Dynamic selection of your library card usage option (stored for future runs).
* Lists audiobooks on your shelf for interactive selection.
* Downloads individual MP3 parts of the selected audiobook.
* Attempts to retrieve any missing parts by navigating backward in the player.
* Organizes downloads in Libation-style folders: `{Author fileAs}/{Series}/{#}_{Title}/Part_NN.mp3` when series metadata is available, otherwise `{Author fileAs}/{Title}/`. Colons and other unsafe characters are stripped from folder names for Android MTP compatibility.
* Downloads the cover image from OverDrive metadata into each book folder as `cover.jpg` (or `.png`/`.webp`).
* Configuration details (library card, PIN, library name, download directory) are stored securely in a `libby_config.json` file after the first run.
* Reads a public Goodreads shelf (title and author per book) with no API key and no Goodreads password. See [Goodreads shelf](#goodreads-shelf).

## Prerequisites

Before running the script, ensure you have the following installed:

* **Python 3.8+**: Download from [python.org](https://www.python.org/downloads/).
* **`pip`**: Python's package installer (usually comes with Python).
* **`playwright`**: For browser automation.
* **`requests`**: For handling HTTP requests (though direct MP3 downloads are handled by Playwright's response).
* **`playwright-stealth`**: To help evade bot detection.
* **Chromium browser drivers**: Required by Playwright.

## Installation

1.  **Clone or download** the `libby_download.py` script to your local machine.

2.  **Open your terminal or command prompt** and navigate to the directory where you saved the script.

3.  **(Recommended) Create a Python virtual environment** to manage dependencies:

    ```bash
    python -m venv libby_env
    ```

4.  **Activate the virtual environment**:

    * **On Windows:**

        ```bash
        .\libby_env\Scripts\activate
        ```

    * **On macOS/Linux:**

        ```bash
        source libby_env/bin/activate
        ```

5.  **Install the required Python packages**:

    ```bash
    pip install playwright requests playwright-stealth
    ```

6.  **Install Playwright's browser drivers**:

    ```bash
    playwright install --with-deps
    ```

    This command will install Chromium and its necessary dependencies.

7.  **Install Playwright chrome browser**:

    ```bash
    playwright install chrome
    ```

## Usage

1.  **Run the script from your activated virtual environment**:

    ```bash
    python libby_download.py
    ```

2.  **First Run Configuration**:
    * The first time you run the script, it will prompt you for your `LIBRARY_CARD_NUMBER`, `LIBBY_PASSWORD` (PIN), `LIBRARY` name (e.g., "Example Public Library"), and `DOWNLOAD_DIRECTORY`.
    * It will also dynamically fetch and list options for "Where do you use your library card?" and ask you to select one by number.
    * This information will be saved to `libby_config.json` in the same directory as the script. **Do not share this file.**

3.  **Subsequent Runs**:
    * On subsequent runs, the script will load the saved configuration from `libby_config.json`.
    * It will then list the audiobooks currently on your Libby shelf and prompt you to enter the number corresponding to the audiobook you wish to download.

## Goodreads shelf

The official Goodreads API has been closed to new developer keys since December 2020. The public shelf RSS feed (`https://www.goodreads.com/review/list_rss/<user_id>?shelf=to-read`) was discontinued in October 2026: it returns HTTP 404, and the signed-out shelf HTML (`/review/list/<user_id>`) redirects to the sign-in page. Both were checked again on 2026-12-10.

What still works, with no login, is Goodreads' embeddable shelf widget (`/review/custom_widget/<user_id>`). It needs a **public** profile and a **public** shelf. Each response holds at most 100 books, so this client walks several sort orders (then a few random samples) until the count on the public profile is met or it has made 40 widget requests. Requests are spaced one second apart. If a harvest comes up short it says so and is safe to run again.

`GOODREADS_METHOD` in `libby_config.json`:

| Value | Behavior |
| --- | --- |
| `widget` (default) | Public shelf widget. This is the method that works. |
| `rss` | Retired RSS URL. Kept so a saved feed can be parsed, and so a live fetch reports the 404 instead of failing silently. |

A signed-in browser scrape of the web shelf would also see a **private** shelf, but it would mean storing a Goodreads password and driving a second Playwright session. That is not implemented. Use the widget unless you need a private shelf; in that case the shelf has to be made public, or a later signed-in method would have to be added.

Add these keys to `libby_config.json` (the file stays gitignored; do not commit it):

```json
"GOODREADS_USER_ID": "12345678",
"GOODREADS_SHELF": "to-read",
"GOODREADS_METHOD": "widget"
```

`GOODREADS_USER_ID` is the number in `https://www.goodreads.com/user/show/12345678`. A full profile URL is also accepted. `GOODREADS_SHELF` defaults to `to-read`.

List the shelf without opening Libby:

```bash
python libby_download.py --list-goodreads
```

Exit codes for that command: `0` the profile count was met, `2` config missing or unreadable, `3` Goodreads could not be read, `4` the harvest was incomplete.

## Placing a Libby hold

`place_audiobook_hold(page, title, author)` searches the signed-in Libby catalog and places a hold on the audiobook edition. The author disambiguates. Ebook results are ignored.

| Result | What happened |
| --- | --- |
| `placed` | Place Hold was clicked. Libby's own confirm button is clicked too. There is no prompt. |
| `already_on_hold` / `already_borrowed` | Nothing was clicked. A duplicate hold is not placed. |
| `not_owned` | This library does not offer that audiobook. |
| `borrowed` | The copy was available now, so the script borrowed it immediately. There is no prompt and no opt-in flag. |
| `not_found` / `ambiguous` | No single audiobook match. No hold is placed. |
| several editions | Handled by the edition policy (see *Automatic mode*): borrow the first available edition, or hold every edition. |

There is no separate command for this yet; the sync flow calls it. The search box, audiobook filter, and Place Hold / Borrow controls are marked `LIVE TEST` in `libby_download.py`. They follow the same tile and `button.circ-confirm-button` patterns as shelf borrows, and still need a pass against a signed-in Libby session.

## Returning a loan

`return_audiobook_loan(page, title, author)` goes shelf → the matching audiobook loan → Return → the same confirm button borrow uses. It returns true when Libby says the title was returned or the loan tile is gone. Two loans that both match are left alone.

The Return link and the overflow menu that sometimes hides it are marked `LIVE TEST`.

## Sync Goodreads to Libby

```bash
python libby_download.py --sync
```

With no flags the script is unchanged: it signs in and asks which shelf audiobook to download.

`--sync` does not prompt. It needs one interactive run first so `libby_config.json` contains the card, PIN, library choice, card-usage choice, and download directory, plus:

```json
"GOODREADS_USER_ID": "12345678",
"GOODREADS_SHELF": "to-read",
"GOODREADS_METHOD": "widget",
"LIBBY_LIBRARY_KEY": "your-library-key"
```

`LIBBY_LIBRARY_KEY` is optional. It is the slug in `https://libbyapp.com/library/<key>`. When it is set, every catalog search uses `/search/<key>/search/query-<text>/format-audiobook/page-1`. When it is omitted, `--sync` reads the signed-in Libby URL and localStorage, then `libby_library_key` in `libby_sync_state.json`, then OverDrive (`https://thunder.api.overdrive.com/v2/libraries/<candidate>`, which returns `preferredKey`). If no key turns up, `--sync` stops once and does not search each title. A search URL is never built without a key. Before the Libby UI, that same API can tell whether the audiobook is owned and available; borrowing and holds still happen in Libby.

Then, for each Want to Read title, with no prompt and no confirm flag:

1. Skip it when the state file says it was downloaded, the part files are still in the Libation-style folder, and the loan was returned.
2. If it is already borrowed, download it (when the files are not already verified) and return the loan. Do not place another hold.
3. If it is already on hold and still waiting, leave that hold. Do not place a duplicate.
4. If the hold is ready, or the search shows the audiobook is available now, borrow it immediately and then download and return it.
5. If the library carries it but it is not available, place a hold immediately.
6. If the library does not carry it, record `last_checked` in `libby_sync_state.json` and do not search that title again until `--recheck-days` (default 30, or `LIBBY_RECHECK_DAYS` when the flag is omitted). The next search borrows it if it is available, or places a hold if it is carried but unavailable.

A short download is left checked out so the next run can retry. If the files verify but the return fails, the next run only retries the return. A not-carried title is not skipped forever: after the recheck interval it is searched again. There is no dry-run and no "ask before borrowing" switch. Libby's own Borrow / Place Hold confirm button is still clicked, because that is how the site completes the action.

An empty shelf (no loans and no holds) is a normal shelf, not an error. Search, borrow, and hold do not require a shelf tile to exist. The library card is logged as its last 4 digits only. The log line for the PIN is `PIN: set`.

Catalog search opens `https://libbyapp.com/search/<library>/search/query-<text>/format-audiobook/page-1` when the library slug is known, so a second title does not depend on the search box still being on screen. Results are read only after the loading spinner is gone and a search-results container (or Libby's own no-results text) is visible. A timeout or a still-loading page is a retry, not "not owned," and does not start the 30-day clock. Diagnostic screenshots (`01_initial_load.png` and the rest) go to `./debug`, not the audiobooks folder.

Pass `--limit N` with `--sync` to process only the first N Want to Read titles, for example `python libby_download.py --sync --limit 5` for a first live test. Goodreads read timeouts and connection errors are retried 3 times (5 s, then 15 s); if the shelf still cannot be read the pass exits 3.

Search results are read from the search-route tile list (`.chaining-group.title-list.title-list-tiles`). The page counts as ready once tiles or Libby's "No results" copy are showing; a spinner only counts while it is actually on screen (not `aria-hidden`, nonzero size, not the mini-player). Each matching audiobook tile is acted on in place: **Borrow** borrows now, **Place Hold** places a hold, **Notify Me** (or no audiobook tile once the search has settled) is "not carried" and starts the 30-day recheck.

State is `libby_sync_state.json` next to the script (gitignored). It is rewritten after each title, so a killed run can be started again. Exit codes: `0` every title was handled, `1` one or more titles failed or Libby sign-in did not finish, `2` config is incomplete, `3` Goodreads could not be read.

The browser stays visible (`headless` is still false). Cron or systemd has to run inside a graphical session that can open Chrome, for example a user service on a logged-in desktop:

```ini
# ~/.config/systemd/user/libby-goodreads-sync.service
[Service]
Type=oneshot
WorkingDirectory=/path/to/Libby-audiobook-download
ExecStart=/path/to/python libby_download.py --sync
```

Search, hold, borrow-from-the-title-page, and return selectors are still marked `LIVE TEST`. The decision logic, part-file check, and state file are covered by unit tests.

## Automatic mode

`python libby_download.py --sync` is the automatic mode: it reads the Goodreads shelf, borrows or holds each title, downloads, verifies, and returns. When a search finds **several audiobook editions** of one book (same title and author, for example two narrators), it follows this policy instead of skipping the title:

0. **A pin wins.** If the book has a recorded edition (see *Choosing an edition*) or a `LIBBY_EDITION_OVERRIDES` entry, only that edition is used and the steps below are skipped.
1. **Available now → borrow the first available edition** right away. The loan reserve still applies: if borrowing would use the loan slot kept free (`LIBBY_RESERVE_LOANS`, default 1) or the card is at its loan cap, the book is deferred to a later pass as for any other title.
2. **None available → hold every edition** that accepts a hold. Before each hold the hold reserve is checked (`LIBBY_RESERVE_HOLDS`, default 1 slot kept free, against the shelf count and again on Libby's hold sheet). Editions that do not fit are deferred and placed on later passes. Which editions have holds is tracked per book in the state file under `edition_holds`.
3. **First hold in wins.** When one edition's hold becomes ready (or an edition is already on your loans), it is borrowed, downloaded, verified, and returned as usual; that edition is recorded as the book's chosen edition in `editions`; and the holds on all the other editions are cancelled. A cancel that fails is retried on the next pass.
4. **Audit log.** Every edition decision is one line starting with `[edition]`: the editions found, the choice, each hold placed, each hold granted, each hold cancelled, and returned extra loans, always with the title and OverDrive id. `grep '\[edition\]' logs/*.log` gives the history.
5. **Lost holds are re-placed.** If a tracked edition hold disappears from the shelf (cancelled or expired) before the book is borrowed, it is placed again on the next pass, still within the hold reserve. This stops once the chosen edition has been downloaded.

Shelf cases, when several shelf tiles match one Goodreads title:

* **Several loans:** the pinned edition (or else the first loan) is downloaded; once it verifies, the extra loans are returned.
* **Several holds:** treated as the multi-hold group above (steps 3 and 5).

Without an author to check, several matches are still treated as ambiguous and skipped, because they may be different books with the same title.

The cancel-hold controls (`cancel_audiobook_hold`) are marked `LIVE TEST` in `libby_download.py`, like the return controls: they follow Libby's hold tile, Manage Hold menu, and Cancel Hold confirm patterns and are covered by unit tests with fakes.

**Finished books are never fetched again.** Before any borrow or hold, automatic mode asks whether the book is already done, and skips it (counted as skip_done) when any of these says yes: the state file's completed bucket (final, even if the files were moved or deleted), the ledger, or a complete book folder already in the output root. Otherwise, before a new borrow or hold, it checks the download attempts cap and Libby's Timeline. See *Avoiding re-downloads*.

## Avoiding re-downloads

Automatic mode must never go round the borrow, download, return loop twice for a book. A book counts as finished when any one of these is true, checked in this order before any borrow or hold:

1. **State file.** The title is in libby_sync_state.json under completed. This no longer depends on the files still being at the output path: moving a finished book elsewhere, or deleting it, leaves it finished.
2. **Ledger.** A durable list of every book this tool (or you, in CLI and interactive mode) downloaded, kept next to the books as .libby-downloaded.json in the output root. It is merged into the state file at the start of each pass, so a fresh state file or a clean working directory still knows what was done. The path is set by --ledger, then LIBBY_LEDGER_FILE (environment or config), then the output root. Entries match on title and author (article-insensitive, subtitle-tolerant), and on the OverDrive media id when one is recorded. The ledger is written atomically under a lock, and a book is recorded only after it is downloaded and verified (or, for backfilled entries, found elsewhere: sources pushed-books and nephila-existing).
3. **Existing folder.** A complete Author/[Series/]Title folder with audio files in the output root, or in any folder named by LIBBY_EXISTING_BOOK_ROOTS (a list in config or a colon separated environment variable), counts as done. A folder with a gap in its Part_NN files is treated as incomplete, not as done.
4. **Libby history.** libbyapp.com/timeline lists everything borrowed on the card. It is read once per pass (read only), and a book that was borrowed as an audiobook before is not borrowed or held again: the log says [history] skipping, and the book is recorded under skipped (reason history) so you can see it. Limits: the Timeline lists borrows only (no returns, no media ids), it loads lazily, and it is matched on title and author, so it is a safety net, not the main record. If it cannot be read the check is skipped for that pass, never guessed. It does not stop a loan already on the shelf or a hold that is ready, and a book whose earlier download of ours failed is retried while its attempts are below the cap. Turn it off with LIBBY_HISTORY_CHECK=0.
5. **Attempts cap.** Each failed download counts. After 3 failed attempts (MAX_DOWNLOAD_ATTEMPTS) the book stops being borrowed and is reported as skip_attempts, so a book that keeps failing cannot cycle borrow, expire and borrow again forever.

Holds and loans that already exist on a book found finished are left alone and reported, not cancelled.

**To fetch a book again on purpose:**

```
python libby_download.py --forget-book "Title" --author "Author"
```

removes the book from the ledger and the state file's completed, skipped, error, attempts and deferred buckets and marks it allowed, which overrides all four signals above until it has been downloaded again. The allowed mark also beats an existing book folder, so the folder does not have to be moved away. The mark is cleared once the book has been downloaded again.

**CLI and interactive mode** are driven by a person, so they download anyway, but they print a [ledger] Warning first when the book is in the state file, the ledger, a book folder or (CLI mode) Libby's Timeline. Books they download are written to the ledger.

**Old versions:** a running pass loaded before this change still needs verified plus local files to treat a book as done, and does not read the ledger. Restart the loop after updating.

## Choosing an edition

When more than one audiobook edition matches a Goodreads title, automatic mode applies the edition policy above and records the edition it ended up with. To pin an edition yourself, give its **OverDrive media id** (the number in the title's Libby/OverDrive URL, or from `--title ... --list-only`). A pinned edition skips the policy.

**Per-book record (primary).** The pick is stored in that book's own record in the sync state file (`libby_sync_state.json`), in a top-level `editions` section next to `completed`, `holds`, `skipped`, and `errors`. Because it sits beside the buckets, it survives the book moving between them.

```json
"editions": {
  "the unwanteds|mcmann": {
    "media_id": "534859",
    "chosen_at": "2026-12-13T20:10:00Z",
    "note": "Simon Jones"
  }
}
```

The key is the same `title|author-last-name` key the other buckets use. Record or remove a pick with the command line (run it from the folder that holds the state file):

```bash
python libby_download.py --set-edition "The Unwanteds" --author "Lisa McMann" --media-id 534859 --edition-note "Simon Jones"
python libby_download.py --clear-edition "The Unwanteds" --author "Lisa McMann"
```

These only edit the state file; they do not sign in to Libby. It is safe to run them while a sync pass is running: the file is written atomically under a lock, the pass saves its own progress without overwriting the `editions` section, and the pass re-reads it before each book.

**Config map (fallback).** For bulk or shared setups you can still list picks in `libby_config.json`. The map keys are a title key (`"the unwanteds|mcmann"`) or the plain title:

```json
"LIBBY_EDITION_OVERRIDES": {"The Unwanteds|mcmann": "534859"}
```

**Precedence:** the book's own record, then `LIBBY_EDITION_OVERRIDES`, then normal matching. The log says which one was used, for example `Edition override (book record): using OverDrive id 534859.` or `(config)`. If the chosen id is not among the search results, normal matching runs instead.

## CLI mode

CLI mode is how you override the automatic pick: borrow the edition you want in Libby yourself, then let the script download it.

```bash
# List the matching editions only (nothing is borrowed, downloaded, returned, or recorded)
python libby_download.py --title "The Unwanteds" --author "Lisa McMann" --list-only

# Download edition 1 from that list (prompts for a number when --pick/--media-id is left out)
python libby_download.py --title "The Unwanteds" --author "Lisa McMann" --pick 1
python libby_download.py --title "The Unwanteds" --author "Lisa McMann" --media-id 534859 --audiobooks-root /path/to/audiobooks
```

Example listing:

```text
1. The Unwanteds — Lisa McMann — audiobook — narrated by Simon Jones — Simon & Schuster Audio — Unabridged — OverDrive 534859
2. The Unwanteds — Lisa McMann — audiobook — narrated by James Langton — Recorded Books, Inc. — Unabridged — OverDrive 2038255
```

What it does:

1. Signs in, searches Libby, and lists the matching audiobook editions with title, author, format, and (from OverDrive's catalog) narrator, publisher, and edition.
2. Takes your pick: `--pick N`, `--media-id ID`, or a prompt.
3. Checks that the chosen edition is on your **loans** shelf, by OverDrive id where the tiles show it. If it is not, it stops with a message. **CLI mode never borrows or places holds.**
4. Takes the book's claim (refusing if the sync loop is working on it), downloads part by part with the normal engine, verifies the parts, returns the loan, records the book as completed in `libby_sync_state.json`, and stores the pick in the book's `editions` record. The file is written under the same lock as the sync loop, and the loop's own saves keep these records.

Use the Goodreads title and author so the record lands on the same key the sync uses. Screen flags: `--display X`, `--private-display`, `--headless` (see below; `--list-only` also opens a browser, so `--private-display` keeps a window off your desktop). Exit codes: 0 done or listed, 1 download/verify/return problem (the loan is left as is), 2 bad input or config, 3 the edition is not on loan, 4 browser or sign-in failure, 5 the sync loop or interactive mode is working on that book.

It is safe to run while the sync loop is running; see *Hands-on modes while the loop runs* below for how.

## Interactive mode

`python libby_download.py` with no mode flag is interactive mode: it lists the audiobooks on your Libby shelf and downloads the one you pick (it does not return the loan). If a hold is ready it can borrow it for you, and **M** leaves the browser open so you can borrow by hand in Libby.

```bash
python libby_download.py                    # real screen if there is one, else a private one
python libby_download.py --display :0       # a specific screen
python libby_download.py --private-display  # a private Xvfb, even on a desktop
python libby_download.py --headless         # no screen
```

Option **M** needs a screen you can see. On a private or headless screen interactive mode warns you at start and again when you pick M; rerun with `--display :N` on a desktop for that.

## Hands-on modes while the loop runs

Interactive mode and CLI mode (`--title`) can run at the same time as `--sync` (the automatic loop). Run them from the same folder as the loop (they share `./locks`, `libby_config.json`, and the state file). Four things keep them apart:

1. **A claim per book.** Before a hands-on mode downloads a loan it writes a claim file under `locks/` holding its pid, owner, start time, the book's key (the same `title|author-last-name` key as the state file), the title and author as the shelf shows them, and the OverDrive id. It removes the claim when it finishes or exits.
   * The sync pass takes the same claim for each book it works on, and **skips any book with a live claim**: no download, no return, no hold, no edition change, no cancelled hold, no returned extra loans. It logs `[claim] skipping '<title>': CLI mode (pid N, since ...) is working on '<title>'` and carries on with the next book. It also compares the shelf's own titles and OverDrive ids with the claims, so a book Goodreads names differently is still skipped.
   * A hands-on mode that finds the loop (or the other hands-on mode) on that book refuses with a clear message and does nothing (`--title` exits with code 5).
   * A claim whose process is gone is ignored and cleaned up, and so is one older than 24 hours. Title matching is loose on purpose (a title that contains the other, with the same author), so it errs on the side of leaving a book alone.
   * Not covered: borrowing a hold by hand in interactive mode happens before the claim, which is taken when you pick the book to download.
2. **A screen of its own.** Hands-on modes use your real screen when one exists (`DISPLAY` or `WAYLAND_DISPLAY` is set and reachable). With no reachable screen they start a private Xvfb on the first free display from `:67`. They never use `:66` (the loop's display), even if `DISPLAY` points at it. `--display X`, `--private-display`, and `--headless` force a choice (one at a time). Automatic mode keeps its own private display and rejects these flags.
3. **Their own logs.** `--sync` run directly writes `libby_run.log` (rewritten each run). CLI mode (`--title`) appends to `libby_cli.log` and interactive mode appends to `libby_interactive.log`. Both mask the card number and PIN.
4. **Their own screenshots.** Diagnostic screenshots and page snapshots go to `debug/cli` and `snapshots/cli` for CLI mode (`--title`), and `debug/interactive` and `snapshots/interactive` for interactive mode, never over the loop's `debug/` and `snapshots/`.

## Audiobooks root

Part files are written under a Libation-style folder inside one root directory. Precedence:

1. `--audiobooks-root`
2. `LIBBY_AUDIOBOOKS_ROOT`
3. `LIBBY_DOWNLOAD_DIRECTORY`
4. `AUDIOBOOKS_ROOT` in `libby_config.json`
5. `DOWNLOAD_DIRECTORY` in `libby_config.json`
6. `./Libby_Audiobook_Downloads` when none of those are set (the same default as before)

```json
"AUDIOBOOKS_ROOT": "/mnt/nephila/audiobooks"
```

```bash
python libby_download.py --sync --audiobooks-root /mnt/nephila/audiobooks
```

`/mnt/nephila/audiobooks` is an example of the ShareSync-synced audiobooks share once it is mounted on the machine that runs the script. The script only writes files there. A CLI or environment override is not written back over a saved `DOWNLOAD_DIRECTORY`.

## Troubleshooting & Debugging

* **`HEADLESS_MODE = False`**: In the `libby_download.py` script, set `HEADLESS_MODE = False` at the top of the file. This will make Playwright launch a visible browser window, allowing you to observe the automation steps and identify where issues might occur.

* **Network Inspection**: While the browser is open (in non-headless mode), press `F12` to open Developer Tools and navigate to the "Network" tab. This can help you see which requests are failing (e.g., `403 Forbidden` responses) and compare them to successful manual browser interactions.

* **Libby Account Access**: If you encounter `403 Forbidden` errors even when manually interacting with the Playwright-launched browser, or if you cannot access Libby audiobooks on the web in any browser, the issue might be a server-side block on your account's web access. In such cases, you will need to contact Libby/OverDrive support directly to resolve the issue.

* **Selector Changes**: Websites can change their HTML structure. If the script stops working, it's possible that a button or input field's selector has changed. You might need to inspect the Libby website's elements using browser developer tools (F12) and update the corresponding selectors in the `libby_download.py` script.
