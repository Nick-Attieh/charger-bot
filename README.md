# chargebot: stop paying to keep your car plugged in

My building's EV charger has a pricing trick that's easy to miss:

- **First 5 hours of a session:** you pay $3/hr, but only while the car is actually drawing power.
- **After 5 hours:** you pay $3/hr for every hour you're plugged in, charging or not.

My car finishes charging in about 2½ hours. If I plug in after work and forget until morning, I pay for 8+ hours of nothing. The charger never warns you.

chargebot watches the charger and reminds me before that happens.

## What it does

| When | You get |
|---|---|
| You plug in | 🔌 "Plugged in: unplug by 5:49 PM" (with a warning if that falls overnight) |
| Before bed, if the window ends overnight | 🌙 "Unplug before bed: it'll be about $15 by 7:00 AM" |
| 1 hour, 30 min and 15 min before the switch | ⏰ "15m left to unplug" |
| At the switch | ⚠️ "Unplug now: $3.00/hr has started" |
| Every 10 min after that | 💸 "Still plugged in: 40m over (≈ $2.00 extra so far)" |
| You unplug | 🔓 A short summary: time, energy, cost, any fees |

It reads the rules from the charger's own pricing, so if the building changes them, the reminders follow. Nothing pings you during quiet hours (11 PM–7 AM by default), except silently.

**Optional extras:**
- **SMS** through Twilio for the urgent reminders.
- **charge.id login.** Uses the exact session start time instead of an estimate, tells you when charging is done, shows real costs, and can **stop the session for you** once charging is done and the window is about to close (`AUTO_STOP`). Afterwards it watches the bill. If the meter keeps running anyway (some chargers bill until you physically unplug), it tells you and turns auto-stop off.

It works with chargers on ChargeLab-powered networks (charge.id, EVStart and other brands). It's built for a charger only you use, like one in your assigned spot.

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

1. Make the repository public: **Settings → General → Danger Zone → Change visibility**. GitHub Actions minutes are free and unlimited on public repos, and checking every 5 minutes would use up a private repo's allowance in days. Your charger name and keys stay hidden in Secrets. The workflow skips itself while the repo is private.
2. Go to **Actions → Charger bot → Run workflow**, pick **check**, and run it. Your phone gets a setup report showing the charger it found and the pricing rule it read.
3. Run it once more with **test** to confirm notifications arrive.

That's it. It checks every 5 minutes from now on.

## Optional: SMS

1. Create a [Twilio](https://www.twilio.com) account and buy a phone number (about US$1.15/month, plus about a cent per text).
2. Add these secrets: `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM` (your Twilio number, e.g. `+15195550100`) and `SMS_TO` (your cell).

Texts go out for the 15-minute warning, the switch itself, the bedtime warning, and every 30 minutes while you're paying for nothing. Quiet hours still apply.

## Optional: charge.id login (exact times, "charging done", auto-stop)

The charger's status is public, but your session details aren't, so this part needs your login. chargebot stores a long-lived login token, not your password.

1. On a computer, log in at [charge.id](https://charge.id). It emails you a sign-in code; there's no password.
2. Make a bookmark and paste this as its URL:

   ```
   javascript:(()=>{const a={};document.cookie.split('; ').forEach(c=>{const i=c.indexOf('=');if(i>0){try{a[decodeURIComponent(c.slice(0,i))]=decodeURIComponent(c.slice(i+1))}catch(e){}}});try{Object.keys(localStorage).forEach(k=>{if(!(k in a))a[k]=localStorage.getItem(k)})}catch(e){}const k=Object.keys(a).find(k=>k.startsWith('CognitoIdentityServiceProvider.')&&k.endsWith('.refreshToken'));if(!k){alert('No charge.id login found. Log in on charge.id in this tab first.');return}const b=k.slice(0,-13);const v=JSON.stringify({refresh_token:a[k],device_key:a[b+'.deviceKey']||undefined});(navigator.clipboard?navigator.clipboard.writeText(v):Promise.reject()).then(()=>alert('Copied. Paste it into the CHARGELAB_LOGIN secret, then close this tab (do not log out).'),()=>prompt('Copy this into the CHARGELAB_LOGIN secret:',v))})()
   ```

3. With the charge.id tab open, click the bookmark. It copies your login. Closing the tab is fine; just don't press **Log out** on charge.id, because that cancels the copied login.
4. Paste it into a new secret named `CHARGELAB_LOGIN`.
5. To let the bot stop sessions for you, add a **variable** (Variables tab, not Secrets) named `AUTO_STOP` with the value `true`.
6. Run the workflow with **check**. The report says whether the login works.

The login gives access to your charge.id account, so keep it in Secrets only. The bot reuses it for about an hour at a time, and if charge.id swaps in a new token, the bot saves that one encrypted with a key only your secret can unlock. If the login ever stops working (for example after you log out of charge.id), the bot tells you and falls back to basic reminders. Repeat steps 1–4 to refresh it.

**How auto-stop decides:** it only stops a session when the car has drawn no power for 10 minutes and the free window closes within 5 minutes, or has already closed. While the car is still charging, the hourly rate is buying real energy, so it leaves it alone.

After a stop it watches the bill. If the cost is still rising at the next check (about 5 minutes later), you get a warning and the reminders resume. If it stays flat for 15 minutes, you get "✅ Confirmed: billing stopped".

## Settings

Put these under **Settings → Secrets and variables → Actions → Variables**. All are optional.

| Variable | Default | What it does |
|---|---|---|
| `QUIET_HOURS` | `23:00-07:00` | No sounds or texts in this window (`off` to disable) |
| `REMIND_BEFORE` | `60,30,15` | Minutes before the switch to remind you |
| `NAG_EVERY` | `10` | Minutes between "still plugged in" reminders |
| `SMS_EVERY` | `30` | Minimum minutes between "still plugged in" texts |
| `SMS_FROM_MINUTES_BEFORE` | `15` | Texts start this many minutes before the switch |
| `BEDTIME_LEAD` | `15` | Minutes before quiet hours to send the bedtime warning |
| `AUTO_STOP` | `false` | Stop the session for you (needs `CHARGELAB_LOGIN`) |
| `WINDOW_MINUTES` / `OVER_RATE` | from the charger | Override the pricing rule if the charger doesn't publish it |
| `CHARGER_PORT` | first port | For chargers with more than one plug |
| `TIMEZONE` | the charger's | e.g. `America/Toronto` |
| `DEBUG` | `false` | Print details in the run logs. **The logs are public on a public repo.** |

## Run it on your own computer instead

GitHub's 5-minute schedule is best-effort and sometimes runs late. For tighter timing, run it on anything that stays on (a Raspberry Pi, a Mac mini, an old laptop):

```bash
cp config.example.env my.env      # fill in your values
python3 chargebot.py check --env-file my.env
python3 chargebot.py loop  --env-file my.env --interval 120
```

It needs only Python 3.10+, with no packages to install.

## Good to know

- **Basic mode estimates the start time.** Without the login, the bot sees when the charger flips from "available" to "in use" and assumes you plugged in at the earlier check. Reminders come a few minutes early rather than late. With the login, times are exact.
- **GitHub turns off schedules after 60 days without activity** in a public repository. The bot re-enables its own schedule once a week to reset that clock. If GitHub ever pauses it anyway, it emails you first; click **Enable workflow** in the Actions tab.
- **charge.id has its own text alerts** (Profile → Notifications: "Upcoming idle fees", "Charging stopped, fees continue"…). They're worth turning on, but they key off idle fees, not the 5-hour switch, so they may stay silent when it matters.
- **Unofficial.** The bot uses the same endpoints as the charge.id website, checking every few minutes. It isn't affiliated with ChargeLab or any charging network, and it could break if they change their site.

## Development

```bash
python3 -m unittest -v      # 40 tests, no network needed
```

`chargebot.py` is one file: config, pricing parser, a pure decision engine (`Engine.tick`) that's easy to test, and thin network clients for ChargeLab, ntfy, Twilio and the login refresh.
