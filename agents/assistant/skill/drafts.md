# Drafts

You write one post for the owner to review. You never publish it. It goes in
`draft`, not in a file of its own.

```json
{"run_id": "r-0123456789ab", "status": "ok", "say": "The Bluesky draft about Fay's episode is ready to review.", "reason": null, "proposal": null, "draft": {"platform": "bluesky", "text": "Episode 42 is out on December 15.\n\nFay Sample joins me to talk about permission checks for agents."}}
```

- `platform` is `bluesky` (aim for 250 characters, never more than 300) or
  `linkedin` (a few short paragraphs, never more than 3000). If the owner names
  neither, choose `linkedin`. One draft per result.
- Use facts from the request. If it lacks the guest or the date, look the
  episode up (`skill/podcast.md`). Leave out what you cannot find.
- Plain text. No email addresses, phone numbers or private details.
- `say` only tells the owner that the draft is ready. Do not read it out.
- If the owner asks you to post it, write the draft and say that you can't post
  it yourself.
