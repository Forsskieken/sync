# Live subtitlesync

Subtitles that run ahead or behind, fixed while the film is playing. You watch,
you hear the line, you nudge — and the page writes the corrected file back.

![Following an episode on the TV, one second early and being pulled back](docs/screenshot.png)

**It works next to a player, not instead of one.** The film runs on the TV
through Jellyfin, or you open the audio track in the browser. This page follows
along, shows the subtitle line that belongs to the moment you are hearing, and
lets you shift it until word and sound meet. There is no automatic detection:
**you tune by ear**, which is why the current line is shown large and why the
buttons go down to a tenth of a second.

## What it does

- **Two sources.** Follow the Jellyfin session on the TV, or open the audio
  locally and scrub through it.
- **Nudge.** ±1 s, ±½ s, ±0.1 s, from the current cue onward or over the whole
  file. Arrow keys work: ←/→ 0.1 s, ↑/↓ 1 s.
- **Save** — the result goes to its own file, `X.SYNCED.<lang>.srt`; the
  original is never written. Saving never disturbs what is being watched. See
  *SYNC and SYNCED* below.
- **TV Sync** makes the player that is playing load the saved subtitle again,
  only when you tap it. See *Live reload* below.
- **Framerate conversion.** A 25 fps subtitle against a 23.976 fps film drifts
  further apart the longer it runs; converting rescales the whole file at once.
- **Audio on request**, not by default: a *Geluid uitpakken* button loads the
  track when you want to listen in the browser. Most of the time the sound is
  already coming from the TV, so extracting it on every file opened would be
  work for nothing. Audio Chrome cannot play is re-encoded to AAC with a
  progress bar; anything already playable is copied straight through.
- **Align on the speech.** One tap puts an English subtitle on the spoken words,
  cue by cue, with a small reading margin. You see before and after, take it
  over, nudge what is left and save. See *Aligning on the speech*.
- **Nudge subtitles embedded in an MKV**, not just loose `.srt` files: pick a
  track, fix the timing, save, and **Inbedden** puts the result into the
  container. That is the one button that stops the playback of that file.
- **Translate.** One tap makes a Dutch or English subtitle from a subtitle file,
  a track in the video or the spoken words, on your own machine. See
  *Translating a subtitle*.
- **Convert to MKV.** A video with a loose `.srt` next to it becomes one MKV
  with the subtitle built in, without re-encoding, so the collection ends up
  in one shape.

## Install

Runs as an ordinary user, not as root — the service may overwrite subtitle
files. **`jan` and `family` below are an example**: use whatever account you
have and whatever group owns the media share. Needs `ffmpeg` for `ffprobe` and
the AAC conversion.

**Why a group.** The films and subtitles all belong to one group — `family`,
gid 1005 say — and only its members may write there. So the account does not
own the files; it joins that group. Inside a container the *number* is what
counts: gid 1005 there must be gid 1005 on the host, or the share reads as
nobody and saving fails. That makes the account uid 1001, gid 1005.

**As root, once:**

```bash
apt update && apt install -y git python3-venv ffmpeg mkvtoolnix

# The group first, with the gid the share already uses.
getent group family || groupadd -g 1005 family

# Then the account. Second line instead of the first if it already exists.
id jan || useradd -u 1001 -g family -m -s /bin/bash jan
usermod -aG family jan

id jan                       # check: uid=1001 gid=1005(family)
install -d -o jan -g family /opt/subtitle-sync
```

`mkvtoolnix` here is the CLI package (`mkvmerge`, `mkvextract`); the GUI
package (`mkvtoolnix-gui`) is not needed and drags in a desktop toolkit.
Version 68 or newer has the current flag names (`--default-track-flag`
instead of `--default-track`); below 50 the MKV features are refused
outright. Check what you got with `mkvmerge --version`.

**A locale quirk, not a bug to fix.** mkvtoolnix aborts on a locale it
doesn't recognize (`std::runtime_error … locale::facet::_S_create_c_locale`),
which happens on a bare `LANG=C` — exactly what a systemd unit's environment
tends to be. The code already sets `LC_ALL=C.UTF-8` on every `mkvmerge`/
`mkvextract` call for that reason; nothing needs to be done for it here, it
is just worth knowing so nobody "fixes" it by removing that.

`groupadd -g` and `useradd -u` are where the numbers come from. Pick the gid
that the media share already uses — `ls -n` on it shows the number — rather
than letting the system choose one.

**As that user:**

### Getting the files there

Two ways. The directory must be empty either way.

Do this as the service account, not as root — files cloned by root are owned by
root and the service cannot build its virtualenv. Cloned as root anyway?
`chown -R jan:family /opt/subtitle-sync` puts it right.

**A — clone, if the machine has a key GitHub knows.** Check with
`ssh -T git@github.com`; it should answer with the repository name. It has none?
Make one and register it as a **read-only deploy key** on this repository
(Settings → Deploy keys), which is scoped to this repo alone:

```bash
ssh-keygen -t ed25519 -C "$(hostname) subtitle-sync" -f ~/.ssh/id_ed25519 -N ""
cat ~/.ssh/id_ed25519.pub        # paste this into the deploy key
```

**B — copy from a machine that already has the files.** No key needed on the
target. Run this on the machine that has the checkout:

```bash
rsync -a --exclude .venv --exclude .git \
      /path/to/subtitle-sync/ jan@<host>:/opt/subtitle-sync/
```

`--exclude .venv` matters: a virtualenv carries absolute paths in
`pyvenv.cfg` and in every shebang under `bin/`, so a copied one does not run.
Build it on the target instead, as the next step does.

**As that user:**

```bash
su - jan
cd /opt/subtitle-sync
# Mind the trailing dot: without it git makes a sync/ subdirectory and every
# step below then fails on a file that is one level down.
git clone git@github.com:Forsskieken/sync.git .    # route A only

python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp subtitle-sync.env.example subtitle-sync.env && chmod 600 subtitle-sync.env
nano subtitle-sync.env             # Jellyfin URL and API key
exit
```

**As root again, to start it:**

```bash
cd /opt/subtitle-sync
cp subtitle-sync.service.example       /etc/systemd/system/subtitle-sync.service
cp deploy/subtitle-align-failed@.service.example /etc/systemd/system/subtitle-align-failed@.service   # message when it gives up; adjust it too
cp subtitle-sync-clean.service.example /etc/systemd/system/subtitle-sync-clean.service
cp subtitle-sync-clean.timer.example   /etc/systemd/system/subtitle-sync-clean.timer
nano /etc/systemd/system/subtitle-sync.service    # User, Group, ReadWritePaths
systemctl daemon-reload
systemctl enable --now subtitle-sync subtitle-sync-clean.timer
systemctl status subtitle-sync --no-pager
journalctl -u subtitle-sync -f
```

The timer empties the audio cache nightly; the service rebuilds what it needs.
Keep `CACHE_DIR` out of `/tmp`: `PrivateTmp=yes` gives the service a `/tmp` of
its own, so a cleaner running outside it would empty the wrong directory and the
real cache would grow unseen. `CacheDirectory=subtitle-sync` puts it in
`/var/cache/subtitle-sync` instead, owned by the service account.

`ReadWritePaths=` in the unit must list the same directories as `ALLOWED_ROOTS`
in the env file. Everything else is read-only, so a mismatch shows up as
"Read-only file system" when saving.

Then open `http://127.0.0.1:8099/`. It listens on the loopback only, so reach it
over an SSH tunnel: `ssh -L 8099:127.0.0.1:8099 jan@<host>`.

### Upgrading from an earlier version

Stop the service, copy the new files over the old ones (as under *Getting the
files there*), and start it again.

One thing to do by hand, only if you used a version from before the track names
carried `sync`: a track that it replaced looks like an untouched original,
although its times are yours. Give it an own name, then the kept
`.mkvtrack.orig` next to it counts as the original again. As the service
account, with the path of that video and the name the track has now (`Engels`
and `eng` here).

Do it while the service is stopped, before the first Save of that episode, and
while nobody is playing the video. `mkvpropedit` writes straight into the MKV,
past the service's check for playback. And whoever saves first gets the old,
already shifted track kept as the "original".

```bash
f='/path/to/Show S02E01.mkv'
python3 - "$f" <<'EOF'
import json, subprocess, sys
video = sys.argv[1]
found = json.loads(subprocess.check_output(["mkvmerge", "-J", video]))["tracks"]
found = [t for t in found if t["type"] == "subtitles" and t["properties"].get("track_name") == "Engels"
         and t["properties"].get("language") == "eng"]
if len(found) != 1:
    sys.exit(f"expected exactly one such track, found {len(found)}; nothing changed")
subprocess.run(["mkvpropedit", video, "--edit", f"track:={found[0]['properties']['uid']}",
                "--set", "name=Engels SYNCED"], check=True)
EOF
```

It changes only the name, and only when exactly one track has that name and
language. On a locale error, prefix the command with `LC_ALL=C.UTF-8`.

### Behind a reverse proxy (https)

To reach it by name over https, put nginx in front and keep the app on the
loopback. Start uvicorn with `--proxy-headers --forwarded-allow-ips 127.0.0.1`
so client addresses in the log are the real ones, not the proxy's. The page
sends only small JSON (a few MB at most; audio for the GPU worker goes straight
to the worker, not through the proxy), so a `client_max_body_size` of 8m will do.
Raise `proxy_read_timeout` well above the 60 s default and turn
`proxy_buffering` off, because audio is streamed in byte ranges. No websocket
headers are needed. A wildcard certificate (DNS-01) keeps the host name out of
public certificate logs.

The user needs read and write access to everything under `ALLOWED_ROOTS`.

## SYNC and SYNCED

Next to a video `X.mkv` the tool keeps two files of its own per language (and per
forced / hearing-impaired flag):

| File | What it is |
|---|---|
| `X.SYNC.en.srt.bak` | A copy of the original, made when work starts: when an embedded track is extracted, or at the first change to a loose `.srt`. Never written again |
| `X.SYNCED.en.srt` | What **Save** writes. There is one per language; a later save overwrites it |

Jellyfin lists external subtitles by their extension, so a file with `.bak`
behind its name stays out of the player's list while the tool treats it as the
same file:

- `SYNC` is written under that name from the start. One from before, without
  `.bak`, stays the `SYNC` as it is and is renamed at the next checked embedding.
- `SYNCED` is visible after **Save**, so that you can watch it before embedding.
  Once **Inbedden** has put it in the video and Jellyfin served the new track
  with the saved times, it is renamed to `X.SYNCED.en.srt.bak`, and Jellyfin is
  told to look again. The page still lists it, as *SYNCED — in de MKV*; saving
  from it writes a new visible `SYNCED`. With both there, the visible one counts.
- When the embedding fails, is cancelled or could not be checked, or the file
  changed meanwhile, nothing is renamed. A rename that fails is only logged: the
  embedding stands. Nor is it retried when the service restarts right between the embedding and the rename: the files then stay visible.

The tool notes (in its state directory) which video each `SYNC` and `SYNCED`
belongs to; its own muxes do not change that. After a new release under the same
name the page says that the file belongs to a previous version, does not open it
by itself, and asks for a second tap before saving from it. About files from
before this was noted it makes no claim: an embedded one then reads *niet zeker
of het in de MKV zit*.

A third file, `X.AUTO.en.srt`, is made from the audio on request, and hidden the
same way once `SYNCED` was saved from it; see
[A subtitle from the audio](#a-subtitle-from-the-audio).

Only these exact names count: a downloaded `X.en.sync.srt` is an ordinary subtitle.
The text of an existing `SYNC` is never changed, so after a new release under the same file
name it still holds the text of the old one (delete it to get a new copy).

`SYNC` is only made from an original, never from text that was already changed. When
there is none (or it cannot be read) Save still writes `SYNCED` and says that no
`SYNC` was made.

Times that a shift pushes before 0:00 are set to 0:00; a line that would end before
it keeps its duration at the start. Saving accepts up to 30000 cues of 4000
characters; aligning on the speech up to 5000 cues.

Changes that were not saved are kept per file (ten files, seven days); the page
says so when one is dropped.

The original (a loose `.srt`, a `.srt.orig` left by earlier versions, or the track
in the MKV) is not written by any of this. Nothing is saved without a tap on
Save: changes that were not saved stay in the browser, and the page offers to
bring them back.

## Embedded subtitles

- The track picker lists embedded tracks alongside loose `.srt` files. Pick
  one, load it and nudge it like any other.
- A SubRip track (`S_TEXT/UTF8`) edits directly. ASS/SSA/WebVTT tracks can be
  edited too, but only by replacing them with SubRip: styling and positioning
  are lost. For ASS/SSA the page asks three taps first. PGS and VobSub (picture
  subtitles) are shown but not editable, since there is no OCR; they pass
  through untouched.

### Saving and embedding are two steps

**Opslaan** writes `SYNCED` (and `SYNC` once), stops every player of **this file**
and has Jellyfin re-read the item. A player keeps the times it loaded at the start,
so it has to start again anyway; the TV and the page say so. A save that is refused
stops nothing, and a player that does not stop does not undo the save. Nothing is
put in the video.

**Inbedden** puts the saved `SYNCED` into the video. It can be tapped when there
is a `SYNCED` for the open subtitle and nothing is unsaved; otherwise the line
under the buttons says why not. A video that is **no MKV (MP4, AVI, ...) becomes
one**, see below.

1. The request goes into the embedding queue, marked *now* (no grace time).
2. Every Jellyfin session that plays **this file** gets a Stop. Sessions playing
   something else are not touched. The server repeats the Stop, up to 40 s, until Jellyfin no
   longer reports them, and the queue waits a few seconds more before it muxes.
3. A client that accepts `DisplayMessage` is told on screen what happens, which
   track to pick, and later that it is ready (or that the episode is unchanged).
4. When a player does not stop, nothing is muxed: the page says to stop it by
   hand, after which the work goes on by itself. When Jellyfin cannot be reached,
   it waits too.

Only a tap on Opslaan or Inbedden ever stops a player: the queue itself never does,
not after a restart and not on a retry. The page shows the progress under the buttons; the
message that it is ready goes away by itself, a failure stays until *OK*.

Embedding rules:

- The SYNCED track **takes the place of the track of its language** (and
  forced / SDH flag); with no such track it is added. It is named after the track
  it replaces, with `SYNCED` behind it.
- Before a track that this tool did not write is replaced, it is kept next to the
  video as `X.<lang>[.forced][.sdh].mkvtrack.orig`. **Do not delete that file**:
  after the replacement it is the only copy of the original track. Media players
  ignore it. A new release under the same name gets `...<flags>.2.mkvtrack.orig`
  and so on. Usually the highest number belongs to the release that is there
  now; when a track was added to a release that had none, its original is the
  loose `.srt` it came from.
- A track whose name already ends in `sync` or `SYNCED` may be an original (the
  convert button names its tracks that way). When there is no other copy to
  start from, it is kept as `...<flags>.unsure.mkvtrack.orig` before it is
  replaced, and the page says that it is not certain to be the original.
- **A video that is no MKV** is converted: same name, `.mkv`, picture and sound
  copied as they are, subtitle tracks of its own kept, `SYNCED` added. The checks
  are those of every mux; only then the old file is removed. It is refused when an
  `.mkv` of that name is there already. To Jellyfin it is a new file: it has
  to look at the folder again right away (not for a folder with a whole library in
  it: that takes it a minute), and the queue waits up to 2.5 minutes for it. The page goes on with the new file.
- With two tracks of one language of which this tool wrote one, that one is replaced.
- Replacing an ASS/SSA track always asks for confirmation: its styling is lost.
- **An MKV that a Jellyfin session is playing is never replaced.** The same check
  runs inside the mux, before it starts and again just before the file is
  swapped. Somebody who starts watching again meanwhile is left alone: the item
  goes back to waiting until the file has been free for `PENDING_GRACE_S`
  (items from before the button existed wait that way too).
- After an embedding that was checked, the loose `SYNC` and `SYNCED` are hidden
  from Jellyfin (see *SYNC and SYNCED*). **TV Sync** on a hidden file only says
  to pick the embedded track on the player.
- *Niet inbedden* cancels an item that is still waiting. A failure and an item
  that waits longer than `PENDING_STUCK_H` hours give one message each on
  `HA_WEBHOOK_URL`; success gives none.
- When the folder of the video is missing or empty (share not mounted) the item
  waits without using up an attempt; after `PENDING_STUCK_H` hours there is one
  message. When the state directory cannot be written nothing is embedded, one
  message goes out and the queue tries again with pauses of up to 15 minutes.
- The queue lives in the service's state directory (`pending/`, mode 700) and
  survives restarts.
- Safety order of every mux: write into a hidden `.<name>.syncpart` chunk **in
  the same directory** as the original, check it (track counts, duration, cue
  count and text), only then swap it in atomically. Any failed check leaves the
  original untouched.
- **Left-overs.** `.<name>.syncpart` and `.<name>.syncold` older than six hours are
  removed, but never while the video they belong to is missing: then they may be
  the only copy. A readable `.syncold` with its `.syncpart` next to it (the swap
  never happened) is put back under the name of the video, never over a file
  that is there (when the service starts or next works in that folder), and you
  get a message.
  If both renames of the fallback swap fail, you get an urgent message naming the
  files; nothing is retried by itself.

## Converting to MKV

- The button for the file you have open (`Naar MKV omzetten` for a loose
  `.srt` next to a non-MKV video, `Ondertitel inbouwen` when it's already an
  MKV) does one file, in two confirming taps, with the same safety order as
  above.
- `convert.py` does the rest of the collection from the command line: `scan`
  only reports; `run` without `--apply` is a dry run too and writes nothing.
  Only `run --apply` touches files. See `convert.py --help`.
- The bulk run leaves `SYNC` and `SYNCED` files alone, and skips a video that is
  being played (or when that cannot be told). The button on the page refuses a
  video that is being played.
- `convert.py` needs the **same** `ALLOWED_ROOTS` and `CACHE_DIR` as the
  running service — its lock file must point at the same place, or two
  rewrites of the same file could run at once. Source the service's env file
  before running it: `set -a; . ./subtitle-sync.env; set +a`. The JSON values
  in that file must be wrapped in single quotes for this to work — a shell
  strips bare double quotes and leaves invalid JSON, where systemd would not.
  The example file shows the form.
- The loose `.srt` is kept next to the video after embedding, unless
  `--drop-srt` is given.

## Aligning on the speech

**Aligning on the speech** (*Spraak sync*) finds, per cue, when the words
are actually said and moves the cue there: it starts a little before the first
word (150 ms), ends a little after the last (400 ms), stays up long enough to read
(17 characters a second, at least 1 s, at most 7 s unless the speech is longer)
and keeps 80 ms between cues. Where two speakers follow each other within 700 ms
the second cue gets a wider lead (250 ms) and the first stays up until just
before it, so nothing flickers. Cues that are not speech — an advert for the
subtitle site, song lyrics, `[door slams]` — stay exactly where they are. A cue the
model is unsure about follows its neighbours instead: it moves by the shift of the
good cues around it (a straight line between them, so a frame-rate drift carries on
through the gap; across a jump, the nearer side). Likewise an "ok" result that
disagrees with the good cues on both sides (more than 1 s for a one- or two-word
cue, 1.5 s for a longer one) is not trusted and treated the same way. So is a result
that would put a cue more than 0.5 s before one that precedes it in the original,
unless the cues around it moved just like it (scenes that really are in another
order); its estimate is kept between those two neighbours. The list marks
these cues as *geschat* (estimated). Only when there is no good cue within two
minutes does an unsure cue stay where it is.

You decide at every step. The result is a before/after list (old time, new time,
shift, status; tap a row to hear that stretch). **Overnemen** puts the new times
in the page as one step (**Herstel** takes back everything not yet saved); nothing is written until you
press **Opslaan**, which saves like always. English only, and it works on the
episode that is open, never on a folder. The subtitle may be off by up to 25 s
(the search window, adjustable); a larger offset is nudged by hand first.

**Jumps and frame rates.** When the subtitle suddenly sits minutes off from some
point on (a commercial block of another length), the aligner searches the audio
up to 5 minutes around where it expects the speech (menu: *Sprong zoeken tot*, 0
switches it off), accepts a hit only when the next cues confirm it, and reports
the jump. When the offset instead grows evenly over the episode, it proposes the
frame-rate conversion (e.g. 25 -> 23.976) as one button that converts and aligns
again; it never converts by itself. A search costs seconds on the GPU but minutes on
the CPU worker, so the CPU does at most 3 searches per run (the GPU 8), each limited to about 40
model calls (about 3 minutes, so near ten minutes in the worst case, even at the 10 minute search distance).

**It starts from the original.** The page sends no cues: the server reads the subtitle
from disk, and takes the original, not what is on screen now. The original is
`<name>.srt.orig` when it exists (the backup that saving makes), else the srt itself,
else the embedded track. Unsaved edits are not part of it (the page says so before it
starts). Before the first track of an MKV is replaced, the original track is kept next
to the video as `<video>.<lang>[.forced][.sdh].mkvtrack.orig`, once; the player's subtitle
lists ignore `.orig` files.

**Embedding.** *Inbedden* puts the saved srt into the MKV as a track (replacing the track
with the same language and flags, otherwise adding one), through the same checked, atomic
mux as everywhere else; the srt stays. An AVI or MP4 becomes an MKV on the way.

**Two methods.** *Per cue* (the default) searches a window around each cue. *Whole
episode* (`method: "global"`) writes the whole episode out once with faster-whisper
(`large-v3-turbo` on the GPU, `small.en` on the CPU), refines the word times with
wav2vec2 forced alignment (torchaudio MMS_FA), and lays the subtitle against that
transcript with a plain sequence match (`align_global.py`, `difflib`). The answer per
cue has the same shape as the per-cue route, so the rules, jump and frame-rate
detection and the page are shared. The transcript stays in the worker's cache (mode
600, pruned with the audio); only the answers per cue leave the machine. If the match
covers under 20 % of the cues the worker warns that the subtitle probably does not
belong to this audio. Choose in the menu (*Uitlijnen*, or `?alignmethod=global`) or
set the server default with `ALIGN_METHOD`.

### Two workers, one protocol

`align_worker.py` is the same program in two places and speaks the same HTTP in
both. It computes with Cohere Transcribe 2 Nano (route B; pinned versions and a
`SHA256SUMS` of the weights, checked when the worker starts — a mismatch answers
`503` and the page falls back, loudly).

| | Where | How it runs |
|---|---|---|
| **GPU worker** | a machine with an NVIDIA card (an episode in about half a minute) | user unit `subtitle-align.service`, TCP on **one LAN address** behind a token |
| **CPU worker** | the machine that runs the web service (about real time, so the next minutes are ready within about as many minutes) | system unit on a Unix socket, started by systemd on the first request, stops after 10 minutes idle |

The web service tries the GPU worker first (`GET /healthz`, 1 s time-out). If it
is off, busy (`409`), refuses the token (`401`), has no model (`503`) or drops out
halfway, the rest goes to the CPU worker, once, without a loop; the page says
where it computed and why. The audio travels as 16 kHz mono FLAC (the centre
channel of a 5.1 track, where the dialogue is) and is kept in the worker's cache
under its sha256, so a retry does not send it twice.

**The GPU is shared.** The card also serves other programs, arbitrated by a small
daemon (ga-gate). Before computing, the worker claims the card (`POST /claim` on
ga-gate's Unix socket, holder `subtitle-sync`), renews the claim every 10 s,
gives up after 10 minutes and releases it afterwards.
The worker process itself never imports torch: the computing runs in a child that
has fully stopped before the release, because a CUDA context keeps memory on the
card for as long as its process lives and ga-gate treats such a process as a
stranger. A lost claim (`409` on a renewal) stops the child at once. The child
dies with the worker (`PR_SET_PDEATHSIG`), so a crash cannot leave a process
holding the card.

**Install.** The venvs and the model are made by `install-align.sh` (CPU worker:
`./install-align.sh`; GPU worker: `./install-align.sh --gpu`; nothing is ever run
as root). The models are the Cohere weights plus, for the whole-episode route,
faster-whisper `small.en` (CPU) or `large-v3-turbo` (GPU) and the wav2vec2 MMS_FA
weights, all pinned by revision and checked against a `SHA256SUMS` when the worker
starts (a mismatch refuses only the whole-episode route, with an ERROR and a message to
Home Assistant). CTranslate2 wants CUDA 12 and torch on the GPU machine is CUDA 13, so
`--gpu` puts the CUDA 12 libraries in `$ALIGN_DIR/cuda12` and the transcription runs in
a child process of its own that sees only those. Units are in `deploy/*.example`:

```bash
# CPU worker, as root (replace the placeholders in the units first):
cp deploy/subtitle-sync-align.socket.example  /etc/systemd/system/subtitle-sync-align.socket
cp deploy/subtitle-sync-align.service.example /etc/systemd/system/subtitle-sync-align.service
cp deploy/subtitle-align-failed@.service.example /etc/systemd/system/subtitle-align-failed@.service
# The web service writes the "reported" flags too: StateDirectory=subtitle-sync in
# its unit (see subtitle-sync.service.example), same account in all three units.
systemctl daemon-reload && systemctl enable --now subtitle-sync-align.socket
ls -ld /run/subtitle-sync    # must be drwxr-xr-x: root owns it and the service user must pass through

# GPU worker, as the desktop user (needs lingering: loginctl enable-linger <user>):
mkdir -p ~/.config/systemd/user ~/.config/subtitle-align && chmod 700 ~/.config/subtitle-align
openssl rand -hex 32 > ~/.config/subtitle-align/token && chmod 600 ~/.config/subtitle-align/token
cp deploy/subtitle-align.service.example ~/.config/systemd/user/subtitle-align.service
cp deploy/subtitle-align-failed@.service.user.example ~/.config/systemd/user/subtitle-align-failed@.service
systemctl --user daemon-reload && systemctl --user enable --now subtitle-align
```

Nothing needs to be created by hand for the flags and caches: `StateDirectory=`
and `CacheDirectory=` make them (a path in `ReadWritePaths=` that does not exist
yet would stop the unit with `226/NAMESPACE`).

Put the same token on the web service's machine in a mode-600 file and name it
in `ALIGN_REMOTE_TOKEN_FILE`. Open one firewall path only: web service →
GPU worker, TCP 8092 (e.g. `ufw allow from <web service> to any port 8092 proto tcp`).
There is no TLS: the token crosses one internal hop. Browsers and VPN clients
talk to the page, never to the worker.

Look: `journalctl --user -u subtitle-align -f` (GPU) and
`journalctl -u subtitle-sync-align -f` (CPU). Logs have the job id, the place,
timings and the real-time factor, never subtitle text above DEBUG and never the
token. A worker that crashes three times in five minutes is switched off by
systemd, and `OnFailure=` sends **one** message through `HA_WEBHOOK_URL`
(`notify.py`), naming the machine and the command to start with; a good start
re-arms it. A switched-off GPU machine is normal and sends nothing.

### The menu

The ☰ button in the header opens the settings, all as − / + tiles (no typing; it
has to work on a wall display). They are kept in the browser (`localStorage`) and
a URL parameter wins over the kept value, e.g. `?lead=300&method=replay`.

| Setting | URL | Default | Range |
|---|---|---|---|
| Lead before the first word | `lead` | 150 ms | 0–1000 |
| Tail after the last word | `tail` | 400 ms | 0–2000 |
| Reading speed | `cps` | 17 chars/s | 10–30 |
| Maximum duration | `max` | 7000 ms | 2000–15000 |
| Gap between cues | `gap` | 80 ms | 0–500 |
| Fast switch: silence below which it counts | `fastgap` | 700 ms | 0–2000 |
| Fast switch: lead of the second cue | `fastlead` | 250 ms | 0–1000 |
| Search window | `window` | 25 s | 5–60 |
| Reload method (TV Sync) | `method` | auto | auto, toggle, replay, stop-resume |
| Alignment method | `alignmethod` | server default | window, global |

The server checks the ranges and answers `400` for anything else.

### Live reload

Saving never touches a player; **TV Sync** is the only thing that reloads one.
After saving, `SYNCED` is what is open, so that external subtitle is what gets
loaded, also when an embedded track was edited. On an Android TV client the button
asks for a second tap: starting again remotely closed the app there.

After every save, with or without a player, the page has Jellyfin re-read the item
and checks that `/Videos/{id}/{source}/Subtitles/{index}/Stream.srt` serves the saved
cue times (within 50 ms; ffmpeg's extraction from an MKV shifts a cue by a few ms). A replaced file is
otherwise noticed by Jellyfin only when its file watcher fires, measured at 60 s later, so the
refresh is repeated every 5 s for up to 75 s. If the old times are still served the page says
so, and TV Sync then leaves the player alone, since reloading it would fetch the old times again.

TV Sync has the player load the subtitle again, without you stopping anything. What a Jellyfin client does with a command from the server is
not documented and differs per client, so the server climbs a ladder and checks
`GET /Sessions` after each step: same item, the new subtitle index, and a position
that is at most 10 s ahead of where it should be. It may be further behind (the
10 s the server waits plus 5 s), since a player that was just started is often
still loading; calling that a failure stopped playback that was fine.

1. The item is refreshed and the subtitle is looked up again — by path for a
   loose `.srt`, by language/codec/order inside an MKV — because indexes can
   shift. The session is only touched if it still plays that item.
2. **toggle** — subtitle off, on with the new index, one second back. Only if the
   session lists `SetSubtitleStreamIndex`.
3. **replay** — `PlayNow` of the same item two seconds before the current
   position with the new index: a new play session, which fetches the file again
   for certain, at the cost of a 2–5 s interruption.
4. **stop-resume** — stop, wait until the session is gone, `PlayNow` again; if the
   client does not start by remote command the page says *Stopped at 23:41 —
   press Resume*.

`method=auto` starts at the method `PLAYER_RELOAD` names for the client (default
**replay**) and goes on down the ladder. A replaced MKV is a new file, so it never
uses toggle. Which method works for which client is measured, not assumed:
change a subtitle by +2 s, save, tap TV Sync, and see whether the new times show, per client,
per kind (`.srt`, MKV) and per method; then set `PLAYER_RELOAD`, e.g.
`'{"Android TV":"replay","Jellyfin Web":"toggle"}'` (the client names as Jellyfin
reports them). The server cannot see what a client really shows, only what it
reports.

## A subtitle from the audio

Some downloads only come with the "forced" subtitle: the few foreign-language
lines. **Maak ondertitel**, in the subtitle box, writes a full English one from
the spoken words. The button is there when the opened subtitle has fewer than one
cue a minute, or when nothing is opened and the video has no ordinary English
subtitle.

- The result is `X.AUTO.en.srt` next to the video, and Jellyfin is told to look
  again. It is a file of its own: an original, `SYNC` and `SYNCED` are not
  touched. It counts as the original only when there is no other one, or when the
  `SYNCED` in use was saved from it. **Save** works on it without any change, so
  that you can embed it; **Inbedden** asks for that save first.
- **After Save only `SYNCED` is left in Jellyfin.** `AUTO` is renamed to
  `X.AUTO.en.srt.bak`, as soon as nobody plays the video. The page still lists it,
  to start over from. Made again, it is visible until the next save.
- **The GPU worker does it, in a couple of minutes.** When that machine is off or
  busy the page says so and nothing is computed: there is no automatic fallback.
  **Op CPU** (a second tap confirms) computes on the machine of the web service,
  with a smaller model. That takes about 1.2 times the duration of the video, is
  less good, is refused above 2 hours 15 minutes, and holds the one job slot all
  that time (embedding and *Spraak sync* wait). **Stop** frees it.
- Speech is faster than reading, so the text is kept short: filler sounds ("uh", "um")
  and words said again at once ("I know, I know, I know") are left out, a long sentence
  is divided evenly, and a line that would only flash goes together with the next.
  Nothing is put in other words.
- **Making it again** (two taps) overwrites the `AUTO` file; an existing one is
  never overwritten otherwise.
- **Limits.** Only when the first audio track is English or has no language. The
  text is what a speech model heard: names and mumbled lines can be wrong. Spoken
  foreign languages are not translated, and the few forced lines are not merged
  in. A song or a loop of the same words is partly dropped, as are lines the model
  was very unsure of.
- A run that fails writes nothing and says why on the page and in the journal
  (`journalctl -u subtitle-sync -g autosub`). Only a failed or interrupted **CPU**
  run also sends a message through `HA_WEBHOOK_URL`; success sends none. Logs hold
  file names and counts, never subtitle text.

## Translating a subtitle

**Vertalen**, the box under the subtitle list, has a tile for Dutch and one for
English. The result is `X.AUTO.nl.srt` (or `.en.srt`) next to the video. It is
machine translation by [Opus-MT](https://huggingface.co/Helsinki-NLP): quick and
light, and in our own measurement about 8 in 100 lines had the meaning wrong.
Good enough to follow a film, not to replace a human subtitle.

- **From what.** The page takes the best source itself: written text before the
  audio; English first, then the spoken language; `SYNCED` before the original,
  an ordinary file before one for the hard of hearing. **Uit:** picks another.
  Never used: forced subtitles, picture subtitles (PGS, VobSub), a file of an
  earlier release of the video, and anything that is a translation itself.
- **Source languages.** English, German, Swedish, Norwegian, Spanish and Finnish
  go straight to Dutch; Danish and French go by way of English. To English:
  Swedish, Norwegian, Danish, German, French, Spanish and Finnish.
- **The times are those of the source.** If they are off, put the source right
  first (*Spraak sync* or by hand, then *Opslaan*) and translate again.
- **Sentence by sentence, without context.** A sentence that runs over several
  cues is translated as one and cut up again.
- **Names** stay as they are: the role names Jellyfin lists for the video, and
  words written with a capital in the middle of a sentence.
- **Sounds** like `[door slams]` and speaker labels are left out; the menu has a
  tile to keep them (`?sounds=keep`).
- **Checks.** A missing or empty line, or text that is not in the asked language,
  means no file. Lines that look doubtful are listed with their times; more than
  5 in 100 of them means no file either. A half file is never written.
- **What it never does.** It does not overwrite a subtitle somebody else made,
  and *Inbedden* will not put a translation into a video that already holds a
  subtitle of that language from someone else.
- **From the audio** needs the GPU worker: it writes out the speech in that
  language, and the machine of the web service translates it.
- **Stop**, a restart or a failure keeps the lines that were done until the next
  nightly cleaning of the cache; tapping again only does the rest.

Translating runs on the CPU of the web service's machine, in the CPU worker, at
low priority and on at most 4 threads (about a minute for 600 lines on a 2012
Xeon). No GPU, no cloud service, and no subtitle text in any log.

**Install the models.** They are not in git (1.6 GB). Convert each
`Helsinki-NLP/opus-mt-*` model once with `ct2-transformers-converter
--quantization int8` into one folder per model (`opus-en-nl`, ...), with
`source.spm` and `target.spm` copied along. Which folder translates which pair of
languages is the table in `translate_models.py` (with, for a model that knows
several target languages, the token such as `>>nld<<`);
`translate-models.sha256` lists the folders and files expected. To take another
model, change those two, under a new folder name. Then, on the machine of the web service, as the user
that owns the install:

```bash
TRANSLATE_SRC=/path/to/converted ./install-align.sh --translate
```

Models you converted yourself have other checksums than the ones listed: write
your own list (`cd /path/to/converted && sha256sum ./*/* > ../mine.sha256`) and
pass it as `TRANSLATE_SUMS`. Restart the worker and the web service afterwards.
A model that no longer matches its checksum switches translating off and sends
one message through `HA_WEBHOOK_URL`. The Opus-MT models are by the University
of Helsinki, CC-BY 4.0.

## Subtitle language

- The language comes from the filename suffix: `film.nl.srt`, `film.eng.srt`,
  `film.Dutch.srt`.
- `dut` and `nld` are the same language to this tool. mkvmerge fills its own
  IETF language field, so a track this tool writes reads back correctly even
  though the older three-letter field comes back as the B-code (`dut`).
- `.forced`, `.sdh`, `.hi` and `.cc` are markers, not languages — so `.hi`
  means hearing impaired, not Hindi. Write `.hin` if you mean Hindi.
- A file whose language can't be determined is asked about in the browser
  (tap a tile) and skipped in a bulk run, unless `--lang <code>` is given.

Chunks left behind by a crash — `.<name>.syncpart` or `.<name>.syncold` — are
safe to delete by hand; the original video is never touched until a chunk has
passed every check.

## Configuration

All of it comes from `subtitle-sync.env`, which is mode 600 and never committed.

| Variable | Meaning |
|---|---|
| `JELLYFIN_URL` | Base URL of the Jellyfin server |
| `JELLYFIN_API_KEY` | Jellyfin API key. The only secret |
| `PATH_MAP` | JSON: how Jellyfin's paths map onto this machine's |
| `ALLOWED_ROOTS` | JSON list. Browsing and saving happen only inside these |
| `CACHE_DIR` | Where converted audio and extracted embedded subtitles are kept. `CacheDirectory=` in the unit creates it |
| `LOG_LEVEL` | `DEBUG`, `INFO` (default), `WARNING`, `ERROR`, `CRITICAL`. `DEBUG` also tells you why a `.srt` next to a video was left out of the list |
| `SUB_LANG_BUTTONS` | JSON list, which language tiles the page offers first when embedding or replacing a subtitle track. A display preference — it never labels anything by itself. Default `["nld","eng"]` |
| `HA_WEBHOOK_URL` | Optional. `convert.py run --apply` posts its summary line here when set, and the web service and the workers post one message per fault (refused token, worker switched off, embedding failed or waiting too long); unset means no notification and no error |
| `PENDING_GRACE_S` | How long a video must be free after playback before the queue muxes a waiting item (default 120). Not for one just asked for with *Inbedden* |
| `PENDING_CHECK_S` | How often the queue looks while something waits (default 30) |
| `PENDING_STUCK_H` | After this many hours of waiting, one message (default 24) |
| `ALIGN_METHOD` | `window` (default) or `global`: what the page uses when the menu has no choice |
| `ALIGN_REMOTE_URL` | Optional. `http://<gpu machine>:8092`; unset means all alignment runs on the CPU worker |
| `ALIGN_REMOTE_TOKEN_FILE` | Path of the file with the GPU worker's token (mode 600; a file readable by others is refused). Read for every job, so a new token needs no restart |
| `ALIGN_REMOTE_LABEL`, `ALIGN_LOCAL_LABEL` | Optional names shown on the page and in messages for the GPU machine and for this machine (defaults `GPU machine`, `this machine`). Set `ALIGN_LOCAL_LABEL` in the env file of each machine that sends fault messages |
| `NOTIFY_STATE_DIR` | Optional. Where the "reported" flags live when systemd's `StateDirectory=` is not set (a run by hand). A directory that cannot be written is logged and the flags are kept in memory instead; the job is never failed over it |
| `ALIGN_LOCAL_SOCKET` | The CPU worker's Unix socket, default `/run/subtitle-sync/align.sock` |
| `PLAYER_RELOAD` | JSON, per Jellyfin client name the method live reload starts with: `toggle`, `replay` or `stop-resume`. Default `replay`; an unknown value is ignored with a warning |

## Security

- **No login.** The unit binds to `127.0.0.1` for that reason — the service may
  overwrite subtitle files anywhere under `ALLOWED_ROOTS`. Reach it over an SSH
  tunnel, or put a proxy with a password in front.
- **Opening it to the network** is a second `ExecStart` line in the unit, ready
  to swap in. On a home network among people you trust that is a fair trade; on
  anything else it means everyone who can reach the port can rewrite your
  subtitle files — and, since the MKV conversion arrived, rewrite and delete
  media files under `ALLOWED_ROOTS` too, not just subtitles.
- **Not as root.** It runs as an ordinary user who has access to `ALLOWED_ROOTS`
  and nothing more.
- Every path is resolved before use and must sit inside `ALLOWED_ROOTS`, so
  `..` and symlinks cannot walk out (`safe_path` in `app.py`).
- The GPU worker binds to one LAN address (never a wildcard), takes only a
  token from a mode-600 file (compared in constant time), checks everything it
  is sent (at most 100 MB, 5000 cues, strict field list, audio named by its own
  sha256 and nothing else) and runs as an ordinary user. The CPU worker has no
  network at all: its socket arrives as an open file.
- Saving only ever writes `SYNCED` (and `SYNC` once), atomically, next to the
  video, and refuses a symlink in that place. The original subtitle file is not
  touched. Replacing an embedded track keeps the old one in `.mkvtrack.orig`;
  converting with the button or `convert.py` keeps no copy of the video, the
  check before the swap is the safeguard.

## The API

| Endpoint | Method | Purpose |
|---|---|---|
| `/api/session` | GET | Current Jellyfin session: item, device, position, subtitle tracks |
| `/api/browse?path=` | GET | Directories, videos and subtitles under a path |
| `/api/video/info` | GET | `{fps, duration_ms}` of a video. The page warns when a subtitle has fewer than one cue a minute (videos from 10 minutes): most likely a "forced" one with only the foreign-language lines |
| `/api/subtitle?path=` | GET | The cues as `{start, end, text}` in ms |
| `/api/sync/begin` | POST | `{video_path, source: {srt_path} or {track_id}, language?}` → makes `SYNC` if it is not there yet: `{sync, created, key, from, synced_name, unsure}`, with `unsure` true when `SYNC` was made from a copy that is not certainly the original. `422 {"code": "language_unknown"}`, `409` when the track is not extracted yet |
| `/api/sync/save` | POST | `{video_path, source, language?, cues, stale_ok?}` → writes `SYNCED` and nothing else: `{saved, sync, sync_error, role, key, synced_name, playing, embed}`. `embed` is always `{skipped: "off"}` and an `embed` in the request is ignored with a warning (both for a page that was still open). `409 {"code": "stale_confirm"}` without `stale_ok: true` when the opened subtitle file belongs to an earlier version of the video; nothing is written then |
| `/api/embed/now` | POST | `{video_path, source, language?, confirm?}` → queues the saved `SYNCED` and stops the sessions that play this file: `{pending, stop: "none"\|"stopped"\|"failed"\|"unknown", device, track_name}`. `409` when there is no `SYNCED`, it belongs to an earlier version, it is embedded or being embedded, or two tracks fit; `409 {"code": "ass_confirm"}` without `confirm: "ass_loss"` when ASS/SSA styling would be lost. Nothing is stopped on a refusal |
| `/api/pending` | GET | The embedding queue: open items and those of the last day |
| `/api/pending/cancel` | POST | `{id}` → cancels an item that is waiting |
| `/api/subtitle/save` | POST | `410 Gone`: an old page; reload it |
| `/api/audio/prepare` | POST | Starts the conversion, returns a job key |
| `/api/audio/progress?key=` | GET | State and percentage of that job |
| `/api/audio?key=` | GET | The audio stream |
| `/api/player/seek` | POST | Move the TV player to a position |
| `/api/item/refresh` | POST | After a save: refresh the item in Jellyfin (found by `item_id` or by `video_path`) and wait until the subtitle URL serves the saved times (`{item_id?, video_path, saved_path, kind, track_hint?, expect: [[start_ms, end_ms], ...]}`) |
| `/api/player/refresh` | POST | TV Sync: refresh the item in Jellyfin and make the playing client load the subtitle again (`{session_id, item_id, saved_path, kind: "srt"\|"mkv", track_hint?, method?, manual: true}`; without `manual` it is refused, so that an old page cannot reload a player by itself) |
| `/api/align/where` | GET | Where a job would run now and the server's default method: `{place, label, method}` |
| `/api/align/start` | POST | `{path, sub_path` *or* `track_id, from_ms, lang, scale?, settings?}` (exactly one of `sub_path`/`track_id`; `scale` 0.8–1.25 stretches the original's times, for the frame-rate button; settings include `jump_search_ms` 0 to 600000, `method` window/global, `refine`) → starts aligning from the original on disk, returns `{job, source}`; cues in the request are ignored (logged). `400` for a non-English subtitle, settings out of range or a path outside the media folders, `409` while another job (a mux too) runs |
| `/api/align/job?id=` | GET | State, place and reason, counts; `rows` (new times and status per cue) when finished or with `rows=1`; `shape` (jumps found and the frame-rate proposal) when finished |
| `/api/autosub/start` | POST | `{path, place: "gpu" or "cpu", redo}` → makes `X.AUTO.en.srt` from the audio, returns `{job}`. `400` when the first audio track is not English or the video is too long for the CPU, `409` when the file exists without `redo` or another job runs |
| `/api/autosub/job?path=` | GET | The latest run for this video since the service started: `{state: running/done/failed/stopped, place, place_label, phase, percent, reason, path, cues, jellyfin}`, or `{state: null}` |
| `/api/autosub/stop` | POST | `{path}` → stops the running one; nothing is written |
| `/api/translate/options?path=` | GET | Per target language (`nld`, `eng`): `{exists, complete, auto, blocked, sources, best}`. Reads only |
| `/api/translate/start` | POST | `{path, target, source, redo, sounds}` → makes `X.AUTO.nl.srt` or `.en.srt`; `source` is `null` (the server chooses), `{srt_path}`, `{track_id}` or `{audio: true}`. `400` for a source that cannot be used, `409` when the file exists without `redo`, there is a checked `SYNCED`, or a job runs. Followed and stopped with the two `autosub` routes above; the state then has `kind: "translate"`, `target`, `source_label`, `check` and `check_total` |
| `/api/mkv/tracks?path=` | GET | Tracks in a container, with `editable`/`reason` per track and the language tiles to offer |
| `/api/mkv/extract` | POST | `{path, track_id}` → starts extracting an embedded track, returns `{job}` |
| `/api/mkv/job?id=` | GET | State, percentage, phase and error of a track/mux job; a finished extract also carries `cues` |
| `/api/mkv/save` | POST | `410 Gone`: an old page; reload it |
| `/api/mkv/ingest` | POST | `{video_path, srt_path, language?, drop_srt?}` → starts converting to MKV / embedding the loose subtitle |

## Tests

```bash
python3 -m unittest discover -s tests
```

They work on generated files in temporary folders and need `ffmpeg` and
`mkvtoolnix`. The tests of the page (`tests/test_sync_html.py`) need a headless
Chromium; without it they are skipped and the run says so on its last line. Set
`SYNC_REQUIRE_BROWSER=1` to make that a failure instead.

## License

MIT — see [`LICENSE`](LICENSE).
