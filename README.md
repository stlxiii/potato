<img src="unraid/icon.png" alt="" width="96">

# potato

**Save disk space by shrinking the videos you want to keep but don't need in top quality.**

Some movies and shows you want to keep, but you'd never notice if they looked a little less
sharp: kids' shows, old series, things you might watch again some day. Potato re-encodes them
into much smaller files ("potato quality"), often half the size or less, and puts the
originals in a trash that empties on its own after a few hours. You can change your mind until then.

Potato runs in Docker and you use it from a web browser. It's built for phones and tablets, but it
works on a computer too.

- **Shrink videos** one by one, or a whole folder at once, in the background. Pick a preset
  (Balanced, Higher quality, Smaller files…) and potato does the rest.
- **Uses your graphics chip** if it can, which makes shrinking many times faster. Potato finds the
  chip by itself.
- **Safe by design:** an original is only replaced once the new file has been checked, and it waits
  in the trash before it's deleted. Videos that wouldn't get meaningfully smaller are left alone.
- **See what you've saved:** the bottom of every page shows the total space saved.
- **Also a simple file manager:** browse, upload, make folders, rename, copy, move and delete,
  with a trash you can restore from. Text files open right in the page.

<p align="center">
  <img src="screenshots/tablet.png" width="97%" alt="A folder of movies on a tablet, with one being shrunk and the total space saved at the bottom">
</p>
<p align="center">
  <img src="screenshots/phone.png" width="32%" alt="TV shows on a phone, with the size of each folder">
  <img src="screenshots/shrink.png" width="32%" alt="Shrinking a whole TV show: 48 videos, with a choice of presets">
  <img src="screenshots/queue.png" width="32%" alt="The potato queue, with one video in progress and what the finished ones saved">
</p>
<p align="center"><sub>The files and numbers in these pictures are made up.</sub></p>

## Install on Unraid

1. In Unraid, open the **Apps** tab and search for **potato**.
2. Tap **Install**. In the form:
   - **Password:** choose the password you'll use to sign in.
   - **Media**, **Movies** and **TV:** the shares that hold your videos, for example
     `/mnt/user/media`, or `/mnt/user/Movies` and `/mnt/user/TV`. Fill in at least one and leave
     the others empty. Use folders that already exist, because Unraid creates the ones that don't.
     Potato can only shrink videos in folders it can write to, so leave **Access Mode** (under
     **Edit**) on Read/Write.
   - **Work folder:** a folder on a fast pool (an SSD), for example `/mnt/cache/potato-work`. If
     your pool isn't called `cache`, use its name instead. Potato encodes videos there. It needs
     free space of about twice the size of the biggest video you shrink.
   - **Graphics:** leave `/dev/dri` in place if your server has Intel or AMD graphics (most Intel
     CPUs have it built in). If it has neither, tap **Remove** next to it, or potato won't start.
     For NVIDIA, see "Use your graphics chip" below.
   - **Web UI:** the port for potato's page. Change `8383` if something else uses it.
3. Tap **Apply**, then open potato from the Docker tab (its icon → **WebUI**) and sign in.

### Add it by hand

Only if you'd rather not use the Apps tab:

1. Open the **Docker** tab and tap **Add Container** at the bottom.
2. Set **Name** to `potato` and **Repository** to `ghcr.io/stlxiii/potato:latest`.
3. Tap **Add another Path, Port, Variable, Label or Device** for each line below:

   | Config Type | Name | Container value | Host value |
   | --- | --- | --- | --- |
   | Port | Web UI | `5000` | `8383` (any free port) |
   | Variable | Password | Key `POTATO_PASSWORD` | the password you'll sign in with |
   | Path | Config | `/config` | `/mnt/user/appdata/potato` |
   | Path | Work folder | `/work` | `/mnt/cache/potato-work` |
   | Path | Movies | `/data/Movies` | `/mnt/user/Movies` |
   | Path | TV | `/data/TV` | `/mnt/user/TV` |
   | Device | Graphics | `/dev/dri` | (Intel or AMD graphics only) |

   Add one Path under `/data` for each share you want potato to see. Name them as you like.
4. Tap **Apply**. Then open `http://your-server:8383` and sign in.

Potato runs as `nobody:users` with Unraid's usual permissions, like the rest of your shares, so
you don't need to set PUID, PGID or UMASK.

## Install with Docker (any Linux server or NAS)

You need Docker on a 64-bit Intel or AMD (x86-64) machine. Create the container with your own
folders on the left of each `:`, then open `http://your-server:8383`:

```sh
docker run -d --name potato --restart unless-stopped \
  -p 8383:5000 \
  -e POTATO_PASSWORD=choose-a-password \
  -e PUID=1000 -e PGID=1000 -e UMASK=022 \
  -v /srv/potato/config:/config \
  -v /srv/potato/work:/work \
  -v /srv/media/Movies:/data/Movies \
  -v /srv/media/TV:/data/TV \
  --device /dev/dri \
  ghcr.io/stlxiii/potato:latest
```

Or with Docker Compose (`docker compose up -d`):

```yaml
services:
  potato:
    image: ghcr.io/stlxiii/potato:latest
    container_name: potato
    restart: unless-stopped
    ports:
      - "8383:5000"
    environment:
      POTATO_PASSWORD: choose-a-password
      PUID: "1000"
      PGID: "1000"
      UMASK: "022"
    volumes:
      - /srv/potato/config:/config
      - /srv/potato/work:/work
      - /srv/media/Movies:/data/Movies
      - /srv/media/TV:/data/TV
    devices:
      - /dev/dri:/dev/dri
```

- **PUID and PGID** are the user and group that will own the files potato writes. Use your own:
  run `id` on the server and copy the `uid` and `gid` numbers. The defaults (99 and 100) suit
  Unraid.
- **UMASK** `022` makes new files writable by their owner only. The default `000` (Unraid's
  convention) makes them writable by everyone.
- **/config** holds potato's database and settings. Keep it, or you lose your settings, the
  trash and the savings total.
- **/work** should be on a fast drive (an SSD) with free space of about twice the size of the
  biggest video you shrink. Without `/work`, potato works as a file manager only.
- **/data/…**: mount each media folder under `/data`. Add `:ro` to one you want potato to look at
  but never change.
- Leave out `--device /dev/dri` (or `devices:`) if the machine has no Intel or AMD graphics.

To update, pull the new image and create the container again. Your settings stay in `/config`.

## Shrinking videos

1. Find a video or a folder and tap its **potato** button (on a phone, tap **⋯** first). You can also select several items with
   **Select**.
2. Pick a preset. **x265 · Balanced** is a good start. Then tap **Shrink**.
3. A card at the top shows the progress. **Details**, or the potato button at
   the top right, lists the queue with Cancel buttons, and what finished until you clear it.
4. To pause, turn off **Shrink videos** at the top of the queue. The video being shrunk stops where it is and carries
   on from there when you turn it back on. If potato restarts in between, that video starts over.

For each video, potato makes a smaller copy in the work folder and checks it. If the copy is at
least 5% smaller (you can change this), it takes the original's place, and the original goes to the
trash. It's deleted after 8 hours (Options → Delete after), and until
then you can restore it from the trash button at the top. While a video is being shrunk, the
original stays where it is and can still be played.

Videos that are already lean are skipped before anything is copied: under 1.5 Mb/s for 1080p
(Options → Skip lean videos), scaled for other sizes, so 6 Mb/s for 4K. They'd take hours to
encode and hardly get smaller.

To shrink only at night, turn on Options → Potato → **Only at set times** and pick the hours
(23:00 to 07:00 at first, in the server's time zone). Videos you queue wait for the start time; one
that's being shrunk when the time is up finishes first.

Which preset?

- **x265** plays on nearly every TV, phone, tablet and media player from the last several years.
  Pick it if you're not sure.
- **AV1** makes even smaller files, but it takes longer to make, and older devices can't play it.
- **Balanced** is hard to tell from the original on a TV. **Smaller files** saves more, and you
  may notice the difference on a big screen. **Higher quality** saves less.
- **720p for phones and tablets** also lowers the resolution, for videos you only watch on small
  screens.

Options → Potato lets you choose the default preset and make your own (duplicate one, then change
it).

Things to know:

- Shrinking is slow on a processor: a 2-hour movie can take a few hours on a small server. A
  graphics chip does it in minutes. By default potato runs at the lowest priority, so the rest
  of the server comes first.
- Videos that are already x265 (with an x265 preset) or AV1 (with an AV1 preset) are skipped,
  and so are HDR and Dolby Vision videos, whose colors wouldn't survive.
- Audio tracks, subtitles and chapters are kept. MP4 and MKV files stay MP4 and MKV. Other
  formats (AVI, WMV…) become MKV.
- Potato only shrinks videos in folders it can write to.

## Use your graphics chip

A graphics chip shrinks videos many times faster than the processor, with files a little bigger
at the same quality. You don't need to set anything up in potato. When it starts, it tests every
graphics chip it can see, and **Options → Hardware encoding** says what it found. Some chips can
make x265 but not AV1. Potato then makes AV1 on the processor. If the chip fails on a video,
potato shrinks that video on the processor instead.

Potato can only see a chip that you give to the container:

- **Intel or AMD** (including the graphics built into most Intel CPUs): add the device
  `/dev/dri`. On Unraid that's **Add another Path, Port, Variable, Label or Device** → Config
  Type **Device**, value `/dev/dri`. With Docker it's `--device /dev/dri`.
- **NVIDIA**: on Unraid, install the **Nvidia Driver** plugin first. Then add
  `--runtime=nvidia` to Extra Parameters (Advanced View) and a Variable `NVIDIA_VISIBLE_DEVICES`
  set to `all`. With Docker, install the NVIDIA Container Toolkit and use
  `--runtime=nvidia -e NVIDIA_VISIBLE_DEVICES=all`.

Restart potato after adding a chip.

## Options

Tap the gear button at the top right. Options has three tabs: General, Detect and Potato. Each
option can also be fixed with a variable on the container. A variable always wins, and the option
then appears greyed out.

| Option | Variable | Default |
| --- | --- | --- |
| Delete after: how long deleted items wait in the trash | `POTATO_DELETE_DELAY_HOURS` | `8` hours |
| Delete without asking: Delete sends items to the trash right away, without a question first. With a delay of `0` they're gone for good within seconds | `POTATO_DELETE_UNASKED` (`1` or `0`) | off |
| Read-only mode: no uploads, new folders, copies, moves or deletes, and shrinking pauses. Restore still works. | `POTATO_READ_ONLY` (`1` or `0`) | off |
| Show sizes: sizes in the file list and sorting by Largest, the same as the weight button | `POTATO_SHOW_SIZES` (`1` or `0`) | off |
| Sort by size with sizes: turning sizes on sorts by Largest, turning them off sorts by name (on the device that does it) | `POTATO_SIZES_SORT` (`1` or `0`) | on |
| Stay signed in for | `POTATO_SESSION_DAYS` | `30` days |
| Keep history for: the Log page and finished jobs | `POTATO_HISTORY_DAYS` | `30` days |
| Keyboard only when you tap: text boxes wait for a tap instead of taking the cursor, so an iPad's or phone's keyboard doesn't pop up by itself | `POTATO_TAP_TO_TYPE` (`1` or `0`) | on |
| Subtitle files: the extensions that count as subtitles | `POTATO_SUBTITLE_EXTS` (like `srt, ass, vtt`) | `srt, ass, ssa, vtt, smi, sub` |
| Detect mode: look through the folders for the problems turned on below, the same as the magnifier button | `POTATO_DETECT` (`1` or `0`) | off |
| Subtitles without a video: a subtitle whose name matches no video in its folder | `POTATO_DETECT_SUBTITLES` (`1` or `0`) | off |
| Partial downloads: files whose name ends in `.part` | `POTATO_DETECT_PARTIAL` (`1` or `0`) | off |
| Episodes in the wrong season: videos and subtitles named for another season than their folder's, like `S03E05` in `Season 2` | `POTATO_DETECT_SEASON` (`1` or `0`) | off |
| Videos without subtitles: none inside, and no subtitle file named like them (each video is opened once) | `POTATO_DETECT_NOSUBS` (`1` or `0`) | off |
| Shrink videos: off pauses the video being shrunk and the others wait, the same as the switch in the potato queue | `POTATO_SHRINK_ON` (`1` or `0`) | on |
| Default preset | `POTATO_SHRINK_PRESET` (a preset's name) | x265 · Balanced |
| Minimum saving: keep the original unless the new file is at least this much smaller (you can change it for one job) | `POTATO_SHRINK_MIN_SAVING` | `5` % |
| Skip lean videos: leave a video alone when its video bitrate is under this for 1080p (scaled for other sizes; 0 tries every video) | `POTATO_SHRINK_LEAN_MBPS` | `1.5` Mb/s |
| Hardware encoding: `auto` uses a graphics chip when there is one, `off` always uses the processor | `POTATO_SHRINK_HARDWARE` | `auto` |
| Videos at a time: shrink several at once on a big server (1 to 8) | `POTATO_SHRINK_JOBS` | `1` |
| Processors: which CPU threads shrinking may use, numbered as in Unraid's CPU pinning (`0-3`, `2,3,6,7`) | `POTATO_SHRINK_CPUS` | all |
| Priority: `lowest`, `low` or `normal` | `POTATO_SHRINK_PRIORITY` | `lowest` |
| Only at set times: potato starts videos only between From and Until | `POTATO_SHRINK_SCHEDULE` (`1` or `0`) | off |
| From, Until: in the server's time zone; Until is the next day when it's earlier | `POTATO_SHRINK_FROM`, `POTATO_SHRINK_UNTIL` (like `23:00`) | `23:00`, `07:00` |

A variable with a value potato can't use is ignored, with a warning on the Log page.

Other variables:

| Variable | Purpose |
| --- | --- |
| `POTATO_PASSWORD` | Required. The sign-in password. Without it potato is locked, also for devices that were signed in. Changing it signs every device out. Ten wrong tries from one address lock it out for 15 minutes. |
| `PUID`, `PGID` | User and group potato runs as. Default `99` and `100` (Unraid's nobody:users). |
| `UMASK` | Permissions for new files and folders. Default `000` (folders 777, files 666, as on Unraid's shares). |
| `TZ` | Time zone for times in the app, for example `Europe/London`. |
| `SECRET_KEY` | Optional. Signs the sign-in cookie. If unset, potato makes one and keeps it in `/config`. |

## The file manager

- **Rename** changes a name within its folder. It never replaces another item: if the name is
  taken, potato says so. Something being copied, moved or shrunk can be renamed once that's done;
  videos waiting in the potato queue follow the new name.
- **Rename like…** in a subtitle's ⋯ menu gives it the name of another file in the folder, so Plex finds
  it. Pick the file from a list, videos first; potato starts with the same episode when it finds one. A
  language or flag in the subtitle's name is kept (`English.srt` becomes `Movie (2020).en.srt`), and you
  see the new name, and can change it, before anything is renamed. If a file has that name already,
  potato offers to delete the one you were renaming instead; the other stays as it is.
- **Subtitle files** are the ones ending in `.srt`, `.ass`, `.ssa`, `.vtt`, `.smi` or `.sub`. Change the
  list in Options, under Subtitles.
- **Text files** open when you tap them, whatever their name ends in (`.txt`, `.nfo`, `.srt`,
  `.json`, or nothing at all): potato looks inside the file to tell. Markdown (`.md`) is formatted, the
  rest is shown as it is. Tapping any other file does nothing, and potato never offers a download. Links
  in a Markdown file to other text files open those; pictures show their description instead, and
  HTML in a file is shown as text, never run.
- **Subtitle files can be edited** there. Tap a line to change just that one, then save or cancel next to it: the
  page stays where it was. The magnifier opens search and replace, for one match or all of them, and
  Undo takes back what you changed since you opened the file. Only the lines you change are written; the
  file's encoding and line endings stay as they are. If something else changed the file meanwhile, nothing is
  saved and potato says so.
- **Delete** puts an item in the trash (the trash button at the top right): it leaves its folder at once
  and is really deleted after the delay set in Options. Until then you can restore it to where it
  was. **Delete now** skips the wait.
- **Select** (next to Filters) lets you pick several items to copy, move, delete or shrink
  together. Copies and moves run in the background with a progress card. If the folder you
  pick already has something with the same name, potato asks first. Folders are merged: only files that are
  in both are replaced, and the old ones go to the trash once the new ones are complete.
- **The ⋯ button** on a file or folder opens everything you can do with it: rename, copy, move,
  shrink or delete. For a video, its format is at the bottom: length, codec, resolution, audio and
  subtitles.
- If the main page would show nothing but one mounted folder, potato opens that folder instead.
- **The arrow** left of the path goes up to the parent folder, from anywhere in the list.
- **Upload** and **New folder** appear in folders potato can write to. An upload waits in the work
  folder until it's complete, and is refused if there isn't enough room for it.
- **The weight button** at the top right turns sizes on and off for the whole app. They're off at
  first, because adding up folders on a big library takes a while and can wake sleeping disks. With
  sizes on, every file and folder shows its size, and you can sort by **Largest** once potato has
  counted the folders in the background.
- **The magnifier button** next to it turns on **detect mode**: a slow look through the folders, at the
  lowest priority, for things that need fixing. Pick what to look for in Options, under Detect (all
  off at first): subtitles that no video in their folder is named like (so Plex won't pair them),
  partial downloads (names ending in `.part`), episodes in the wrong season (`S03E05` in a
  folder called `Season 2`; names without such a number are left alone), and videos without subtitles
  (more on that one below). Items with a problem turn yellow, and their sheet
  says what's wrong; a folder with a problem somewhere inside turns lighter yellow, so you can
  follow it down. The folder on screen is looked at first. Items in the trash count as already
  gone. Detect mode only reads, never changes anything, but it does read every folder, which can
  wake sleeping disks.

  **Mark as checked** in an item's sheet is for something that's fine as it is: it's no longer yellow for
  that problem, though a different one still shows. In a yellow folder's sheet it does the same for
  everything inside. The same sheet can undo it. It follows the item when potato renames, moves, shrinks or
  restores it, and is forgotten once the item is deleted.

  **Videos without subtitles** is the one check that needs more than names. A video with a subtitle file
  named like it is fine; potato opens the others, one at a time, to look for subtitles inside. Any
  language counts. Forced subtitles don't, and ones that are part of the picture can't be seen. The first
  look takes a few hours on a big library and keeps the disks awake; the other checks don't wait for it.
  After that only new and changed videos are opened, and it carries on where it stopped after a restart.

  You can add your own checks there too, with name patterns (`*` for anything, `?` for one
  character, commas between several): files named like `*.nfo`, folders named like `Sample`,
  folders with a video but no file named like `poster.*`, or folders with a video not named like
  `* (????)` (no year at the end).
- **Filters** shows hidden files, and with detect mode on can show only the things to fix.
- **Log** shows everything potato did: deletes, shrinks, copies, sign-ins and errors.

## How potato keeps your files safe

- The web page never deletes, moves or overwrites anything itself. It only records what you asked
  for. A separate background process does the work after checking that each file is still the
  one you picked (same size and date). The image build fails if code that deletes or moves files
  turns up anywhere else.
- Deleted items wait in a hidden folder called `.potato-trash` at the top of the volume they're on, so moving
  them there is instant and media servers no longer see them. It goes away when it's empty. If an item can't be
  moved there, it waits where it is, hidden in potato only (a shrunk video's original as `name.old`).
- Restoring never overwrites: if the name was taken meanwhile, the restored item gets a number.
- potato only deletes what's on its trash list. Anything else it put in its trash folder itself goes back
  where it came from after a restart.
- **Files you or another program put in `.potato-trash`** join the trash list once they haven't changed for a
  minute, so a copy can finish. From then on they're like anything else there: you can restore them, and they're
  deleted for good after the usual delay. potato can't know where a loose file was, so restoring puts it at the
  top of its volume. A program can say where by making what potato makes: a folder for the item, and
  next to it a file with the same name plus `.json`, holding `{"from": "Folder/Video.mkv", "by": "its name"}`.
  Hidden files and another potato's items are left alone.
- A shrunk video replaces the original only if it has a video track, the same length, and is
  smaller by the minimum saving, and only if the original hasn't changed in the meantime.
- If potato restarts in the middle of a job, it cleans up the work folder and starts that video
  over.
- A folder with another mounted volume inside can't be deleted or moved, so nothing reaches into
  that volume by accident.

## Security

- There's one password, and anyone who has it can change everything in the folders you map. Map only
  the folders potato needs.
- potato uses plain HTTP. Don't open its port to the internet: from outside, use a VPN, or a reverse
  proxy with HTTPS that passes on the `Host` or `X-Forwarded-Host` header. Behind a proxy, potato
  sees every visitor as one address, so ten wrong passwords stop all new sign-ins for 15 minutes.
- Over plain HTTP, the password and the sign-in cookie travel unencrypted, so use it only on your
  home network. When a page comes over HTTPS (or through a proxy that sends
  `X-Forwarded-Proto: https`), the cookie is marked Secure and the browser never sends it over
  plain HTTP again. Set the proxy to send plain HTTP visitors to HTTPS too.
- Signing out ends that device's sign-in for good. Changing the password signs every device out.

## Development

Changes reach `main` through pull requests. GitHub Actions builds the image and runs the tests
inside it for every branch and pull request (from forks too), and `main` only takes a pull request
whose **Build and test** check passed. Only `main` publishes the image, as
`ghcr.io/stlxiii/potato:latest`. To try local
changes, build the image with `docker build -t potato .` and run `potato` instead of the
published name.

- `app.py` is the web app (Flask, served by gunicorn). `worker.py` is the background process, the
  only code that deletes, moves or overwrites files. `detect.py` is detect mode's scanner, a third
  process at the lowest priority that only reads. `run.py` starts all three, switches to
  PUID:PGID, and copies their output to the Log page.
  `check_delete_isolation.py` runs during the build and fails it if code that deletes, moves or
  overwrites files appears anywhere but `worker.py` (subfolders included; `tests/` and virtual
  environments are skipped).
- `volumes.py` knows which folders are mounted, `texts.py` reads text files and changes their lines, `merging.py` what a copy or move would replace, `media.py` builds the ffmpeg commands, `presets.py` holds the presets, `hardware.py` finds
  graphics chips, `settings.py` holds the options, and `db.py` holds the SQLite database.
- `requirements.txt` pins the exact Python packages: raise the versions there to update them.
- `dev/run-dev.sh` runs a test copy, `potato-dev`, on port 8384 with no password
  (`POTATO_DEV=1`, which must never be set on a real install). `dev/mock-media.sh` fills a test
  folder with tiny real videos, pictures and subtitles (`reset` starts it over). Both read your
  folders from `dev/dev.env`: copy `dev/dev.env.example` to `dev/dev.env` and set them there.
  git ignores `dev.env`, so your paths stay on your machine. The test copy's image, `potato:dev`, is
  the normal one plus pytest and Playwright with headless Chromium and WebKit (the Dockerfile's
  `EXTRAS=dev`, pinned in `dev/requirements-pages.txt`), to run the tests and check pages inside it; the
  published image leaves them out.
- `tests/` holds the tests (pytest). They use temporary folders and tiny videos made with ffmpeg,
  never your media. See "Running the tests" below.
- `unraid/potato.xml` is the template for Unraid's Apps tab, `unraid/icon.svg` the icon (`icon.png`
  is made from it, 512 × 512), and `ca_profile.xml` the page about this repository in Apps.
- `screenshots/` holds the pictures for this page and for Apps, made with invented files.

### Running the tests

You need Python 3.13 or later and ffmpeg (with x265) on your PATH. From the repository folder:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
```

The tests cover the code that replaces and deletes files: shrinking, the swap with the original,
recovering after a restart, the trash, renaming, and `check_delete_isolation.py`. Also the lean
skip, showing text files, and naming subtitles like another file. The first tests came
from [klppl/potatoes](https://github.com/klppl/potatoes), a fork of potato.

## License

Potato is free to use, change and share under the [MIT License](LICENSE). The Docker image also
contains other software, such as ffmpeg, with licenses of its own.
