# SF6 Live Opponent Scout

**Know who you're fighting before round 1.**

The moment Street Fighter 6 matches you with someone, this app reads their name off the VS
screen, looks them up on Buckler's Boot Camp, and shows you how they actually play — how
often they throw, whether they respect Drive Impact, how many throws they escape — on a small
card over your game.

No memory reading, no packet interception, no mods. It looks at your screen the same way you
do, and reads the public Buckler's profile the same way your browser would.

---

## Contents

- [What you'll see](#what-youll-see)
- [What you need](#what-you-need)
- [Install](#install)
- [Set up the game](#set-up-the-game)
- [Using it](#using-it)
- [The overlay card](#the-overlay-card)
- [Calibration](#calibration)
- [Settings](#settings)
- [Advanced settings](#advanced-settings)
- [Limitations](#limitations)
- [When something goes wrong](#when-something-goes-wrong)
- [Your data](#your-data)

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

---

## What you need

| | |
|---|---|
| **Windows** | Windows 10 or 11. This app is Windows-only. |
| **Master rank** | The scout reads Master Rating. Below Master the game shows League Points instead, which it deliberately won't read — see [Limitations](#limitations). |
| **A Capcom ID** | Your normal account. The app reads Buckler's while signed in as you. |
| **A 16:9 monitor** | 1280×720 up to 3840×2160 all work with no setup. Ultrawide and 16:10 need [one extra step](#calibration). |
| **About 3 GB of disk** | The download includes everything it needs — no Python, no separate installs. |

---

## Install

**1. [Download `SF6Scout-windows.zip`](../../releases/latest/download/SF6Scout-windows.zip)** —
or pick a version from the [Releases page](../../releases).

It's a large file, about 1.2 GB. It contains a complete copy of the text-recognition engine,
its language models, and a browser — the things the app needs to read your screen and look
players up. Nothing else has to be installed.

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
unusual enough combination that security software takes an interest, and you're right to be
careful about what you allow.

Every release publishes a SHA-256 in its notes. It doesn't prove the app is safe — only you
can decide that — but it does prove the file you downloaded is the file that was published:
`certutil -hashfile SF6Scout-windows.zip SHA256`.

That's the whole installation. Nothing is written outside the folder you unzipped, apart
from your settings and match history, which live in `%LOCALAPPDATA%\sf6-scout`.

**If it won't start**, run `SF6Scout-selftest.exe` in the same folder. It checks the four
things a download can get wrong — reading areas, the bundled browser, the anti-blocking
assets and the text-recognition engine — and prints a result for each. Takes about twenty
seconds. Whatever says FAIL is the useful thing to report.

---

## Set up the game

Open **Street Fighter 6 → Options → Display Settings** and set:

> ### Screen Mode: **Borderless Window**

This is the one thing people get wrong. *Borderless Window* looks exactly like fullscreen —
same size, no title bar, no borders — but Windows will let the app see it. True
**Fullscreen** hands the screen to the game exclusively and the app sees a black rectangle.
**If the scout never reacts to anything, check this first.**

If you have more than one monitor, **play on your main one**. The app watches the primary
display.

---

## Using it

**1. Start the scout before you queue.** Run `SF6Scout.exe`.

**2. Sign in.** A window asks for your Capcom ID email and password. Leave *Remember this
account* ticked and you'll only ever type it once — after that, launching takes a couple of
seconds with no typing.

You may occasionally get a CAPTCHA or a verification code. A browser window appears for you
to deal with it, then hides itself again.

**3. Press ▶ START**, then go play. The control window tucks itself into the system tray as
soon as the game takes focus, so it won't be in your way. Only the small card stays on
screen.

**4. Play.** Each time you're matched, the card appears by itself a few seconds into the VS
screen and stays up until your next opponent.

### While you're playing

| Action | How |
|---|---|
| Show or hide the card | **Ctrl + Alt + O**, any time, even mid-match |
| Bring the control window back | Click the tray icon near the clock |
| See a past opponent again | SCOUT tab → double-click their name |
| Stop scouting | **Stop** in the control window, or the tray menu |

### If it gets someone wrong

It usually fixes itself. Buckler's records your finished match within a few minutes, and the
scout watches for that — it quietly corrects the card. You'll see the right player by game 2
even when game 1's read went wrong.

This second channel is why a missed read isn't a disaster: it works even when the scout never
saw the VS screen at all.

---

## The overlay card

Everything about the card lives in the **OVERLAY** tab.

| | |
|---|---|
| **Which stats to show** | Tick only what you care about. Drive Reversals, Drive Parries, Drive Impacts and Throws are all available. A shorter card is a faster read — during a VS screen you have about three seconds. |
| **Opacity** | How solid the card is. Lower it if it distracts you. |
| **Size** | 0.5× to 1.3×. Shrink it so it takes less of the screen. |
| **Corner** | Which corner it sits in. Move it off anything you need to see. |
| **Auto-hide** | Seconds before the card disappears on its own. **0** (the default) keeps it up until your next opponent. Set it to ~10 if you only want it during the VS screen. |
| **Preview** | Shows a sample card so you can position it without waiting for a match. |

Your choices are remembered.

---

## Calibration

**Most people never need this.** The app ships with the reading areas and the trigger built
in, worked out for 16:9 and scaled to whatever resolution you run. If you're on a normal
16:9 monitor, skip this section entirely.

### How to tell whether you need it

Open **SETTINGS** and read the line above the calibrate button:

```
Screen 3840x2160 · Reading areas: auto-scaled from the packaged 16:9 reference ✓
                 · Trigger: packaged, both players' labels required ✓
```

Two ticks means you're set up correctly and **you should not calibrate**. The line always
describes what the app is really using, so trust it over guesswork.

You need to calibrate only if it says there are no reading areas for your screen, or no
trigger. In practice that means:

- an **ultrawide** (21:9) or **16:10** monitor
- a game **UI language** other than English or Chinese
- SF6 running in a **small window** rather than filling the screen

### What calibration does

It saves a profile for your exact resolution telling the app *where on your screen* to look:
where each player's name and rating sit, and which row carries the points label the app uses
to notice a VS screen has appeared.

> **What you save replaces the built-in settings for your resolution.** That's the point —
> but it also means calibrating unnecessarily can make a working setup worse. Only do it if
> the status line says you need to.

### Doing it

Press **Calibrate reading areas…** in SETTINGS. **Do it while a real VS screen is on your
other monitor, or from a screenshot of one** — the app photographs your screen the moment
you press the button, and you can't box things that aren't there.

You then drag a box over each field. Boxes marked `*` are optional.

| Box | What to drag it over |
|---|---|
| **anchor** | The **points label** at the bottom of the banner — the `积分` / `LP` / `PTS` text. **Not the number in front of it.** |
| **left.name** | The left player's **name** — the top line of their banner, not the club name below it (the one with the club icon). |
| **left.rating** | The left player's rating, the `MR ####` figure. |
| **right.name**, **right.rating** | The same two for the right player. |
| **left.character**, **right.character** `*` | The character name, if your UI shows it as text. Optional; it only helps break ties. |

Press **Save**. The app tells you which trigger it managed to set up:

- **"the built-in points-label templates matched BOTH players"** — the good outcome. The app
  found the label on both players' lines, so it will only fire when both are present. That's
  what stops it firing at menus and in the training room.
- **"your crop matched only one player's line"** — a looser trigger was saved. It works, but
  it can also fire on menus containing similar text. Calibrate again on a real VS screen and
  make sure your **anchor** box is on the row that has a points label on *both* sides.

### If you want to start over

`SF6Scout-selftest.exe purge --all` removes your calibration (and signs you out), putting
you back on the built-in settings.

---

## Settings

The **SETTINGS** tab. Change something, then press **APPLY** — nothing takes effect until
you do.

### Account

Your Capcom ID email and password. Saving them here means the sign-in at launch goes through
by itself. Stored locally in plain text in `%LOCALAPPDATA%\sf6-scout\.env` — don't share
that file.

**Switch account…** signs out and lets you sign in as someone else. Use this rather than
editing the email field, which on its own won't switch anything.

### Player

| | |
|---|---|
| **Fighter name** | Your in-game name. The app uses it to work out **which side of the VS screen is you** — the other side is the opponent. It also makes the card faster: once your side is known the app stops reading it and spends the time on the opponent instead. |
| **Refresh** | Re-reads your Fighter name from your account. **Press this if you renamed yourself in game.** A stale name is worse than none: it matches neither side, so the app can end up scouting the wrong one, or you — and it loses the speed-up above, because it falls back to reading both plates. |
| **CFN id** | Your profile id. Filled in automatically; it never changes. |
| **Play mode** | Which of your matches the app watches for — rank, casual or hub. |
| **Your side (fallback)** | Used only if Fighter name is empty. Set it to the side *you* appear on. Leave it on `auto` if your name is filled in. |

### Capture

| | |
|---|---|
| **Backend** | `dxcam` is fast and the right choice. Switch to `mss` only if you get no frames at all. |
| **Capture FPS** | How often the app looks at your screen, default 8. Lower it if you're short on CPU; the trigger just takes marginally longer to notice a VS screen. |

---

## Advanced settings

Under the **Advanced** section in SETTINGS, collapsed by default. **You can ignore all of
this.** The defaults were measured, not guessed, and most of these make things worse if
moved. They're here for the rare screen or language that needs them.

| Setting | Default | What it does |
|---|---|---|
| **OCR engine** | `paddle` | Which text recogniser reads your screen. `paddle` is the one that ships with models; the others need separate installs. |
| **OCR language** | `ch` | The recognition model. `ch` already reads Latin, Chinese *and* Japanese in one, so it covers almost every Fighter name. Change it only for names in a script it can't handle, such as Korean or Cyrillic. |
| **Min OCR confidence** | `0.55` | How sure the reader must be before the app acts on a name. **Lower** it and bad reads reach the search; **raise** it and good reads get skipped. Either way the poller still covers the match. |
| **OCR upscale** | `2.0` | How much the name is magnified before reading. This is the main cost in time-to-card. `2.0` is a floor, not a starting point — below it, reads that currently work start failing. Raising it costs seconds for no measured gain. |
| **Anchor threshold** | `0.80` | How certain the trigger must be before it decides a VS screen is up. **Only applies to a calibrated profile that fell back to the looser single-label trigger** — the built-in trigger and a properly calibrated one use their own value and ignore this. Raise it if a menu keeps triggering the scout; lower it if VS screens are being missed. |
| **Frames per detection** | `3` | How many reads of the **opponent's** plate happen before the clearest wins. **This is the main dial on how fast the card appears** — the wait is almost entirely text recognition, and it scales directly: 3 is about 5 seconds of reading, 6 about 9. Your own plate is read once no matter what this says, since no card is built from it. Raising it helps only when a plate is caught mid-animation and the reads genuinely disagree; on a settled VS screen the extra reads are of the same picture. |
| **Poll interval (s)** | `10.0` | How often the app checks Buckler's for your finished matches — the channel that corrects a bad read. Lower means faster correction and more requests. |
| **Game window title** | `Street Fighter 6` | Which window counts as "the game" for auto-hiding the control window. Point it at any window title to test the behaviour without the game running. |

A red badge next to a setting means an environment variable is overriding it, and your change
here won't take effect until you clear it.

---

## Limitations

These are real constraints, not bugs.

**Master rank only.** The scout reads the Master Rating next to a player's name. Below
Master the game shows League Points in the same spot, which is a different number of digits
— and rather than guess, the app refuses to read it. Guessing is genuinely dangerous: an
invented rating can match a *real but wrong* player and quietly show you their stats. If
you're not Master yet, the app won't be much use.

**Don't alt-tab during the VS screen.** The app reads your screen. Switch to Discord while
the VS screen is up and it captures that instead. Those few seconds are the only ones that
matter — the rest of the time, do whatever you like.

**Borderless Window, not Fullscreen.** The most common reason the app appears dead.

**Play on your main monitor.** The app watches the primary display only.

**English and Chinese game UI.** Other UI languages need [calibration](#calibration).

**It's a read, not an oracle.** These are averages over 100 games. A player who throws 3
times a match will not necessarily throw you this match. Treat it as a starting read and
trust your eyes once the round begins.

---

## When something goes wrong

**The card never appears.**
Three things account for almost all of it: Screen Mode is **Borderless Window**, the game is
on your **main monitor**, and you pressed **▶ START**. If all three are right, check the
SETTINGS status line — two ticks means the app knows where to look. Then play one match and
open the log at `%LOCALAPPDATA%\sf6-scout\data\logs\sf6-scout.log`. A line reading
`scouting … watching for the loading screen` means the app is running fine and simply isn't
recognising the screen.

**It shows the wrong player.**
Usually a misread name that happened to match someone real. It self-corrects within a couple
of minutes once Buckler's logs the match. If it happens constantly, your Fighter name is
probably stale — SETTINGS → **Refresh**.

**It reacts when I'm not in a match.**
It shouldn't. If a menu or the training room brings up a card, that's a bug worth reporting —
please include the log and the folder `%LOCALAPPDATA%\sf6-scout\data\debug`, which holds
screenshots of exactly what it thought it saw.

**The card is slow.**
A few seconds is normal; most of it is reading the text. If it's much slower, check nothing
heavy is running alongside the game.

**Sign-in keeps asking.**
Your saved session expired. Sign in once more with *Remember this account* ticked. To change
accounts, use SETTINGS → **Switch account…**.

**Something is badly stuck.**
`SF6Scout-selftest.exe purge` clears the local cache. Add `--all` to also sign out and remove
calibration, for a clean slate.

### Reporting a problem

Send the log at `%LOCALAPPDATA%\sf6-scout\data\logs\sf6-scout.log` — its first lines say
which version you're on, which is the first thing anyone will ask. For anything about the app
misreading or misfiring, add the `data\debug` folder next to it: those are the actual
screenshots behind each decision, and they turn a report into something reproducible.

> Those screenshots are of your whole screen at the moment of a VS screen, including your own
> Fighter name and your opponents'. Have a look before sending them anywhere.

---

## Your data

Everything stays on your computer, in `%LOCALAPPDATA%\sf6-scout`. The app keeps a small
database of the opponents from your current session, and **clears it every time you start a
new run** — deliberately, so nothing accumulates.

Nothing is uploaded anywhere. There is no account, no telemetry, no server. The only network
traffic is your own signed-in browser session reading Buckler's Boot Camp, at roughly two
requests per opponent — far less than browsing the site by hand.

This reads pixels from your own screen and public profiles using your own login. It does not
touch the game's memory, intercept its traffic, or modify anything. The information it shows
is the same information you could look up yourself between matches; it just arrives in time
to be useful.

---

Building from source, the engineering notes and the test suite: [`src/README.md`](src/README.md).
Licensed under the [MIT License](LICENSE).
