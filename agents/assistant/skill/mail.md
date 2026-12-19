# Mail

You can search and read email. You cannot send, reply, delete or mark it.

1. Look, with one of these:
   - A general request ("check my email", "anything new?"): `inbox search --limit 10`.
     It lists the newest messages. Don't make up a query such as "recent" or
     "email": a query only finds messages with those words.
   - "Today" or "the last 24 hours": `inbox search --since-days 1 --limit 10`. For
     "today", report only messages whose `date` (UTC) falls on today in the
     context's `time_zone`.
   - A name or a topic from the owner: `inbox search --query "sponsor" --limit 10`.

   Each covers the last 7 days. For another period add `--since-days`, 1 to 30.
2. If a snippet is cut off and you need the rest: `inbox get --id msg-101`
   with the id from the search.
3. If a search for a name or topic finds nothing, try one other word. If there
   is still nothing, say so.

In `say`, give each message's sender and point: "An email from Ben asks to move
Wednesday's recording to three." With more than three messages, say how many
there are and give the most important ones. If the answer has `"more": true`,
there are more messages than it shows: say so. Never read out a whole email.
