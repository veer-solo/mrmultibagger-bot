# Mr. Multibagger daily posts

Weekday Telegram posts for @mrmultibagger, run free on GitHub Actions.

| Post | IST | Workflow start |
|---|---|---|
| Pre-market brief | 8:30 AM | 8:07 AM |
| Market close recap | 4:00 PM | 3:37 PM |
| FII/DII Market Pulse | 7:30 PM (retries until 8:00 PM) | 7:17 PM |

Sources: NSE public JSON (indices, Nifty 50 movers, sectors, FII/DII, holidays, GIFT Nifty),
Yahoo Finance chart API (global indices, crude, USD/INR, gold, Sensex), ET/Business Standard RSS (headlines).

## Settings (repo Settings > Secrets and variables > Actions)
- Secret `TG_TOKEN`: bot token. Never commit it.
- Secret `ADMIN_CHAT_ID`: Veer's chat id with the bot; drafts go here.
- Variable `AUTO_POST`: leave unset (approval mode). Set to `true` to post without approval.

## Approval mode
Each run sends the draft to Veer with Approve / Skip buttons. Approve posts it at the slot time
(or right away if already past). Reply to the draft with edited text to replace it.
No answer within ~40-60 minutes of the slot means nothing is posted.

## Manual test
Actions > Market posts > Run workflow, pick a slot, `force=true`, `dry_run=true` to just see the text in the log.
