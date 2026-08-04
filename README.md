# SF6 Live Opponent Scout

**Know who you're fighting before round 1.**

The moment Street Fighter 6 matches you with someone, this app reads their name off the VS
screen, looks them up on Buckler's Boot Camp, and shows you how they actually play — how
often they throw, whether they respect Drive Impact, how many throws they escape — on a small
card over your game.

No memory reading, no packet interception, no mods. It looks at your screen the same way you
do, and reads the public Buckler's profile the same way your browser would.

---

## What you'll see

A few seconds after the VS screen appears, a card shows up in the corner of your screen:

```
  ShotoGangOrDie
  MR 1525  ·  Ken

  DRIVE IMPACTS
    Performed                        1.1
    Opp DI Countered With Own        0.2
  THROWS
    Times Landed                     1.8
    Times Hit By                     1.4
    Throw Escapes                    0.7

  avg per match · last 100 games
```

Those numbers are averages per match over their last 100 games. Someone landing 3.5 throws a
match is going to keep throwing you. Someone with 0.2 throw escapes is not teching. That's
the read you get to take into game 1 instead of game 3.

You choose which stats appear — Drive Reversals, Drive Parries, Drive Impacts and Throws are
all available, and you can show all of them or just the two you care about.

---

## What you need

| | |
|---|---|
| **Windows** | Windows 10 or 11. This app is Windows-only. |
| **Master rank** | The scout reads Master Rating. Below Master the game shows League Points instead, which it deliberately won't read — see [Limitations](#limitations-please-read). |
| **A Capcom ID** | Your normal account. The app reads Buckler's while signed in as you. |
| **A 16:9 monitor** | 1920×1080, 2560×1440, 3840×2160 and 1280×720 all work with no setup. Ultrawide and 16:10 need one extra calibration step. |
| **About 3 GB of disk** | The download includes everything it needs — no Python, no separate installs. |

---

## Download and run

**1. Get the app.** Download `SF6Scout-windows.zip` from the
[Releases page](../../releases).

It's a large file. It contains a complete copy of the text-recognition engine, its language
models, and a browser — the things the app needs to read your screen and look players up.
Nothing else has to be installed.

**2. Unzip it somewhere you own** — your Desktop, `C:\Games\SF6Scout`, anywhere like that.

> **Not into `C:\Program Files`.** The app keeps its language models in its own folder and
> needs to be able to write there. Program Files is protected by Windows and it won't be
> able to.

**3. Run `SF6Scout.exe`.**

**4. Windows will warn you.** It says *"Windows protected your PC"*, because this app isn't
code-signed — that's a certificate that costs money, and this is a small experimental
release. Click **More info**, then **Run anyway**.

If your antivirus quarantines it instead, you'll need to allow it explicitly. Nothing here
is hidden: the app captures your screen, opens a browser, and reads Buckler's. That's an
unusual enough combination that security software takes an interest, and you're right to
be careful about what you allow. The source is all in this repository.

That's the whole installation. There's no setup wizard and nothing is written outside the
folder you unzipped, apart from your settings and match history — those live in
`%LOCALAPPDATA%\sf6-scout`.

### If it doesn't start

Run **`SF6Scout-selftest.exe`**, in the same folder. It checks the four things a download
can get wrong — the reading areas, the bundled browser, the anti-blocking assets and the
text-recognition engine — and prints a result for each. It takes about twenty seconds. If
something says FAIL, that output is the useful thing to report.

---

## Setting up the game

Open **Street Fighter 6 → Options → Display Settings** and set:

- **Screen Mode: Borderless Window**

This matters and it's the one thing people get wrong. *Borderless Window* looks exactly like
fullscreen — same size, no title bar, no borders — but Windows will let the app see it.
True **Fullscreen** mode hands the screen over to the game exclusively and the app sees a
black rectangle. If the scout never reacts to anything, check this setting first.

If you have more than one monitor, **play on your main one**. The app watches the primary
display.

---

## Using it

**1. Start the scout before you start queueing.**

```powershell
sf6-scout run
```

**2. Sign in.** A window asks for your Capcom ID email and password. Leave *Remember this
account* ticked and you'll only ever type it once — after that, launching takes a couple of
seconds with no typing.

You may occasionally get a CAPTCHA or a verification code. A browser window will appear for
you to deal with it, then hide itself again.

**3. Press START** in the control window, then go play. The control window tucks itself into
the system tray as soon as the game takes focus, so it won't be in your way. Only the small
card stays on screen.

**4. Play.** Each time you're matched, the card appears by itself a few seconds into the VS
screen and stays up until your next opponent. Everyone you meet is listed in the control
window's SCOUT tab — double-click any of them to bring their card back.

### While you're playing

| Action | How |
|---|---|
| Show or hide the card | **Ctrl + Alt + O**, any time, even mid-match |
| Bring the control window back | Click the tray icon near the clock |
| See a past opponent again | SCOUT tab → double-click their name |
| Stop scouting | STOP in the control window, or the tray menu |

If the app misreads someone or misses them entirely, it usually fixes itself. Buckler's
records your finished match within a few minutes, and the scout is watching for that — it
will quietly correct the card. You'll see the right player by game 2 even when game 1's read
went wrong.

---

## Limitations (please read)

These are real constraints, not bugs. Knowing them up front will save you confusion.

**Master rank only.** The scout reads the Master Rating number next to a player's name.
Below Master, the game shows League Points in the same spot, which is a different number of
digits — and rather than guess, the app refuses to read it. Guessing there is genuinely
dangerous: an invented rating can match a *real but wrong* player and quietly show you their
stats. If you're not Master yet, the app won't be much use.

**Don't switch away during the VS screen.** The app reads your screen. If you alt-tab to
Discord or your browser while the VS screen is up, it captures whatever's in front instead
and the read fails. Those few seconds are the only ones that matter — the rest of the time
you can do whatever you like.

**Borderless Window, not Fullscreen.** Covered above, and worth repeating because it's the
most common reason the app appears dead.

**Play on your main monitor.** The app watches the primary display only.

**16:9 screens work out of the box.** If you're on an ultrawide or a 16:10 laptop, the
reading areas won't line up. Run `sf6-scout calibrate` once and drag the boxes over both
players' names and ratings.

**It's a read, not an oracle.** These are averages over 100 games. A player who throws 3
times a match will not necessarily throw you this match. Treat it as a starting read, and
trust your eyes over the card once the round begins.

**One language of the game UI at a time.** The trigger ships with templates for the English
and Chinese interfaces. Other UI languages may need `sf6-scout calibrate`.

---

## Making it yours

Open the control window and use the **OVERLAY** tab:

- **Which stats to show** — tick only what you care about. A shorter card is a faster read.
- **Opacity, size and corner** — put it where it won't cover anything you need.
- **Auto-hide** — seconds before the card disappears on its own. The default, 0, leaves it
  up until your next opponent.
- **Preview** — see your changes on a sample card without waiting for a match.

The **SETTINGS** tab holds your identity (Fighter name, CFN ID) and capture options. Most
people never need to touch it. One button worth knowing: **Refresh**, which re-reads your
Fighter name from your account after you rename yourself in game. The app uses your name to
work out which side of the VS screen is *you*, so a stale name genuinely matters.

---

## When something goes wrong

**The card never appears.**
Check Screen Mode is **Borderless Window**, the game is on your main monitor, and you pressed
START. If all three are right, play one match and look at
`%LOCALAPPDATA%\sf6-scout\data\logs\sf6-scout.log` — a line
saying `scouting … watching for the loading screen` means the app is running correctly and
just isn't recognising the screen.

**It shows the wrong player.**
Usually a misread name that happened to match someone real. It self-corrects within a couple
of minutes once Buckler's logs the match. If it happens constantly, your Fighter name may be
stale — SETTINGS → **Refresh**.

**The card is slow.**
Expect a few seconds. Most of that is reading the text. If it's much slower, drop
`SF6_OCR_UPSCALE` to `2.0` in your `.env` (this is already the default) and make sure nothing
else heavy is running.

**Sign-in keeps asking.**
Your saved session expired. Sign in once more with *Remember this account* ticked. To switch
accounts entirely, use SETTINGS → **Switch account…** — editing the email field alone won't
do it.

**Something is badly stuck.**
`sf6-scout purge` clears the local cache. `sf6-scout purge --all` also signs you out and
removes calibration, giving you a clean slate.

---

## Your data

Everything stays on your computer, in `%LOCALAPPDATA%\sf6-scout`. The app keeps a small
database there holding the opponents from your current session, and **it clears that every
time you start a new run** — this is deliberate, so nothing accumulates.

Nothing is uploaded anywhere. There is no account, no telemetry, no server. The only network
traffic is your own signed-in browser session reading Buckler's Boot Camp, at roughly two
requests per opponent — far less than browsing the site yourself.

Your Capcom ID password is stored only if you tick *Remember this account*, and only in
`%LOCALAPPDATA%\sf6-scout\.env` on your own machine. Don't share that file.

---

## Playing fair

This reads pixels from your own screen and public profiles from Buckler's Boot Camp using
your own login. It does not touch the game's memory, intercept its traffic, or modify
anything — those are bannable and are firmly out of scope.

The information it shows you is the same information you could look up by hand between
matches. It just gets it to you in time to be useful.

Use your own account, don't run it at volume, and don't redistribute what it collects.

---

## Extra commands

Double-clicking `SF6Scout.exe` starts scouting, which is all most people need. The same
executable takes a command if you want one — open PowerShell in the app folder and run:

| Command | What it does |
|---|---|
| `.\SF6Scout.exe` | Start the app — sign-in, control window and overlay |
| `.\SF6Scout.exe calibrate` | Set the reading areas by hand (ultrawide and 16:10 screens) |
| `.\SF6Scout.exe gui` | Open the interface with no game and no sign-in, to adjust the overlay |
| `.\SF6Scout-selftest.exe` | Check the install and print a report |
| `.\SF6Scout-selftest.exe purge` | Clear the local cache; add `--all` to also sign out |
| `.\SF6Scout-selftest.exe ocr-test <image>` | Test the reader against a saved screenshot |

Use `SF6Scout-selftest.exe` for anything that prints — the main app is a windowed program
with nowhere to print to, so text output would be invisible.

Settings live in `%LOCALAPPDATA%\sf6-scout\.env`. Every option is documented in
[`.env.example`](.env.example) in this repository.

---

## For developers

Engineering notes, the live-verified findings behind each design decision, the module map and
the test instructions are in [`docs/internals.md`](docs/internals.md).

```powershell
git clone https://github.com/<owner>/StreetFessor6.git
cd StreetFessor6
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -e ".[paddle,dev]"
playwright install chromium
$env:PYTHONPATH = "src"; python -m pytest tests/ -q
sf6-scout run
```

From a checkout the app keeps its `.env`, `data/` and `calibration/` in the working
directory, exactly as it always has; only a packaged build uses `%LOCALAPPDATA%`.

Building the distributable: [`packaging/build.py`](packaging/build.py).

Licensed under the [MIT License](LICENSE).
