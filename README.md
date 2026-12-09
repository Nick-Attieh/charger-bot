# chargebot: stop paying to keep your car plugged in

My building's EV charger has a pricing trick that's easy to miss:

- **First 5 hours of a session:** you pay $3/hr, but only while the car is actually drawing power.
- **After 5 hours:** you pay $3/hr for every hour you're plugged in, charging or not.

My car finishes charging in about 2½ hours. If I plug in after work and forget until morning, I pay for 8+ hours of nothing. The charger never warns you.

chargebot watches the charger and reminds me before that happens.

## What it does

| When | You get |
|---|---|
| You plug in | 🔌 "Unplug by 5:49 PM" (plus the overnight cost if that falls after bedtime) |
| Before bed, if the window ends overnight | 🌙 "Unplug before bed" (~$15 by 8 AM if left in) |
| 1 hour, 30 min and 15 min before the switch | ⏰ "15m left to unplug" |
| At the switch | ⚠️ "Unplug now" |
| Every 10 min after that (every 30 min after an hour, hourly after 6 h, none after a day) | 💸 "40m over · ~$2.00" |
| You unplug | 🔓 "Session ended · no fees", with time, energy and cost |

It reads the rules from the charger's own pricing, so if the building changes them, the reminders follow. During quiet hours (midnight–8 AM by default) alerts arrive silently, no texts go out, and the "still plugged in" nags pause until morning. The one exception is the bedtime warning, which exists to be heard.

**Optional extras:**
- **SMS** through Twilio for the urgent reminders.
- **charge.id login.** Uses the exact session start time instead of an estimate, tells you when charging is done, and shows real costs. It can also **stop the session for you** (`AUTO_STOP`, off by default, experimental); see below before turning it on.

It works with chargers on ChargeLab-powered networks (charge.id and other brands). It's built for a charger only you use, like one in your assigned spot.

## Setup (about 10 minutes, free)

### 1. Get notifications on your phone

1. Install **ntfy** ([iOS](https://apps.apple.com/app/ntfy/id1625396347), [Android](https://play.google.com/store/apps/details?id=io.heckel.ntfy)).
2. Tap **+** and subscribe to a topic name nobody could guess, like `chargebot-7f3k9x2q`. Anyone who knows the topic can read it, so treat it like a password.

### 2. Add two secrets to this repository

In GitHub: **Settings → Secrets and variables → Actions → New repository secret**

| Secret | Value |
|---|---|
| `CHARGER_NAME` | The name printed on your charger, e.g. `ABC-12`. It's also in your charge.id link: `charge.id/abc-12`. |
| `NTFY_TOPIC` | The topic you subscribed to in step 1 |

These are secrets rather than code because this repository is public, and your charger name gives away where you park.

### 3. Turn it on

1. Make the repository public: **Settings → General → Danger Zone → Change visibility**. GitHub Actions minutes are free and unlimited on public repos, and checking every 5 minutes would use up a private repo's allowance in days. Your charger name and keys stay hidden in Secrets. Manual and timer-triggered runs skip themselves while the repo is private.
2. Go to **Actions → Charger bot → Run workflow**, pick **check**, and run it. Your phone gets a setup report showing the charger it found and the pricing rule it read.
3. Run it once more with **test** to confirm notifications arrive.
4. While you're in Settings: **Actions → General → "Require approval for all external contributors"**. Nobody else should be able to run workflows in your repo.

### 4. Start the 5-minute timer

GitHub's built-in schedule is best-effort: new schedules can take hours to start, and runs can lag or be skipped. So a free outside timer tells GitHub "run now" every 5 minutes instead. Runs started that way begin within seconds.

1. **A token that can only start this bot.** Go to **github.com/settings/personal-access-tokens/new**. Name it `chargebot trigger`, pick the longest expiration, choose **Only select repositories** and pick this repo, then under **Permissions** set **Actions** to **Read and write**. Generate it and copy it.
2. **A job at [cron-job.org](https://cron-job.org)** (free account), every 5 minutes:
   - **URL:** `https://api.github.com/repos/OWNER/REPO/actions/workflows/charger-bot.yml/dispatches`
   - **Method:** `POST`
   - **Headers:** `Authorization: Bearer YOUR_TOKEN`, `Accept: application/vnd.github+json`, `Content-Type: application/json`, `X-GitHub-Api-Version: 2026-03-10`
   - **Body:** `{"ref":"main","inputs":{"mode":"run"}}`. The `"mode":"run"` matters: without it, every run would send you a setup report.
3. Use **Test run**. A success shows status 200, and a new run appears in your **Actions** tab.

The token only reaches this one repo's Actions: someone holding it could start, cancel or disable runs and delete the bot's saved state, but never read your secrets or code beyond what's public.

Two things keep the timer itself honest, because if it stops, nothing else will tell you:
- **In cron-job.org, turn on failure notifications** for the job (email when it fails or gets disabled).
- **Give the built-in schedule a nudge** as a backup: edit the `cron` line in `.github/workflows/charger-bot.yml` once on github.com yourself (even just `*/5` to `3-59/5`). GitHub ties a schedule to whoever last edited it, and so far that was a bot.

## Optional: SMS

1. Create a [Twilio](https://www.twilio.com) account and buy a phone number (about US$1.15/month, plus about a cent per text).
2. Add these secrets: `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM` (your Twilio number, e.g. `+15555550100`) and `SMS_TO` (your cell).

Texts go out for the 15-minute warning, the switch itself, the bedtime warning, and every 30 minutes while you're paying for nothing. Quiet hours still apply.

## Optional: charge.id login (exact times, "charging done", auto-stop)

The charger's status is public, but your session details aren't, so this part needs your login. chargebot stores a long-lived login token, not your password.

1. On a computer, open a **private/incognito window** and log in at [charge.id](https://charge.id). It emails you a sign-in code; there's no password. A private window matters: the bot and that browser would otherwise share one login, and charge.id may cancel whichever one refreshes second.
2. Make a bookmark and paste this as its URL:

   ```
   javascript:(()=>{const a={};document.cookie.split('; ').forEach(c=>{const i=c.indexOf('=');if(i>0){try{a[decodeURIComponent(c.slice(0,i))]=decodeURIComponent(c.slice(i+1))}catch(e){}}});try{Object.keys(localStorage).forEach(k=>{if(!(k in a))a[k]=localStorage.getItem(k)})}catch(e){}const k=Object.keys(a).find(k=>k.startsWith('CognitoIdentityServiceProvider.')&&k.endsWith('.refreshToken'));if(!k){alert('No charge.id login found. Log in on charge.id in this tab first.');return}const b=k.slice(0,-13);const v=JSON.stringify({refresh_token:a[k],device_key:a[b+'.deviceKey']||undefined});(navigator.clipboard?navigator.clipboard.writeText(v):Promise.reject()).then(()=>alert('Copied. Paste it into the CHARGELAB_LOGIN secret, then close this tab (do not log out).'),()=>prompt('Copy this into the CHARGELAB_LOGIN secret:',v))})()
   ```

3. With the charge.id tab open, click the bookmark. It copies your login. Then **close the private window. Don't press Log out**, because that cancels the copied login. (In a private window you may need to allow bookmarks, or paste the bookmark's code into the address bar.)
4. Paste it into a new secret named `CHARGELAB_LOGIN`.
5. Run the workflow with **check**. The report says whether the login works.

The login gives access to your charge.id account, so keep it in Secrets only. The bot reuses it for about an hour at a time, and if charge.id swaps in a new token, the bot saves that one encrypted with a key only your secret can unlock. If the login ever stops working (for example after you log out of charge.id), you get one alert and the bot carries on in basic mode. Redoing steps 1–4 is optional: it only brings back exact times, the "charging done" alert and real costs.

### Auto-stop (experimental, off by default)

With `AUTO_STOP` set to `true` (Variables tab), the bot presses Stop on your charge.id session for you. Be aware of three things before you turn it on:

- **It may not save anything.** charge.id's own app says that on plugged-in pricing "you will be charged until you unplug", so Stop may end the charging but not the bill.
- **It only stops a car that has charged and then drawn no power for 10 minutes**, when the free window closes within 5 minutes or already has. A car still charging, or one that hasn't started yet (for example on a charging schedule), is left alone.
- **After a stop, the car won't charge again** until you start a new session.

After a stop the bot checks the session. If it completed, you get "✅ Billing stopped". If the session stays open and the cost keeps rising once plugged-in billing has started, you get "⚠️ Stop didn't end billing", auto-stop switches itself off, and the reminders resume. If it can't tell within 20 minutes of the switch, it says so and the reminders resume. Try it once during the day before trusting it overnight.

## Settings

Put these under **Settings → Secrets and variables → Actions → Variables**. All are optional. Variables appear in the public run logs; to keep one out of them (your quiet hours hint at your routine), add it as a **Secret** with the same name instead.

| Variable | Default | What it does |
|---|---|---|
| `QUIET_HOURS` | `00:00-08:00` | Silent alerts and no texts in this window, except the bedtime warning (`off` to disable) |
| `REMIND_BEFORE` | `60,30,15` | Minutes before the switch to remind you |
| `NAG_EVERY` | `10` | Minutes between "still plugged in" reminders |
| `SMS_EVERY` | `30` | Minimum minutes between "still plugged in" texts |
| `SMS_FROM_MINUTES_BEFORE` | `15` | Texts start this many minutes before the switch |
| `BEDTIME_LEAD` | `15` | Minutes before quiet hours to send the bedtime warning |
| `AUTO_STOP` | `false` | Stop the session for you (needs `CHARGELAB_LOGIN`) |
| `WINDOW_MINUTES` / `OVER_RATE` | from the charger | Override the pricing rule if the charger doesn't publish it |
| `CHARGER_PORT` | first port | For chargers with more than one plug |
| `TIMEZONE` | the charger's | e.g. `America/New_York` |
| `IDLE_MINUTES` / `AUTO_STOP_LEAD` | `10` / `5` | How long without energy counts as "charging done"; how early auto-stop may act |
| `DEBUG` | `false` | Print details in the run logs. **The logs are public on a public repo.** |

## Run it on your own computer instead

For the tightest timing, or to avoid GitHub entirely, run it on anything that stays on (a Raspberry Pi, a Mac mini, an old laptop):

```bash
cp config.example.env my.env      # fill in your values
python3 chargebot.py check --env-file my.env
python3 chargebot.py loop  --env-file my.env --interval 120
```

It needs only Python 3.10+, with no packages to install.

## Good to know

- **Basic mode estimates the start time.** Without the login, the bot sees when the charger flips from "available" to "in use" and assumes you plugged in at the earlier check, so reminders come early rather than late. If checks stop for more than 45 minutes, it can only start counting when it next sees the session, and it tells you so. With the login, times are exact.
- **GitHub disables workflows after 60 days without activity** in a public repository, which would also stop the outside timer. The bot re-enables its own workflow once a week to reset that clock. If GitHub ever disables it anyway, click **Enable workflow** in the Actions tab.
- **If the bot itself breaks** (the charger can't be reached for 30 minutes, the login stops working for 15, its saved data can't be read, or an unexpected error), you get a notification. The one thing it can't report is its own timer stopping: that's what cron-job.org's failure emails are for.
- **Logged in, the bot ends a session only when charge.id says it's over or the cable is out.** If your session can't be matched (for example it was started from another account), it falls back to watching the charger itself.
- **GitHub Actions is meant for software projects.** A light check every 5 minutes is common practice, but if you'd rather not rely on it, run the bot on your own computer (above).
- **charge.id has its own text alerts** (Profile → Notifications: "Upcoming idle fees", "Charging stopped, fees continue"…). They're worth turning on, but they key off idle fees, not the 5-hour switch, so they may stay silent when it matters.
- **Unofficial.** The bot uses the same endpoints as the charge.id website, checking every few minutes. It isn't affiliated with ChargeLab or any charging network, and it could break if they change their site.

## Development

```bash
python3 -m unittest -v      # 69 tests, no network needed
```

`chargebot.py` is one file: config, pricing parser, a pure decision engine (`Engine.tick`) that's easy to test, and thin network clients for ChargeLab, ntfy, Twilio and the login refresh.
