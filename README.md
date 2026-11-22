# shinchoku-anki

An Anki add-on that records learning activity in [Shinchoku](https://github.com/tensake/shinchoku) and shows the server's Japanese progress calculation in the deck browser.

## Connect

1. Open [the local Shinchoku server](http://localhost:1040) and complete your account's first password change.
2. Restart Anki after updating the add-on. Open **Tools > Shinchoku: Configure** and enter your Shinchoku username and new password. The server defaults to `http://localhost:1040`. If you had the old `10ku.net` prototype URL configured, the add-on switches to localhost and asks for your local credentials.
3. Add a deck and choose **Vocabulary**, **Kanji**, or **Grammar**. For vocabulary and kanji, use `-is:new -is:suspended` in **Expression** to count cards once they have been studied. With an empty expression, all matching cards count.
4. Save and use **Tools > Shinchoku: Sync now** to refresh on demand. Check **Recent activity** in Shinchoku for events from `anki`.

For a hosted instance, set the server URL to its final HTTPS origin. The account must have finished setup on that server. Anki stores the supplied credentials in its local add-on configuration.

## What sync records

- Vocabulary and kanji use the UTC day of the first recorded answer on a matching card. Rules that count unique fields use the earliest answer across matching cards for that value. Sync corrects previously uploaded dates when review history is available and reconciles changes to deck rules. Starting counts and studied cards without a recorded answer are placed on that metric's earliest review day as an opening balance. If the metric has no review dates, the add-on uses the earliest available study-time day, then the existing upload date or current UTC day. A starting count applies when the metric first syncs.
- For Japanese, the kanji metric counts dedicated Kanji decks using their configured counting mode and review dates. It also adds distinct kanji from studied vocabulary that are not covered by counted Kanji deck items, dated by their first matching vocabulary review. In **Tools > Shinchoku: Configure > Decks**, clear **Extract kanji from vocabulary (Japanese)** to remove vocabulary-derived characters from the metric and grid on the next sync.
- Overlapping deck rules are deduplicated within a metric and counting mode. Use the same counting mode for overlapping rules. Unique-by-field matching ignores surrounding whitespace, repeated whitespace, HTML and letter case. Field contents stay in Anki.
- Grammar rules send a snapshot of the percentage of matching cards that have been studied. Overlapping grammar rules count each card once. If you have no grammar rules, a nonzero grammar baseline supplies a snapshot.
- The add-on keeps a local sync history in `user_files/sync.sqlite3`, separate from your credentials. It retries interrupted uploads with the same external IDs and records the event UUIDs returned by the server. Keep that file when reinstalling the add-on. Use one Anki installation to upload each collection for a given Shinchoku account and language.
- After **Delete all data** in Shinchoku, the next sync restores the Anki records from that local history with their original dates.

Automatic sync runs when the deck browser is rendered after collection changes or when a refresh is due. The server's saved Japanese preset determines the percentage shown in Anki.

## Test

Run `python -m unittest discover -s tests -v` with Anki's Python libraries installed.
The live-server test uses `SHINCHOKU_E2E_URL`, `SHINCHOKU_E2E_USERNAME` and
`SHINCHOKU_E2E_PASSWORD` and expects an empty disposable account that has
completed setup.

The add-on also syncs recorded answer time from the decks you configured as Shinchoku study time, grouped by UTC day. Overlapping deck rules count each review once. Anki's recorded answer-time limit applies, and time outside card review is excluded.

When log encryption is enabled in Shinchoku under **Settings → Data**, enter the same account password in the add-on settings. The add-on encrypts new logs before uploading them. Anki's Python environment needs the `cryptography` package for AES-GCM. Encrypted entries are available in Shinchoku after sign-in, and server-side progress reports use readable entries.


### Shinchoku kanji grid

A server with kanji-grid support receives a current maturity snapshot during
Japanese syncs. Shinchoku uses the longest Anki review interval observed for
each kanji across your configured kanji decks and, when extraction is enabled,
your vocabulary decks. Cards in learning
or relearning count as less than one day, and new cards do not contribute.
Each rule reads its selected field, or the note's first field if no field is
selected. Use rules and fields that contain the written word or kanji.
Only the characters and their best intervals are uploaded. Sync skips this
snapshot while the account uses private logs. Older servers still receive the
regular learning entries.
