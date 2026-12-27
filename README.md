# InstaScrape

Keep your own copy of Instagram posts and reels: the ones you saved in collections, or those of an account you can see. For journalists, researchers, archivists and documentary makers who cannot rely on material staying online.

<p>
  <img src="docs/choose.png" width="330" alt="The InstaScrape window: a list of collections with checkboxes, a folder to save to, and a Begin button">
  <img src="docs/gallery.png" width="560" alt="A finished archive open in a browser: a grid of posts with search">
</p>

1. Log in on Instagram's own page.
2. Tick the collections you want, or everything. Or choose **An account** and enter its name.
3. Choose a folder, press **Begin**, and leave it running.

Run it again later and it adds only what is new.

### Collections

Under **Only some of the posts** you can limit a run by date or by position. A post in several collections is kept in each of them, unless you tick **Only posts that are not in this archive yet**.

### Accounts

You can save the posts, the reels or both of a public account, or of a private one that accepted you as a follower. InstaScrape sees what your own login is shown, and nothing else.

Before a run starts, you choose the range: by position, where 1 is the newest, or by the date posted. It is set to everything, from 1 to the last. Posts that are already anywhere in the archive are left out, so that there are no doubles. Untick that to make the account's folder complete by itself.

Stories, highlights, comments and posts in which the account is only tagged are not saved.

## Install

You need Google Chrome, Microsoft Edge, Brave, Chromium or Vivaldi. InstaScrape uses the browser you already have.

Download the file for your computer from [Releases](https://github.com/alternateash/instascrape/releases), unzip it and open InstaScrape. The downloads are not signed with a paid developer certificate, so the first time:

- **macOS:** try to open it, then go to System Settings → Privacy & Security and choose **Open Anyway**.
- **Windows:** choose **More info**, then **Run anyway**.

Or run it from the source, with Python 3.9 or newer and nothing else to install:

```sh
git clone --depth 1 https://github.com/alternateash/instascrape
cd instascrape
python3 -m instascrape
```

## Before you use it

**Instagram's terms do not allow automated collection, and Instagram could restrict your account for it.** InstaScrape makes requests one at a time with pauses, takes regular breaks, and stops at the first warning instead of trying to get around it. It does not disguise itself: Instagram can tell that the browser is automated. None of this is a guarantee. If losing access to an account would harm your work, think about that first.

Saving a post does not give you the right to publish it. Copyright, privacy and the safety of the people shown still apply. That matters most for private accounts, whose posts were meant for approved followers only.

## What you get

```
InstaScrapedMedia/
  index.html               browse and search everything, offline
  posts.csv                one row per post, for a spreadsheet
  not-saved.csv            posts that could not be saved, and why (only if there are any)
  manifest-sha256.txt      a fingerprint of every file in data/
  data/
    Harbour strike/
      2025-03-14_harbour.desk_DHx1a2B3c4D_01.mp4
      2025-03-14_harbour.desk_DHx1a2B3c4D_01_cover.jpg
      2025-03-14_harbour.desk_DHx1a2B3c4D.json
```

- Photos and videos are the largest versions Instagram offers for the post, stored exactly as received. For videos this can be smaller than the original upload.
- The `.json` file holds the caption, author, date posted, location, tagged accounts, sound, like and comment counts at the time, and where each file came from.
- All times are UTC. The date in a file name is the date the post was published.
- A post in several collections is stored in each of those folders, unless you chose to avoid doubles. An account has a folder too, such as `@harbour.desk`.
- Comments and stories are not saved. Instagram does not say when you saved a post, so that is not recorded.

The folder is a [BagIt](https://www.rfc-editor.org/rfc/rfc8493) package, the format libraries and archives use for handing over digital material, so their tools can check it.

### Checking that nothing changed

Choose an existing archive in the window and press **Check the files**, or run:

```sh
python3 -m instascrape verify "path/to/InstaScrapedMedia"
```

This shows whether a file has changed since it was saved. It cannot prove what Instagram showed at the time. For evidence, also record the fingerprint of `manifest-sha256.txt` somewhere you cannot alter later, such as an email to a colleague.

## Privacy

- You log in on instagram.com, in a browser window you can inspect. InstaScrape never sees your password and never reads your session key.
- There is no server, account, analytics or update check. The browser talks to Instagram, and InstaScrape talks to the browser over a private pipe. It opens no network ports.
- The browser uses its own profile, separate from your everyday browsing.
- **Log out** works at any time, also during a run and without a connection. It ends the run and removes the login from this computer at once, and the rest of the profile when the window closes. It does not touch saved posts. Instagram may keep listing the device under its login activity until you remove it there.
- An archive does not name the account that made it, or say what that account liked or follows.

**Before you share an archive**, know that it contains the names of your collections and of the accounts you saved, with Instagram's internal numbers for them, and that a post from a private account shows that its maker could see that account. The `private_account` column in `posts.csv` marks those.

The profile and the last folder you used are kept in `~/Library/Application Support/InstaScrape` (macOS), `%LOCALAPPDATA%\InstaScrape` (Windows) or `~/.local/share/instascrape` (Linux). Delete that folder to remove every trace except your archives.

New archives go to your home folder by default, because Documents and Desktop are often copied to a cloud service.

## When it stops working

InstaScrape reads the same data as Instagram's website, which changes without notice. If the window says that Instagram changed something, look for a newer version, or [open an issue](https://github.com/alternateash/instascrape/issues) with the text under **Technical details**. It does not identify your account.

## Development

There are no dependencies. The tests drive the real window in a real browser against a stand-in Instagram, and never contact the real one. They need the `openssl` command.

```sh
python3 -m unittest
```

| File | What it does |
|---|---|
| `browser.py` | starts the installed browser and talks to it |
| `instagram.py` | signing in, collections, and reasons to stop |
| `account.py` | what Instagram's page of one account asks for, and is told |
| `posts.py` | which facts about a post are kept |
| `archive.py` | the archive folder |
| `runner.py` | one unattended run, and its pace |
| `app.py`, `ui/` | the window and the offline gallery |

The first version (0.9.12) is kept in [`previous-version/`](previous-version). It is no longer maintained.

To release, change the version in `instascrape/__init__.py` and push a tag such as `v1.0.0`. The downloads are built for every system and wait in a draft release until you publish it.

MIT licence.
