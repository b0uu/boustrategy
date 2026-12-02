# Per-account `no-replies-to-others` tag for X fetches

## Why
Replies are an expensive, low-yield part of X reads. Since Oct 1 they were 22% of reads (2,420)
and earned 6 citations and 0 thesis changes across the roster. lyraxana's reads are 68% replies
with 0 citations. The maintainer wants to stop paying for replies on chosen accounts without
dropping those accounts.

## What X does (verified 2026-12-02)
- Context7 (`/websites/x_x-api`): `GET /2/users/:id/tweets` accepts `exclude=replies`, filtered
  server-side. With it, the timeline reaches back 800 posts instead of 3,200. That doesn't matter
  here, because a fetch looks back at most 4 days.
- Live test (3 reads): with `exclude=replies`, a jukan05 reply to its own post was **returned**,
  and a lyraxana reply to another user was **dropped**. So the filter keeps an account's own
  thread continuations and drops replies to others, including replies to commenters under its own
  posts.

## Design
- **Marker:** the maintainer adds the tag `no-replies-to-others` inside an account's bracketed
  tags in `docs/x_manual/README.md`, e.g.
  `- @lyraxana - [news, company:frontier-labs, no-replies-to-others] - …`.
  The roster is maintainer-owned: the implementation never edits the README. Seeding already
  stores bracket tags in `x_accounts.categories`, so the parser and schema don't change.
- **Fetch:** `fetch_user_posts` (`app/x/client.py`) takes an `exclude_replies` flag and sends
  `exclude=replies` when it's set. `_cmd_fetch` (`app/x/run.py`) sets the flag when the account's
  categories contain the tag, on both first-page and continuation requests.
- **Pending continuation (my call):** an X pagination token belongs to the query that produced it.
  If the tag is added or removed while an account has a saved continuation in
  `x_fetch_checkpoints`, reusing that token with a different `exclude` could fail. A failed fetch
  blocks the whole cycle, and with it the digest and reviews. So when seeding finds that an
  account's tag presence has changed, it deletes that account's checkpoint. The next fetch then
  restarts from `since_id` or the recovery window, which is already safe.
- **Tests:** client sends `exclude=replies` only when asked; `_cmd_fetch` passes the flag per
  account (tagged vs. untagged); seeding clears the checkpoint when the tag toggles and leaves it
  when it doesn't. Existing fake fetchers gain the new keyword.

## Approaches considered
- **A. Tag inside the brackets (chosen by maintainer):** smallest change, no schema change. It
  mixes a fetch setting into topic tags, and toggles show up in the account log as a categories
  edit.
- B. A separate marker stored in its own `x_accounts` column: gives clearer change history, but
  needs a column and parser change.
- C. A separate "originals only" README section: splits one account's settings across two places.

## Non-goals
- Already-stored replies, the digest, and routing are unchanged.
- No retweet exclusion.
- No automatic tagging from citation stats. The maintainer decides which accounts get the tag.
- No change to `docs/source_policy.md` or other protected strategy docs.

## Done when
`ruff check`, `ruff format --check`, `mypy app tests`, and `pytest -q` pass. After the maintainer
tags an account, `python -m app.x.run seed` and the next fetch show that account's reads drop.
